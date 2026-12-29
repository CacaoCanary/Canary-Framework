"""Observe HTTP, WebSocket and unit lifecycles without publishing a management interface by default.

应用用 Monitor.wrap 记录请求。管理端口单独挂 Monitor.management，明确选择是否展示依赖图。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
from collections.abc import Awaitable, Callable, MutableMapping
from dataclasses import dataclass
from time import perf_counter, time
from typing import Any
from uuid import uuid4

from canary_framework.core import Canary, Context, Key, init, scope_of, start
from canary_framework.web.asgi import Application, connection_context, dispatch
from canary_framework.web.asgi.app.http import Response

type _Message = MutableMapping[str, Any]
type _Receive = Callable[[], Awaitable[_Message]]
type _Send = Callable[[_Message], Awaitable[None]]
type _Check = Callable[[], bool | Awaitable[bool]]
type _Series = tuple[str, str, str, str, str]

_log = logging.getLogger(__name__)
_REQUEST_ID = Key[str]()
_VALID_ID = re.compile(rb"[A-Za-z0-9._:-]{1,128}")
_methods = frozenset(
    ["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS", "CONNECT", "TRACE"]
)


def request_id() -> str | None:
    """Return the monitored connection's request ID in the current context.

    在请求任务及继承其上下文的代码中可用。没有监控上下文时返回 None。
    """
    ctx = Context.current()
    return ctx.get(_REQUEST_ID) if ctx is not None else None


def _identifier(scope: _Message) -> str:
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


@dataclass(slots=True)
class _Totals:
    count: int = 0
    seconds: float = 0.0


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _labels(series: _Series) -> str:
    keys = ("protocol", "method", "route", "status", "outcome")
    return ",".join(f'{k}="{_escape(v)}"' for k, v in zip(keys, series, strict=True))


class Monitor(Canary):
    """Collect per-scope metrics and expose an optional, separate management ASGI app.

    一个作用域可有多个应用共享同一个 Monitor。统计保留到作用域销毁，按协议、方法、模板、
    状态码、结果分组；超出 max_series 的新组合合并到每种协议的 overflow 桶。
    """

    max_series = 1024
    check_timeout = 1.0

    def __init__(self) -> None:
        self._checks: list[_Check] = []
        self._listeners: list[Callable[[RequestEvent], None]] = []
        self._active = {"http": 0, "websocket": 0}
        self._errors = {"http": 0, "websocket": 0}
        self._totals: dict[_Series, _Totals] = {}
        self._managed = False
        self._accepting = True

    @init
    def _attach(self) -> None:
        # 纯 ASGI 包装器可以独立使用。一旦进入应用图，准入始终由该图决定。
        self._managed = True

    def set_ready(self, ready: bool) -> None:
        """Allow traffic when checks pass, or explicitly drain before stopping.

        只影响就绪探针；实际是否接单由业务控制。
        """
        self._accepting = ready

    def add_check(self, check: _Check) -> None:
        """Register a readiness check. Each check must return True within check_timeout."""
        self._checks.append(check)

    async def ready(self) -> bool:
        """Check readiness while running, checking again for a drain during the probe."""
        if not self._managed or not self._accepting:
            return False
        scope = scope_of(self)
        track = scope.track(scope.key_of(self), start)
        if not track.accepting:
            return False
        try:
            async with asyncio.timeout(self.check_timeout):
                healthy = await asyncio.gather(*(self._check(check) for check in self._checks))
        except TimeoutError:
            return False
        return track.accepting and self._accepting and all(healthy)

    @staticmethod
    async def _check(check: _Check) -> bool:
        try:
            result = (
                check() if inspect.iscoroutinefunction(check) else await asyncio.to_thread(check)
            )
            if inspect.isawaitable(result):
                result = await result
            return result is True
        except Exception:
            # 探针只公开是否可用，异常细节可能包含连接串。
            return False

    def observe(self, listener: Callable[[RequestEvent], None]) -> None:
        """Register a synchronous completion listener, e.g. a trace export queue."""
        self._listeners.append(listener)

    def _count(self, series: _Series, seconds: float) -> None:
        protocol, _, _, _, outcome = series
        self._active[protocol] -= 1
        if outcome == "error":
            self._errors[protocol] += 1
        total = self._totals.get(series)
        if total is None:
            if len(self._totals) >= self.max_series:
                series = (protocol, "OTHER", "<overflow>", "0", "overflow")
            total = self._totals.setdefault(series, _Totals())
        total.count += 1
        total.seconds += seconds

    def _notify(self, event: RequestEvent) -> None:
        for listener in tuple(self._listeners):
            try:
                listener(event)
            except (Exception, asyncio.CancelledError):
                _log.exception("Canary request observer failed")

    def wrap(self, app: Application) -> Application:
        """Observe an ASGI app through the final send and any cleanup.

        在 @init 中使用 self.app = self.monitor.wrap(self.app)。只观察 HTTP 与 WebSocket；
        原始异常和任务取消照常传播。
        """

        async def monitored(scope: _Message, receive: _Receive, send: _Send) -> None:
            protocol = scope["type"]
            if protocol not in self._active:
                await app(scope, receive, send)
                return
            identifier = _identifier(scope)
            scope = {**scope, "canary.request_id": identifier}
            method = scope["method"] if protocol == "http" else "WEBSOCKET"
            if protocol == "http" and method not in _methods:
                method = "OTHER"
            status: int | None = None
            code: int | None = None
            disconnected = False
            completed = False

            async def read() -> _Message:
                nonlocal disconnected, code
                message = await receive()
                if message["type"] == "websocket.disconnect":
                    code = message.get("code", 1005)
                    disconnected = True
                elif message["type"] == "http.disconnect" and not completed:
                    disconnected = True
                return message

            async def write(message: _Message) -> None:
                nonlocal status, code, disconnected, completed
                kind = message["type"]
                if kind in (
                    "http.response.start",
                    "websocket.http.response.start",
                    "websocket.accept",
                ):
                    status = 101 if kind == "websocket.accept" else message["status"]
                    # WebSocket 2.0 的 accept 消息不支持 headers。
                    if (
                        kind != "websocket.accept"
                        or scope.get("asgi", {}).get("spec_version", "2.0") != "2.0"
                    ):
                        headers = [
                            (k, v)
                            for k, v in message.get("headers", ())
                            if k.lower() != b"x-request-id"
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

            async with connection_context(scope, self if self._managed else None) as ctx:
                ctx.bind(_REQUEST_ID, identifier)
                self._active[protocol] += 1
                started_at = time()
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
                    self._count((protocol, method, route, str(status or 0), outcome), seconds)
                    # 仅做指标聚合时无需为每次请求构建不可变事件。
                    if self._listeners:
                        self._notify(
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

        return monitored

    def metrics(self) -> str:
        """Render a Prometheus text exposition with per-protocol activity and bounded series."""
        lines = ["# TYPE canary_requests_in_flight gauge"]
        for protocol, active in self._active.items():
            lines.append(f'canary_requests_in_flight{{protocol="{protocol}"}} {active}')
        lines.append("# TYPE canary_request_errors_total counter")
        for protocol, errors in self._errors.items():
            lines.append(f'canary_request_errors_total{{protocol="{protocol}"}} {errors}')
        lines.append("# TYPE canary_requests_total counter")
        durations = ["# TYPE canary_request_duration_seconds summary"]
        for series, total in self._totals.items():
            labels = _labels(series)
            lines.append(f"canary_requests_total{{{labels}}} {total.count}")
            durations.append(f"canary_request_duration_seconds_count{{{labels}}} {total.count}")
            durations.append(f"canary_request_duration_seconds_sum{{{labels}}} {total.seconds}")
        return "\n".join([*lines, *durations, ""])

    def snapshot(self) -> list[dict[str, Any]]:
        """List units, dependencies and latest phase timings in topological order.

        使用图内编号区分同名单元，只取类名和阶段信息，不访问实例属性和异常。
        """
        scope = scope_of(self)
        ids = {cls: index for index, cls in enumerate(scope.graph)}
        units: list[dict[str, Any]] = [
            {
                "id": ids[cls],
                "name": cls.__name__,
                "dependencies": [ids[d] for d in deps],
                "phases": {},
            }
            for cls, deps in scope.graph.items()
        ]
        for (cls, phase), track in scope.tracks.items():
            if cls in ids:
                units[ids[cls]]["phases"][phase] = {
                    "state": track.state.name.lower(),
                    "active_contexts": track.users.count if track.users else 0,
                    "draining": track.draining,
                    "enter_result": track.enter_result,
                    "enter_seconds": track.enter_seconds,
                    "leave_result": track.leave_result,
                    "leave_seconds": track.leave_seconds,
                }
        return units

    def management(self, *, graph: bool = False) -> Application:
        """Build a separate ASGI application; exposing the dependency graph requires opt-in.

        交给独立的管理端口，需由调用方控制访问。图与单元状态默认均不对外展示。
        """

        async def serve(scope: _Message, receive: _Receive, send: _Send) -> None:
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
                return
            method = scope["method"]
            if method not in ("GET", "HEAD"):
                response = Response(status=405, headers={"allow": "GET, HEAD"})
            else:
                response = await self._endpoint(scope["path"], graph)

            async def forward(message: _Message) -> None:
                if method == "HEAD" and message["type"] == "http.response.body":
                    message = {**message, "body": b""}
                await send(message)

            await response.send(forward)

        return dispatch({"/": serve})

    async def _endpoint(self, path: str, graph: bool) -> Response:
        if path == "/health/live":
            return Response.json({"live": True})
        if path == "/health/ready":
            ready = await self.ready()
            return Response.json({"ready": ready}, status=200 if ready else 503)
        if path == "/metrics":
            return Response(self.metrics(), media_type="text/plain; version=0.0.4; charset=utf-8")
        if graph and path == "/management/units":
            return Response.json({"units": self.snapshot()})
        if graph and path == "/management/graph":
            return Response.json(
                {
                    "nodes": [
                        {k: v for k, v in unit.items() if k != "phases"} for unit in self.snapshot()
                    ]
                }
            )
        return Response(status=404)
