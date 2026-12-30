"""Reading, streaming and handing off the request body."""

from __future__ import annotations

import asyncio
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    MutableMapping,
)
from typing import Any

from canary_framework.core import Context, LifecycleError
from canary_framework.web.asgi.app.http.connection import (
    ClientDisconnect,
    Connection,
    HTTPError,
    Lifetime,
    Message,
    Receive,
    Send,
)
from canary_framework.web.asgi.app.http.forms import FormData, FormError, parse_form
from canary_framework.web.asgi.app.http.response import Response, _close_stream

_FORM_LIMIT = 16 * 1024 * 1024


async def _replay(body: bytes) -> AsyncGenerator[bytes]:
    if body:
        yield body


class _Upload(AsyncIterator[bytes]):
    """One borrow of the live body. Closing an unstarted iterator also returns it."""

    __slots__ = ("_request", "_revoked", "deadline", "returned", "scope")

    def __init__(self, request: Request, scope: Lifetime) -> None:
        self._request: Request | None = request
        self._revoked = False
        self.scope = scope
        self.returned: asyncio.Event | None = None
        self.deadline: float | None = None

    def release(self, *, revoke: bool = False) -> None:
        if self._request is not None:
            self._request = None
            self._revoked = revoke
            if self.returned is not None:
                self.returned.set()

    async def aclose(self) -> None:
        self.release()

    async def __anext__(self) -> bytes:
        if self._revoked:
            raise LifecycleError("Upload outlived its scope")
        request = self._request
        if request is None:
            raise StopAsyncIteration
        while True:
            chunk, last = await request._read_chunk()
            if self._request is None:
                raise LifecycleError("Upload closed during read")
            if last:
                # 最后一块交给业务前就归还读取权，不能等下一次 anext。
                self.release()
            if chunk:
                return chunk
            if last:
                raise StopAsyncIteration


class Request(Connection):
    """One HTTP request with a one-shot stream and optional body or form cache."""

    __slots__ = (
        "_body",
        "_form",
        "_reading",
        "_receive",
        "_seen",
        "_sending",
        "_upload",
        "max_body_size",
    )

    def __init__(
        self,
        scope: MutableMapping[str, Any],
        receive: Receive,
        *,
        max_body_size: int | None = None,
    ) -> None:
        super().__init__(scope)
        if max_body_size is not None and max_body_size < 0:
            raise ValueError("max_body_size must be non-negative")
        self.max_body_size = max_body_size
        self._receive = receive
        self._body: bytes | None = None
        self._form: FormData | None = None
        self._upload: _Upload | None = None
        self._reading = self._sending = False
        self._seen = 0

    @property
    def method(self) -> str:
        """HTTP method, in uppercase."""
        return str(self.scope["method"])

    def stream(self, *, scope: Lifetime = "call") -> _Upload | AsyncGenerator[bytes]:
        """Borrow live input once, or replay a cached body.

        普通读取权在调用结束时归还。要在响应中继续读，返回前取得 scope="request"
        的迭代器，未读完的输入须有有限请求预算。可提前 aclose() 交还读取权。
        """
        if scope not in ("call", "request"):
            raise ValueError(f"Unknown upload scope {scope!r}")
        if self._body is not None:
            return _replay(self._body)
        if self._sending:
            raise LifecycleError("Borrow live input before returning the response")
        if self._upload is not None:
            raise RuntimeError("Request stream already consumed")
        self._upload = _Upload(self, scope)
        return self._upload

    async def _read_chunk(self) -> tuple[bytes, bool]:
        if self._reading:
            raise LifecycleError("Concurrent reads of a request body")
        self._reading = True
        try:
            message = await self._receive()
        finally:
            self._reading = False
        if message["type"] == "http.disconnect":
            raise ClientDisconnect
        chunk = message.get("body", b"")
        self._seen += len(chunk)
        if self.max_body_size is not None and self._seen > self.max_body_size:
            raise HTTPError(413)
        return chunk, not message.get("more_body", False)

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

    def _revoke(self) -> None:
        if self._upload is not None:
            self._upload.release(revoke=True)

    def _rollback(self) -> None:
        """Keep cached input, revoke readers from the failed attempt."""
        self._revoke()
        self._sending = False

    async def aclose(self) -> None:
        """Return any live upload and close all files when the exchange ends."""
        self._sending = True
        self._revoke()
        if self._form is not None:
            self._form._close()

    async def _handoff(self, response: Response) -> None:
        """Check live input while the handler can still roll back."""
        self._sending = True
        upload = self._upload
        if upload is None or upload._request is None:
            return
        if upload.scope == "call" or not response._streams(self.scope.get("method") == "HEAD"):
            self._revoke()
            return
        ctx = self._request or Context.current()
        deadline = ctx.deadline if ctx is not None else None
        if deadline is None or deadline <= asyncio.get_running_loop().time():
            self._revoke()
            await _close_stream(response.body)
            if deadline is None:
                raise LifecycleError(
                    'Sending with stream(scope="request") requires a finite budget'
                )
            raise TimeoutError("Upload budget exhausted before send")
        upload.deadline = deadline
        upload.returned = asyncio.Event()

    async def respond(self, response: Response, send: Send) -> None:
        """Send a response, cancelling a running stream when the client leaves."""
        if not self._sending:
            await self._handoff(response)
        head = self.scope.get("method") == "HEAD"
        if not response._streams(head):
            await response.send(send, head=head)
            return

        # 只有 Expect 需要等最终响应头发出后才可丢弃上传，否则 receive 会触发
        # 100 Continue。普通发送即使阻塞在响应头，也要能观察断开。
        started = None
        for name, value in self.scope.get("headers", ()):
            if name.lower() == b"expect" and value.strip().lower() == b"100-continue":
                started = asyncio.Event()
                break
        complete = False

        async def forward(message: Message) -> None:
            nonlocal complete
            await send(message)
            if message["type"] == "http.response.start":
                if started is not None:
                    started.set()
            elif not message.get("more_body", False):
                complete = True

        async def watch() -> None:
            upload = self._upload
            if upload is not None and upload.returned is not None:
                async with asyncio.timeout_at(upload.deadline):
                    await upload.returned.wait()
            if started is not None:
                await started.wait()
            while not complete:
                await self._read_chunk()
                # 即使上游已有大量缓存，也要让发送任务有机会结束。
                await asyncio.sleep(0)

        writer = asyncio.create_task(response.send(forward))
        watcher = asyncio.create_task(watch())
        try:
            await asyncio.wait((writer, watcher), return_when=asyncio.FIRST_COMPLETED)
            if writer.done() or complete:
                await writer
            else:
                await watcher
        finally:
            writer.cancel()
            watcher.cancel()
            await asyncio.gather(writer, watcher, return_exceptions=True)
            self._revoke()
