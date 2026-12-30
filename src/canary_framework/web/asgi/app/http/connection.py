"""HTTP and WebSocket connection metadata and errors."""

from __future__ import annotations

from collections.abc import (
    Awaitable,
    Callable,
    Mapping,
    MutableMapping,
)
from contextlib import AbstractAsyncContextManager, AbstractContextManager
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from typing import Any, Literal
from urllib.parse import parse_qs

from canary_framework.core import Context, LifecycleError
from canary_framework.web.asgi.app.http.headers import Headers, _Fields

type Lifetime = Literal["request", "call"]
type Message = MutableMapping[str, Any]
type Receive = Callable[[], Awaitable[Message]]
type Send = Callable[[Message], Awaitable[None]]


class ClientDisconnect(Exception):  # noqa: N818 — 与 ASGI 生态使用的异常名一致
    """The HTTP client disconnected before the exchange finished."""


class HTTPError(Exception):
    """An error that is answered with a status code.

    在路由、校验、接口或服务中抛出，由应用转换为响应。用 @error(HTTPError) 可以统一改写。
    """

    def __init__(self, status: int, detail: Any = None, *, headers: _Fields | None = None) -> None:
        self.status = status
        self.detail = HTTPStatus(status).phrase if detail is None else detail
        self.headers = Headers(headers)
        super().__init__(f"{status}: {self.detail}")


class Connection:
    """What a request and a WebSocket connection share: the scope, headers, query and path.

    HTTP 请求与 WebSocket 连接共有的部分：scope、请求头、Cookie、查询参数、路径参数。
    """

    __slots__ = ("_call", "_cookies", "_headers", "_query", "_request", "path_params", "scope")

    def __init__(self, scope: MutableMapping[str, Any]) -> None:
        self._request: Context | None = None
        self._call: Context | None = None
        #: ASGI 的 scope，原样。
        self.scope = scope
        #: 路径参数，校验之前的字符串。
        self.path_params: dict[str, str] = {}
        self._headers: Headers | None = None
        self._query: dict[str, list[str]] | None = None
        self._cookies: dict[str, str] | None = None

    def _begin(self, scope: Lifetime) -> Context:
        """Open a fresh pair of nested contexts for each handling attempt."""
        parent = Context.current()
        ctx = parent.child() if parent is not None else Context()
        if scope == "request":
            self._request = ctx
        else:
            self._call = ctx
        return ctx

    def _context(self, scope: Lifetime) -> Context:
        ctx = self._request if scope == "request" else self._call
        if ctx is None or scope not in ("request", "call"):
            raise LifecycleError(f"outside the {scope!r} context")
        return ctx

    async def enter[T](
        self,
        manager: AbstractAsyncContextManager[T] | AbstractContextManager[T],
        *,
        scope: Lifetime = "request",
    ) -> T:
        """Keep a resource through the response or just the handler call."""
        return await self._context(scope).enter(manager)

    @property
    def path(self) -> str:
        """The decoded path without the query string."""
        return str(self.scope["path"])

    @property
    def headers(self) -> Headers:
        """Case-insensitive headers, including repeated fields."""
        if self._headers is None:
            self._headers = Headers(
                (name.decode("latin-1"), value.decode("latin-1"))
                for name, value in self.scope.get("headers", ())
            )
        return self._headers

    @property
    def cookies(self) -> Mapping[str, str]:
        """Cookies from all Cookie headers, with quoted values decoded."""
        if self._cookies is None:
            self._cookies = {}
            for header in self.headers.getlist("cookie"):
                try:
                    cookies = SimpleCookie(header)
                except CookieError:
                    continue
                self._cookies.update({key: item.value for key, item in cookies.items()})
        return self._cookies

    @property
    def query(self) -> Mapping[str, list[str]]:
        """Query parameters, including empty and repeated values."""
        if self._query is None:
            raw = self.scope.get("query_string", b"").decode("latin-1")
            self._query = parse_qs(raw, keep_blank_values=True)
        return self._query
