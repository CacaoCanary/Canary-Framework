"""OpenAPI 3.1 from an endpoint table, with optional Swagger UI and ReDoc routes.

`openapi` 仅读取接口表。需要同时提供文档服务时，让应用继承 `OpenAPI`；
文档也是普通接口，照常经过应用的路由、中间件和拦截器。
"""

from __future__ import annotations

import inspect
import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from html import escape
from http import HTTPStatus
from types import UnionType
from typing import Annotated, Any, ClassVar, Union, get_args, get_origin

from pydantic import TypeAdapter
from pydantic.json_schema import GenerateJsonSchema, JsonSchemaMode
from pydantic_core import core_schema, to_json, to_jsonable_python

from canary_framework.core import DeclarationError, init
from canary_framework.web.asgi.app.app import App
from canary_framework.web.asgi.app.binding import Endpoint, Param
from canary_framework.web.asgi.app.http import Response
from canary_framework.web.asgi.app.routes import WEBSOCKET, get

__all__ = ["OpenAPI", "openapi", "operation"]

type _JSON = dict[str, Any]
type _Security = Sequence[Mapping[str, Sequence[str]]]
type _Responses = Mapping[int | str, str | type | _JSON]
_MARK = "__canary_openapi__"
_JSON_MEDIA = "application/json"


@dataclass(frozen=True, slots=True)
class _Operation:
    tags: Sequence[str] = ()
    summary: str | None = None
    description: str | None = None
    operation_id: str | None = None
    responses: _Responses | None = None
    security: _Security | None = None
    deprecated: bool = False
    include_in_schema: bool = True


def operation[F: Callable[..., Any]](
    *,
    tags: Sequence[str] = (),
    summary: str | None = None,
    description: str | None = None,
    operation_id: str | None = None,
    responses: _Responses | None = None,
    security: _Security | None = None,
    deprecated: bool = False,
    include_in_schema: bool = True,
) -> Callable[[F], F]:
    """Describe an endpoint without wrapping it or changing its behaviour.

    `responses` 的值可为说明文字、JSON 模型类型或完整的 OpenAPI Response 对象。
    `security` 只描述鉴权要求，执行鉴权仍由应用负责。
    """
    mark = _Operation(
        tags, summary, description, operation_id, responses, security, deprecated, include_in_schema
    )

    def decorate(fn: F) -> F:
        setattr(fn, _MARK, mark)
        return fn

    return decorate


class _WireSchema(GenerateJsonSchema):
    """Match the endpoint serializer's default alias policy."""

    def model_schema(self, schema: core_schema.ModelSchema) -> _JSON:
        # 输入用校验别名；输出遵循各模型的 serialize_by_alias，和 dump_json 一致。
        previous = self.by_alias
        if self.mode == "serialization":
            self.by_alias = schema["cls"].model_config.get("serialize_by_alias", False)
        try:
            return super().model_schema(schema)
        finally:
            self.by_alias = previous


class _Schemas:
    """Collect placeholders, then resolve all references in one pass."""

    def __init__(self) -> None:
        self._targets: list[_JSON] = []
        self._inputs: list[tuple[int, JsonSchemaMode, TypeAdapter[Any]]] = []

    def add(self, annotation: Any, mode: JsonSchemaMode = "validation") -> _JSON:
        target: _JSON = {}
        self._inputs.append((len(self._targets), mode, TypeAdapter(annotation)))
        self._targets.append(target)
        return target

    def resolve(self) -> _JSON:
        # 同一批次计算引用，pydantic 才能为同名模型和输入/输出不同的模型分配独立名称。
        refs, definitions = TypeAdapter.json_schemas(
            self._inputs,
            ref_template="#/components/schemas/{model}",
            schema_generator=_WireSchema,
        )
        for (index, _), schema in refs.items():
            target = self._targets[index]
            target.update(schema | target)
        return dict(definitions.get("$defs", {}))


def _inputs(params: Iterable[Param]) -> Iterator[Param]:
    """Iterate the public inputs, including those consumed by providers."""
    for param in params:
        if param.source == "inject":
            yield from _inputs(getattr(param, "inputs", ()))
        elif param.source not in ("request", "websocket"):
            yield param


