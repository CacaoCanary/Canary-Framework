# Logging

Canary uses the standard Python `logging` module for lifecycle events, web requests, and
outbound calls. The host application controls logging configuration. Canary leaves
`basicConfig`, handlers, and the root logger untouched. The application can set the level
for `canary_framework` as a whole or configure individual loggers.

```python
import logging

logging.basicConfig(format="%(levelname)s %(name)s %(message)s")
logging.getLogger("canary_framework").setLevel(logging.INFO)
```

For example, a `GET /orders/42?token=abc` request matching `/orders/{order_id}` could produce these lines.

```text
INFO canary_framework.core.lifecycle OrdersApp.start ok (0.08 ms)
INFO canary_framework.web.access GET /orders/{order_id} 200 ok (1.23 ms)
INFO canary_framework.core.lifecycle OrdersApp.stop ok (0.04 ms)
```

## Lifecycle Events and Timing

The `canary_framework.core.lifecycle` logger records the outcome of each phase operation
that actually ran. In the [startup failure example](lifecycle.md#rollback), it records
`Cache.start failed` and `Cache.stop ok`. The service was still waiting for its dependencies,
so there is no `Service.start` record. To distinguish a pending operation from one blocked
by a failed dependency, inspect `scope_of(service).phase_results()`. In this example,
the `enter_result` for `Service` is `blocked`.

The duration of an operation excludes time spent waiting for dependencies.
Since [concurrent branches can overlap](architecture.md#timing), adding the durations
of individual units generally does not give the total startup time.

## Loggers and Levels

| Logger | Level | When it logs and what it includes |
| --- | --- | --- |
| `canary_framework.core.lifecycle` | INFO, ERROR on failure | At the end of each executed stage, including custom stages and rollback. Fields include `unit`, `phase`, `outcome` and `duration_seconds`. |
| `canary_framework.web.server` | INFO | The listener is ready, with its actual port. |
| `canary_framework.web.access` | INFO | At HTTP or WebSocket completion. Fields include `method`, `route`, `status`, `close_code`, `outcome`, `duration_seconds` and `request_id`. |
| `canary_framework.web.asgi.app` | ERROR | Unhandled application errors and lifespan failures, with tracebacks. |
| `canary_framework.cloud.client` | DEBUG | The outgoing request hook records the client type, method and current `request_id`. It omits the URL. |

To silence access logs, add `logging.getLogger("canary_framework.web.access").setLevel(logging.WARNING)`.
Uvicorn and HTTPX have their own loggers. Configure them separately.

Access records use the route template or `<unmatched>` and omit path values, query strings,
headers and bodies. Enabling logs alone leaves response headers unchanged and generates no request ID.
With [Monitor](extensions/observability.md#request-event), access records and completion events
share the same timing and request ID. Streaming responses include sending and cleanup.
Use a formatter to display `LogRecord.request_id`. In business code, import `request_id`
from `canary_framework.web` and pass `extra={"request_id": request_id()}` when needed.

## Additional Fields in Application Logs

Subclass `CanaryLog` for shared fields or domain methods. This example sets the framework level
to WARNING to show a single payment.

<!-- verify -->
```python title="log_orders.py"
import asyncio
import logging
import sys

from canary_framework import Canary, CanaryLog

logging.basicConfig(stream=sys.stdout, level=logging.INFO, format="%(name)s %(message)s")
logging.getLogger("canary_framework").setLevel(logging.WARNING)

class OrderLog(CanaryLog):
    def paid(self, order_id):
        self.info("paid order %s", order_id, extra={"order_id": order_id})

class Checkout(Canary):
    log = OrderLog(logging.getLogger("orders"), {"service": "checkout"})

    def pay(self, order_id):
        self.log.paid(order_id)

async def main():
    async with Checkout() as checkout:
        checkout.pay(42)

asyncio.run(main())
```

```text title="python log_orders.py"
orders paid order 42
```

`CanaryLog` extends `logging.LoggerAdapter`. Here `log` is an ordinary class attribute you declare.
The record from `paid()` carries both `service="checkout"` and `order_id=42`.
Per-call `extra` wins on duplicate keys without mutating the shared fields.
To change message formatting, override `process(msg, kwargs)` and call `super().process`.

`CanaryLog` contains ordinary logging exceptions so a broken handler cannot interrupt cleanup
or replace an application error. Code using a standard `Logger` retains its usual error handling.
