"""OpenAPI 3.1 from an endpoint table, with optional Swagger UI and ReDoc routes.

`openapi` 仅读取接口表。需要同时提供文档服务时，让应用继承 `OpenAPI`；
文档也是普通接口，照常经过应用的路由、中间件和拦截器。
"""

from __future__ import annotations

import inspect
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from html import escape
from http import HTTPStatus
from itertools import chain
from typing import Any, ClassVar, get_origin

from pydantic import TypeAdapter
from pydantic.fields import FieldInfo
from pydantic.json_schema import GenerateJsonSchema, JsonSchemaMode
from pydantic_core import core_schema, to_json, to_jsonable_python

from canary_framework.core import DeclarationError, init
from canary_framework.web.asgi.app.app import App
from canary_framework.web.asgi.app.binding import Endpoint, Param, _none_status
from canary_framework.web.asgi.app.http import Response, _empty
from canary_framework.web.asgi.app.params import base_type, non_nullable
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


def _fields(endpoint: Endpoint) -> dict[tuple[str, str], list[Param]]:
    """Use the compiled provider order, visiting shared dependencies only once."""
    groups: dict[tuple[str, str], list[Param]] = {}
    inputs = chain.from_iterable(provider.params for provider in endpoint._providers)
    for param in chain(endpoint.params, inputs):
        source = param.source
        if source in ("request", "websocket", "context", "inject"):
            continue
        name = param.alias.lower() if source == "header" else param.alias
        # 文件和文本共享表单的名字空间。不能将同一个值同时解释成两种编码。
        key = ("form" if source == "file" else source, name)
        group = groups.setdefault(key, [])
        if group:
            first = group[0]
            if first.source != source or base_type(non_nullable(first.annotation)) != base_type(
                non_nullable(param.annotation)
            ):
                raise DeclarationError(
                    f"OpenAPI: conflicting {key[0]} field {name!r} at "
                    f"{first._where}.{first.name} and {param._where}.{param.name}"
                )
        group.append(param)
    return groups


def _field_schema(group: list[Param], required: bool, schemas: _Schemas) -> _JSON:
    """Intersect constraints. A default must apply to every consumer."""
    first = group[0]
    if first.source == "file":
        binary: _JSON = {"type": "string", "format": "binary"}
        if get_origin(base_type(non_nullable(first.annotation))) is list:
            return {"type": "array", "items": binary}
        return binary
    if first.source == "body" and not first._json:
        return schemas.add(non_nullable(first.annotation))

    parts = [schemas.add(first.annotation)]
    parts.extend(schemas.add(p.annotation) for p in group[1:] if p.annotation != first.annotation)
    schema = parts[0] if len(parts) == 1 else {"allOf": parts}
    if not required:
        default = to_jsonable_python(first.default)
        if all(to_jsonable_python(p.default) == default for p in group[1:]):
            schema["default"] = default
    return schema


def _field_description(group: list[Param]) -> _JSON:
    # 只复制当前使用位置的说明，模型本身及示例仍由 pydantic 生成。
    descriptions = dict.fromkeys(
        field.description
        for param in group
        for field in getattr(param.annotation, "__metadata__", ())
        if isinstance(field, FieldInfo) and field.description
    )
    return {"description": "\n\n".join(descriptions)} if descriptions else {}


def _request(endpoint: Endpoint, schemas: _Schemas) -> _JSON:
    """Group ordinary parameters, JSON bodies and form parts by wire name."""
    request: _JSON = {}
    fields: _JSON = {}
    required = []
    multipart = False
    for (source, name), group in _fields(endpoint).items():
        first = group[0]
        mandatory = any(param.required for param in group)
        schema = _field_schema(group, mandatory, schemas)
        if source == "body":
            media = _JSON_MEDIA if first._json else "application/octet-stream"
            request["requestBody"] = {
                **_field_description(group),
                "required": mandatory,
                "content": {media: {"schema": schema}},
            }
        elif source == "form":
            multipart |= first.source == "file"
            fields[name] = schema
            if mandatory:
                required.append(name)
        else:
            request.setdefault("parameters", []).append(
                {
                    **_field_description(group),
                    "in": source,
                    "name": name,
                    "schema": schema,
                    "required": mandatory,
                }
            )
    if fields:
        form: _JSON = {"type": "object", "properties": fields}
        if required:
            form["required"] = required
        content = {"multipart/form-data": {"schema": form}}
        if not multipart:
            content["application/x-www-form-urlencoded"] = {"schema": form}
        request["requestBody"] = {"required": bool(required), "content": content}
    return request


