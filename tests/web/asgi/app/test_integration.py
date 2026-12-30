"""Web 能力组合后仍遵循同一份接口声明和资源回收顺序。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, MutableMapping
from contextlib import asynccontextmanager
from typing import Annotated, Any

import httpx
import pytest
from websockets.asyncio.client import connect

from canary_framework import Canary, Context, DeclarationError, Phase, dep, init, start
from canary_framework.web.asgi.app import (
    App,
    Connection,
    EventStream,
    File,
    Form,
    Guard,
    Header,
    HTTPError,
    Inject,
    Monitor,
    OpenAPI,
    Path,
    Request,
    RequestEvent,
    Response,
    Router,
    UploadFile,
    WebSocket,
    error,
    get,
    operation,
    post,
    request_id,
    use,
    websocket,
)
from canary_framework.web.asgi.server import Server

pytestmark = pytest.mark.integration


class Access(Guard):
    async def check(self, connection: Connection) -> bool:
        return connection.cookies.get("access") == "ok"


class Subscription(Canary):
    def __init__(self) -> None:
        self.events: list[tuple[str, str | None]] = []

    async def __call__(
        self, team: Annotated[str, Header("X-Team")], number: Annotated[int, Path("id")]
    ) -> AsyncIterator[str]:
        self.events.append(("subscribe", request_id()))
        try:
            yield f"{team}/{number}"
        finally:
            self.events.append(("unsubscribe", request_id()))


class Api(OpenAPI):
    access = dep(Access)
    subscription = dep(Subscription)
    monitor = dep(Monitor)

    @init
    def observe(self) -> None:
        self.events: list[RequestEvent] = []
        self.monitor.observe(self.events.append)
        self.app = self.monitor.wrap(self.app)

    @get("/teams/{id}")
    @use(Access)
    @operation(tags=["team"])
    async def team(self, name: Annotated[str, Inject(Subscription)]) -> EventStream:
        async def messages() -> AsyncIterator[str]:
            yield name
            yield str(request_id())

        return EventStream(messages())

    @websocket("/teams/{id}")
    @use(Access)
    async def join(
        self, socket: WebSocket, ctx: Context, name: Annotated[str, Inject(Subscription)]
    ) -> None:
        assert ctx is Context.current() and request_id() == "chat"
        await socket.send(name)

    @post("/import")
    async def submit(
        self,
        files: Annotated[list[UploadFile], File("documents")],
        author: Annotated[str, Form()],
    ) -> str:
        return author


class Gateway(Server, access_log=False):
    api = dep(Api)
    port = 0


async def test_custom_target_drains_a_live_websocket_before_releasing_the_app() -> None:
    drained = Phase("drained")
    serving = Phase("serving", after=start, leave=drained)
    online = Phase("online", after=serving)
    events: list[str] = []

    class Chat(Router, prefix="/chat", target=online):
        @online
        def publish(self) -> None:
            events.append("online")

        @websocket("/stream")
        async def stream(self, socket: WebSocket) -> None:
            try:
                await socket.send("ready")
                await socket.receive()
            finally:
                events.append("disconnected")

    class Room(App):
        chat = dep(Chat)

        @drained
        def release(self) -> None:
            events.append("released")

    class Host(Server, target=serving, timeout_graceful_shutdown=1, lifespan="on"):
        room = dep(Room)
        port = 0

    async with (
        asyncio.timeout(4),
        Host() as host,
        connect(f"ws://127.0.0.1:{host.port}/chat/stream") as client,
    ):
        assert await client.recv() == "ready"
        await host.stop()
        await client.wait_closed()
        assert events == ["online", "disconnected", "released"]


async def test_guard_then_injection_then_stream_and_metrics_over_real_connections() -> None:
    async with Gateway() as server:
        api = server.api
        route = "/teams/{id}"
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{server.port}") as client:
            forbidden = await client.get("/teams/91")
            assert forbidden.status_code == 403
            assert api.subscription.events == []
            headers = {"cookie": "access=ok", "X-Team": "dev", "X-Request-ID": "report"}
            response = await client.get("/teams/91", headers=headers)
            assert response.text == "data: dev/91\n\ndata: report\n\n"
            assert response.headers["x-request-id"] == "report"

        async with connect(
            f"ws://127.0.0.1:{server.port}/teams/92",
            additional_headers={**headers, "X-Request-ID": "chat"},
        ) as socket:
            assert await socket.recv() == "dev/92"
            await socket.wait_closed()

    assert api.subscription.events == [
        ("subscribe", "report"),
        ("unsubscribe", "report"),
        ("subscribe", "chat"),
        ("unsubscribe", "chat"),
    ]
    assert [(e.route, e.status) for e in api.events] == [(route, 403), (route, 200), (route, 101)]
    assert request_id() is None
    metrics = api.monitor.metrics()
    assert route in metrics and "/teams/91" not in metrics and "/teams/92" not in metrics


async def test_document_uses_real_provider_parameters_and_repeated_file_fields() -> None:
    async with (
        Api() as app,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        paths = (await client.get("/openapi.json")).json()["paths"]
        assert set(paths["/teams/{id}"]) == {"get"}
        team = paths["/teams/{id}"]["get"]
        assert team["tags"] == ["team"]
        assert {(p["in"], p["name"]) for p in team["parameters"]} == {
            ("path", "id"),
            ("header", "x-team"),
        }
        form = paths["/import"]["post"]["requestBody"]["content"]["multipart/form-data"]["schema"]
        assert set(form["required"]) == {"documents", "author"}
        assert form["properties"]["documents"] == {
            "type": "array",
            "items": {"type": "string", "format": "binary"},
        }


async def test_upload_outlives_handler_and_is_released_when_client_disconnects() -> None:
    files: list[UploadFile] = []
    closed = asyncio.Event()
    disconnected = asyncio.Event()

    class Export(App):
        @post
        async def echo(self, upload: Annotated[UploadFile, File()]) -> EventStream:
            files.append(upload)

            async def events() -> AsyncIterator[str]:
                try:
                    yield (await upload.read()).decode()
                    await asyncio.Event().wait()
                finally:
                    assert not upload.closed
                    closed.set()

            return EventStream(events())

    request = httpx.Request("POST", "http://localhost/", files={"upload": ("a.txt", b"hello")})
    body = request.read()
    received = False

    async def receive() -> dict[str, Any]:
        nonlocal received
        if not received:
            received = True
            return {"type": "http.request", "body": body}
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(message: MutableMapping[str, Any]) -> None:
        if message["type"] == "http.response.body":
            assert message["body"] == b"data: hello\n\n"
            disconnected.set()

    scope = {"type": "http", "method": "POST", "path": "/", "headers": request.headers.raw}
    async with asyncio.timeout(3), Export() as app:
        await app(scope, receive, send)
    assert closed.is_set() and files[0].closed


async def test_failure_inside_error_handler_rolls_back_both_lifetimes() -> None:
    log: list[str] = []

    @asynccontextmanager
    async def acquire(kind: str) -> AsyncIterator[None]:
        try:
            yield
        except RuntimeError:
            log.append(kind)
            raise

    class Example(App):
        @get
        async def fail(self) -> None:
            raise HTTPError(409)

        @error(HTTPError)
        async def recover(self, request: Request, exc: HTTPError) -> Response:
            await request.enter(acquire("request"))
            await request.enter(acquire("call"), scope="call")
            raise RuntimeError("failure inside handler")

    async with (
        Example() as app,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        assert (await client.get("/")).status_code == 500
    assert log == ["call", "request"]


async def test_invalid_size_limit_fails_at_init() -> None:
    class Invalid(App):
        max_body_size = -1

    with pytest.raises(DeclarationError, match="max_body_size"):
        await Invalid().init()