def _inner(annotation: Any) -> Any:
    """Unwrap Annotated and Optional for the two binary wire formats."""
    if get_origin(annotation) is Annotated:
        return _inner(get_args(annotation)[0])
    if get_origin(annotation) in (Union, UnionType):
        rest = [item for item in get_args(annotation) if item is not type(None)]
        if len(rest) == 1:
            return _inner(rest[0])
    return annotation


def _request(params: Iterable[Param], schemas: _Schemas) -> _JSON:
    """Group ordinary parameters, JSON bodies and form parts by wire name."""
    selected: dict[tuple[str, str], Param] = {}
    for param in _inputs(params):
        name = getattr(param, "alias", None) or param.name
        if param.source == "header":
            name = name.lower()
        key = param.source, name
        if key not in selected or (param.required and not selected[key].required):
            selected[key] = param

    request: _JSON = {}
    fields: _JSON = {}
    required = []
    multipart = False
    for (source, name), param in selected.items():
        inner = _inner(param.annotation)
        raw = source == "body" and inner is bytes
        if source == "file" or raw:
            schema: _JSON = {"type": "string", "format": "binary"}
            if get_origin(inner) is list:
                schema = {"type": "array", "items": schema}
        else:
            schema = schemas.add(param.annotation)
            if not param.required and source != "path":
                schema["default"] = to_jsonable_python(param.default)

        if source == "body":
            media = "application/octet-stream" if raw else _JSON_MEDIA
            request["requestBody"] = {
                "required": param.required,
                "content": {media: {"schema": schema}},
            }
        elif source in ("file", "form"):
            multipart |= source == "file"
            fields[name] = schema
            if param.required:
                required.append(name)
        else:
            request.setdefault("parameters", []).append(
                {
                    "in": source,
                    "name": name,
                    "schema": schema,
                    "required": source == "path" or param.required,
                }
            )
    if fields:
        form: _JSON = {"type": "object", "properties": fields}
        if required:
            form["required"] = required
        media = "multipart/form-data" if multipart else "application/x-www-form-urlencoded"
        request["requestBody"] = {"required": bool(required), "content": {media: {"schema": form}}}
    return request


def _response(code: str, model: Any, schemas: _Schemas) -> _JSON:
    """Describe the status and JSON emitted by a typed endpoint."""
    try:
        description = HTTPStatus(int(code)).phrase
    except ValueError:
        description = "Response"
    response: _JSON = {"description": description}
    if (
        model is not Any
        and model is not type(None)
        and not (isinstance(model, type) and issubclass(model, Response))
        and code not in ("204", "304")
    ):
        response["content"] = {_JSON_MEDIA: {"schema": schemas.add(model, "serialization")}}
    return response


def _describe(endpoint: Endpoint, meta: _Operation, schemas: _Schemas) -> _JSON:
    """Translate one operation to OpenAPI, leaving references for the batch pass."""
    result = _request(endpoint.params, schemas)
    status = 204 if endpoint.returns is type(None) and endpoint.status == 200 else endpoint.status
    declared = {str(code): value for code, value in (meta.responses or {}).items()}
    responses: dict[str, _JSON] = {}
    if str(status) not in declared:
        responses[str(status)] = _response(str(status), endpoint.returns, schemas)
    if result:
        responses.setdefault("422", {"description": "Request validation failed"})
    for code, value in declared.items():
        if not re.fullmatch(r"default|[1-5](?:[0-9]{2}|XX)", code):
            raise DeclarationError(f"{endpoint.name}: invalid response code {code!r}")
        if isinstance(value, type):
            responses[code] = _response(code, value, schemas)
        elif isinstance(value, str):
            responses[code] = {"description": value}
        else:
            if "description" not in value and "$ref" not in value:
                raise DeclarationError(f"{endpoint.name}: response {code} needs a description")
            responses[code] = deepcopy(value)
    result["responses"] = responses

    head, _, tail = (inspect.getdoc(endpoint.call) or "").partition("\n")
    if summary := meta.summary if meta.summary is not None else head:
        result["summary"] = summary
    if description := meta.description if meta.description is not None else tail.strip():
        result["description"] = description
    if meta.tags:
        result["tags"] = list(meta.tags)
    if meta.deprecated:
        result["deprecated"] = True
    if meta.security is not None:
        result["security"] = [{k: list(v) for k, v in item.items()} for item in meta.security]
    return result


