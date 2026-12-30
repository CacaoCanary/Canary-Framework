"""同一条连接上的各层执行共享标识，资源按各自边界归还。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

import httpx
import pytest

from canary_framework import Context, Key, LifecycleError, dep, init
from canary_framework.web.asgi.app import (
    App,
    Inject,
    Monitor,
    OpenAPI,
    Request,
    Response,
    error,
    get,
    request_id,
)

pytestmark = pytest.mark.integration
number = Key[int]()
activity = Key[str]()


@asynccontextmanager
async def _record(events: list[str], name: str) -> AsyncIterator[None]:
    try:
        yield
    finally:
        events.append(name)


async def identify(ctx: Context, item: int) -> int:
    ctx.bind(number, item)
    await asyncio.sleep(0)
    return item


async def transaction(ctx: Context, value: Annotated[int, Inject(identify)]) -> int:
    assert ctx is Context.current()
    assert ctx.get(number) == value
    ctx.bind(activity, "call")
    return value


class Items(OpenAPI):
    monitor = dep(Monitor)

    @init
    def setup(self) -> None:
        self.events: list[str] = []
        self.app = self.monitor.wrap(self.app)

    @get("/items/{item}")
    async def item(
        self,
        ctx: Context,
        value: Annotated[int, Inject(transaction, scope="call")],
        again: Annotated[int, Inject(identify)],
    ) -> Response:
        assert ctx is Context.current()
        assert ctx.get(number) == value == again
        assert ctx.get(activity) == "call"
        await ctx.enter(_record(self.events, f"commit {value}"))

        async def stream() -> AsyncIterator[str]:
            current = Context.current()
            assert current is not None and current is not ctx
            assert current.get(number) == value
            assert current.get(activity) is None
            assert f"commit {value}" in self.events
            yield f"{request_id()}/{value}"

        return Response(stream())

    @get("/bad")
    async def bad(self, request: Request, ctx: Context) -> None:
        await request.enter(_record(self.events, "close"))
        await ctx.enter(_record(self.events, "rollback"))
        ctx.bind(activity, "failed")
        raise ValueError("failed")

    @error(ValueError)
    async def recover(self, request: Request, exc: ValueError) -> Response:
        ctx = Context.current()
        assert ctx is not None and ctx.get(activity) is None
        assert self.events == ["rollback", "close"]
        await ctx.enter(_record(self.events, "handler"))
        return Response(str(request_id()), status=409)


async def test_bindings_survive_streaming_but_never_cross_requests_or_enter_openapi() -> None:
    async with (
        Items() as app,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http,
    ):
        replies = await asyncio.gather(
            *(http.get(f"/items/{i}", headers={"x-request-id": f"id{i}"}) for i in range(24))
        )
        assert [r.text for r in replies] == [f"id{i}/{i}" for i in range(24)]
        spec = (await http.get("/openapi.json")).json()
        params = spec["paths"]["/items/{item}"]["get"]["parameters"]
        assert [(p["name"], p["in"]) for p in params] == [("item", "path")]
        assert Context.current() is None


async def test_failure_drops_bindings_but_retains_connection_identity() -> None:
    async with (
        Items() as app,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http,
    ):
        reply = await http.get("/bad", headers={"x-request-id": "order-9"})
        assert (reply.status_code, reply.text) == (409, "order-9")
        assert app.events == ["rollback", "close", "handler"]


async def test_external_monitor_and_detached_task_cannot_leak_request_ids() -> None:
    released = asyncio.Event()
    children: list[asyncio.Task[str | None]] = []

    async def later() -> str | None:
        await released.wait()
        return request_id()

    class Service(App):
        @get("/")
        async def show(self, ctx: Context) -> str:
            assert ctx is Context.current()
            children.append(asyncio.create_task(later()))
            return str(request_id())

    async with (
        Service() as service,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=Monitor().wrap(service)), base_url="http://test"
        ) as http,
    ):
        reply = await http.get("/", headers={"x-request-id": "outside"})
        assert reply.json() == "outside"
        released.set()
        assert await children[0] is None


async def test_app_stop_drains_the_entire_http_response_and_then_rejects_work() -> None:
    opened, release = asyncio.Event(), asyncio.Event()

    class Blocking(App):
        monitor = dep(Monitor)

        @get("/")
        async def slow(self) -> Response:
            async def stream() -> AsyncIterator[str]:
                opened.set()
                await asyncio.wait_for(release.wait(), 2)
                yield "done"

            return Response(stream())

    async with (
        asyncio.timeout(3),
        Blocking() as service,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=service), base_url="http://test"
        ) as http,
    ):
        request = asyncio.create_task(http.get("/"))
        await opened.wait()
        stopping = asyncio.create_task(service.stop())
        await asyncio.sleep(0)
        phase = service.monitor.snapshot()[-1]["phases"]["start"]
        assert phase["active_contexts"] == 1 and phase["draining"]
        with pytest.raises(LifecycleError, match="stopping"):
            await http.get("/")
        assert not stopping.done()
        release.set()
        assert (await request).text == "done"
        await stopping
        assert service.monitor.snapshot()[-1]["phases"]["start"]["active_contexts"] == 0


async def test_asgi_layers_share_only_the_same_connection() -> None:
    from canary_framework.web.asgi import connection_context

    class Service(App):
        @get("/")
        async def show(self, ctx: Context) -> str | None:
            return ctx.get(activity)

    async with Service() as app, Context() as caller:
        caller.bind(activity, "different connection")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as http:
            assert (await http.get("/")).status_code == 204

        scope = {"type": "http", "method": "GET", "path": "/"}
        body = bytearray()

        async def receive() -> dict[str, object]:
            return {"type": "http.disconnect"}

        async def send(message: object) -> None:
            if isinstance(message, dict):
                body.extend(message.get("body", b""))

        async with connection_context(scope) as connection:
            connection.bind(activity, "outer")
            await Monitor().wrap(app)(scope, receive, send)
            assert body == b'"outer"'
            assert Context.current() is connection


async def test_managed_monitor_stays_closed_until_restart() -> None:
    async with (
        asyncio.timeout(3),
        Monitor() as monitor,
        App() as app,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=monitor.wrap(app)), base_url="http://test"
        ) as http,
    ):
        async with Context(monitor):
            stopping = asyncio.create_task(monitor.stop())
            await asyncio.sleep(0)
            assert not await monitor.ready()
            with pytest.raises(LifecycleError):
                await http.get("/")
        await stopping
        with pytest.raises(LifecycleError):
            await http.get("/")
        await monitor.start()
        assert await monitor.ready()
        assert (await http.get("/")).status_code == 404


async def test_argumentless_route_releases_call_before_send_and_rolls_back_before_recovery() -> (
    None
):
    events: list[str] = []

    class Service(App):
        budget = 30

        @get("/")
        async def plain(self) -> Response:
            ctx = Context.current()
            assert ctx is not None and ctx.deadline is not None
            ctx.bind(activity, "inside")
            await ctx.enter(_record(events, "return"))
            return Response("ok")

        @get("/fail")
        async def fail(self) -> None:
            ctx = Context.current()
            assert ctx is not None
            ctx.bind(activity, "failed")
            await ctx.enter(_record(events, "rollback"))
            raise ValueError

        @error(ValueError)
        async def recover(self, request: Request, exc: ValueError) -> Response:
            ctx = Context.current()
            assert ctx is not None and ctx.get(activity) is None
            assert events[-1] == "rollback"
            await request.enter(_record(events, "release"))
            return Response("recovered")

    async def receive() -> dict[str, object]:
        return {"type": "http.disconnect"}

    async def send(message: object) -> None:
        ctx = Context.current()
        assert ctx is not None and ctx.get(activity) is None and ctx.deadline is not None
        if isinstance(message, dict) and message["type"] == "http.response.body":
            events.append(message["body"].decode())

    async with Service() as service:
        for path in ("/", "/fail"):
            await service({"type": "http", "path": path, "method": "GET"}, receive, send)
            assert Context.current() is None
    assert events == ["return", "ok", "rollback", "recovered", "release"]
