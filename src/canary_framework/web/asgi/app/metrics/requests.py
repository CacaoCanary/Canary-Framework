"""Per-connection metadata and completion events."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from time import perf_counter, time
from typing import TYPE_CHECKING
from uuid import uuid4

from canary_framework.core import CanaryLog
from canary_framework.web.asgi import Application
from canary_framework.web.asgi.app.http.connection import Message, Receive, Send

if TYPE_CHECKING:
    from canary_framework.web.asgi.app.metrics.monitor import Monitor


_VALID_ID = re.compile(rb"[A-Za-z0-9._:-]{1,128}")
_methods = frozenset(
    ["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS", "CONNECT", "TRACE"]
)


def _identifier(scope: Message) -> str:
    values: list[bytes] = [v for k, v in scope.get("headers", ()) if k.lower() == b"x-request-id"]
    if len(values) == 1 and _VALID_ID.fullmatch(values[0]):
        return values[0].decode("ascii")
    return uuid4().hex


@dataclass(frozen=True, slots=True)
class RequestEvent:
    """One completed request or connection, safe to forward to a trace exporter.

    status 为 HTTP 响应或握手状态码，尚未应答时为 None；route 只来自匹配的路由模板。
    started_at 是 Unix 时间戳，duration_seconds 用单调时钟计算。
    """

    request_id: str
    protocol: str
    method: str
    route: str
    status: int | None
    close_code: int | None
    outcome: str
    started_at: float
    duration_seconds: float


access_log = CanaryLog(logging.getLogger("canary_framework.web.access"))


async def observe(
    app: Application,
    scope: Message,
    receive: Receive,
    send: Send,
    monitor: Monitor | None = None,
) -> None:
    """Account for the whole exchange once, with or without a metrics collector.

    只有 Monitor 创建请求标识、写入响应头。只打开日志不改变协议行为。
    """
    protocol = scope["type"]
    identifier = scope["canary.request_id"] if monitor is not None else None
    method = scope["method"] if protocol == "http" else "WEBSOCKET"
    if protocol == "http" and method not in _methods:
        method = "OTHER"
    status: int | None = None
    code: int | None = None
    disconnected = False
    completed = False

    async def read() -> Message:
        nonlocal disconnected, code
        message = await receive()
        if message["type"] == "websocket.disconnect":
            code = message.get("code", 1005)
            disconnected = True
        elif message["type"] == "http.disconnect" and not completed:
            disconnected = True
        return message

    async def write(message: Message) -> None:
        nonlocal status, code, disconnected, completed
        kind = message["type"]
        if kind in (
            "http.response.start",
            "websocket.http.response.start",
            "websocket.accept",
        ):
            status = 101 if kind == "websocket.accept" else message["status"]
            # WebSocket 2.0 的 accept 消息不支持 headers。
            if identifier is not None and (
                kind != "websocket.accept"
                or scope.get("asgi", {}).get("spec_version", "2.0") != "2.0"
            ):
                headers = [
                    (k, v) for k, v in message.get("headers", ()) if k.lower() != b"x-request-id"
                ]
                headers.append((b"x-request-id", identifier.encode("ascii")))
                message = {**message, "headers": headers}
        elif kind == "websocket.close":
            code = message.get("code", 1000)
            if status is None:
                status = 403
        try:
            await send(message)
        except OSError:
            disconnected = True
            raise
        if kind == "http.response.body" and not message.get("more_body"):
            completed = True

    started_at = time() if monitor is not None else 0.0
    started = perf_counter()
    outcome = "error"
    try:
        await app(scope, read, write)
        if disconnected:
            outcome = "disconnected"
        elif status is not None and status < 500 and code != 1011:
            outcome = "ok" if status < 400 and code != 1008 else "rejected"
    except asyncio.CancelledError:
        outcome = "cancelled"
        raise
    except OSError:
        if disconnected:
            outcome = "disconnected"
        raise
    finally:
        seconds = perf_counter() - started
        template = scope.get("canary.route")
        route = template if isinstance(template, str) else "<unmatched>"
        if monitor is not None:
            monitor._count((protocol, method, route, str(status or 0), outcome), seconds)
            if monitor._listeners:
                assert identifier is not None
                monitor._notify(
                    RequestEvent(
                        identifier,
                        protocol,
                        method,
                        route,
                        status,
                        code,
                        outcome,
                        started_at,
                        seconds,
                    )
                )
        if access_log.isEnabledFor(logging.INFO):
            access_log.info(
                "%s %s %s %s (%.2f ms)",
                method,
                route,
                status or "-",
                outcome,
                seconds * 1000,
                extra={
                    "protocol": protocol,
                    "method": method,
                    "route": route,
                    "status": status,
                    "close_code": code,
                    "outcome": outcome,
                    "duration_seconds": seconds,
                    "request_id": identifier,
                },
            )
