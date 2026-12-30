"""Build the OpenAPI document from the compiled endpoint table."""

from __future__ import annotations

import inspect
import re
from collections.abc import Iterable, Mapping
from copy import deepcopy

from canary_framework.core import DeclarationError
from canary_framework.web.asgi.app.injection.endpoint import Endpoint
from canary_framework.web.asgi.app.openapi.operation import (
    _JSON,
    _JSON_MEDIA,
    _MARK,
    _Operation,
)
from canary_framework.web.asgi.app.openapi.schema import _request, _response, _Schemas, _success
from canary_framework.web.asgi.app.routing.routes import WEBSOCKET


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
