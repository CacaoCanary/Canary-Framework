# Observability

[Access logs](../logging.md) record the outcome of HTTP requests and WebSocket connections.
The `Monitor` unit provides programmatic access to completion events, aggregated metrics,
and health checks. A business application and a management server that depend on the same
`Monitor` share the metrics and the state of the dependency graph.

`Monitor` ships with `canary-framework[app]`. Applications that also require
[`Server`](server.md) can install `canary-framework[web]`.

## Request Completion Events {#request-event}

A request ID correlates records for a single request. A route template groups separate
requests by operation. The following application handles queries for two book identifiers
and registers a completion listener with `observe()`. The example uses `httpx` to send requests in process.

<!-- verify -->
```python title="watch_request.py"
import asyncio

import httpx

from canary_framework import dep, init
from canary_framework.web.asgi.app import App, Monitor, get


class Books(App):
    monitor = dep(Monitor)

    @init
    def instrument(self):
        self.app = self.monitor.wrap(self.app)

    @get("/books/{book_id}")
    async def book(self, book_id: int) -> int:
        return book_id


async def main():
    async with Books() as app:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            events = []
            app.monitor.observe(events.append)
            for number in (7, 8):
                headers = {"X-Request-ID": f"book-{number}"}
                await client.get(f"/books/{number}", headers=headers)
            for event in events:
                print(event.request_id, event.method, event.route, event.status, event.outcome)


if __name__ == "__main__":
    asyncio.run(main())
```

```text title="python watch_request.py"
book-7 GET /books/{book_id} 200 ok
book-8 GET /books/{book_id} 200 ok
```

Use `request_id` to find one request in logs and `route` to aggregate the endpoint's traffic.
Labeling metrics with book IDs would create a new time series for each new book. Both events
share `/books/{book_id}`, keeping the number of route labels constant as the library grows.
The list is useful for this short example. Forward events to a bounded queue or log sink in a long-running service.

## A Separate Management Port

`wrap` observes requests. To expose probes and metrics, explicitly serve `management()` on
another ASGI server. This example exposes management endpoints on `127.0.0.1:9090` only and
serves application traffic on port `8000`.

```python
import asyncio

from canary_framework import Canary, dep, init, start, stop
from canary_framework.web.asgi.app import App, Monitor, get, request_id
from canary_framework.web.asgi.server import Server


class Api(App):
    monitor = dep(Monitor)

    @init
    def instrument(self) -> None:
        self.app = self.monitor.wrap(self.app)

    @get("/books/{book_id}")
    async def book(self, book_id: int) -> dict[str, object]:
        return {"book_id": book_id, "request_id": request_id()}


class Public(Server):
    api = dep(Api)


class Admin(Server):
    monitor = dep(Monitor)
    host = "127.0.0.1"
    port = 9090

    @init
    def expose(self) -> None:
        self.app = self.monitor.management()


class Process(Canary):
    public = dep(Public)
    admin = dep(Admin)
    monitor = dep(Monitor)

    @init
    @stop
    def drain(self) -> None:
        self.monitor.set_ready(False)

    @start
    def ready(self) -> None:
        self.monitor.set_ready(True)


async def main() -> None:
    async with Process():
        await asyncio.Event().wait()


asyncio.run(main())
```

Here the root controls readiness so that both ports must start listening first. To drain traffic,
call `monitor.set_ready(False)`, wait for upstream traffic to stop, then shut down. The switch
only affects readiness. The application decides whether to accept new work. Each new instance has its own setting.

| GET or HEAD | Behaviour |
|---|---|
| `/health/live` | 200 when the management port can answer |
| `/health/ready` | 200 while Monitor is running, accepts traffic and all checks pass, otherwise 503 |
| `/metrics` | Prometheus text exposition |
| `/management/units` | Only with `management(graph=True)`. Unit graph, phase states and timings |
| `/management/graph` | Only with `management(graph=True)`. Unit IDs, class names and dependency IDs |

Management endpoints have no built-in authentication. Bind them to an internal address and
restrict access at the management ingress. Metrics can expose route templates. The graph includes
class and phase names.

## Readiness Checks

Call `self.monitor.add_check(self.db.ping)` once in `@init` to register a zero-argument check.
Each readiness probe runs all checks concurrently. Ordinary functions use the thread pool,
coroutines run on the event loop. Every check must return `True`. A timeout or exception yields
only `{"ready": false}`. The shared timeout `monitor.check_timeout` defaults to one second.
Configure timeouts on blocking drivers too, since cancelling the wait cannot stop a running thread.

Each check runs in `Context(scope.root)`. This keeps sibling units such as a database alive
until the check finishes. Borrow resources from a separate root explicitly. A timeout returns
unready while the worker drains. New probes also return unready during this interval so they
cannot pile up behind a stuck check. Shutdown waits for the actual thread to return.

## Request IDs and Completion Events

`canary_framework.web` and `canary_framework.web.asgi.app` export the same `request_id()`.
It reads the current binding of the core `REQUEST_ID` key.
The [HTTP client](client.md) can opt into forwarding this ID per service.

HTTP requests and WebSocket connections have a correlation ID available through `request_id()`
and `scope["canary.request_id"]`. Outside the monitored context `request_id()` returns `None`.
Child tasks can read the inherited [execution context](../context.md) until it closes.
Later calls return `None`. A single `X-Request-ID` matching
`[A-Za-z0-9._:-]{1,128}` is reused. All other requests get a generated ID. Use the ID only for
correlation. HTTP responses and WebSocket handshakes supporting custom headers include the ID.

Register `self.monitor.observe(queue.put_nowait)` in `@init` to forward immutable `RequestEvent`
objects to a log or tracing exporter. Listeners are synchronous and should return promptly. A
listener exception is logged and other listeners still run. Events include these fields.

- `request_id`, `protocol`, `method` and `route`. The route template comes from `scope["canary.route"]`.
- `status` and `close_code` hold the HTTP or handshake status and WebSocket close code, or `None` if unknown.
- `started_at` is a Unix timestamp. `duration_seconds` measures the entire ASGI call on a monotonic clock, including streaming and cleanup.
- `outcome` is one of `ok`, `rejected`, `error`, `disconnected` and `cancelled`.

## Metrics and Snapshots

`monitor.metrics()` returns the same text as the management endpoint. The in-flight gauge
`canary_requests_in_flight` and server error counter `canary_request_errors_total` are grouped by
protocol. `canary_requests_total` and `canary_request_duration_seconds` (`_count` and `_sum`) are
grouped by protocol, method, route template, status and outcome. A missing status is recorded as
0 and unmatched routes use `<unmatched>`. Each Monitor retains up to `max_series` combinations
(1024 by default). Further combinations share one `<overflow>` bucket per protocol. Totals live
for the scope's lifetime. Each worker process has independent metrics.

`active_contexts` counts executions registered directly on the unit. Dependencies are counted
only when used as entry units. `draining` means admission has closed while existing work finishes.

`monitor.snapshot()` lists units in dependency order. IDs distinguish units with identical class
names. Each phase includes the current `state`, latest `enter_result`, `leave_result` and their
`enter_seconds` and `leave_seconds`. Timings measure the unit's own construction and hooks,
excluding waits for dependencies. Results survive rollback and reset at the next entry. Values
are `ok`, `failed`, `blocked` (dependency failure) or `cancelled`. Fields without a measurement are
`None`.
