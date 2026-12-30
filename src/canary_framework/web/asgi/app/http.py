"""HTTP connections, request bodies, responses and streaming."""

from __future__ import annotations

import asyncio
import mimetypes
import re
from collections.abc import (
    AsyncIterable,
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Iterator,
    Mapping,
    MutableMapping,
)
from contextlib import AbstractAsyncContextManager, AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from email.utils import format_datetime
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qs, quote

from pydantic_core import to_json

from canary_framework.core import Context, LifecycleError
from canary_framework.web.asgi.app.forms import FormData, FormError, parse_form
from canary_framework.web.asgi.app.injection import Lifetime
from canary_framework.web.asgi.app.sync import run_sync

type _Message = MutableMapping[str, Any]
type _Receive = Callable[[], Awaitable[_Message]]
type _Send = Callable[[_Message], Awaitable[None]]
type _Fields = Mapping[str, str] | Iterable[tuple[str, str]]
type _SameSite = Literal["lax", "strict", "none"] | None

_JSON = "application/json"
_TEXT = "text/plain; charset=utf-8"
_BYTES = "application/octet-stream"
_CONTENT_TYPES = {
    media: (b"content-type", media.encode("ascii")) for media in (_JSON, _TEXT, _BYTES)
}
_FIELD_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9a-z-]+")
_INVALID_VALUE = re.compile(r"[\x00-\x08\x0a-\x1f\x7f]")
_FORM_LIMIT = 16 * 1024 * 1024


class Headers(MutableMapping[str, str]):
    """Case-insensitive headers preserving every occurrence on the wire.

    按名字赋值覆盖同名头，add 追加一条，getlist 读取每一条。单值读取时合并同名头，Set-Cookie 取最后一条。
    """

    def __init__(self, fields: _Fields | None = None) -> None:
        self._values: dict[str, list[str]] = {}
        if fields is None:
            return
        if isinstance(fields, Headers):
            fields = fields.multi_items()
        elif isinstance(fields, Mapping):
            fields = fields.items()
        for name, value in fields:
            self.add(name, value)

    def __getitem__(self, key: str) -> str:
        key = key.lower()
        values = self._values[key]
        if key == "set-cookie":
            return values[-1]
        return ("; " if key == "cookie" else ", ").join(values)

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __setitem__(self, key: str, value: str) -> None:
        self._values[key.lower()] = [value]

    def __delitem__(self, key: str) -> None:
        del self._values[key.lower()]

    def add(self, name: str, value: str) -> None:
        """Append a header without replacing earlier values."""
        self._values.setdefault(name.lower(), []).append(value)

    def getlist(self, name: str) -> list[str]:
        """Return all values of a header without joining them."""
        return list(self._values.get(name.lower(), ()))

    def multi_items(self) -> Iterator[tuple[str, str]]:
        """Yield every name/value pair, including repeated ones."""
        for name, values in self._values.items():
            for value in values:
                yield name, value

    def copy(self) -> Headers:
        return Headers(self)

    def _raw(self, length: int | None = None) -> list[tuple[bytes, bytes]]:
        """Encode once, replacing Content-Length on the wire only."""
        fields = []
        for name, values in self._values.items():
            if length is not None and name == "content-length":
                fields.append((b"content-length", str(length).encode("ascii")))
                length = None
                continue
            if not _FIELD_NAME.fullmatch(name):
                raise ValueError(f"Invalid response header {name!r}")
            key = name.encode("ascii")
            for value in values:
                if _INVALID_VALUE.search(value):
                    raise ValueError(f"Invalid response header {name!r}")
                fields.append((key, value.encode("latin-1")))
        if length is not None:
            fields.append((b"content-length", str(length).encode("ascii")))
        return fields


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