def _response(code: str, model: Any, schemas: _Schemas) -> _JSON:
    """Describe the status and JSON emitted by a typed endpoint."""
    try:
        description = HTTPStatus(int(code)).phrase
    except ValueError:
        description = "Response"
    response: _JSON = {"description": description}
    inner = base_type(model)
    if (
        inner is not Any
        and inner is not type(None)
        and not (isinstance(inner, type) and issubclass(inner, Response))
        and not (code.isdigit() and _empty(int(code)))
    ):
        response["content"] = {_JSON_MEDIA: {"schema": schemas.add(model, "serialization")}}
    return response


def _success(endpoint: Endpoint, declared: _JSON, schemas: _Schemas) -> dict[str, _JSON]:
    """A top-level None is an empty message. Nested nulls are still JSON values."""
    responses: dict[str, _JSON] = {}
    model = non_nullable(endpoint.returns)
    empty = str(_none_status(endpoint.status))
    status = str(endpoint.status)
    if base_type(model) is type(None):
        return {empty: _response(empty, type(None), schemas)}
    if status not in declared or isinstance(declared[status], str):
        responses[status] = _response(status, Any if endpoint.method == "HEAD" else model, schemas)
    if model != endpoint.returns:
        if empty != status:
            responses[empty] = _response(empty, type(None), schemas)
        elif "content" in responses.get(status, {}):
            responses[status]["description"] += ". The response body may be empty."
    return responses


def _describe(endpoint: Endpoint, meta: _Operation, schemas: _Schemas) -> _JSON:
    """Translate one operation to OpenAPI, leaving references for the batch pass."""
    result = _request(endpoint, schemas)
    declared = {str(code): value for code, value in (meta.responses or {}).items()}
    responses = _success(endpoint, declared, schemas)
    if result:
        responses.setdefault("422", {"description": "Request validation failed"})
    if body := result.get("requestBody"):
        content = body["content"]
        if _JSON_MEDIA in content:
            responses.setdefault(
                "415", {"description": "Expected application/json or application/*+json"}
            )
        elif "application/octet-stream" not in content:
            responses.setdefault("400", {"description": "Malformed form data"})
            responses.setdefault("415", {"description": "Expected form data"})
            responses.setdefault("413", {"description": "Form limit exceeded"})
    for code, value in declared.items():
        if not re.fullmatch(r"default|[1-5](?:[0-9]{2}|XX)", code):
            raise DeclarationError(f"{endpoint.name}: invalid response code {code!r}")
        if isinstance(value, type):
            responses[code] = _response(code, value, schemas)
        elif isinstance(value, str):
            responses.setdefault(code, {})["description"] = value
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
    ids: dict[str, int] = {}  # 已分配的名字及用它生成的最大后缀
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
        if operation_id in ids:
            # 同名接口从上次分配的位置继续，并跳过已被显式名称占用的后缀。
            suffix = ids[endpoint.name]
            while operation_id in ids:
                suffix += 1
                operation_id = f"{endpoint.name}_{suffix}"
            ids[endpoint.name] = suffix
        ids[operation_id] = 1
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
        document = openapi(
            self.endpoints,
            self.title,
            self.version,
            description=self.description,
            security_schemes=self.security_schemes,
        )
        if self.max_body_size is not None:
            for path in document["paths"].values():
                for operation in path.values():
                    if "requestBody" in operation:
                        operation["responses"].setdefault(
                            "413", {"description": "Request body too large"}
                        )
        return document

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

    _relative_routes = (openapi_json, swagger_ui, redoc)

    def _page(self, body: str) -> Response:
        html = (
            '<!doctype html><html><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f"<title>{escape(self.title)}</title></head><body>{body}</body></html>"
        )
        return Response(html, media_type="text/html; charset=utf-8")
