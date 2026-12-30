"""HTTP response serialization and stream cleanup."""

from __future__ import annotations

from collections.abc import (
    AsyncIterator,
)
from datetime import datetime
from email.utils import format_datetime
from http.cookies import SimpleCookie
from typing import Any, Literal

from pydantic_core import to_json

from canary_framework.web.asgi.app.http.connection import ClientDisconnect, Message, Send
from canary_framework.web.asgi.app.http.headers import Headers, _Fields

type _SameSite = Literal["lax", "strict", "none"] | None

_JSON = "application/json"
_TEXT = "text/plain; charset=utf-8"
_BYTES = "application/octet-stream"
_CONTENT_TYPES = {
    media: (b"content-type", media.encode("ascii")) for media in (_JSON, _TEXT, _BYTES)
}


async def _close_stream(stream: object) -> None:
    if close := getattr(stream, "aclose", None):
        await close()


def _empty(status: int) -> bool:
    return status in (204, 304) or 100 <= status < 200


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

    def _streams(self, head: bool) -> bool:
        return not isinstance(self.body, bytes) and not head and not _empty(self.status)

    async def send(self, send: Send, *, head: bool = False) -> None:
        """Send the response and close the body even on failure or cancellation."""
        body = self.body
        empty = _empty(self.status)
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
        async def emit(message: Message) -> None:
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
