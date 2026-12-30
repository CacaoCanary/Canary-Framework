"""Access logs share the ASGI completion boundary with Monitor."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import MutableMapping
from typing import Any

import httpx
import pytest

from canary_framework import dep, init
from canary_framework.web.asgi.app import App, Monitor, RequestEvent, WebSocket, get, websocket

pytestmark = pytest.mark.integration

_ACCESS = "canary_framework.web.access"


class Store(App):
    @get("/orders/{order}")
    async def read(self, order: str) -> str:
        await asyncio.sleep(0)
        return order

    @websocket("/chat/{room}")
    async def chat(self, socket: WebSocket, room: str) -> None:
        await socket.accept()
        await socket.close(1000)


async def test_logging_alone_does_not_modify_the_protocol(caplog: pytest.LogCaptureFixture) -> None:
    async with (
        Store() as app,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local"
        ) as client,
    ):
        with caplog.at_level(logging.INFO, _ACCESS):
            response = await client.get(
                "/orders/private?token=secret",
                headers={"Authorization": "secret", "X-Request-ID": "untrusted"},
            )
            assert "X-Request-ID" not in response.headers
            assert (await client.get("/private")).status_code == 404
        with caplog.at_level(logging.WARNING, _ACCESS):
            assert (await client.get("/orders/another")).status_code == 200

    found, missing = [r for r in caplog.records if r.name == _ACCESS]
    assert (vars(found)["route"], vars(found)["status"], vars(found)["outcome"]) == (
        "/orders/{order}",
        200,
        "ok",
    )
    assert vars(found)["request_id"] is None and vars(found)["duration_seconds"] >= 0
    assert (vars(missing)["route"], vars(missing)["outcome"]) == ("<unmatched>", "rejected")
    for key in ("private", "secret", "untrusted"):
        assert key not in found.getMessage() + missing.getMessage()


async def test_one_access_log_per_monitored_request(caplog: pytest.LogCaptureFixture) -> None:
    events: list[RequestEvent] = []

    class Observed(Store):
        monitor = dep(Monitor)

        @init
        def instrument(self) -> None:
            self.monitor.observe(events.append)
            self.app = self.monitor.wrap(self.app)

    async with (
        Observed() as app,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local"
        ) as client,
    ):
        with caplog.at_level(logging.INFO, _ACCESS):
            await asyncio.gather(
                *(
                    client.get("/orders/123", headers={"X-Request-ID": key})
                    for key in ("first", "second")
                )
            )
    logs = [r for r in caplog.records if r.name == _ACCESS]
    assert sorted(vars(r)["request_id"] for r in logs) == ["first", "second"]
    assert [
        (vars(r)["request_id"], vars(r)["route"], vars(r)["duration_seconds"]) for r in logs
    ] == [(e.request_id, e.route, e.duration_seconds) for e in events]


async def test_websocket_logged_at_close(caplog: pytest.LogCaptureFixture) -> None:
    async def receive() -> MutableMapping[str, Any]:
        return {"type": "websocket.connect"}

    async def send(message: MutableMapping[str, Any]) -> None:
        assert not any(r.name == _ACCESS for r in caplog.records)

    async with Store() as app:
        with caplog.at_level(logging.INFO, _ACCESS):
            await app({"type": "websocket", "path": "/chat/private"}, receive, send)
    (log,) = [r for r in caplog.records if r.name == _ACCESS]
    assert (vars(log)["method"], vars(log)["status"], vars(log)["close_code"]) == (
        "WEBSOCKET",
        101,
        1000,
    )
    assert vars(log)["route"] == "/chat/{room}"
