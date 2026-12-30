"""Application units: a small web framework whose routers and application are units.

应用单元。安装 ``canary-framework[app]`` 即可使用参数校验、文件上传和 OpenAPI::

    from canary_framework import dep
    from canary_framework.web.asgi.app import App, Router, get, post

    class ReaderApi(Router, prefix="/readers"):
        readers = dep(ReaderService)

        @get("/{reader_id}")
        async def show(self, reader_id: int) -> Reader:
            return await self.readers.get(reader_id)

        @post(status=201)
        async def create(self, body: NewReader) -> Reader:
            return await self.readers.create(body)

    class LibraryApi(App):
        readers = dep(ReaderApi)

- :class:`App` 是应用单元，它自己就是一个 ASGI 应用：交给本包的服务器单元，或任何别的 ASGI
  服务器（``uvicorn main:app``）。
- :class:`Router` 是带路由的单元，``dep()`` 一个路由单元即把它挂到自己之下。
- ``get`` / ``post`` / ``put`` / ``patch`` / ``delete`` / ``head`` / ``options`` 标记方法为接口。
  形参按名字与注解绑定，也可用 ``Annotated`` 显式指定来源，校验用 pydantic。
- :class:`Response` 与 :class:`HTTPError` 用来自己决定应答；``error`` 标记应用单元上处理某类
  异常的方法。
- ``websocket`` 标记 WebSocket 接口，连接是一个 :class:`WebSocket`；对端离开时收发抛出
  :class:`WebSocketClosedError`，接口里不必捕获。

- ``App.endpoints`` 是拍平之后的全部接口，每个是一个 :class:`Endpoint`，形参是 :class:`Param`。

应用级依赖用 dep()，请求和连接级依赖用 Inject。OpenAPI 是显式启用的 App 子类，
管理端点由 Monitor.management() 单独挂载。
"""

from canary_framework.web import request_id
from canary_framework.web.asgi.app.app import App
from canary_framework.web.asgi.app.http.connection import ClientDisconnect, Connection, HTTPError
from canary_framework.web.asgi.app.http.forms import FormData, UploadFile
from canary_framework.web.asgi.app.http.headers import Headers
from canary_framework.web.asgi.app.http.request import Request
from canary_framework.web.asgi.app.http.response import Response
from canary_framework.web.asgi.app.http.stream import EventStream, FileResponse, ServerSentEvent
from canary_framework.web.asgi.app.http.websocket import WebSocket, WebSocketClosedError
from canary_framework.web.asgi.app.injection.endpoint import Endpoint
from canary_framework.web.asgi.app.injection.parameter import Param
from canary_framework.web.asgi.app.injection.provider import Inject
from canary_framework.web.asgi.app.injection.sources import (
    Body,
    Cookie,
    File,
    Form,
    Header,
    Path,
    Query,
)
from canary_framework.web.asgi.app.metrics.monitor import Monitor
from canary_framework.web.asgi.app.metrics.requests import RequestEvent
from canary_framework.web.asgi.app.openapi import OpenAPI, operation
from canary_framework.web.asgi.app.routing.middleware import (
    CallNext,
    Guard,
    Middleware,
    SocketNext,
    use,
)
from canary_framework.web.asgi.app.routing.router import Router
from canary_framework.web.asgi.app.routing.routes import (
    delete,
    error,
    get,
    head,
    options,
    patch,
    post,
    put,
    websocket,
)

__all__ = [
    "App",
    "Body",
    "CallNext",
    "ClientDisconnect",
    "Connection",
    "Cookie",
    "Endpoint",
    "EventStream",
    "File",
    "FileResponse",
    "Form",
    "FormData",
    "Guard",
    "HTTPError",
    "Header",
    "Headers",
    "Inject",
    "Middleware",
    "Monitor",
    "OpenAPI",
    "Param",
    "Path",
    "Query",
    "Request",
    "RequestEvent",
    "Response",
    "Router",
    "ServerSentEvent",
    "SocketNext",
    "UploadFile",
    "WebSocket",
    "WebSocketClosedError",
    "delete",
    "error",
    "get",
    "head",
    "operation",
    "options",
    "patch",
    "post",
    "put",
    "request_id",
    "use",
    "websocket",
]
