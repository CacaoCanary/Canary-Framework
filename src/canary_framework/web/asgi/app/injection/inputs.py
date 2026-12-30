"""Read and validate inputs and bind injected values."""

from __future__ import annotations

import re
from typing import Any

from pydantic import ValidationError

from canary_framework.core import Context
from canary_framework.web.asgi.app.http.connection import HTTPError, Lifetime
from canary_framework.web.asgi.app.http.forms import UploadFile
from canary_framework.web.asgi.app.http.request import Request
from canary_framework.web.asgi.app.http.websocket import WebSocket
from canary_framework.web.asgi.app.injection.parameter import Param

_JSON = "application/json"
_JSON_SUFFIX = re.compile(r"application/[!#$%&'*+.^_`|~0-9a-z-]+\+json")


def _inject(params: tuple[Param, ...], arguments: dict[str, Any], ctx: Context) -> None:
    for param in params:
        if param._provider is not None:
            arguments[param.name] = ctx.get(param._provider)


async def _read(
    params: tuple[Param, ...],
    connection: Request | WebSocket,
    errors: list[dict[str, Any]],
    scope: Lifetime = "call",
) -> dict[str, Any]:
    arguments: dict[str, Any] = {}
    for param in params:
        source = param.source
        if source == "inject":
            continue
        if source == "context":
            arguments[param.name] = connection._context(scope)
            continue
        if source in ("request", "websocket"):
            arguments[param.name] = connection
            continue
        if source == "body":
            assert isinstance(connection, Request)  # WebSocket 接口在建表时就拒绝了 body
            value: Any = await connection.body()
            absent = not value
            if not absent and param._json:
                _check_json_media(connection)
        elif source == "path":
            value, absent = connection.path_params[param.alias], False
        elif source == "cookie":
            value = connection.cookies.get(param.alias)
            absent = value is None
        else:
            values: list[Any]
            if source == "header":
                values = connection.headers.getlist(param.alias)
            elif source in ("form", "file"):
                assert isinstance(connection, Request)
                values = (await connection.form()).getlist(param.alias)
                if any(isinstance(v, UploadFile) != (source == "file") for v in values):
                    errors.append(
                        {"loc": _loc(param), "msg": "Invalid form field", "type": "form_type"}
                    )
                    continue
            else:
                values = connection.query.get(param.alias, [])
            absent = not values
            value = values if param._many else values[-1] if values else None
            if source == "file" and not absent:
                arguments[param.name] = value
                continue
        if absent:
            if param.required:
                errors.append({"loc": _loc(param), "msg": "Field required", "type": "missing"})
            continue
        try:
            arguments[param.name] = param._validate(value)
        except ValidationError as exc:
            for item in exc.errors(include_url=False, include_context=False, include_input=False):
                loc = [*_loc(param), *item["loc"]]
                errors.append({"loc": loc, "msg": item["msg"], "type": item["type"]})
    return arguments


def _check_json_media(request: Request) -> None:
    types = request.headers.getlist("content-type")
    if not types:
        return
    media = types[0].partition(";")[0].strip().lower()
    if len(types) != 1 or (media != _JSON and not _JSON_SUFFIX.fullmatch(media)):
        raise HTTPError(415)


def _loc(param: Param) -> list[str]:
    return ["body"] if param.source == "body" else [param.source, param.alias]
