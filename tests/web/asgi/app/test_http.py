"""HTTP 请求与响应的字节边界、文件所有权和断开时序。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest

from canary_framework.web.asgi.app import (
    ClientDisconnect,
    EventStream,
    FileResponse,
    Headers,
    HTTPError,
    Request,
    Response,
    ServerSentEvent,
    UploadFile,
)

pytestmark = pytest.mark.unit


def incoming(
    *chunks: bytes,
    media: str = "application/x-www-form-urlencoded",
    limit: int | None = None,
    method: str = "POST",
) -> Request:
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    chunks = chunks or (b"",)
    for index, chunk in enumerate(chunks):
        queue.put_nowait(
            {"type": "http.request", "body": chunk, "more_body": index + 1 < len(chunks)}
        )
    return Request(
        {"method": method, "headers": [(b"Content-Type", media.encode())]},
        queue.get,
        max_body_size=limit,
    )


async def outgoing(response: Response, request: Request | None = None) -> tuple[Headers, bytes]:
    sent: list[dict[str, Any]] = []

    async def send(message: Any) -> None:
        sent.append(message)

    await (request or incoming()).respond(response, send)
    assert sent[0]["type"] == "http.response.start"
    assert not sent[-1].get("more_body")
    return Headers((key.decode(), value.decode()) for key, value in sent[0]["headers"]), b"".join(
        chunk["body"] for chunk in sent[1:]
    )


async def test_streaming_and_replay() -> None:
    request = incoming(b"a", b"", b"b", limit=2)
    assert [chunk async for chunk in request.stream()] == [b"a", b"b"]
    with pytest.raises(RuntimeError, match="consumed"):
        await request.body()

    request = incoming(b"ab", b"cd")
    assert await request.body() == await request.body() == b"abcd"
    assert [chunk async for chunk in request.stream()] == [b"abcd"]
    assert await incoming(limit=0).body() == b""

    with pytest.raises(ValueError, match="max_body_size"):
        incoming(limit=-1)
    with pytest.raises(HTTPError) as error:
        await incoming(b"abc", b"d", limit=3).body()
    assert error.value.status == 413


async def test_streamed_response_can_read_request_without_losing_the_first_chunk() -> None:
    request = incoming(b"abc", b"def")

    async def echo() -> AsyncIterator[bytes]:
        # 给断连监听器机会先读一条消息。
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        async for part in request.stream():
            yield part

    async with asyncio.timeout(2):
        _, data = await outgoing(Response(echo()), request)
    assert data == b"abcdef"


async def test_disconnect_after_reading_the_body_still_cancels_a_stream() -> None:
    messages: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    messages.put_nowait({"type": "http.request", "body": b"done"})
    request = Request({"method": "POST"}, messages.get)
    assert await request.body() == b"done"
    closed = asyncio.Event()

    async def stream() -> AsyncIterator[bytes]:
        try:
            yield b"first"
            messages.put_nowait({"type": "http.disconnect"})
            await asyncio.Event().wait()
        finally:
            closed.set()

    async with asyncio.timeout(2):
        with pytest.raises(ClientDisconnect):
            await outgoing(Response(stream()), request)
    assert closed.is_set()


async def test_disconnect_watcher_waits_for_the_last_upload_chunk() -> None:
    reading = asyncio.Event()
    messages: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    messages.put_nowait({"type": "http.request", "body": b"first", "more_body": True})

    async def receive() -> dict[str, Any]:
        if messages.empty():
            reading.set()
        return await messages.get()

    request = Request({"method": "POST"}, receive)
    received = []

    async def echo() -> AsyncIterator[bytes]:
        async for chunk in request.stream():
            received.append(chunk)
            yield chunk
        await asyncio.Event().wait()

    async with asyncio.timeout(2):
        task = asyncio.create_task(outgoing(Response(echo()), request))
        await reading.wait()
        messages.put_nowait({"type": "http.request", "body": b"last"})
        messages.put_nowait({"type": "http.disconnect"})
        with pytest.raises(ClientDisconnect):
            await task
    assert received == [b"first", b"last"]


async def test_urlencoded_repeated_blank_and_unicode() -> None:
    request = incoming(b"k=first&k=&", b"k=%E7%8C%AB&a=b+c")
    form = await request.form()
    assert await request.form() is form
    assert dict(form) == {"k": "猫", "a": "b c"}
    assert len(form) == 2
    assert form.getlist("k") == ["first", "", "猫"]
    assert form.getlist("missing") == []
    await request.aclose()
    with pytest.raises(ValueError, match="form limits"):
        await incoming().form(max_fields=-1)


MULTIPART = 'multipart/form-data; boundary="unit"'
FIELD = b'--unit\r\nContent-Disposition: form-data; name="title"\r\n\r\nCanary\r\n'
FILE = (
    b'--unit\r\nContent-Disposition: form-data; name="file"; filename="logo.png"\r\n'
    b"Content-Type: image/png\r\n\r\n"
)
END = b"--unit--\r\n"


async def test_multipart_across_chunks_spools_files_and_closes_them() -> None:
    data = b"A" * (1024 * 1024 + 1)
    request = incoming(
        FIELD[:12],
        FIELD[12:] + FILE[:-3],
        FILE[-3:] + data,
        b"\r\n" + FILE,
        b"\r\n" + END,
        media=MULTIPART,
    )
    form = await request.form()
    assert form["title"] == "Canary"
    first, second = form.getlist("file")
    assert isinstance(first, UploadFile) and isinstance(second, UploadFile)
    assert (first.filename, first.content_type, first.size) == ("logo.png", "image/png", len(data))
    assert await first.read(2) == b"AA"
    assert await first.seek(0) == 0
    assert await first.read() == data
    assert await second.read() == b""
    await first.close()
    assert first.closed
    assert not second.closed
    await request.aclose()
    assert second.closed


@pytest.mark.parametrize(
    ("media", "data", "status"),
    [
        ("application/json", b"{}", 415),
        ("application/x-www-form-urlencoded", b"bad=%FF", 400),
        ("application/x-www-form-urlencoded", b"a=b&c=d", 413),
        ("multipart/form-data", b"invalid", 400),
        (MULTIPART, b"wrong", 400),
        (MULTIPART, b"--unit\r\nContent-Disposition: form-data\r\n\r\n" + END, 400),
        (MULTIPART, FIELD + FIELD + END, 413),
        pytest.param(
            MULTIPART,
            b"--unit\r\n" + (b"X-Long: " + b"a" * 4096 + b"\r\n") * 4 + b"\r\n" + END,
            413,
            id="headers-too-large",
        ),
        (MULTIPART, FILE + b"\r\n" + END, 413),
    ],
)
async def test_form_errors(media: str, data: bytes, status: int) -> None:
    with pytest.raises(HTTPError) as error:
        await incoming(data, media=media).form(max_fields=1, max_files=0)
    assert error.value.status == status


async def test_implicit_and_explicit_form_size_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("canary_framework.web.asgi.app.http._FORM_LIMIT", 2)
    with pytest.raises(HTTPError) as error:
        await incoming(b"a=1").form()
    assert error.value.status == 413
    assert (await incoming(b"a=1", limit=3).form())["a"] == "1"


async def test_incomplete_form_closes_its_file(monkeypatch: pytest.MonkeyPatch) -> None:
    files: list[UploadFile] = []

    class Tracked(UploadFile):
        def __init__(self, filename: str, content_type: str | None) -> None:
            super().__init__(filename, content_type)
            files.append(self)

    monkeypatch.setattr("canary_framework.web.asgi.app.forms.UploadFile", Tracked)
    with pytest.raises(HTTPError) as error:
        await incoming(FILE + b"partial", media=MULTIPART).form()
    assert error.value.status == 400
    assert len(files) == 1 and files[0].closed


async def test_headers_and_cookies() -> None:
    request = incoming()
    request.scope["headers"] = [
        (b"cookie", b'a="hello world"'),
        (b"Cookie", b"b=2"),
        (b"X-Trace", b"one"),
        (b"x-trace", b"two"),
    ]
    assert request.query == {}
    assert request.headers["Cookie"] == 'a="hello world"; b=2'
    assert request.cookies == {"a": "hello world", "b": "2"}
    assert request.headers["X-Trace"] == "one, two"
    assert request.headers.getlist("x-trace") == ["one", "two"]

    fields = Headers([("Link", "one"), ("link", "two")])
    fields.add("x", "y")
    del fields["X"]
    assert list(fields) == ["link"]
    assert len(fields) == 1
    response = Response.json({}, headers=fields)
    response.set_cookie(
        "auth",
        "OK",
        domain="example.org",
        secure=True,
        httponly=True,
        expires=datetime(2030, 1, 1, tzinfo=UTC),
    )
    response.delete_cookie("old", path="/app")
    headers, _ = await outgoing(response)
    assert headers.getlist("link") == ["one", "two"]
    auth, old = headers.getlist("Set-Cookie")
    assert "auth=OK" in auth and "HttpOnly" in auth and "Secure" in auth
    assert "Domain=example.org" in auth and "2030" in auth
    assert "Path=/app" in old and "Max-Age=0" in old
    assert headers["set-cookie"] == old
    with pytest.raises(ValueError, match="samesite"):
        response.set_cookie("a", samesite="bad")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="header"):
        await outgoing(Response(headers={"x": "one\r\nY: two"}))


@pytest.mark.parametrize("failed", ["http.response.start", "http.response.body"])
async def test_short_response_reports_disconnect_on_either_send(failed: str) -> None:
    async def broken(message: Any) -> None:
        if message["type"] == failed:
            raise BrokenPipeError

    with pytest.raises(ClientDisconnect) as failure:
        await Response(b"ok").send(broken)
    assert isinstance(failure.value.__cause__, BrokenPipeError)


async def test_response_headers_are_local_to_each_send() -> None:
    response = Response("猫")

    async def middleware(message: Any) -> None:
        if message["type"] == "http.response.start":
            message["headers"].append((b"x-local", b"once"))

    await response.send(middleware)
    headers, body = await outgoing(response, incoming(method="HEAD"))
    assert body == b""
    assert headers == {"content-type": "text/plain; charset=utf-8", "content-length": "3"}
    assert "content-length" not in response.headers
    response.headers["content-type"] = "text/custom"
    response.headers.add("Content-Length", "99")
    response.headers.add("content-length", "100")
    original = response.headers.copy()
    headers, body = await outgoing(response)
    assert body == "猫".encode()
    assert headers["content-type"] == "text/custom"
    assert headers.getlist("content-length") == ["3"]
    assert (
        response.headers.getlist("content-length")
        == original.getlist("content-length")
        == ["99", "100"]
    )
    response.headers = Headers({"x-only": "replacement"})
    assert (await outgoing(response))[0] == {"x-only": "replacement", "content-length": "3"}


async def test_custom_media_and_header_names_are_still_validated() -> None:
    with pytest.raises(ValueError, match="header"):
        await outgoing(Response(media_type="text/plain\r\nX-Invalid: value"))
    with pytest.raises(ValueError, match="header"):
        await outgoing(Response(headers={"bad name": "value"}))
    response = Response.json({})
    response.headers.add("content-type", "bad\x00value")
    with pytest.raises(ValueError, match="header"):
        await outgoing(response)


@pytest.mark.parametrize("status", [103, 204, 304])
async def test_no_content_never_adds_a_length_or_sends_a_body(status: int) -> None:
    headers, body = await outgoing(Response(b"ignored", status=status))
    assert "content-length" not in headers
    assert body == b""


async def test_file_download_and_head(tmp_path: Path) -> None:
    path = tmp_path / "测试.txt"
    path.write_bytes(b"data")
    headers, body = await outgoing(FileResponse(path, chunk_size=2))
    assert headers["content-length"] == "4"
    assert headers["content-disposition"] == f"attachment; filename*=UTF-8''{quote(path.name)}"
    assert headers["content-type"] == "text/plain"
    assert body == b"data"
    head, empty = await outgoing(FileResponse(path), incoming(method="HEAD"))
    assert head == headers and empty == b""
    with pytest.raises(HTTPError) as error:
        FileResponse(tmp_path)
    assert error.value.status == 404
    with pytest.raises(ValueError, match="chunk_size"):
        FileResponse(path, chunk_size=0)


async def test_sse_encoding() -> None:
    async def events() -> AsyncIterator[str | ServerSentEvent]:
        yield "hello"
        yield ServerSentEvent("a\r\nb\rc\n", event="tick", id="3", retry=450)

    headers, body = await outgoing(EventStream(events()))
    assert headers["content-type"].startswith("text/event-stream")
    assert headers["cache-control"] == "no-cache"
    assert (
        body
        == b"data: hello\n\nevent: tick\nid: 3\nretry: 450\ndata: a\ndata: b\ndata: c\ndata: \n\n"
    )
    with pytest.raises(ValueError, match="Invalid SSE"):
        ServerSentEvent("hello", id="bad\nid").encode()
    with pytest.raises(ValueError, match="retry"):
        ServerSentEvent("hello", retry=-1).encode()


@pytest.mark.parametrize("failure", ["disconnect", "send", "cancel"])
async def test_sse_always_releases_the_source(failure: str) -> None:
    started = asyncio.Event()
    closed = asyncio.Event()
    forever = asyncio.Event()

    async def events() -> AsyncIterator[str]:
        try:
            yield "hello"
            await forever.wait()
        finally:
            closed.set()

    async def receive() -> dict[str, Any]:
        await started.wait()
        if failure != "disconnect":
            await forever.wait()
        return {"type": "http.disconnect"}

    async def send(message: Any) -> None:
        if message["type"] == "http.response.body":
            started.set()
            if failure == "send":
                raise BrokenPipeError

    request = Request({"method": "GET"}, receive)
    async with asyncio.timeout(2):
        task = asyncio.create_task(request.respond(EventStream(events()), send))
        await started.wait()
        if failure == "cancel":
            task.cancel()
        with pytest.raises(asyncio.CancelledError if failure == "cancel" else ClientDisconnect):
            await task
        assert closed.is_set()


async def test_cancelled_parser_waits_for_the_file_writer(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    loop = asyncio.get_running_loop()
    writing = asyncio.Event()
    proceed = threading.Event()
    files: list[UploadFile] = []

    class Paused(UploadFile):
        def _write(self, chunk: bytes) -> None:
            files.append(self)
            loop.call_soon_threadsafe(writing.set)
            assert proceed.wait(5)
            assert not self.closed
            super()._write(chunk)

    monkeypatch.setattr("canary_framework.web.asgi.app.forms.UploadFile", Paused)
    request = incoming(FILE + b"data\r\n" + END, media=MULTIPART)
    parsing = asyncio.create_task(request.form())
    try:
        await asyncio.wait_for(writing.wait(), timeout=2)
        parsing.cancel()
        await asyncio.sleep(0)
        parsing.cancel()
        await asyncio.sleep(0)
        assert not parsing.done()
    finally:
        proceed.set()
    with pytest.raises(asyncio.CancelledError):
        await parsing
    assert len(files) == 1 and files[0].closed and files[0].size == 4
