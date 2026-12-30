"""Application assembly and ASGI lifespan."""

from __future__ import annotations

from collections.abc import Callable, MutableMapping
from typing import Any, ClassVar

from canary_framework.core import Canary, DeclarationError, LifecycleError, init, scope_of
from canary_framework.web import BUDGET_HEADER, MAX_BUDGET_MS
from canary_framework.web.asgi import Application, connection_context
from canary_framework.web.asgi.app.http.connection import Message, Receive, Send
from canary_framework.web.asgi.app.injection.endpoint import Endpoint
from canary_framework.web.asgi.app.routing.dispatch import (
    Dispatcher,
    Handlers,
    _log,
)
from canary_framework.web.asgi.app.routing.middleware import layers_of
from canary_framework.web.asgi.app.routing.router import mounts
from canary_framework.web.asgi.app.routing.routes import ERRORS, WEBSOCKET, marked
from canary_framework.web.asgi.app.routing.table import Table

_BUDGET = BUDGET_HEADER.lower().encode("ascii")
_BUDGET_DIGITS = len(str(MAX_BUDGET_MS))


def _incoming_budget(scope: Message, local: float | None) -> float | None:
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

    async def __call__(self, scope: MutableMapping[str, Any], receive: Receive, send: Send) -> None:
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

    async def _lifespan(self, receive: Receive, send: Send) -> None:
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
        handlers: Handlers = {}
        for call, types in marked(self, ERRORS):
            handlers.update(dict.fromkeys(types, call))
        self.endpoints = tuple(endpoints)
        self.app = Dispatcher(http, sockets, handlers, outer, self.max_body_size)
