"""Derive wire schemas from endpoint inputs and outputs."""

from __future__ import annotations

from http import HTTPStatus
from itertools import chain
from typing import Any, get_origin

from pydantic import TypeAdapter
from pydantic.fields import FieldInfo
from pydantic.json_schema import GenerateJsonSchema, JsonSchemaMode
from pydantic_core import core_schema, to_jsonable_python

from canary_framework.core import DeclarationError
from canary_framework.web.asgi.app.http.response import Response, _empty
from canary_framework.web.asgi.app.injection.endpoint import Endpoint, _none_status
from canary_framework.web.asgi.app.injection.parameter import Param
from canary_framework.web.asgi.app.injection.sources import base_type, non_nullable
from canary_framework.web.asgi.app.openapi.operation import _JSON, _JSON_MEDIA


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
