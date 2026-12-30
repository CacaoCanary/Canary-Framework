"""Compile endpoint signatures and provider dependencies once at startup."""

from __future__ import annotations

import dataclasses
import inspect
import typing
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel

from canary_framework.core import Canary, Context, DeclarationError, deps_of, scope_of
from canary_framework.web.asgi.app.http.connection import Lifetime
from canary_framework.web.asgi.app.http.request import Request
from canary_framework.web.asgi.app.http.websocket import WebSocket
from canary_framework.web.asgi.app.injection.parameter import _MISSING, Param, _Provider
from canary_framework.web.asgi.app.injection.provider import Inject, resolver
from canary_framework.web.asgi.app.injection.sources import base_type, non_nullable, split_source


class _Plan:
    """Compile one endpoint and its provider graph, dependencies first.

    建表时按提供者身份去重和查环。整个接口（含嵌套提供者）共用路径参数和协议。
    """

    def __init__(self, socket: bool, path_names: tuple[str, ...], owner: object) -> None:
        self.socket = socket
        self.path_names = frozenset(path_names)
        self.owner = owner
        self.bound: set[str] = set()
        self._body: str | None = None
        self.providers: dict[int, _Provider] = {}
        self._active: set[int] = set()

    def parameters(
        self, call: Callable[..., Any], where: str, scope: Lifetime = "call"
    ) -> tuple[tuple[Param, ...], dict[str, Any]]:
        try:
            hints = typing.get_type_hints(call, include_extras=True)
            signature = inspect.signature(call)
        except Exception as exc:
            raise DeclarationError(f"{where}: cannot resolve its annotations: {exc}") from exc
        params: list[Param] = []
        for parameter in signature.parameters.values():
            name = parameter.name
            if parameter.kind in (
                parameter.VAR_POSITIONAL,
                parameter.VAR_KEYWORD,
                parameter.POSITIONAL_ONLY,
            ):
                raise DeclarationError(f"{where}: {name} cannot be bound from a request")
            annotation = hints.get(name, Any if name == "body" else str)
            markers = [m for m in getattr(annotation, "__metadata__", ()) if isinstance(m, Inject)]
            annotation, explicit = split_source(annotation, f"{where}.{name}")
            base = base_type(annotation)
            if explicit and (markers or base is Request or base is WebSocket or base is Context):
                raise DeclarationError(f"{where}: conflicting sources for {name}")
            if markers:
                if len(markers) > 1 or parameter.default is not _MISSING:
                    raise DeclarationError(f"{where}: {name} requires one Inject and no default")
                marker = markers[0]
                if scope == "request" and marker.scope == "call":
                    raise DeclarationError(
                        f"{where}: a request provider cannot depend on a call provider"
                    )
                provider = self._provider(marker, where)
                params.append(Param(name, "inject", base, _MISSING, where, provider))
                continue
            alias = name
            if explicit:
                source = explicit.source
                alias = explicit.alias or (name.replace("_", "-") if source == "header" else name)
            elif base is Context:
                source = "context"
            elif base is Request:
                source = "request"
            elif base is WebSocket:
                source = "websocket"
            elif name in self.path_names:
                source = "path"
            elif name == "body":
                source = "body"
            else:
                source = "query"
                if _is_structure(base_type(non_nullable(annotation))):
                    raise DeclarationError(
                        f"{where}: {name} looks like a request body. "
                        f"Name the parameter 'body', or give it a scalar type to read it "
                        f"from the query string."
                    )
            if source == "path":
                if alias not in self.path_names or parameter.default is not _MISSING:
                    raise DeclarationError(f"{where}: invalid path parameter {alias!r}")
                self.bound.add(alias)
            if source in ("body", "form", "file"):
                # 表单可包含多个字段；JSON 或字节流只能有一个消费者，包括嵌套提供者。
                if self._body is not None and (source == "body" or self._body == "body"):
                    raise DeclarationError(f"{where}: conflicting request body declarations")
                self._body = source
            if self.socket and source in ("request", "body", "form", "file"):
                raise DeclarationError(
                    f"{where}: a WebSocket endpoint has no {source}; "
                    f"read headers and messages from its WebSocket parameter"
                )
            if not self.socket and source == "websocket":
                raise DeclarationError(
                    f"{where}: only a @websocket endpoint can take a WebSocket parameter"
                )
            params.append(Param(name, source, annotation, parameter.default, where, alias=alias))
        return tuple(params), hints

    def _provider(self, marker: Inject, where: str) -> _Provider:
        call = marker.provider
        key = id(call)
        if key in self._active:
            raise DeclarationError(f"{where}: circular Inject dependency")
        if cached := self.providers.get(key):
            if cached.scope != marker.scope:
                raise DeclarationError(f"{where}: conflicting scopes for the same provider")
            return cached
        if isinstance(call, type):
            if not (isinstance(self.owner, Canary) and call in deps_of(type(self.owner))):
                raise DeclarationError(
                    f"{where}: declare dep({call.__name__}) on the endpoint owner"
                )
            unit = scope_of(self.owner).instances[call]
            if not callable(unit):
                raise DeclarationError(f"{where}: {call.__name__} is not callable")
            call = unit
        if not inspect.isroutine(call):
            call = typing.cast(Any, call).__call__
        self._active.add(key)
        params, _ = self.parameters(call, getattr(call, "__qualname__", repr(call)), marker.scope)
        self._active.remove(key)
        provider = self.providers[key] = _Provider(resolver(call), marker.scope, params)
        return provider


def _is_structure(annotation: Any) -> bool:
    if not isinstance(annotation, type):
        return typing.get_origin(annotation) is dict
    return (
        issubclass(annotation, BaseModel | dict)
        or dataclasses.is_dataclass(annotation)
        or typing.is_typeddict(annotation)
    )
