"""可观测性：管理端口、请求边界、指标基数、依赖图与失败后的快照。"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any

import httpx
import pytest

from canary_framework import Canary, Phase, dep, init, start, stop
from canary_framework.test import running
from canary_framework.web.asgi import Application
from canary_framework.web.asgi.app import App, Monitor, Request, RequestEvent, get, request_id
from canary_framework.web.asgi.server import Server

pytestmark = pytest.mark.integration

type Message = MutableMapping[str, Any]
type Receive = Callable[[], Awaitable[Message]]
type Send = Callable[[Message], Awaitable[None]]


async def send(_: Message) -> None:
    pass


async def disconnected() -> Message:
    return {"type": "http.disconnect"}


def client(app: Application) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local")


class Api(App):
    monitor = dep(Monitor)

    @init
    def instrument(self) -> None:
        self.app = self.monitor.wrap(self.app)

    @get("/items/{item}")
    async def lookup(self, item: int, request: Request) -> dict[str, object]:
        assert request.scope["canary.request_id"] == request_id()
        return {"value": item, "request_id": request_id()}


async def test_separate_admin_port_and_default_private_graph() -> None:
    class Public(Server):
        api = dep(Api)
        port = 0

    class Admin(Server):
        monitor = dep(Monitor)
        port = 0

        @init
        def expose(self) -> None:
            self.app = self.monitor.management()

    class Process(Canary):
        admin = dep(Admin)
        public = dep(Public)

    async with Process() as process:
        assert process.public.api.monitor is process.admin.monitor
        async with (
            httpx.AsyncClient(base_url=f"http://127.0.0.1:{process.public.port}") as public,
            httpx.AsyncClient(base_url=f"http://127.0.0.1:{process.admin.port}") as admin,
        ):
            assert (await public.get("/metrics")).status_code == 404
            response = await public.get(
                "/items/123?token=secret", headers={"X-Request-Id": "abc-123"}
            )
            assert response.json() == {"value": 123, "request_id": "abc-123"}
            assert response.headers.get_list("X-Request-ID") == ["abc-123"]
            assert (await admin.get("/management/units")).status_code == 404
            assert (await admin.get("/management/graph")).status_code == 404
            assert (await admin.get("/health/live")).json() == {"live": True}
            assert (await admin.get("/health/ready")).status_code == 200
            process.admin.monitor.set_ready(False)
            assert (await admin.get("/health/ready")).status_code == 503
            assert (await admin.head("/health/live")).status_code == 200
            assert (await admin.post("/health/live")).status_code == 405
            metrics = await admin.get("/metrics")
            assert metrics.headers["content-type"].startswith("text/plain")
            assert 'canary_requests_total{protocol="http",method="GET"' in metrics.text
            assert "secret" not in metrics.text and "abc-123" not in metrics.text
            assert "/items/123" not in metrics.text
    assert not await process.admin.monitor.ready()


async def test_readiness_failure_is_private_and_checks_are_bounded() -> None:
    async def fail() -> bool:
        raise RuntimeError("secret")

    async def wait() -> bool:
        await asyncio.Event().wait()
        return True

    monitor = Monitor()
    assert not await monitor.ready()
    async with monitor, client(monitor.management()) as http:
        monitor.add_check(lambda: True)
        assert await monitor.ready()
        monitor.add_check(fail)
        response = await http.get("/health/ready")
        assert response.status_code == 503
        assert response.json() == {"ready": False}
        monitor.check_timeout = 0.01
        monitor.add_check(wait)
        async with asyncio.timeout(1):
            assert not await monitor.ready()


async def test_draining_during_probe_and_fresh_graph() -> None:
    monitor = Monitor()
    called = asyncio.Event()
    finish = asyncio.Event()

    async def check() -> bool:
        called.set()
        await finish.wait()
        return True

    monitor.add_check(check)
    async with monitor:
        probe = asyncio.create_task(monitor.ready())
        await called.wait()
        monitor.set_ready(False)
        finish.set()
        assert not await probe
    assert not await monitor.ready()
    async with Monitor() as monitor:
        monitor.set_ready(False)
        assert not await monitor.ready()
        monitor.set_ready(True)
        assert await monitor.ready()


async def test_snapshot_exposes_only_declarations_and_phase_results() -> None:
    run = Phase("serve", after=start, leave=Phase("drain"))

    class Process(Canary, target=run):
        monitor = dep(Monitor)
        secret = "sensitive-value"

    async with Process() as process:
        monitor = process.monitor
        async with client(monitor.management(graph=True)) as http:
            graph = (await http.get("/management/graph")).json()
            assert graph == {
                "nodes": [
                    {"id": 0, "name": "Monitor", "dependencies": []},
                    {"id": 1, "name": "Process", "dependencies": [0]},
                ]
            }
            response = await http.get("/management/units")
            assert "sensitive-value" not in response.text
            units = response.json()["units"]
            assert units == monitor.snapshot()
            phase = units[1]["phases"]["serve"]
            assert phase["state"] == "entered" and phase["enter_result"] == "ok"
            assert phase["enter_seconds"] >= 0
            assert phase["leave_seconds"] is None
        await process.stop()
        phase = monitor.snapshot()[1]["phases"]["serve"]
        assert phase["state"] == "finished" and phase["leave_result"] == "ok"
        assert phase["leave_seconds"] >= 0
    assert monitor.snapshot()[0]["phases"]["start"]["state"] == "finished"


async def test_blocked_dependency_failure_rollback_and_fresh_graph() -> None:
    class Database(Canary):
        unavailable = True

        @start
        def connect(self) -> None:
            if self.unavailable:
                raise ValueError("secret dsn")

        @stop
        def disconnect(self) -> None:
            if self.unavailable:
                raise ValueError("secret cleanup")

    class Root(Canary):
        monitor = dep(Monitor)
        db = dep(Database)

    root = Root()
    await root.init()
    with pytest.raises(ValueError, match="secret dsn"):
        await root.start()
    snapshot = root.monitor.snapshot()
    assert "secret" not in repr(snapshot)
    phase = snapshot[1]["phases"]["start"]
    assert phase["state"] == "finished"
    assert phase["enter_result"] == phase["leave_result"] == "failed"
    assert phase["enter_seconds"] >= 0 and phase["leave_seconds"] >= 0
    blocked = snapshot[2]["phases"]["start"]
    assert blocked["enter_result"] == "blocked" and blocked["enter_seconds"] is None
    assert blocked["leave_result"] is None
    Database.unavailable = False
    async with Root() as root:
        phase = root.monitor.snapshot()[1]["phases"]["start"]
        assert phase["enter_result"] == "ok" and phase["leave_result"] is None


async def test_cancellation_during_a_stop_hook_is_visible_after_reset() -> None:
    stopping = asyncio.Event()

    class Process(Canary):
        monitor = dep(Monitor)

        @stop
        async def wait(self) -> None:
            stopping.set()
            await asyncio.Event().wait()

    root = Process()
    await root.init()
    await root.start()
    task = asyncio.create_task(root.stop())
    await stopping.wait()
    assert root.monitor.snapshot()[1]["phases"]["start"]["state"] == "leaving"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert root.monitor.snapshot()[1]["phases"]["start"]["leave_result"] == "cancelled"
    await root.stop()


async def test_concurrent_contexts_cancellation_and_stream_duration(
    caplog: pytest.LogCaptureFixture,
) -> None:
    access = "canary_framework.web.access"
    caplog.set_level("INFO", logger=access)
    monitor = Monitor()
    events: list[RequestEvent] = []
    monitor.observe(events.append)
    both = asyncio.Barrier(3)
    finish = asyncio.Event()

    async def stream(scope: Message, receive: Receive, write: Send) -> None:
        scope["canary.route"] = "/items/{item}"
        await write({"type": "http.response.start", "status": 200})
        await write({"type": "http.response.body", "more_body": True, "body": b"data"})
        await both.wait()
        await finish.wait()
        assert request_id() == scope["path"][1:]
        await write({"type": "http.response.body", "body": b""})

    app = monitor.wrap(stream)
    first, second = [
        asyncio.ensure_future(
            app(
                {
                    "type": "http",
                    "method": "GET",
                    "path": "/" + key,
                    "headers": [(b"x-request-id", key.encode())],
                },
                disconnected,
                send,
            )
        )
        for key in ("first", "second")
    ]
    await both.wait()
    assert request_id() is None
    assert not events
    assert not any(r.name == access for r in caplog.records)
    assert 'canary_requests_in_flight{protocol="http"} 2' in monitor.metrics()
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    finish.set()
    await second
    assert [(e.request_id, e.outcome) for e in events] == [("first", "cancelled"), ("second", "ok")]
    assert all(e.duration_seconds > 0 and e.route == "/items/{item}" for e in events)
    assert [
        (vars(r)["request_id"], vars(r)["outcome"]) for r in caplog.records if r.name == access
    ] == [("first", "cancelled"), ("second", "ok")]
    assert 'canary_requests_in_flight{protocol="http"} 0' in monitor.metrics()


async def test_bounded_labels_and_rejected_untrusted_ids() -> None:
    monitor = Monitor()
    monitor.max_series = 1
    events: list[RequestEvent] = []
    monitor.observe(events.append)

    async def endpoint(scope: Message, receive: Receive, write: Send) -> None:
        scope["canary.route"] = scope["template"]
        await write(
            {"type": "http.response.start", "status": 200, "headers": [(b"x-request-id", b"stale")]}
        )
        await write({"type": "http.response.body", "body": b""})

    emitted: list[Message] = []

    async def capture(message: Message) -> None:
        emitted.append(message)

    for template in ('/first"\n', "/second", "/third", '/first"\n'):
        await monitor.wrap(endpoint)(
            {
                "type": "http",
                "method": "CUSTOM-METHOD",
                "template": template,
                "headers": [(b"X-Request-Id", b"bad\n")],
            },
            disconnected,
            capture,
        )
    assert len({e.request_id for e in events}) == 4
    assert emitted[0]["headers"] == [(b"x-request-id", events[0].request_id.encode())]
    assert len(events[0].request_id) == 32
    metrics = monitor.metrics()
    assert r'route="/first\"\n"' in metrics
    assert "<overflow>" in metrics and "/second" not in metrics and "/third" not in metrics
    assert "CUSTOM-METHOD" not in metrics
    assert metrics.count("canary_requests_total{") == 2
    assert metrics.count("canary_request_duration_seconds_count{") == 2
    assert metrics.count("canary_request_duration_seconds_sum{") == 2
    assert 'outcome="overflow"} 2' in metrics


async def test_failures_observers_and_transport_errors(caplog: pytest.LogCaptureFixture) -> None:
    monitor = Monitor()
    events: list[RequestEvent] = []

    def broken_listener(event: RequestEvent) -> None:
        raise ValueError("observer")

    monitor.observe(broken_listener)
    monitor.observe(events.append)

    async def failing(scope: Message, receive: Receive, write: Send) -> None:
        raise ValueError("application")

    async def partial(scope: Message, receive: Receive, write: Send) -> None:
        await write({"type": "http.response.start", "status": 500})
        await write({"type": "http.response.body", "body": b"error"})

    async def disconnect(scope: Message, receive: Receive, write: Send) -> None:
        await receive()

    async def broken_send(message: Message) -> None:
        raise BrokenPipeError

    scope = {"type": "http", "method": "GET"}
    with pytest.raises(ValueError, match="application"):
        await monitor.wrap(failing)(scope, disconnected, send)
    assert request_id() is None
    await monitor.wrap(partial)(scope, disconnected, send)
    await monitor.wrap(disconnect)(scope, disconnected, send)
    with pytest.raises(BrokenPipeError):
        await monitor.wrap(partial)(scope, disconnected, broken_send)
    assert [e.outcome for e in events] == ["error", "error", "disconnected", "disconnected"]
    assert "observer" in caplog.text
    assert 'canary_request_errors_total{protocol="http"} 2' in monitor.metrics()


async def test_websocket_handshake_and_close_codes() -> None:
    monitor = Monitor()
    events: list[RequestEvent] = []
    monitor.observe(events.append)
    messages: list[Message] = []

    async def capture(message: Message) -> None:
        messages.append(message)

    async def connect(scope: Message, receive: Receive, write: Send) -> None:
        await write({"type": "websocket.accept"})
        if "code" in scope:
            await write({"type": "websocket.close", "code": scope["code"]})
        else:
            await receive()

    async def left() -> Message:
        return {"type": "websocket.disconnect", "code": 1001}

    scope = {"type": "websocket", "path": "/chat"}
    await monitor.wrap(connect)({**scope, "code": 1011}, left, capture)
    assert messages[0] == {"type": "websocket.accept"}
    await monitor.wrap(connect)({**scope, "asgi": {"spec_version": "2.3"}}, left, capture)
    assert messages[2]["headers"] == [(b"x-request-id", events[1].request_id.encode())]
    await monitor.wrap(monitor.management())(scope, left, capture)
    assert [(e.status, e.close_code, e.outcome) for e in events] == [
        (101, 1011, "error"),
        (101, 1001, "disconnected"),
        (403, 1008, "rejected"),
    ]
    assert 'canary_request_errors_total{protocol="websocket"} 1' in monitor.metrics()
    assert all(e.route == "<unmatched>" for e in events)


async def test_lifespan_is_forwarded_without_recording() -> None:
    monitor = Monitor()
    events: list[RequestEvent] = []
    monitor.observe(events.append)
    sequence = iter(["lifespan.startup", "lifespan.shutdown"])
    seen: list[str] = []

    async def read() -> Message:
        return {"type": next(sequence)}

    async def capture(message: Message) -> None:
        seen.append(message["type"])

    await monitor.wrap(monitor.management())({"type": "lifespan"}, read, capture)
    assert seen == ["lifespan.startup.complete", "lifespan.shutdown.complete"]
    assert not events


async def test_probe_holds_siblings_until_actual_completion() -> None:
    events: list[str] = []
    entered, release = asyncio.Event(), asyncio.Event()

    class Store(Canary):
        async def ping(self) -> bool:
            entered.set()
            await release.wait()
            events.append("ping")
            return True

        @stop
        def close(self) -> None:
            events.append("store")

    class Host(Canary):
        monitor = dep(Monitor)
        store = dep(Store)

        @stop
        def close(self) -> None:
            events.append("host")

    async with asyncio.timeout(2), Host() as host:
        host.monitor.add_check(host.store.ping)
        probe = asyncio.create_task(host.monitor.ready())
        await entered.wait()
        stopping = asyncio.create_task(host.stop())
        await asyncio.sleep(0)
        assert not await host.monitor.ready()
        assert not events
        release.set()
        assert not await probe
        await stopping
    assert events == ["ping", "host", "store"]


async def test_timed_out_thread_keeps_borrow_until_it_really_returns() -> None:
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()
    events: list[str] = []

    class Host(Canary):
        monitor = dep(Monitor)

        def ping(self) -> bool:
            loop.call_soon_threadsafe(entered.set)
            release.wait(3)
            events.append("ping")
            return True

        @stop
        def close(self) -> None:
            events.append("close")

    async with asyncio.timeout(2), Host() as host:
        host.monitor.check_timeout = 0.05
        host.monitor.add_check(host.ping)
        probe = asyncio.create_task(host.monitor.ready())
        try:
            await entered.wait()
            assert not await probe
            assert not await host.monitor.ready()
            stopping = asyncio.create_task(host.stop())
            await asyncio.sleep(0)
            assert not stopping.done() and not events
        finally:
            release.set()
        await stopping
    assert events == ["ping", "close"]


async def test_passive_snapshot_does_not_make_a_monitor_a_root() -> None:
    class Host(Canary):
        monitor = dep(Monitor)

    monitor = Monitor()
    assert monitor.snapshot() == []
    async with running(Host, {Monitor: monitor}) as service:
        assert service.monitor is monitor
