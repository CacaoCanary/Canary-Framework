---
lab: client
---

# HTTP Client

`canary_framework.cloud.client.Client` integrates an asynchronous HTTPX client into the
application lifecycle. Services that depend on the same client unit share a connection pool.
The request identifier and remaining time for each outbound call come from the current
[execution context](../context.md). Calls can therefore reuse connections while keeping
request metadata local to each execution.

## Installation {#install}

A worker making outbound requests only needs `[cloud]`. Add the ASGI app to receive requests.
Include the server if Canary should also listen on a port.

=== "Worker"

    ```bash
    pip install "canary-framework[cloud]"
    ```

=== "ASGI gateway"

    ```bash
    pip install "canary-framework[app,cloud]"
    ```

=== "With server"

    ```bash
    pip install "canary-framework[web,cloud]"
    ```

Cloud depends only on the core and HTTPX. The [gateway example](#gateway) uses `[app,cloud]`.
Cloud and Web are independent [provisional extensions](../versioning.md#extensions).

??? info "Run the examples from a source checkout"
    From the repository root, run `pip install ".[cloud]"` for the worker or `pip install ".[app,cloud]"` for both examples.

## Client Configuration and Lifecycle

An application can define a `Client` subclass for each upstream service, combining its
base URL and network options with the operations that the service exposes. The following
example assumes that the catalog returns a JSON object for each product.

```python
from canary_framework.cloud.client import Client


class CatalogClient(Client):
    base_url = "https://catalog.example"
    timeout = 5.0

    async def product(self, product_id: int) -> dict:
        response = await self.http.get(f"/products/{product_id}")
        response.raise_for_status()
        return response.json()
```

A service can declare `catalog = dep(CatalogClient)` to obtain the client. The `product()`
method determines how to handle status codes and response bodies. In this case,
`raise_for_status()` raises an HTTPX exception for an unsuccessful response. Canary
does not retry requests automatically.

- The default `build()` creates a fresh `httpx.AsyncClient` in `@start`. Set `base_url`,
  `timeout` and `limits` on the class or read settings from dependencies in `@init`.
  Starting the unit does not probe the peer.
- The read-only `http` property returns the native client. Access before startup or after
  shutdown raises `LifecycleError`. Leave closure to the unit and avoid mutating shared
  headers, cookies and hooks. A response's `Set-Cookie` remains available on that response.
  Canary prevents automatic persistence in the shared cookie jar.
- If you override `build()`, return a new, unopened `AsyncClient` with the desired address,
  timeout, TLS settings and transport. Canary retains existing HTTPX hooks and installs
  its request hook and cookie policy.
- Override `async def prepare(self, request, ctx)` to edit just this request. It runs on
  each send, including redirects. Outside an execution, `ctx` is `None`. Code that adds
  credentials must check their destination.

## Connection Sharing and Request Isolation {#calls}

The following lookups use the same `Client` instance in two separate contexts. Only the
first context binds `REQUEST_ID`.

<!-- canary-calls -->

The example uses the HTTPX `MockTransport` to simulate the upstream service in process.
The `peer` function prints the path, the request identifier, and whether the budget is
within five seconds.

<!-- verify -->
```python title="users.py"
import asyncio

import httpx

from canary_framework import REQUEST_ID, Canary, Context, dep
from canary_framework.cloud.client import Client


async def peer(request: httpx.Request) -> httpx.Response:
    left = int(request.headers["X-Canary-Budget-Ms"])
    print(request.url.path, request.headers.get("X-Request-ID"), 0 < left <= 5000)
    return httpx.Response(200, json={"name": "Ada"})


class Users(Client):
    base_url = "https://users.example"
    forward_request_id = True
    forward_budget = True

    def build(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.base_url, transport=httpx.MockTransport(peer)
        )

    async def name(self, uid: int) -> str:
        response = await self.http.get(f"/users/{uid}")
        response.raise_for_status()
        return response.json()["name"]


class Orders(Canary):
    users = dep(Users)


async def main():
    async with Orders() as orders:
        client = orders.users.http
        async with Context(orders, budget=5) as job:
            job.bind(REQUEST_ID, "order-42")
            print(await orders.users.name(7))
        async with Context(orders, budget=5):
            print(await orders.users.name(8))
        print("same client", client is orders.users.http)
    print("closed", client.is_closed)


asyncio.run(main())
```

```text title="python users.py"
/users/7 order-42 True
Ada
/users/8 None True
Ada
same client True
closed True
```

The second call prints `None` because the first binding has gone out of scope.
`same client True` shows both calls borrowed the same client. `closed True` shows the
root released it. The mock opens no TCP connections, so it cannot demonstrate socket reuse.

## Crossing Service Boundaries

Inbound headers are private by default. Opt in per service. Enabling either option requires
an absolute HTTP(S) base URL. Startup fixes the allowed scheme, host and port. Cross-origin
absolute URLs and redirects raise `httpx.RequestError` before the send.

| Option | Outbound | Receiver |
|---|---|---|
| `forward_request_id = True` | Fill in a known `X-Request-ID`, preserving an explicit value | [Monitor](observability.md) validates and binds the ID to `REQUEST_ID` |
| `forward_budget = True` | Send remaining whole milliseconds in `X-Canary-Budget-Ms`, rounded down | Set `App.accept_budget = True` only on a trusted ingress |

`App.budget` sets a local ceiling in seconds for each HTTP request or WebSocket connection.
The app accepts one budget header containing 1 to 15 decimal digits. Duplicate, negative,
empty or malformed values leave the local policy in force. Very large outbound values are
capped at the largest 15-digit millisecond count. The shorter of the two limits wins.
Allow for network transit time by enforcing the total wait in the caller.

## Header Propagation in a Gateway {#gateway}

The following gateway enables request ID propagation only. The example requires
`canary-framework[app,cloud]`. An `ASGITransport` invokes the gateway and a `MockTransport`
records the headers received by the user service.

<!-- verify -->
```python title="gateway.py"
import asyncio

import httpx

from canary_framework import dep, init
from canary_framework.cloud.client import Client
from canary_framework.web.asgi.app import App, Monitor, get


async def peer(request: httpx.Request) -> httpx.Response:
    print("id", request.headers.get("X-Request-ID"))
    print("budget", "X-Canary-Budget-Ms" in request.headers)
    print("auth", "Authorization" in request.headers)
    return httpx.Response(200, json={"name": "Ada"})


class Users(Client):
    base_url = "https://users.example"
    forward_request_id = True

    def build(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.base_url, transport=httpx.MockTransport(peer)
        )


class Gateway(App):
    monitor = dep(Monitor)
    users = dep(Users)
    budget = 5.0

    @init
    def instrument(self):
        self.app = self.monitor.wrap(self.app)

    @get("/profile")
    async def profile(self) -> dict[str, str]:
        response = await self.users.http.get("/me")
        response.raise_for_status()
        return response.json()


async def main():
    async with Gateway() as app, httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as browser:
        headers = {"X-Request-ID": "order-42", "Authorization": "Bearer demo"}
        response = await browser.get("/profile", headers=headers)
        response.raise_for_status()
        print(response.json()["name"])


asyncio.run(main())
```

```text title="python gateway.py"
id order-42
budget False
auth False
Ada
```

[Monitor](observability.md) binds the incoming ID to `REQUEST_ID` and `Users` opts in to
forwarding it. The gateway's five-second budget still limits local network operations.
The peer receives neither a budget header nor user credentials. Setting `forward_budget = True`
on `Users` also sends the budget header. Forwarding credentials remains an application decision.

## Network Timeouts and Execution Budgets

Even with header forwarding off, the client checks the current [budget](../context.md)
before sending. An exhausted budget raises `httpx.TimeoutException`. Otherwise the pool,
connect, read and write timeouts each use the smaller of their configured limit and the
remaining budget, for this request only. A stream may keep returning chunks across many reads.
Use `asyncio.timeout_at(ctx.deadline)` around the work that needs a total time limit.

## Streaming a Response

Use `async with client.http.stream(...)` in an ordinary task. A Web handler's `call`
ends before the response is sent. Give the upstream response to the longer-lived
`request` execution using `request.enter()`.

```python
from canary_framework import dep
from canary_framework.cloud.client import Client
from canary_framework.web.asgi.app import App, Request, Response, get


class FileClient(Client):
    base_url = "https://files.example"


class Download(App):
    files = dep(FileClient)

    @get("/download/{file_id}")
    async def download(self, file_id: int, request: Request) -> Response:
        stream = self.files.http.stream("GET", f"/files/{file_id}")
        upstream = await request.enter(stream)
        upstream.raise_for_status()
        return Response(upstream.aiter_bytes())
```

Normal completion, disconnect, task cancellation and a headers-only `HEAD` all close the
upstream response. Registration on the entry unit protects the pool through the dependency
graph until the request finishes. Independent jobs should enter `Context(entry_unit)`.
