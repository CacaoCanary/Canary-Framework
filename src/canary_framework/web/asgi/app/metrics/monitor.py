"""Lifecycle-aware readiness, metrics, and the optional management application."""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from canary_framework.core import Canary, CanaryLog, Context, init, scope_of
from canary_framework.web import REQUEST_ID
from canary_framework.web.asgi import Application, connection_context, dispatch
from canary_framework.web.asgi.app.http.connection import Message, Receive, Send
from canary_framework.web.asgi.app.http.response import Response
from canary_framework.web.asgi.app.metrics.requests import (
    RequestEvent,
    _identifier,
    observe,
)
from canary_framework.web.asgi.app.sync import run_sync

type _Check = Callable[[], bool | Awaitable[bool]]
type _Series = tuple[str, str, str, str, str]

_log = CanaryLog(logging.getLogger("canary_framework.web.asgi.app.observability"))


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
        self._draining: set[asyncio.Task[bool]] = set()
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
        if not self._managed or not self._accepting or self._draining:
            return False
        scope = scope_of(self)
        if not scope.accepting(self):
            return False
        if not self._checks:
            return True
        # 检查可以借用同图内的兄弟单元。根的退出先于整张图的其他节点。
        tasks = [asyncio.create_task(self._check(scope.root, check)) for check in self._checks]
        try:
            done, pending = await asyncio.wait(tasks, timeout=self.check_timeout)
        finally:
            # 超时结束的是探针响应。阻塞线程仍需在自己的 Context 内归还借用。
            for task in tasks:
                if not task.done():
                    self._draining.add(task)
                    task.add_done_callback(self._draining.discard)
                    task.cancel()
        return (
            not pending
            and self._accepting
            and scope.accepting(self)
            and scope.accepting(scope.root)
            and all(not task.cancelled() and task.result() for task in done)
        )

    @staticmethod
    async def _check(root: object, check: _Check) -> bool:
        try:
            async with Context(root):
                result = check() if inspect.iscoroutinefunction(check) else await run_sync(check)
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

        async def monitored(scope: Message, receive: Receive, send: Send) -> None:
            protocol = scope["type"]
            if protocol not in self._active:
                await app(scope, receive, send)
                return
            identifier = _identifier(scope)
            scope = {**scope, "canary.request_id": identifier}
            async with connection_context(scope, self if self._managed else None) as ctx:
                ctx.bind(REQUEST_ID, identifier)
                self._active[protocol] += 1
                await observe(app, scope, receive, send, self)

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
        if not self._managed:
            return []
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
        for cls, phase, result in scope.phase_results():
            units[ids[cls]]["phases"][phase] = result
        return units

    def management(self, *, graph: bool = False) -> Application:
        """Build a separate ASGI application; exposing the dependency graph requires opt-in.

        交给独立的管理端口，需由调用方控制访问。图与单元状态默认均不对外展示。
        """

        async def serve(scope: Message, receive: Receive, send: Send) -> None:
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
                return
            method = scope["method"]
            if method not in ("GET", "HEAD"):
                response = Response(status=405, headers={"allow": "GET, HEAD"})
            else:
                response = await self._endpoint(scope["path"], graph)

            async def forward(message: Message) -> None:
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
