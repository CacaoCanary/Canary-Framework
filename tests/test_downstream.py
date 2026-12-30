"""入站执行、出站 HTTP 客户端和另一个服务间的生命周期与传播。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from canary_framework import Context, Key, dep, entry_of, init, stop
from canary_framework.cloud.client import Client
from canary_framework.web import BUDGET_HEADER, request_id
from canary_framework.web.asgi.app import App, Monitor, Request, Response, get
from canary_framework.web.asgi.server import Server

pytestmark = pytest.mark.functional


class Measured(App):
    monitor = dep(Monitor)

    @init
    def instrument(self) -> None:
        self.app = self.monitor.wrap(self.app)


async def test_two_services_forward_only_the_requested_metadata_over_tcp() -> None:
    secret = Key[str]()

    class Users(Measured):
        accept_budget = True
        budget = 60.0

        @get("/me")
        async def info(self, ctx: Context, request: Request) -> dict[str, Any]:
            return {
                "id": request_id(),
                "budget": ctx.remaining(),
                "header": request.headers[BUDGET_HEADER],
                "secret": ctx.get(secret),
                "auth": request.headers.get("authorization"),
                "cookie": request.headers.get("cookie"),
            }

    class Listener(Server, access_log=False):
        port = 0
        users = dep(Users)

    class UsersClient(Client):
        forward_request_id = True
        forward_budget = True

        @init
        def configure(self) -> None:
            self.base_url = f"http://127.0.0.1:{server.port}"

    class Gateway(Measured):
        users = dep(UsersClient)
        budget = 30.0

        @get("/")
        async def relay(self, ctx: Context) -> Response:
            ctx.bind(secret, "local")
            async with ctx.child(budget=10):
                response = await self.users.http.get("/me")
            assert Context.current() is ctx
            return Response.json(response.json())

    async with (
        asyncio.timeout(10),
        Listener() as server,
        Gateway() as gateway,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=gateway), base_url="http://test"
        ) as http,
    ):

        async def run(i: int) -> None:
            headers = {
                "x-request-id": f"id-{i}",
                "cookie": "user=alice",
                "authorization": "secret",
                BUDGET_HEADER: "0",
            }
            result = await http.get("/", headers=headers)
            assert result.status_code == 200
            body = result.json()
            assert body["id"] == result.headers["x-request-id"] == f"id-{i}"
            assert 0 < body["budget"] <= int(body["header"]) / 1000 <= 10
            assert body["secret"] is body["auth"] is body["cookie"] is None

        await asyncio.gather(*(run(i) for i in range(10)))
        assert request_id() is None
        pool = gateway.users.http
    assert pool.is_closed


@pytest.mark.parametrize(
    ("incoming", "ceiling"),
    [
        ([], 30),
        (["0"], 0),
        (["60000"], 30),
        (["10000"], 10),
        (["1", "2"], 30),
        (["-1"], 30),
        (["0.5"], 30),
        (["0" * 1000], 30),
    ],
)
async def test_incoming_budget_can_only_reduce_the_local_limit(
    incoming: list[str], ceiling: int
) -> None:
    class Api(App):
        budget = 30.0
        accept_budget = True

        @get("/")
        async def remaining(self, ctx: Context) -> float | None:
            return ctx.remaining()

    async with (
        Api() as app,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http,
    ):
        response = await http.get("/", headers=[(BUDGET_HEADER, v) for v in incoming])
        assert ceiling - 1 < response.json() <= ceiling


@pytest.mark.parametrize("outcome", ["complete", "disconnect", "cancel", "head"])
async def test_relay_closes_upstream_before_pool_on_every_exit(outcome: str) -> None:
    opened, finish, disconnect = asyncio.Event(), asyncio.Event(), asyncio.Event()
    log: list[str] = []

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            log.append("read")
            yield b"start"
            opened.set()
            await finish.wait()
            yield b"end"

        async def aclose(self) -> None:
            assert not pool.is_closed
            log.append("closed")

    class Files(Client):
        def build(self) -> httpx.AsyncClient:
            async def respond(request: httpx.Request) -> httpx.Response:
                return httpx.Response(200, stream=Body())

            return httpx.AsyncClient(
                base_url="https://files.test", transport=httpx.MockTransport(respond)
            )

    class Gateway(App):
        files = dep(Files)

        @get("/")
        async def download(self, request: Request, ctx: Context) -> Response:
            response = await request.enter(self.files.http.stream("GET", "/"))
            assert ctx is Context.current()
            return Response(response.aiter_bytes())

    async def receive() -> dict[str, Any]:
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message: Any) -> None:
        if data := message.get("body"):
            log.append(data.decode())

    async with asyncio.timeout(3), Gateway() as app:
        pool = app.files.http
        scope = {"type": "http", "method": "HEAD" if outcome == "head" else "GET", "path": "/"}
        if outcome == "head":
            await app(scope, receive, send)
            assert log == ["closed"]
        else:
            serving = asyncio.create_task(app(scope, receive, send))
            await opened.wait()
            stopping = asyncio.create_task(app.stop())
            await asyncio.sleep(0)
            assert not stopping.done() and not pool.is_closed
            if outcome == "cancel":
                serving.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await serving
            else:
                if outcome == "disconnect":
                    disconnect.set()
                else:
                    finish.set()
                await serving
            await stopping
            chunks = ["start", "end"] if outcome == "complete" else ["start"]
            assert log == ["read", *chunks, "closed"]
    assert pool.is_closed


async def test_shutdown_keeps_the_client_until_the_inflight_request_and_listener_finish() -> None:
    """真实监听器停机，仍在等待下游的请求应保有预算、标识与连接池。"""
    received, release, stopping = asyncio.Event(), asyncio.Event(), asyncio.Event()
    order: list[str] = []

    async def peer(request: httpx.Request) -> httpx.Response:
        received.set()
        await release.wait()
        assert request.headers["x-request-id"] == "in-flight"
        assert 0 < int(request.headers[BUDGET_HEADER]) <= 5_000
        assert not pool.is_closed
        return httpx.Response(200, text="ok")

    class Downstream(Client):
        forward_budget = True
        forward_request_id = True

        def build(self) -> httpx.AsyncClient:
            return httpx.AsyncClient(
                base_url="https://orders.test", transport=httpx.MockTransport(peer)
            )

        @stop
        def check_order(self) -> None:
            assert listener.done() and pool.is_closed
            order.append("pool closed")

    class Gateway(Measured):
        orders = dep(Downstream)
        budget = 10.0

        @get("/")
        async def relay(self, ctx: Context) -> Response:
            async with ctx.child(budget=5):
                response = await self.orders.http.get("/")
            assert Context.current() is ctx and request_id() == "in-flight"
            order.append("response")
            return Response(response.content)

    class Listener(Server, access_log=False):
        port = 0
        gateway = dep(Gateway)

    async def shutdown() -> None:
        stopping.set()
        await server.stop()

    async with (
        asyncio.timeout(10),
        Listener() as server,
        httpx.AsyncClient(trust_env=False) as caller,
        asyncio.TaskGroup() as tasks,
    ):
        pool = server.gateway.orders.http
        listener = entry_of(server)
        response = tasks.create_task(
            caller.get(f"http://127.0.0.1:{server.port}/", headers={"x-request-id": "in-flight"})
        )
        try:
            await received.wait()
            shutdown_task = tasks.create_task(shutdown())
            await stopping.wait()
            assert not listener.done() and not pool.is_closed
        finally:
            release.set()
        assert (await response).text == "ok"
        await listener.wait()
        await shutdown_task
    assert order == ["response", "pool closed"]


async def test_cloud_budget_encoding_fits_the_web_decoder_at_the_wire_limit() -> None:
    class Receiver(App):
        accept_budget = True

        @get
        async def read(self, request: Request, ctx: Context) -> dict[str, Any]:
            return {"wire": request.headers[BUDGET_HEADER], "remaining": ctx.remaining()}

    class Sender(Client):
        forward_budget = True

        def build(self) -> httpx.AsyncClient:
            return httpx.AsyncClient(
                base_url="https://peer.test", transport=httpx.ASGITransport(app=receiver)
            )

    async with Receiver() as receiver, Sender() as sender, Context(sender, budget=10**14):
        body = (await sender.http.get("/")).json()
        assert body["wire"] == "999999999999999"
        assert 0 < body["remaining"] <= int(body["wire"]) / 1000
