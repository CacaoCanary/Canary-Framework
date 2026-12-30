# Middleware and Guards

A `Guard` checks a condition before the endpoint is invoked. A `Middleware` wraps the
downstream invocation and can act on both the request and the response. A guard is
sufficient for an access decision. Use middleware to inspect or replace a downstream response.

Both are units and participate in dependency injection, lifecycle management, and testing.
`dep()` declares the dependency. `@use(...)` selects the application, router, or endpoint
to intercept. Declaring the dependency alone does not enable interception.

## Endpoint and Application Interception

During maintenance, an order service can continue to accept queries while suspending
new orders. The following application applies `Writable` only to the write operation
and uses `Stamp` at the application level to identify the service on normally returned
responses. The example requires `canary-framework[app]` and `httpx`.

<!-- verify -->
```python title="maintenance.py"
import asyncio

import httpx

from canary_framework import Canary, dep
from canary_framework.web.asgi.app import (
    App, CallNext, Connection, Guard, HTTPError, Middleware,
    Request, Response, Router, get, post, use,
)


class Gate(Canary):
    accepting = True


class Writable(Guard):
    gate = dep(Gate)

    async def check(self, connection: Connection) -> None:
        if not self.gate.accepting:
            raise HTTPError(503, "maintenance", headers={"retry-after": "30"})


class Stamp(Middleware):
    async def handle(self, request: Request, call_next: CallNext) -> Response:
        response = await call_next(request)
        response.headers["x-service"] = "orders"
        return response


class Orders(Router, prefix="/orders"):
    writable = dep(Writable)

    @get
    async def listing(self) -> list[str]:
        return []

    @post(status=201)
    @use(Writable)
    async def create(self, body: dict[str, str]) -> dict[str, str]:
        return body


@use(Stamp)
class Api(App):
    stamp = dep(Stamp)
    orders = dep(Orders)


async def main():
    async with Api() as app:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            app.orders.writable.gate.accepting = False
            read = await client.get("/orders")
            write = await client.post("/orders")
            print(read.status_code, read.headers["x-service"])
            print(write.status_code, write.headers["retry-after"])


if __name__ == "__main__":
    asyncio.run(main())
```

```text title="python maintenance.py"
200 orders
503 30
```

The read returns through `Stamp`, which adds the service name. The write raises inside
`Writable`. Statements following `await call_next(request)` are skipped on this path.
The guard supplies a `Retry-After` value of 30 seconds.

A missing body would normally result in a 422 response. In this example, `Writable`
rejects the POST before validation, so the client receives 503. Applying `@use(Writable)`
to the `Orders` class would also restrict reads during maintenance.

## Declaration and Invocation Order

- Declare each type listed in `@use` as a direct `dep()` of the decorated class, or of the class
  owning a decorated method. Inherited declarations work. The app checks dependencies, endpoint
  marks and async method signatures during assembly.
- Enter the application first, then follow the mounting path from parent to child routers,
  then enter the endpoint method. Class marks accumulate in reverse MRO order, base classes first.
  Method marks follow normal method overriding rules.
- `@use(A, B)` is equivalent to `@use(A)` above `@use(B)`. A enters before B and returns after B.
  Repeating a type invokes the same instance once per occurrence.
- Interception runs after matching and before parameter validation and invocation.
  The raw path parameters are available on `connection.path_params`. The full path template is
  available in `connection.scope["canary.route"]`. Each mounting path has its own chain even
  when multiple paths share a router.
- Only application layers run for 404 and 405 fallbacks. No endpoint template is available then.
  HEAD requests answered by GET use the GET chain.
- Units are shared across requests. Store per-request data in local variables or
  `connection.scope`. Instance attributes on middleware and routers are shared.

## Short-Circuiting and Exception Handling

`Guard.check(connection)` checks HTTP requests and WebSocket handshakes.
Return `None` or `True` to allow the connection. Returning `False` raises `HTTPError(403)`.
Raise `HTTPError` yourself to set the status, detail or headers.

Inside `Middleware.handle(request, call_next)`, `await call_next(request)` produces the downstream
`Response`. Modify or replace it, or return a `Response` immediately to skip all remaining layers.
Each layer may call the next step once in its own task, with the original connection.
An unused step expires when the layer returns or raises. Exceptions propagate outwards.
The application's `@error` and default handlers turn uncaught exceptions into HTTP responses.
Use `try/finally` for cleanup that must also run on errors and cancellation.

The HTTP response has yet to be sent when `call_next` returns. To observe the status actually sent,
all streaming chunks or mapped error responses, or to handle CORS, wrap `self.app` with native
ASGI middleware in the application's `@init`. Native wrappers run outside `@use`.

## WebSocket

`Middleware` passes both protocols through by default. Overriding only `handle` leaves WebSockets
unchanged. Override `handle_websocket` to wrap a whole connection.

```python
from canary_framework.web.asgi.app import SocketNext, WebSocket


class RequireVersion(Middleware):
    async def handle_websocket(self, socket: WebSocket, call_next: SocketNext) -> None:
        if socket.query.get("version") != ["2"]:
            raise HTTPError(400, "version 2 required")
        await call_next(socket)
```

Reject a handshake before sending, receiving or calling `accept()`. An `HTTPError` at that point
uses its HTTP status on servers supporting denial responses. Other servers refuse the handshake.
After acceptance, `HTTPError` closes with code 1008 and other unhandled errors with 1011.
WebSockets use the application's connection error handling and skip HTTP `@error` handlers.
Outer layers unwind when the connection handler ends.
