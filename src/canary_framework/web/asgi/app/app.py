"""The application unit.

应用单元：沿依赖图把接口拍平成一张表；它自己就是一个 ASGI 应用。
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any, ClassVar, Never

from canary_framework.core import (
    Canary,
    Context,
    DeclarationError,
    LifecycleError,
    init,
    scope_of,
)
from canary_framework.web import BUDGET_HEADER, MAX_BUDGET_MS
from canary_framework.web.asgi import Application, connection_context
from canary_framework.web.asgi.app.binding import Endpoint, invoke, respond
from canary_framework.web.asgi.app.http import ClientDisconnect, HTTPError, Request, Response
from canary_framework.web.asgi.app.middleware import Chain, answer, connect, layers_of
from canary_framework.web.asgi.app.router import Table, mounts
from canary_framework.web.asgi.app.routes import ERRORS, WEBSOCKET, marked
from canary_framework.web.asgi.app.websocket import WebSocket, WebSocketClosedError

_log = logging.getLogger("canary_framework.web.asgi.app")
_BUDGET = BUDGET_HEADER.lower().encode("ascii")
_BUDGET_DIGITS = len(str(MAX_BUDGET_MS))

type _Message = MutableMapping[str, Any]
type _Receive = Callable[[], Awaitable[_Message]]
type _Send = Callable[[_Message], Awaitable[None]]
type _Handlers = dict[type[Exception], Callable[..., Any]]


def _incoming_budget(scope: _Message, local: float | None) -> float | None:
    """A single unsigned millisecond value may only shorten the local budget."""
    found = None
    for name, value in scope.get("headers", ()):
        if name.lower() != _BUDGET:
            continue
        if found is not None or len(value) > _BUDGET_DIGITS or not value.isdigit():
            return local
        found = int(value) / 1000
    if found is None:
        return local
    return found if local is None else min(local, found)


class App(Canary):
    """A unit that is an ASGI application, built from the routers it depends on.

    应用单元。它是一个单元，也是一个 ASGI 应用——``await app(scope, receive, send)``——所以
    任何 ASGI 服务器都能服务它::

        class LibraryApi(App):
            readers = dep(ReaderApi)
            loans = dep(LoanApi)

            @error(DomainError)
            async def on_domain_error(self, request: Request, exc: DomainError) -> Response:
                return Response.json({"msg": exc.message}, status=exc.code)

    **交给本包的服务器单元**——图由 Canary 驱动，监听是生命周期的一部分::

        class Gateway(Server):
            api = dep(LibraryApi)
            port = 8010

        async with Gateway():
            ...

    **交给别的 ASGI 服务器**——图由服务器的 lifespan 消息驱动：启动时这个单元连同它的依赖
    按序 ``init``、``start``，停止时逆序回收::

        app = LibraryApi()          # main.py
        # $ uvicorn main:app --reload

    ``@init`` 沿依赖图收集自己的接口与它直接依赖的路由单元的接口，拍平成一张表。路径重复、
    签名无法绑定之类的问题在这一步就抛出 ``DeclarationError``，不会留到请求到来时。

    请求交给 :attr:`app`。子类的 ``@init`` 在它建好之后运行，可以给它包上任意 ASGI 中间件::

        @init
        def wrap(self) -> None:
            self.app = CORSMiddleware(self.app, allow_origins=["*"])

    那张表可以从 :attr:`endpoints` 读出来：每个接口的方法、完整路径、形参各自从哪里取值、
    返回注解。生成 OpenAPI 文档、导出客户端之类的事读它就够了。
    """

    #: 被服务器单元服务时应答的路径前缀。请求按最长前缀分发，应用看到的仍是完整路径。
    path: str = "/"
    #: HTTP 请求体的字节上限。None 时仅表单解析有默认上限。
    max_body_size: int | None = None
    #: 每个请求或连接的本地时间预算（秒）。只在可信入口接受上游传来的剩余毫秒数。
    budget: float | None = None
    accept_budget = False
    #: 处理请求的 ASGI 应用，``@init`` 之后可用。可以在子类的 ``@init`` 里包上中间件。
    app: Application
    #: 全部接口，只读，``@init`` 之后可用。自己的在前，然后是依赖的路由单元的，按声明顺序。
    #: WebSocket 接口也在其中，``method`` 是 ``"WEBSOCKET"``。
    endpoints: tuple[Endpoint, ...]
    # 只有应用自带的辅助路由随分发前缀移动。业务路由始终使用完整路径。
    _relative_routes: ClassVar[tuple[Callable[..., Any], ...]] = ()

    async def __call__(
        self, scope: MutableMapping[str, Any], receive: _Receive, send: _Send
    ) -> None:
        """The ASGI entry point.

        ASGI 入口。请求交给 :attr:`app`；lifespan 消息用来启动与回收这个单元所在的图。

        :raises LifecycleError: 单元还没启动、正在停止或已经停止。
        """
        if scope["type"] == "lifespan":
            await self._lifespan(receive, send)
            return
        try:
            app = self.app
        except AttributeError:
            raise LifecycleError(
                f"{type(self).__name__} was asked to serve before its lifecycle began. "
                f"Start it ('async with app:', or a Server unit that depends on it), "
                f"or let the ASGI server send lifespan messages."
            ) from None
        budget = _incoming_budget(scope, self.budget) if self.accept_budget else self.budget
        async with connection_context(scope, self, budget=budget):
            await app(scope, receive, send)

    # 只为这个入口保证连接上下文。子类覆盖 __call__ 后由 Server 照常包裹。
    __canary_connection__ = __call__

    async def _lifespan(self, receive: _Receive, send: _Send) -> None:
        """由服务器的 lifespan 消息驱动这张图；已经由 Canary 启动的，只应答、不重复驱动。"""
        owns = False
        message = await receive()
        if message["type"] == "lifespan.startup":
            lifetime = scope_of(self)
            owns = lifetime.root is self and not lifetime.ready
            try:
                if lifetime.closing:
                    raise LifecycleError("this application has already shut down")
                if owns:
                    await self.__aenter__()
            except Exception as exc:
                _log.error("%s failed to start", type(self).__name__, exc_info=exc)
                failure = f"{type(exc).__name__}: {exc}"
                await send({"type": "lifespan.startup.failed", "message": failure})
                return
            try:
                await send({"type": "lifespan.startup.complete"})
                message = await receive()
            except BaseException as exc:
                if owns:
                    await self.__aexit__(type(exc), exc, exc.__traceback__)
                raise
        if owns:
            try:
                await self.__aexit__(None, None, None)
            except Exception as exc:
                _log.error("%s failed to stop", type(self).__name__, exc_info=exc)
                failure = f"{type(exc).__name__}: {exc}"
                await send({"type": "lifespan.shutdown.failed", "message": failure})
                return
        if message["type"] == "lifespan.shutdown":
            await send({"type": "lifespan.shutdown.complete"})

    @init
    def _assemble(self) -> None:
        # HTTP 与 WebSocket 各一张表：同一路径可以两者都有，互不影响。
        if self.max_body_size is not None and (
            type(self.max_body_size) is not int or self.max_body_size < 0
        ):
            raise DeclarationError("App.max_body_size must be a non-negative integer or None")
        http, sockets = Table(), Table()
        endpoints = []
        outer = layers_of(self)
        for template, route, call, chain in mounts(self, "", outer):
            relative = getattr(call, "__func__", None) in self._relative_routes
            path = self.path.rstrip("/") + template if relative else template
            table = sockets if route.method == WEBSOCKET else http
            endpoints.append(table.add(path, route, call, chain))
        handlers: _Handlers = {}
        for call, types in marked(self, ERRORS):
            handlers.update(dict.fromkeys(types, call))
        self.endpoints = tuple(endpoints)
        self.app = _Web(http, sockets, handlers, outer, self.max_body_size)


class _Web:
    """ASGI 应用本身：查表、调用接口、把异常变成响应。"""

    __slots__ = ("_handlers", "_max_body_size", "_outer", "_sockets", "_table")

    def __init__(
        self,
        table: Table,
        sockets: Table,
        handlers: _Handlers,
        outer: Chain,
        max_body_size: int | None,
    ) -> None:
        self._table = table
        self._sockets = sockets
        self._handlers = handlers
        self._outer = outer
        self._max_body_size = max_body_size

    async def __call__(
        self,
        scope: MutableMapping[str, Any],
        receive: Callable[[], Awaitable[_Message]],
        send: Callable[[_Message], Awaitable[None]],
    ) -> None:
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

    async def _connect(self, scope: _Message, receive: _Receive, send: _Send) -> None:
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
                _log.error("WEBSOCKET %s failed", socket.path, exc_info=exc)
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
    _log.error("%s %s failed", request.method, request.path, exc_info=exc)
    return Response.json({"detail": "Internal Server Error"}, status=500)


async def _not_found(_: Request | WebSocket) -> Never:
    raise HTTPError(404)


def _refuse(exc: Exception) -> Response:
    """握手阶段的错误响应，样子与 HTTP 接口没有处理器时相同。"""
    if isinstance(exc, HTTPError):
        return Response.json({"detail": exc.detail}, status=exc.status, headers=exc.headers)
    return Response.json({"detail": "Internal Server Error"}, status=500)


def _prefixed(send: _Send) -> _Send:
    """把 ``http.response.*`` 消息改写成 ``websocket.http.response.*``。"""

    async def forward(message: _Message) -> None:
        await send({**message, "type": "websocket." + message["type"]})

    return forward
