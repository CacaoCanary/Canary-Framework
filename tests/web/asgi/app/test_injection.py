"""请求级注入：接口表、提供者图、回收边界和短生命周期的资源。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Iterator, MutableMapping
from contextlib import contextmanager, nullcontext
from typing import Annotated, Any

import httpx
import pytest
from pydantic import Field

from canary_framework import Canary, Context, DeclarationError, LifecycleError, dep, start
from canary_framework.test import running
from canary_framework.web.asgi.app import (
    App,
    HTTPError,
    Inject,
    Request,
    Response,
    Router,
    WebSocket,
    error,
    get,
    websocket,
)

pytestmark = pytest.mark.functional


# 每次请求各自产生一个列表。一条依赖直接拿它，另一条通过嵌套得到它。
async def numbers(number: int, multiplier: Annotated[int, Field(gt=0)] = 1) -> list[int]:
    await asyncio.sleep(0)
    return [number * multiplier]


def again(value: Annotated[list[int], Inject(numbers)]) -> list[int]:
    value.append(7)
    return value


class Prefix(Canary):
    @start
    async def ready(self) -> None:
        self.label = "real"


class Current(Canary):
    prefix = dep(Prefix)

    async def __call__(self, request: Request) -> str:
        return f"{self.prefix.label}:{request.headers['x-name']}"


class Reader(Router, prefix="/api"):
    identity = dep(Current)

    @get("/{number}")
    async def detail(
        self,
        a: Annotated[list[int], Inject(numbers)],
        b: Annotated[list[int], Inject(again)],
        name: Annotated[str, Inject(Current)],
        extra: Annotated[int, Field(gt=0)] = 1,
    ) -> dict[str, Any]:
        assert a is b
        return {"name": name, "values": b}


class Api(App):
    reader = dep(Reader)


def _client(app: App) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def test_nested_graph_uses_shared_units_but_cache_is_private_to_each_request() -> None:
    class Replacement(Prefix):
        @start
        async def ready(self) -> None:
            self.label = "fake"

    async with running(Api, {Prefix: Replacement()}) as app, _client(app) as client:
        result = await asyncio.gather(
            *(client.get(f"/api/{i}?multiplier=2", headers={"X-Name": str(i)}) for i in range(8))
        )
        assert [item.json() for item in result] == [
            {"name": f"fake:{i}", "values": [i * 2, 7]} for i in range(8)
        ]
        a, b, name, extra = app.endpoints[0].params
        assert (a.source, a.required, a.annotation) == ("inject", False, list[int])
        assert [(p.name, p.source) for p in a.inputs] == [
            ("number", "path"),
            ("multiplier", "query"),
        ]
        assert b.inputs[0].inputs is a.inputs
        assert name.inputs[0].source == "request"
        assert extra.inputs == ()


async def test_all_inputs_are_validated_before_acquiring_any_dependencies() -> None:
    async with Api() as app, _client(app) as client:
        response = await client.get("/api/bad?multiplier=0&extra=-1")
    assert response.status_code == 422  # Current 没有被调用，否则缺少 x-name 会报错
    assert [item["loc"] for item in response.json()["detail"]] == [
        ["query", "extra"],
        ["path", "number"],
        ["query", "multiplier"],
    ]


class Session(Canary):
    def __init__(self) -> None:
        self.events: list[str] = []
        self.requests: list[Request] = []

    async def __call__(self, request: Request) -> AsyncIterator[list[str]]:
        self.requests.append(request)
        self.events.append("open")
        try:
            yield self.events
        except BaseException as exc:
            self.events.append(type(exc).__name__)
            raise
        finally:
            await asyncio.sleep(0)
            self.events.append("close")


def transaction(
    events: Annotated[list[str], Inject(Session)], fail: bool = False
) -> Iterator[list[str]]:
    events.append("begin")
    try:
        yield events
    except BaseException:
        events.append("rollback")
        raise
    else:
        if fail:
            raise ValueError("no commit")
        events.append("commit")


@contextmanager
def stamp(events: list[str]) -> Iterator[str]:
    events.append("enter")
    try:
        yield "ok"
    finally:
        events.append("exit")


class Operation(App):
    session = dep(Session)

    @get("/stream")
    async def stream(
        self,
        request: Request,
        log: Annotated[list[str], Inject(transaction, scope="call")],
        reject: bool = False,
    ) -> Response:
        value = await request.enter(stamp(log))
        if reject:
            raise ValueError("rejected")

        async def stream() -> AsyncIterator[str]:
            log.append("first")
            yield value
            log.append("last")
            yield "!"

        return Response(stream())

    @error(ValueError)
    async def error_response(self, request: Request, exc: ValueError) -> Response:
        self.session.events.append("handled")
        await request.enter(stamp(self.session.events))
        return Response(str(exc), status=409)


async def test_transaction_exits_before_send_and_request_resources_outlive_the_stream() -> None:
    async with Operation() as app, _client(app) as client:
        assert (await client.get("/stream")).text == "ok!"
        assert app.session.events == [
            "open",
            "begin",
            "enter",
            "commit",
            "first",
            "last",
            "exit",
            "close",
        ]
        request = app.session.requests[0]
        with pytest.raises(LifecycleError, match="outside"):
            await request.enter(nullcontext())


async def test_rollback_sees_original_error_and_error_handler_can_acquire_a_new_resource() -> None:
    async with Operation() as app, _client(app) as client:
        response = await client.get("/stream?reject=true")
        assert (response.status_code, response.text) == (409, "rejected")
        assert app.session.events == [
            "open",
            "begin",
            "enter",
            "rollback",
            "exit",
            "ValueError",
            "close",
            "handled",
            "enter",
            "exit",
        ]


async def test_commit_failure_preempts_the_success_response() -> None:
    async with Operation() as app, _client(app) as client:
        response = await client.get("/stream?fail=true")
        assert (response.status_code, response.text) == (409, "no commit")
        assert "first" not in app.session.events
        assert "ValueError" in app.session.events


async def _never() -> MutableMapping[str, Any]:
    raise AssertionError("unexpected receive")


async def test_send_failure_never_attempts_a_second_response() -> None:
    scope = {"type": "http", "path": "/stream", "method": "GET", "query_string": b""}
    messages: list[str] = []

    async def send(message: MutableMapping[str, Any]) -> None:
        messages.append(message["type"])
        if len(messages) == 2:
            raise OSError("disconnect")

    async with Operation() as app:
        # ASGI send 的 OSError 会转换为 ClientDisconnect，回收后安静结束。
        await app(scope, _never, send)
        assert messages == ["http.response.start", "http.response.body"]
        assert app.session.events[-3:] == ["exit", "ClientDisconnect", "close"]


async def broken() -> AsyncIterator[str]:
    try:
        yield "ready"
    finally:
        raise RuntimeError("cleanup")


async def test_cancellation_cleans_up_both_scopes_and_preserves_the_reason() -> None:
    ready = asyncio.Event()

    class Wait(App):
        session = dep(Session)

        @get
        async def block(
            self,
            events: Annotated[list[str], Inject(transaction, scope="call")],
            resource: Annotated[str, Inject(broken)],
        ) -> None:
            ready.set()
            await asyncio.Event().wait()

    async with Wait() as app, _client(app) as client:
        task = asyncio.create_task(client.get("/"))
        await asyncio.wait_for(ready.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError) as caught:
            await task
        assert "cleanup" in caught.value.__notes__[0]
        assert app.session.events == ["open", "begin", "rollback", "CancelledError", "close"]


def transferred(socket: WebSocket) -> Awaitable[str]:
    return asyncio.sleep(0, result=socket.path)


async def subscription(
    socket: WebSocket,
    path: Annotated[str, Inject(transferred)],
) -> AsyncIterator[str]:
    socket.scope["events"].append("subscribed")
    try:
        yield path
    finally:
        socket.scope["events"].append("released")


async def test_socket_providers_are_shared_for_the_connection_and_released_on_disconnect() -> None:
    class Live(App):
        @websocket
        async def live(
            self,
            socket: WebSocket,
            a: Annotated[str, Inject(subscription)],
            b: Annotated[str, Inject(subscription)],
        ) -> None:
            assert a == b == "/"
            await socket.receive()

    events: list[str] = []
    incoming = iter([{"type": "websocket.connect"}, {"type": "websocket.disconnect"}])

    async def receive() -> dict[str, str]:
        return next(incoming)

    async def send(message: MutableMapping[str, Any]) -> None:
        events.append(message["type"])

    async with Live() as app:
        await app({"type": "websocket", "path": "/", "events": events}, receive, send)
    assert events == ["subscribed", "websocket.accept", "released"]


async def denied(log: Annotated[list[str], Inject(Session)]) -> str:
    raise HTTPError(403)


async def test_failed_provider_releases_its_own_dependencies() -> None:
    class Denied(App):
        session = dep(Session)

        @get
        async def forbidden(self, token: Annotated[str, Inject(denied)]) -> None:
            raise AssertionError("endpoint cannot run")

    async with Denied() as app, _client(app) as client:
        assert (await client.get("/")).status_code == 403
        assert app.session.events == ["open", "HTTPError", "close"]


def circular(value: Annotated[str, Inject(circular)]) -> str:
    return value


def no_args() -> None:
    pass


def invalid_lifetime(value: Annotated[None, Inject(no_args, scope="call")]) -> None:
    pass


@pytest.mark.parametrize(
    ("params", "message"),
    [
        ("a: Annotated[str, Inject(circular)]", "circular"),
        ("a: Annotated[str, Inject(Current)]", "declare dep"),
        ("a: Annotated[str, Inject(Prefix)]", "not callable"),
        ("a: Annotated[str, Inject(no_args), Inject(no_args)]", "one Inject"),
        ("a: Annotated[str, Inject(no_args)] = ''", "no default"),
        ("a: Annotated[str, Inject(invalid_lifetime)]", "cannot depend on a call"),
        (
            "a: Annotated[str, Inject(no_args)], b: Annotated[str, Inject(no_args, scope='call')]",
            "conflicting scopes",
        ),
    ],
)
async def test_bad_providers_fail_before_serving(params: str, message: str) -> None:
    namespace = globals().copy()
    exec(f"async def route(self, {params}) -> None: pass", namespace)
    app = type("Broken", (App,), {"route": get(namespace["route"]), "prefix": dep(Prefix)})
    with pytest.raises(DeclarationError, match=message):
        await app().init()


def test_invalid_markers_fail_immediately() -> None:
    with pytest.raises(DeclarationError, match="callable"):
        Inject(42)  # type: ignore[arg-type]
    with pytest.raises(DeclarationError, match="unknown scope"):
        Inject(no_args, scope="invalid")  # type: ignore[arg-type]


async def test_cancelling_a_sync_handler_keeps_its_borrowed_session_alive_until_it_returns() -> (
    None
):
    import threading

    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    class Worker(App):
        session = dep(Session)

        @get
        def blocking(self, events: Annotated[list[str], Inject(Session)]) -> None:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(timeout=3)
            events.append("worker finished")

    async with Worker() as app, _client(app) as client:
        task = asyncio.create_task(client.get("/"))
        await asyncio.wait_for(entered.wait(), 2)
        try:
            task.cancel()
            await asyncio.sleep(0)
            assert app.session.events == ["open"]
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert app.session.events == ["open", "worker finished", "CancelledError", "close"]


class Shared(Canary):
    def __init__(self) -> None:
        self.entries = 0

    async def __aenter__(self) -> Shared:
        self.entries += 1
        return await super().__aenter__()

    def __call__(self) -> Shared:
        return self


async def test_returning_a_unit_does_not_enter_its_application_lifetime_again() -> None:
    class Site(App):
        shared = dep(Shared)

        @get
        async def home(self, value: Annotated[Shared, Inject(Shared)]) -> int:
            assert self.shared is value
            return value.entries

    async with Site() as app, _client(app) as client:
        assert (await client.get("/")).json() == 0


class Handle:
    def __init__(self) -> None:
        self.events: list[str] = []

    def __enter__(self) -> Handle:
        self.events.append("enter")
        return self

    def __exit__(self, *args: object) -> None:
        self.events.append("exit")


class Handles(Canary):
    def __init__(self) -> None:
        self.shared = Handle()

    def __call__(self) -> Handle:
        return self.shared


async def acquire(ctx: Context) -> Handle:
    return await ctx.enter(Handle())


async def test_return_never_transfers_ownership_even_for_a_manager_returning_itself() -> None:
    acquired: list[Handle] = []

    class Site(App):
        handles = dep(Handles)

        @get
        async def home(
            self,
            shared: Annotated[Handle, Inject(Handles)],
            local: Annotated[Handle, Inject(acquire)],
        ) -> int:
            assert shared is self.handles.shared
            assert not shared.events
            assert local.events == ["enter"]
            acquired.append(local)
            return 1

    async with Site() as app, _client(app) as client:
        for _ in range(2):
            assert (await client.get("/")).json() == 1
        assert not app.handles.shared.events
        assert [handle.events for handle in acquired] == [["enter", "exit"]] * 2