def openapi(
    endpoints: Iterable[Endpoint],
    title: str,
    version: str = "0.1.0",
    *,
    description: str = "",
    security_schemes: Mapping[str, _JSON] | None = None,
) -> _JSON:
    """Build an OpenAPI 3.1 document from the public endpoint table.

    每次生成一份独立的字典。WebSocket 和显式隐藏的接口不进入文档。
    """
    schemes = deepcopy(dict(security_schemes or {}))
    schemas = _Schemas()
    paths: _JSON = {}
    templates: dict[str, str] = {}
    ids: set[str] = set()
    for endpoint in endpoints:
        meta: _Operation = getattr(endpoint.call, _MARK, _Operation())
        if endpoint.method == WEBSOCKET or not meta.include_in_schema:
            continue
        template = re.sub(r"\{[^}]+\}", "{}", endpoint.path)
        if templates.setdefault(template, endpoint.path) != endpoint.path:
            raise DeclarationError(
                f"OpenAPI: conflicting path templates {templates[template]} and {endpoint.path}"
            )
        path = paths.setdefault(endpoint.path, {})
        method = endpoint.method.lower()
        if method in path:
            raise DeclarationError(f"OpenAPI: duplicate {endpoint.method} {endpoint.path}")

        operation_id = meta.operation_id or endpoint.name
        if meta.operation_id and operation_id in ids:
            raise DeclarationError(f"OpenAPI: duplicate operationId {operation_id!r}")
        suffix = 1
        while operation_id in ids:
            suffix += 1
            operation_id = f"{endpoint.name}_{suffix}"
        ids.add(operation_id)
        for requirement in meta.security or ():
            for name in requirement:
                if name not in schemes:
                    raise DeclarationError(f"{endpoint.name}: unknown security scheme {name!r}")
        operation = _describe(endpoint, meta, schemas)
        operation["operationId"] = operation_id
        path[method] = operation
    info = {"title": title, "version": version}
    if description:
        info["description"] = description
    components: _JSON = {"schemas": schemas.resolve()}
    if schemes:
        components["securitySchemes"] = schemes
    return {"openapi": "3.1.0", "info": info, "paths": paths, "components": components}


_SWAGGER = "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5"


class OpenAPI(App):
    """An opt-in application with its own OpenAPI document and two interactive views.

    继承该类即可开启三条文档路由。覆盖 `build_document()` 定制文档，
    或使用独立的 `openapi()` 函数决定文档由谁提供。
    """

    title = "Canary API"
    version = "0.1.0"
    description = ""
    security_schemes: ClassVar[Mapping[str, _JSON]] = {}
    swagger_js = f"{_SWAGGER}/swagger-ui-bundle.js"
    swagger_css = f"{_SWAGGER}/swagger-ui.css"
    redoc_js = "https://cdn.jsdelivr.net/npm/redoc@2/bundles/redoc.standalone.js"

    def build_document(self) -> _JSON:
        """Generate the document once after the routes are assembled."""
        return openapi(
            self.endpoints,
            self.title,
            self.version,
            description=self.description,
            security_schemes=self.security_schemes,
        )

    @init
    def _describe_api(self) -> None:
        self._document = to_json(self.build_document())

    @get("/openapi.json")
    @operation(include_in_schema=False)
    async def openapi_json(self) -> Response:
        return Response(self._document, media_type=_JSON_MEDIA)

    @get("/docs")
    @operation(include_in_schema=False)
    async def swagger_ui(self) -> Response:
        return self._page(
            f'<link rel="stylesheet" href="{escape(self.swagger_css)}">'
            '<div id="swagger-ui"></div>'
            f'<script src="{escape(self.swagger_js)}"></script>'
            '<script>SwaggerUIBundle({url:"./openapi.json",dom_id:"#swagger-ui",'
            "validatorUrl:null,queryConfigEnabled:false})</script>"
        )

    @get("/redoc")
    @operation(include_in_schema=False)
    async def redoc(self) -> Response:
        return self._page(
            '<div id="redoc"></div>'
            f'<script src="{escape(self.redoc_js)}"></script>'
            '<script>Redoc.init("./openapi.json",{disableGoogleFont:true},'
            'document.getElementById("redoc"))</script>'
        )

    def _page(self, body: str) -> Response:
        html = (
            '<!doctype html><html><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f"<title>{escape(self.title)}</title></head><body>{body}</body></html>"
        )
        return Response(html, media_type="text/html; charset=utf-8")
