"""Request middleware and connection guards, assembled from the unit graph.

用 ``@use(...)`` 选择本单元已经声明的依赖。单元实例属于应用，每一层的下一步只属于
这一次调用。同一个路由挂到两处，实例共享，拦截顺序各自独立。
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable
from typing import Any

from canary_framework.core import Canary, DeclarationError, deps_of, scope_of
from canary_framework.web.asgi.app.http.connection import Connection, HTTPError
from canary_framework.web.asgi.app.http.request import Request
from canary_framework.web.asgi.app.http.response import Response
from canary_framework.web.asgi.app.http.websocket import WebSocket

type CallNext = Callable[[Request], Awaitable[Response]]
type SocketNext = Callable[[WebSocket], Awaitable[None]]

USES = "__canary_web_use__"


class Middleware(Canary):
    """Wrap the next handler. Override one or both protocols.

    HTTP 的 ``handle`` 返回响应，WebSocket 的 ``handle_websocket`` 管理一次连接。
    不调用 ``call_next`` 即短路。连接相关状态放在局部变量或连接上，单元是共享的。
    """

    async def handle(self, request: Request, call_next: CallNext) -> Response:
        """Handle one request, returning the response to send."""
        return await call_next(request)

    async def handle_websocket(self, socket: WebSocket, call_next: SocketNext) -> None:
        """Handle one WebSocket, starting before the handshake is accepted."""
        await call_next(socket)


class Guard(Middleware):
    """A check shared by HTTP requests and WebSocket handshakes.

    实现 ``async def check(self, connection)``，正常返回 None 或 True 即放行。
    返回 False 等同于抛 HTTPError(403)，其他拒绝原因可直接抛 HTTPError。
    """

    async def check(self, connection: Connection) -> bool | None:
        """Decide whether the connection may proceed."""
        raise NotImplementedError

    async def _allow(self, connection: Connection) -> None:
        result = await self.check(connection)
        if result is False:
            raise HTTPError(403)
        if result is not None and result is not True:
            raise TypeError(f"{type(self).__name__}.check() must return bool or None")

    async def handle(self, request: Request, call_next: CallNext) -> Response:
        await self._allow(request)
        return await call_next(request)

    async def handle_websocket(self, socket: WebSocket, call_next: SocketNext) -> None:
        await self._allow(socket)
        await call_next(socket)


def use[F: Callable[..., Any]](*layers: type[Middleware]) -> Callable[[F], F]:
    """Mark an App, Router or endpoint for interception, outermost first.

    标记所属单元须用 ``dep()`` 直接依赖列出的类型。同层按书写顺序（从上至下、从左至右）
    进入，返回时相反。类上的标记沿路由挂载路径传给子路由。
    """
    if not layers or any(not isinstance(t, type) or not issubclass(t, Middleware) for t in layers):
        raise DeclarationError("@use(): supply one or more Middleware or Guard classes")

    def mark(target: F) -> F:
        # 装饰器从下到上求值。这里只读自身，继承的标记在装配时沿 MRO 各收集一次。
        setattr(target, USES, (*layers, *vars(target).get(USES, ())))
        return target

    return mark


type Chain = tuple[Middleware, ...]


def layers_of(unit: Canary, method: Callable[..., Any] | None = None) -> Chain:
    """Resolve marks against direct dependencies, including provided replacements."""
    classes: list[type[Middleware]] = []
    if method is None:
        for owner in reversed(type(unit).__mro__):
            classes.extend(vars(owner).get(USES, ()))
    else:
        classes.extend(getattr(method, USES, ()))
    if not classes:
        return ()
    instances = scope_of(unit).instances
    deps = deps_of(type(unit))
    chain: list[Middleware] = []
    for cls in classes:
        if cls not in deps:
            where = type(unit).__name__ if method is None else method.__qualname__
            raise DeclarationError(f"{where}: @use({cls.__name__}) requires dep({cls.__name__})")
        step = instances[cls]
        assert isinstance(step, Middleware)
        _validate(step)
        chain.append(step)
    return tuple(chain)


def _validate(step: Middleware) -> None:
    """Check bound signatures once, when the application builds its route tables."""
    cls = type(step)
    if isinstance(step, Guard):
        if type(step).check is Guard.check:
            raise DeclarationError(f"{cls.__name__} must implement check()")
        _signature(step, "check", 1)
    _signature(step, "handle", 2)
    _signature(step, "handle_websocket", 2)


def _signature(step: Middleware, name: str, arity: int) -> None:
    method = getattr(step, name)
    try:
        if not inspect.iscoroutinefunction(method):
            raise TypeError("expected async def")
        inspect.signature(method).bind(*([None] * arity))
    except (TypeError, ValueError) as exc:
        raise DeclarationError(f"{type(step).__name__}.{name}: {exc}") from exc


class _Next[C: Connection, T]:
    """A continuation is valid only in its own middleware frame and task."""

    __slots__ = ("pending",)

    def __init__(self, connection: C, handler: Callable[[C], Awaitable[T]]) -> None:
        self.pending: tuple[asyncio.Task[Any] | None, C, Callable[[C], Awaitable[T]]] | None = (
            asyncio.current_task(),
            connection,
            handler,
        )

    async def __call__(self, connection: C) -> T:
        if self.pending is None:
            raise RuntimeError("call_next() was already called or the middleware has exited")
        task, original, handler = self.pending
        if connection is not original:
            raise RuntimeError("call_next() needs the original connection")
        if asyncio.current_task() is not task:
            raise RuntimeError("call_next() must run in the middleware task")
        self.pending = None
        return await handler(connection)


async def answer(request: Request, chain: Chain, handler: CallNext, index: int = 0) -> Response:
    """Run HTTP layers around a matched endpoint or the application's fallback."""
    if index == len(chain):
        return await handler(request)

    async def following(current: Request) -> Response:
        return await answer(current, chain, handler, index + 1)

    step = _Next(request, following)
    try:
        response = await chain[index].handle(request, step)
    finally:
        step.pending = None
    if not isinstance(response, Response):
        raise TypeError(f"{type(chain[index]).__name__}.handle() must return Response")
    return response


async def connect(socket: WebSocket, chain: Chain, handler: SocketNext, index: int = 0) -> None:
    """Run WebSocket layers around a connection."""
    if index == len(chain):
        await handler(socket)
        return

    async def following(current: WebSocket) -> None:
        await connect(current, chain, handler, index + 1)

    step = _Next(socket, following)
    try:
        await chain[index].handle_websocket(socket, step)
    finally:
        step.pending = None
