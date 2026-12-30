"""Dispatch HTTP and WebSocket requests through the routing table."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any, Never

from canary_framework.core import CanaryLog, Context
from canary_framework.web.asgi.app.http.connection import (
    ClientDisconnect,
    HTTPError,
    Message,
    Receive,
    Send,
)
from canary_framework.web.asgi.app.http.request import Request
from canary_framework.web.asgi.app.http.response import Response
from canary_framework.web.asgi.app.http.websocket import WebSocket, WebSocketClosedError
from canary_framework.web.asgi.app.injection.endpoint import invoke, respond
from canary_framework.web.asgi.app.metrics.requests import access_log, observe
from canary_framework.web.asgi.app.routing.middleware import Chain, answer, connect
from canary_framework.web.asgi.app.routing.routes import WEBSOCKET
from canary_framework.web.asgi.app.routing.table import Table

_log = CanaryLog(logging.getLogger("canary_framework.web.asgi.app"))

type Handlers = dict[type[Exception], Callable[..., Any]]


class Dispatcher:
    """ASGI 应用本身：查表、调用接口、把异常变成响应。"""

    __slots__ = ("_handlers", "_max_body_size", "_outer", "_sockets", "_table")

    def __init__(
        self,
        table: Table,
        sockets: Table,
        handlers: Handlers,
        outer: Chain,
        max_body_size: int | None,
    ) -> None:
        self._table = table
        self._sockets = sockets
        self._handlers = handlers
        self._outer = outer
        self._max_body_size = max_body_size

    async def __call__(self, scope: Message, receive: Receive, send: Send) -> None:
        # Monitor 已包裹整个连接。没有它时，只有启用访问日志才需要跟踪收发。
        if (
            access_log.isEnabledFor(logging.INFO)
            and "canary.request_id" not in scope
            and scope["type"] in ("http", "websocket")
        ):
            await observe(self._dispatch, scope, receive, send)
        else:
            await self._dispatch(scope, receive, send)

    async def _dispatch(self, scope: Message, receive: Receive, send: Send) -> None:
        kind = scope["type"]
        if kind == "websocket":
            await self._connect(scope, receive, send)
            return
        if kind != "http":
            return
        direct = self._table.direct.get((scope["path"], scope["method"]))
        request: Request | None = None
        failure: Exception | None = None
        sending = False
        parent = Context.current()
        try:
            while True:
                try:
                    # 同一套执行边界。失败时先回收两层资源，再为错误处理器建立新的一对。
                    lifetime = parent.child() if parent is not None else Context()
                    async with lifetime:
                        async with lifetime.child() as call:
                            if direct is not None:
                                scope["canary.route"] = direct.path
                                response = direct.response(await direct.call())
                            else:
                                if request is None:
                                    request = Request(
                                        scope, receive, max_body_size=self._max_body_size
                                    )
                                request._request, request._call = lifetime, call
                                if failure is None:
                                    response = await self._answer(request)
                                else:
                                    response = await self._recover(request, failure)
                                if request._upload is not None:
                                    await request._handoff(response)
                        sending = True
                        if (
                            request is None
                            and isinstance(response.body, bytes)
                            and scope["method"] != "HEAD"
                        ):
                            await response.send(send)
                        else:
                            if request is None:
                                request = Request(scope, receive, max_body_size=self._max_body_size)
                            await request.respond(response, send)
                    return
                except Exception as exc:
                    if sending or isinstance(exc, ClientDisconnect):
                        raise
                    if request is not None:
                        request._rollback()
                    if failure is not None:
                        # 错误处理器本身失败时不再递归调用处理器。
                        assert request is not None
                        await request.respond(_fallback(request, exc), send)
                        return
                    direct = None
                    failure = exc
        except ClientDisconnect:
            return
        finally:
            if request is not None:
                await request.aclose()

    async def _answer(self, request: Request) -> Response:
        found = self._table.find(request.scope["path"])
        if found is None:
            return await answer(request, self._outer, _not_found)
        methods, values = found
        method = request.scope["method"]
        hit = methods.get(method)
        if hit is None and method == "HEAD":
            hit = methods.get("GET")
        if hit is None:

            async def not_allowed(_: Request) -> Response:
                allowed = set(methods)
                if "GET" in allowed:
                    allowed.add("HEAD")
                raise HTTPError(405, headers={"allow": ", ".join(sorted(allowed))})

            return await answer(request, self._outer, not_allowed)
        endpoint, names, chain = hit
        request.scope["canary.route"] = endpoint.path
        if names:
            request.path_params = dict(zip(names, values, strict=True))
        if not chain:
            return await endpoint(request)
        return await answer(request, chain, endpoint)

    async def _connect(self, scope: Message, receive: Receive, send: Send) -> None:
        """WebSocket：查表、调用接口；接口结束时连接若还开着，按结束的方式关闭它。

        握手应答之前出错，服务器支持 ``websocket.http.response`` 扩展时应答一个与 HTTP 接口
        相同的错误响应（404、422、``HTTPError`` 的状态码、500），否则拒绝握手。之后出错，
        ``HTTPError`` 以 1008 关闭，其余以 1011 关闭并记日志。``@error`` 处理器不参与。
        """
        socket = WebSocket(scope, receive, send)
        try:
            async with socket._begin("request"):
                async with socket._begin("call"):
                    await self._serve_socket(socket)
                await socket.close()
        except WebSocketClosedError:
            return
        except Exception as exc:
            if not isinstance(exc, HTTPError):
                _log.error(
                    "WEBSOCKET %s failed",
                    scope.get("canary.route", "<unmatched>"),
                    exc_info=exc,
                    extra={"request_id": scope.get("canary.request_id")},
                )
            if socket._connecting and "websocket.http.response" in scope.get("extensions", {}):
                await _refuse(exc).send(_prefixed(send))
            else:
                await socket.close(1008 if isinstance(exc, HTTPError) else 1011)
            return

    async def _serve_socket(self, socket: WebSocket) -> None:
        found = self._sockets.find(socket.path)
        if found is None:
            await connect(socket, self._outer, _not_found)
            return
        methods, values = found
        endpoint, names, chain = methods[WEBSOCKET]
        socket.scope["canary.route"] = endpoint.path
        if names:
            socket.path_params = dict(zip(names, values, strict=True))
        await connect(socket, chain, endpoint.serve)

    async def _recover(self, request: Request, exc: Exception) -> Response:
        """交给类型最贴近的处理器；没有处理器时，``HTTPError`` 按自身应答，其余应答 500。"""
        for klass in type(exc).__mro__:
            handler = self._handlers.get(klass)
            if handler is not None:
                return respond(await invoke(handler, request, exc))
        return _fallback(request, exc)


def _fallback(request: Request, exc: Exception) -> Response:
    if isinstance(exc, HTTPError):
        return Response.json({"detail": exc.detail}, status=exc.status, headers=exc.headers)
    _log.error(
        "%s %s failed",
        request.method,
        request.scope.get("canary.route", "<unmatched>"),
        exc_info=exc,
        extra={"request_id": request.scope.get("canary.request_id")},
    )
    return Response.json({"detail": "Internal Server Error"}, status=500)


async def _not_found(_: Request | WebSocket) -> Never:
    raise HTTPError(404)


def _refuse(exc: Exception) -> Response:
    """握手阶段的错误响应，样子与 HTTP 接口没有处理器时相同。"""
    if isinstance(exc, HTTPError):
        return Response.json({"detail": exc.detail}, status=exc.status, headers=exc.headers)
    return Response.json({"detail": "Internal Server Error"}, status=500)


def _prefixed(send: Send) -> Send:
    """把 ``http.response.*`` 消息改写成 ``websocket.http.response.*``。"""

    async def forward(message: Message) -> None:
        await send({**message, "type": "websocket." + message["type"]})

    return forward