class Request(Connection):
    """One HTTP request with a one-shot stream and optional body or form cache."""

    __slots__ = (
        "_body",
        "_drained",
        "_form",
        "_prefetch",
        "_receive",
        "_started",
        "_waiter",
        "max_body_size",
    )

    def __init__(
        self,
        scope: MutableMapping[str, Any],
        receive: _Receive,
        *,
        max_body_size: int | None = None,
    ) -> None:
        super().__init__(scope)
        if max_body_size is not None and max_body_size < 0:
            raise ValueError("max_body_size must be non-negative")
        self.max_body_size = max_body_size
        self._receive = receive
        self._body: bytes | None = None
        self._started = False
        self._form: FormData | None = None
        self._prefetch: asyncio.Future[_Message] | None = None
        self._drained = False
        self._waiter: asyncio.Event | None = None

    @property
    def method(self) -> str:
        """HTTP method, in uppercase."""
        return str(self.scope["method"])

    async def stream(self) -> AsyncIterator[bytes]:
        """Yield non-empty chunks once. A cached body can be replayed."""
        if self._body is not None:
            if self._body:
                yield self._body
            return
        if self._started:
            raise RuntimeError("Request stream already consumed")
        self._started = True
        seen = 0
        while True:
            pending, self._prefetch = self._prefetch, None
            message = await pending if pending is not None else await self._receive()
            if message["type"] == "http.disconnect":
                raise ClientDisconnect
            chunk = message.get("body", b"")
            seen += len(chunk)
            if self.max_body_size is not None and seen > self.max_body_size:
                raise HTTPError(413)
            last = not message.get("more_body", False)
            if last:
                self._drained = True
                if self._waiter is not None:
                    self._waiter.set()
            if chunk:
                yield chunk
            if last:
                return

    async def body(self) -> bytes:
        """Read and cache all bytes. Never return a truncated body."""
        if self._body is None:
            self._body = b"".join([chunk async for chunk in self.stream()])
        return self._body

    async def form(self, *, max_fields: int = 1000, max_files: int = 100) -> FormData:
        """Read and cache URL-encoded or multipart form data.

        表单默认限制 16 MiB，配置 max_body_size 后采用该限制。首次读取时设置字段与文件数量上限。
        """
        if self._form is None:

            async def limited() -> AsyncIterator[bytes]:
                seen = 0
                async for chunk in self.stream():
                    seen += len(chunk)
                    if self.max_body_size is None and seen > _FORM_LIMIT:
                        raise HTTPError(413)
                    yield chunk

            try:
                self._form = await parse_form(
                    limited(), self.headers.get("content-type", ""), max_fields, max_files
                )
            except FormError as exc:
                raise HTTPError(exc.status, str(exc)) from exc
        return self._form

    async def aclose(self) -> None:
        """Close all uploaded files when the exchange ends."""
        if self._form is not None:
            self._form._close()

    async def _disconnect(self) -> None:
        # 流式响应也可能从 request.stream() 读数据。最多预取一条消息给它，不能抢读上传流。
        if not self._started:
            self._prefetch = asyncio.ensure_future(self._receive())
            message = await self._prefetch
            if message["type"] == "http.disconnect":
                return
            if not message.get("more_body", False):
                self._drained = True
        if not self._drained:
            self._waiter = asyncio.Event()
            await self._waiter.wait()
        await self._receive()  # 最后一块之后，ASGI 下一条消息是 http.disconnect

    async def respond(self, response: Response, send: _Send) -> None:
        """Send a response, cancelling a running stream when the client leaves."""
        if self.scope.get("method") == "HEAD":
            await response.send(send, head=True)
        elif isinstance(response.body, bytes):
            await response.send(send)
        else:
            writer = asyncio.create_task(response.send(send))
            watcher = asyncio.create_task(self._disconnect())
            try:
                await asyncio.wait((writer, watcher), return_when=asyncio.FIRST_COMPLETED)
                if writer.done():
                    await writer
                else:
                    await watcher
                    raise ClientDisconnect
            finally:
                writer.cancel()
                watcher.cancel()
                await asyncio.gather(writer, watcher, return_exceptions=True)


async def _close_stream(stream: object) -> None:
    if close := getattr(stream, "aclose", None):
        await close()


