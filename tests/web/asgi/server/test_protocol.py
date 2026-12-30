"""响应合并只改变 TCP 写入次数，保留 ASGI 的消息边界与断开行为。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest

from canary_framework import Context, dep, init
from canary_framework.web.asgi.app import (
    App,
    OpenAPI,
    Request,
    Response,
    WebSocket,
    get,
    post,
    websocket,
)
from canary_framework.web.asgi.server import Server
from canary_framework.web.asgi.server.http import BufferedH11, _Writes

pytestmark = pytest.mark.integration


class Sink(asyncio.Transport):
    def __init__(self) -> None:
        self.events: list[bytes | str] = []

    def write(self, data: Any) -> None:
        self.events.append(bytes(data))

    def close(self) -> None:
        self.events.append("closed")


async def test_only_adjacent_short_writes_share_a_packet() -> None:
    raw = Sink()
    out = _Writes(raw, asyncio.get_running_loop())
    out.write(b"headers")
    out.write(b"first")
    out.write(b"next")
    await asyncio.sleep(0)
    assert raw.events == [b"headersfirst", b"next"]


async def test_headers_can_arrive_before_the_first_chunk() -> None:
    raw = Sink()
    out = _Writes(raw, asyncio.get_running_loop())
    out.write(b"headers")
    await asyncio.sleep(0)
    assert raw.events == [b"headers"]
    out.write(b"chunk")
    assert raw.events == [b"headers", b"chunk"]


async def test_large_writes_and_close_flush_in_order() -> None:
    raw = Sink()
    large = b"x" * 65536
    out = _Writes(raw, asyncio.get_running_loop())
    out.write(b"headers")
    out.write(large)
    assert raw.events == [b"headers", large]
    out = _Writes(raw, asyncio.get_running_loop())
    out.write(large)
    assert raw.events[-1] is large
    out = _Writes(raw, asyncio.get_running_loop())
    out.write(b"final")
    out.close()
    await asyncio.sleep(0)
    assert raw.events == [b"headers", large, large, b"final", "closed"]


async def test_pipelining_keeps_response_and_execution_boundaries() -> None:
    seen: list[Context] = []

    class Api(App):
        @get("/")
        async def show(self) -> int:
            ctx = Context.current()
            assert ctx is not None
            seen.append(ctx)
            return len(seen)

    class Gateway(Server):
        port = 0
        api = dep(Api)

    async with asyncio.timeout(3), Gateway() as server:
        reader, writer = await asyncio.open_connection(server.host, server.port)
        try:
            writer.write(
                b"GET / HTTP/1.1\r\nHost: local\r\n\r\n"
                b"GET / HTTP/1.1\r\nHost: local\r\nConnection: close\r\n\r\n"
            )
            for body in (b"1", b"2"):
                headers = await reader.readuntil(b"\r\n\r\n")
                assert headers.startswith(b"HTTP/1.1 200 ")
                assert await reader.readexactly(1) == body
            assert await reader.read() == b""
        finally:
            writer.close()
            await writer.wait_closed()
    assert len(seen) == 2 and seen[0] is not seen[1]


async def test_overridden_entry_keeps_the_outer_execution() -> None:
    class Wrapped(App):
        async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
            ctx = Context.current()
            assert ctx is not None and scope["canary.context"] is ctx
            await super().__call__(scope, receive, send)
            assert ctx is Context.current()

    class Gateway(Server, http="h11"):
        api = dep(Wrapped)
        port = 0

    async with asyncio.timeout(3), Gateway() as server:
        assert server._uvicorn is not None and server._uvicorn.config.http == "h11"
        reader, writer = await asyncio.open_connection(server.host, server.port)
        try:
            writer.write(b"GET / HTTP/1.1\r\nHost: local\r\nConnection: close\r\n\r\n")
            assert (await reader.read()).startswith(b"HTTP/1.1 404 ")
        finally:
            writer.close()
            await writer.wait_closed()


async def test_idle_alarm_is_reused_and_cannot_close_an_active_request() -> None:
    entered = asyncio.Event()
    release = asyncio.Event()

    class Api(App):
        @get("/")
        async def ready(self) -> str:
            return "ok"

        @get("/slow")
        async def slow(self) -> str:
            entered.set()
            await release.wait()
            return "ok"

    class Gateway(Server, http=BufferedH11, timeout_keep_alive=1):
        api = dep(Api)
        port = 0

    async with asyncio.timeout(5), Gateway() as server:
        reader, writer = await asyncio.open_connection(server.host, server.port)
        try:

            async def reply() -> None:
                headers = await reader.readuntil(b"\r\n\r\n")
                assert headers.startswith(b"HTTP/1.1 200 ")
                assert await reader.readexactly(4) == b'"ok"'

            writer.write(b"GET / HTTP/1.1\r\nHost: local\r\n\r\n")
            await reply()
            assert server._uvicorn is not None
            (protocol,) = server._uvicorn.server_state.connections
            assert isinstance(protocol, BufferedH11)
            alarm = protocol._alarm
            assert alarm is not None
            writer.write(b"GET / HTTP/1.1\r\nHost: local\r\n\r\n")
            await reply()
            assert protocol._alarm is alarm
            assert server._uvicorn.server_state.total_requests == 2

            # 模拟旧截止时间到达，新的空闲期尚未结束。
            alarm.cancel()
            protocol._expire()
            later = protocol._alarm
            assert later is not None and later is not alarm
            writer.write(b"GET /slow HTTP/1.1\r\nHost: local\r\n\r\n")
            await entered.wait()
            later.cancel()
            protocol._expire()
            assert protocol._alarm is None
            release.set()
            await reply()
            assert await reader.read() == b""
        finally:
            release.set()
            writer.close()
            await writer.wait_closed()


async def test_websocket_upgrade_cancels_the_previous_http_idle_alarm() -> None:
    class Api(App):
        @get("/")
        async def ping(self) -> int:
            return 1

        @websocket("/")
        async def greet(self, socket: WebSocket) -> None:
            await socket.send("ok")

    class Gateway(Server, http=BufferedH11):
        api = dep(Api)
        port = 0

    async with asyncio.timeout(3), Gateway() as server:
        reader, writer = await asyncio.open_connection(server.host, server.port)
        try:
            writer.write(b"GET / HTTP/1.1\r\nHost: local\r\n\r\n")
            assert (await reader.readuntil(b"\r\n\r\n")).startswith(b"HTTP/1.1 200 ")
            assert await reader.readexactly(1) == b"1"
            assert server._uvicorn is not None
            (protocol,) = server._uvicorn.server_state.connections
            assert isinstance(protocol, BufferedH11)
            alarm = protocol._alarm
            assert alarm is not None

            writer.write(
                b"GET / HTTP/1.1\r\nHost: local\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n"
                b"Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n"
            )
            assert (await reader.readuntil(b"\r\n\r\n")).startswith(b"HTTP/1.1 101 ")
            assert await reader.readexactly(4) == b"\x81\x02ok"
            assert alarm.cancelled() and protocol.transport is protocol._writes.transport
        finally:
            writer.close()
            await writer.wait_closed()


async def test_continue_does_not_wait_for_the_request_body() -> None:
    class Gateway(Server):
        port = 0

        @init
        def mount(self) -> None:
            async def echo(scope: Any, receive: Any, send: Any) -> None:
                message = await receive()
                await send(
                    {
                        "type": "http.response.start",
                        "status": 200,
                        "headers": [(b"content-length", b"2")],
                    }
                )
                await send({"type": "http.response.body", "body": message["body"]})

            self.app = echo

    async with asyncio.timeout(3), Gateway() as server:
        reader, writer = await asyncio.open_connection(server.host, server.port)
        try:
            writer.write(
                b"POST / HTTP/1.1\r\nHost: local\r\nContent-Length: 2\r\n"
                b"Expect: 100-continue\r\nConnection: close\r\n\r\n"
            )
            assert (await reader.readuntil(b"\r\n\r\n")).startswith(b"HTTP/1.1 100 ")
            writer.write(b"ok")
            assert (await reader.readuntil(b"\r\n\r\n")).startswith(b"HTTP/1.1 200 ")
            assert await reader.read() == b"ok"
        finally:
            writer.close()
            await writer.wait_closed()


@pytest.mark.parametrize("mode", ["unread", "partial", "deferred", "returned", "stalled"])
@pytest.mark.parametrize("http", [BufferedH11, "h11"])
async def test_disconnect_with_unfinished_upload_releases_stream_and_request(
    mode: str, http: Any
) -> None:
    events: list[str] = []
    released = asyncio.Event()
    unblock = asyncio.Event()

    @asynccontextmanager
    async def resource() -> AsyncIterator[None]:
        try:
            yield
        except BaseException as exc:
            events.append(type(exc).__name__)
            raise
        finally:
            events.append("release")
            released.set()

    class Api(App):
        budget = 0.15 if mode == "stalled" else 2

        @post("/")
        async def watch(self, request: Request) -> Response:
            await request.enter(resource())
            source = None
            if mode == "partial":
                await anext(request.stream())
            elif mode != "unread":
                source = request.stream(scope="request")

            async def stream() -> AsyncIterator[bytes]:
                try:
                    if source is not None and mode == "returned":
                        await anext(source)
                        await source.aclose()
                    yield b"start"
                    if source is not None and mode == "deferred":
                        async for chunk in source:
                            yield chunk
                    await unblock.wait()
                finally:
                    events.append("closed")

            return Response(stream())

    class Gateway(Server, http=http, timeout_graceful_shutdown=1):
        port = 0
        api = dep(Api)

    async with asyncio.timeout(4), Gateway() as server:
        reader, writer = await asyncio.open_connection(server.host, server.port)
        try:
            writer.write(b"POST / HTTP/1.1\r\nHost: local\r\nContent-Length: 6\r\n\r\nabc")
            await reader.readuntil(b"start\r\n")
            if mode == "deferred":
                await reader.readuntil(b"c\r\n")
            writer.close()
            await writer.wait_closed()
            await asyncio.wait_for(released.wait(), 1)
            reason = "TimeoutError" if mode == "stalled" else "ClientDisconnect"
            assert events == ["closed", reason, "release"]
        finally:
            unblock.set()
            writer.close()
            await writer.wait_closed()


async def test_builtin_docs_follow_the_application_dispatch_prefix_only() -> None:
    class Root(OpenAPI):
        title = "Root"

    class Billing(OpenAPI):
        title = "Billing"
        path = "/billing"

        @get("/billing/ping")
        async def ping(self) -> str:
            return "pong"

        @get("/other")
        async def other(self) -> None: ...

    class Gateway(Server):
        port = 0
        root = dep(Root)
        billing = dep(Billing)

    async with (
        Gateway() as server,
        httpx.AsyncClient(base_url=f"http://{server.host}:{server.port}") as client,
    ):
        assert (await client.get("/openapi.json")).json()["info"]["title"] == "Root"
        for page in ("/billing/docs", "/billing/redoc"):
            assert "./openapi.json" in (await client.get(page)).text
        doc = (await client.get("/billing/openapi.json")).json()
        assert doc["info"]["title"] == "Billing"
        assert set(doc["paths"]) == {"/billing/ping", "/other"}
        assert (await client.get("/billing/ping")).json() == "pong"
        assert (await client.get("/billing/other")).status_code == 404


async def test_discarding_an_unread_body_does_not_request_continue() -> None:
    class Api(App):
        @post("/")
        async def reject(self) -> Response:
            async def body() -> AsyncIterator[bytes]:
                await asyncio.sleep(0)
                yield b"done"

            return Response(body(), status=403)

    class Gateway(Server):
        port = 0
        api = dep(Api)

    async with asyncio.timeout(3), Gateway() as server:
        reader, writer = await asyncio.open_connection(server.host, server.port)
        try:
            writer.write(
                b"POST / HTTP/1.1\r\nHost: local\r\nContent-Length: 2\r\n"
                b"Expect: 100-continue\r\nConnection: close\r\n\r\n"
            )
            assert (await reader.readuntil(b"\r\n\r\n")).startswith(b"HTTP/1.1 403 ")
            assert b"done" in await reader.read()
        finally:
            writer.close()
            await writer.wait_closed()
