"""出站调用的连接池、生命期、预算和请求隔离。全部使用内存传输。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Self

import httpx
import pytest

from canary_framework import (
    REQUEST_ID,
    Canary,
    Context,
    DeclarationError,
    Key,
    LifecycleError,
    dep,
    init,
    start,
)
from canary_framework.cloud.client import Client
from canary_framework.test import running

pytestmark = pytest.mark.integration


class Upstream(Client):
    base_url = "https://api.test"

    def build(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.base_url, transport=httpx.MockTransport(self.answer), timeout=self.timeout
        )

    async def answer(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"path": request.url.path})


async def test_native_defaults_lifecycle_and_fresh_pool() -> None:
    class Api(Client):
        timeout = httpx.Timeout(8, connect=1)
        limits = httpx.Limits(max_connections=3)

        @init
        def configure(self) -> None:
            self.base_url = "https://api.test/v1"

    api = Api()
    await api.init()
    with pytest.raises(LifecycleError):
        _ = api.http
    async with api:
        old = api.http
        assert type(old) is httpx.AsyncClient
        assert old.build_request("GET", "/users").url == "https://api.test/v1/users"
        assert old.timeout.connect == 1 and old.timeout.read == 8
        with pytest.raises(AttributeError):
            setattr(api, "http", old)  # noqa: B010
    assert old.is_closed
    with pytest.raises(LifecycleError):
        _ = api.http
    with pytest.raises(LifecycleError):
        await api.start()
    async with Api() as fresh:
        assert fresh.http is not old and not fresh.http.is_closed
    async with Client() as generic:
        assert isinstance(generic.http, httpx.AsyncClient)


async def test_one_client_per_graph_doubles_and_rollback() -> None:
    class Service(Canary):
        api = dep(Upstream)

    class App(Canary):
        service = dep(Service)
        api = dep(Upstream)

        @start
        async def probe(self) -> None:
            assert self.api is self.service.api
            await self.api.http.get("/ready")

    class Down(Upstream):
        async def answer(self, request: httpx.Request) -> httpx.Response:
            self.pool = self.http
            raise httpx.ConnectError("offline", request=request)

    down = Down()
    with pytest.raises(httpx.ConnectError, match="offline"):
        async with running(App, {Upstream: down}):
            pytest.fail("probe failed")
    assert down.pool.is_closed
    async with running(App) as app:
        assert (await app.api.http.get("/ready")).json() == {"path": "/ready"}


async def test_transport_start_failure_releases_partial_client_and_preserves_failure() -> None:
    class Broken(httpx.AsyncBaseTransport):
        async def __aenter__(self) -> Self:
            raise ValueError("open")

        async def aclose(self) -> None:
            raise RuntimeError("close")

    class Api(Client):
        def build(self) -> httpx.AsyncClient:
            self.pool = httpx.AsyncClient(transport=Broken())
            return self.pool

    api = Api()
    with pytest.raises(ValueError, match="open") as caught:
        async with api:
            pytest.fail("failed to start")
    assert api.pool.is_closed
    assert "close" in caught.value.__notes__[0]
    with pytest.raises(LifecycleError):
        _ = api.http


async def test_context_headers_are_per_request_cookies_do_not_cross_calls() -> None:
    tenant = Key[str]()

    class Api(Upstream):
        forward_request_id = True

        async def prepare(self, request: httpx.Request, ctx: Context | None) -> None:
            assert ctx is Context.current()
            if ctx is not None:
                request.headers["x-tenant"] = str(ctx.get(tenant))
            await asyncio.sleep(0)

        async def answer(self, request: httpx.Request) -> httpx.Response:
            assert "cookie" not in request.headers
            assert "authorization" not in request.headers
            return httpx.Response(200, headers={"set-cookie": "user=alice; Path=/"})

    async def lookup(index: int) -> None:
        async with Context(api) as ctx:
            ctx.bind(REQUEST_ID, f"id-{index}")
            ctx.bind(tenant, f"tenant-{index}")
            result = await api.http.get("/")
            assert ctx.get(REQUEST_ID) == result.request.headers["x-request-id"] == f"id-{index}"
            assert result.request.headers["x-tenant"] == f"tenant-{index}"
            assert result.cookies["user"] == "alice"

    async with Api() as api:
        await asyncio.gather(*(lookup(i) for i in range(24)))
        assert not api.http.cookies
        assert "x-tenant" not in api.http.headers
        fresh = await api.http.get("/")
        assert "x-request-id" not in fresh.request.headers
        assert "x-tenant" not in fresh.request.headers
        async with Context(api) as ctx:
            ctx.bind(REQUEST_ID, "inherited")
            explicit = await api.http.get("/", headers={"x-request-id": "provided"})
            assert explicit.request.headers.get_list("x-request-id") == ["provided"]


async def test_forwarding_is_opt_in_and_never_sends_to_another_origin() -> None:
    class Service(Upstream):
        forward_budget = True
        forward_request_id = True

        async def answer(self, request: httpx.Request) -> httpx.Response:
            assert request.url.host == "api.test"
            return httpx.Response(302, headers={"location": "https://elsewhere.test/"})

    async with Upstream() as plain, Service() as api, Context(api, budget=60) as ctx:
        ctx.bind(REQUEST_ID, "internal")
        result = await plain.http.get("/")
        assert "x-request-id" not in result.request.headers
        assert "X-Canary-Budget-Ms" not in result.request.headers
        with pytest.raises(httpx.RequestError, match="across origins"):
            await api.http.get("/", follow_redirects=True)
        for url in ("https://elsewhere.test", "http://api.test", "https://api.test:8443"):
            with pytest.raises(httpx.RequestError, match="across origins"):
                await api.http.get(url)

    class NoTarget(Client):
        forward_request_id = True

    with pytest.raises(DeclarationError, match="base_url"):
        async with NoTarget():
            pytest.fail("a propagation target is required")


async def test_only_network_timeouts_are_shortened_and_not_shared() -> None:
    class Api(Upstream):
        timeout = httpx.Timeout(None, read=0.5, connect=90)
        forward_budget = True

    async with Api() as api:
        async with Context(api, budget=30) as ctx:
            response = await api.http.get("/")
            limits = response.request.extensions["timeout"]
            assert 0 < limits["connect"] == limits["write"] == limits["pool"] <= 30
            assert limits["read"] == 0.5
            assert int(response.request.headers["X-Canary-Budget-Ms"]) == int(limits["pool"] * 1000)
            assert Context.current() is ctx
            custom = await api.http.get("/", timeout=0.1)
            assert set(custom.request.extensions["timeout"].values()) == {0.1}
            unbounded = await api.http.get("/", timeout=None)
            assert 0 < unbounded.request.extensions["timeout"]["read"] <= 30
        assert api.http.timeout == Api.timeout
        async with Context(api):
            fresh = await api.http.get("/")
            assert fresh.request.extensions["timeout"] == Api.timeout.as_dict()
            assert "X-Canary-Budget-Ms" not in fresh.request.headers


async def test_expired_budget_refuses_dispatch_without_cancelling_the_caller() -> None:
    async with Upstream() as api, Context(api, budget=0):
        with pytest.raises(httpx.TimeoutException, match="budget") as error:
            await api.http.get("/late")
        assert error.value.request.url.path == "/late"
        await asyncio.sleep(0)


async def test_client_drains_an_explicit_execution_including_stream_cleanup() -> None:
    events: list[str] = []

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"data"

        async def aclose(self) -> None:
            assert not pool.is_closed
            events.append("closed")

    class Api(Upstream):
        async def answer(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=Body())

    async with asyncio.timeout(3), Api() as api:
        pool = api.http
        async with Context(api) as ctx:
            response = await ctx.enter(api.http.stream("GET", "/stream"))
            assert Context.current() is ctx
            stopping = asyncio.create_task(api.stop())
            await asyncio.sleep(0)
            assert not stopping.done() and not response.is_closed
            assert api.http is pool
        await stopping
        assert pool.is_closed and events == ["closed"]


async def test_preparation_consumes_budget_and_preserves_native_hooks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 500.0
    hooks: list[str] = []

    async def native_hook(request: httpx.Request) -> None:
        hooks.append("native")

    class Api(Upstream):
        forward_budget = True

        def build(self) -> httpx.AsyncClient:
            pool = super().build()
            pool.event_hooks["request"].append(native_hook)
            return pool

        async def prepare(self, request: httpx.Request, ctx: Context | None) -> None:
            nonlocal now
            now += 0.125
            hooks.append("prepare")

    async with Api() as api:
        with monkeypatch.context() as patch:
            patch.setattr(asyncio.get_running_loop(), "time", lambda: now)
            async with Context(api, budget=0.25):
                first = await api.http.get("/")
                assert first.request.headers["X-Canary-Budget-Ms"] == "125"
                with pytest.raises(httpx.TimeoutException):
                    await api.http.get("/")
            assert hooks == ["native", "prepare"] * 2


async def test_wrong_origin_cannot_be_enabled_by_mutating_the_pool() -> None:
    class Api(Upstream):
        forward_request_id = True

    async with Api() as api, Context(api) as ctx:
        ctx.bind(REQUEST_ID, "id")
        api.http.base_url = "https://elsewhere.test"
        with pytest.raises(httpx.RequestError, match="across origins"):
            await api.http.get("/")


async def test_log_identifies_upstream_without_url_or_headers(
    caplog: pytest.LogCaptureFixture,
) -> None:
    name = "canary_framework.cloud.client"
    with caplog.at_level("DEBUG", name):
        async with Upstream() as api, Context(api) as ctx:
            ctx.bind(REQUEST_ID, "order-42")
            await api.http.get("/private?token=secret", headers={"Authorization": "secret"})
    (record,) = [r for r in caplog.records if r.name == name]
    assert vars(record)["request_id"] == "order-42"
    assert record.getMessage() == "Upstream sending GET"