class Response:
    """An HTTP response with bytes, text or an async iterator of chunks."""

    __slots__ = ("_headers", "_media_type", "body", "status")

    def __init__(
        self,
        body: bytes | str | AsyncIterator[bytes | str] = b"",
        *,
        status: int = 200,
        headers: _Fields | None = None,
        media_type: str | None = None,
    ) -> None:
        self.status = status
        if media_type is None:
            media_type = _TEXT if isinstance(body, str) else _BYTES
        self._media_type = media_type
        self._headers: Headers | None = None
        if headers is not None:
            self._headers = Headers(headers)
            self._headers.setdefault("content-type", media_type)
        self.body: bytes | AsyncIterator[bytes | str] = (
            body.encode() if isinstance(body, str) else body
        )

    @property
    def headers(self) -> Headers:
        """Materialize mutable headers only when needed by the caller."""
        if self._headers is None:
            self._headers = Headers()
            self._headers["content-type"] = self._media_type
        return self._headers

    @headers.setter
    def headers(self, value: Headers) -> None:
        self._headers = value

    def _raw_headers(self, length: int | None) -> list[tuple[bytes, bytes]]:
        # 只共享框架已编码的不可变字段。自定义媒体类型和修改过的头仍要逐项校验。
        if self._headers is None and (field := _CONTENT_TYPES.get(self._media_type)) is not None:
            if length is None:
                return [field]
            return [field, (b"content-length", str(length).encode("ascii"))]
        return self.headers._raw(length)

    @classmethod
    def json(cls, data: Any, *, status: int = 200, headers: _Fields | None = None) -> Response:
        """A JSON response, including support for pydantic models and dataclasses."""
        return cls(to_json(data), status=status, headers=headers, media_type=_JSON)

    def set_cookie(
        self,
        key: str,
        value: str = "",
        *,
        max_age: int | None = None,
        expires: datetime | str | int | None = None,
        path: str = "/",
        domain: str | None = None,
        secure: bool = False,
        httponly: bool = False,
        samesite: _SameSite = "lax",
    ) -> None:
        """Append a Set-Cookie header, preserving other cookies."""
        if samesite not in (None, "lax", "strict", "none"):
            raise ValueError("samesite must be lax, strict, none or None")
        cookie = SimpleCookie()
        cookie[key] = value
        item = cookie[key]
        if max_age is not None:
            item["max-age"] = max_age
        if expires is not None:
            item["expires"] = (
                format_datetime(expires, usegmt=True) if isinstance(expires, datetime) else expires
            )
        if domain is not None:
            item["domain"] = domain
        item["path"] = path
        item["secure"] = secure
        item["httponly"] = httponly
        if samesite is not None:
            item["samesite"] = samesite
        self.headers.add("set-cookie", item.OutputString())

    def delete_cookie(self, key: str, *, path: str = "/", domain: str | None = None) -> None:
        """Expire a cookie for its original path and domain."""
        self.set_cookie(key, max_age=0, expires=0, path=path, domain=domain)

    async def send(self, send: _Send, *, head: bool = False) -> None:
        """Send the response and close the body even on failure or cancellation."""
        body = self.body
        empty = self.status in (204, 304) or 100 <= self.status < 200
        if isinstance(body, bytes):
            headers = self._raw_headers(None if empty else len(body))
            try:
                await send(
                    {"type": "http.response.start", "status": self.status, "headers": headers}
                )
                await send({"type": "http.response.body", "body": b"" if head or empty else body})
            except OSError as exc:
                raise ClientDisconnect from exc
            return

        # 只翻译发送端的 OSError，流生产者自己的读写错误应原样上抛。
        async def emit(message: _Message) -> None:
            try:
                await send(message)
            except OSError as exc:
                raise ClientDisconnect from exc

        try:
            await emit(
                {
                    "type": "http.response.start",
                    "status": self.status,
                    "headers": self._raw_headers(None),
                }
            )
            if not head and not empty:
                async for chunk in body:
                    data = chunk.encode() if isinstance(chunk, str) else chunk
                    await emit({"type": "http.response.body", "body": data, "more_body": True})
            await emit({"type": "http.response.body", "body": b""})
        finally:
            await _close_stream(body)


class FileResponse(Response):
    """Stream a local file as an attachment. The application chooses the trusted path."""

    def __init__(
        self,
        path: str | Path,
        *,
        filename: str | None = None,
        media_type: str | None = None,
        headers: _Fields | None = None,
        chunk_size: int = 64 * 1024,
    ) -> None:
        source = Path(path)
        if chunk_size < 1:
            raise ValueError("chunk_size must be positive")
        if not source.is_file():
            raise HTTPError(404)
        name = filename or source.name
        guessed = mimetypes.guess_type(name)[0]
        super().__init__(
            self._chunks(source, chunk_size),
            headers=headers,
            media_type=media_type or guessed or _BYTES,
        )
        self.headers["content-length"] = str(source.stat().st_size)
        self.headers.setdefault(
            "content-disposition", f"attachment; filename*=UTF-8''{quote(name, safe='')}"
        )

    @staticmethod
    async def _chunks(path: Path, size: int) -> AsyncIterator[bytes]:
        with path.open("rb") as file:
            while chunk := await run_sync(file.read, size):
                yield chunk


@dataclass(frozen=True, slots=True)
class ServerSentEvent:
    """An SSE record. Multiline data is sent as a sequence of data fields."""

    data: str
    event: str | None = None
    id: str | None = None
    retry: int | None = None

    def encode(self) -> bytes:
        """Encode a complete UTF-8 event including its blank terminator."""
        lines = []
        for name, value in (("event", self.event), ("id", self.id)):
            if value is not None:
                if any(c in value for c in "\r\n\x00"):
                    raise ValueError(f"Invalid SSE {name}")
                lines.append(f"{name}: {value}")
        if self.retry is not None:
            if type(self.retry) is not int or self.retry < 0:
                raise ValueError("retry must be a non-negative integer")
            lines.append(f"retry: {self.retry}")
        text = self.data.replace("\r\n", "\n").replace("\r", "\n")
        lines.extend(f"data: {part}" for part in text.split("\n"))
        return ("\n".join(lines) + "\n\n").encode()


class EventStream(Response):
    """An SSE response from an async iterable of text or structured events."""

    def __init__(
        self, events: AsyncIterable[str | ServerSentEvent], *, headers: _Fields | None = None
    ) -> None:
        super().__init__(
            _EventIterator(events), headers=headers, media_type="text/event-stream; charset=utf-8"
        )
        self.headers.setdefault("cache-control", "no-cache")


class _EventIterator:
    """Close the source even if sending headers fails before the first event."""

    def __init__(self, events: AsyncIterable[str | ServerSentEvent]) -> None:
        self._events = aiter(events)

    def __aiter__(self) -> _EventIterator:
        return self

    async def __anext__(self) -> bytes:
        event = await anext(self._events)
        return (ServerSentEvent(event) if isinstance(event, str) else event).encode()

    async def aclose(self) -> None:
        await _close_stream(self._events)
