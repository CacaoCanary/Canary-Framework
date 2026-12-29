# HTTP client

An order service can reuse one pool for every user lookup. Each lookup needs its own
request ID, tenant data and time budget. Model the upstream as a `Client` subclass and
declare it with `dep()` to get lifecycle ordering and test substitution.

Install `pip install "canary-framework[web]"`. For outbound HTTP alone you can also install
`canary-framework` and `httpx>=0.28` together. The client works independently of ASGI.

## Follow one call

HTTPX's in-memory transport stands in for the user service. It prints the incoming ID and
checks the time budget. The second lookup uses the same pool in a new execution. Watch its ID.

<!-- verify -->
```python title="users.py"
import asyncio

import httpx

from canary_framework import Canary, Context, dep
from canary_framework.web import BUDGET_HEADER, REQUEST_ID
from canary_framework.web.client import Client


async def peer(request: httpx.Request) -> httpx.Response:
    left = int(request.headers[BUDGET_HEADER])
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
        pool = orders.users.http
        async with Context(orders, budget=5) as job:
            job.bind(REQUEST_ID, "order-42")
            print(await orders.users.name(7))
        async with Context(orders, budget=5):
            print(await orders.users.name(8))
        print("same pool", pool is orders.users.http)
    print("closed", pool.is_closed)


asyncio.run(main())
```

```text title="python users.py"
/users/7 order-42 True
Ada
/users/8 None True
Ada
same pool True
closed True
```

To reach a real peer, remove the `build()` override and use the service's actual `base_url`.
Business methods interpret status codes and payloads. HTTPX responses and exceptions retain
their native types. Canary adds no retries.

## Pool and request ownership

- The default `build()` creates a fresh `httpx.AsyncClient` on each `@start`. Set `base_url`,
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

## Crossing service boundaries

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

## Network timeouts and execution budgets

Even with header forwarding off, the client checks the current [budget](../context.md)
before sending. An exhausted budget raises `httpx.TimeoutException`. Otherwise the pool,
connect, read and write timeouts each use the smaller of their configured limit and the
remaining budget, for this request only. A stream may keep returning chunks across many reads.
Use `asyncio.timeout_at(ctx.deadline)` around the work that needs a total time limit.

## Streaming a response

Use `async with client.http.stream(...)` in an ordinary task. A Web handler's `call`
ends before the response is sent. Give the upstream response to the longer-lived
`request` execution using `request.enter()`.

```python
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
