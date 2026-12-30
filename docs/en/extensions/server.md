# Web Server

The `canary_framework.web.asgi.server` module provides `Server`, a unit based on Uvicorn.
Declaring the server as part of the dependency graph ensures that it begins listening
after its dependencies start and stops serving requests before they are released.
A server can host a [Canary application](app.md), a [third-party ASGI application](#external-app),
or several applications selected by path.

```bash
pip install "canary-framework[server]"
```

!!! note "Provisional API"
    Extensions may change in a minor release until they are declared stable; see
    [Versioning & Compatibility](../versioning.md#extensions).

## Port Binding {#port}

Install the app, server and example test client with `pip install "canary-framework[web]" httpx`.
The server binds to loopback and lets the OS choose an available port with `port = 0`.
The program sends one HTTP request over a real socket and shuts down.

<!-- verify -->
```python title="local_server.py"
import asyncio

import httpx

from canary_framework import dep
from canary_framework.web.asgi.app import App, get
from canary_framework.web.asgi.server import Server


class Health(App):
    @get("/ping")
    async def ping(self) -> dict[str, bool]:
        return {"ok": True}


class Local(Server):
    api = dep(Health)
    host = "127.0.0.1"
    port = 0


async def main():
    server = Local()
    async with server:
        print("bound:", server.port > 0)
        async with httpx.AsyncClient(trust_env=False) as client:
            response = await client.get(f"http://127.0.0.1:{server.port}/ping")
            print(response.status_code, response.json())
    print("after stop:", server.port)


asyncio.run(main())
```

```text title="python local_server.py"
bound: True
200 {'ok': True}
after stop: 0
```

Once the context opens, requests can reach the assigned port. After shutdown `port` returns
to its declared value. Read it again on the next instance. Use [ASGITransport](app.md#trace) for
parameter binding tests. A real socket lets you test binding, listening and shutdown.

Each HTTP request and WebSocket connection has its own [execution context](../context.md).
Even a plain ASGI app can use `Context.current()`. The server signals long-lived connections
to close before the application waits for executions to finish and return resources.

## Serving Multiple Applications on One Port

In the following example, `LibraryApi` declares the path `/` and `Metrics` declares
`/metrics`. One `Gateway` instance serves both applications.

```python
from canary_framework import dep
from canary_framework.web.asgi.server import Server


class Gateway(Server):
    api = dep(LibraryApi)           # an application unit, answering /
    metrics = dep(Metrics)          # another, answering /metrics

    host = "0.0.0.0"
    port = 8010


async with Gateway():
    ...
```

The server registers a direct dependency as an application if it is callable and declares
a `path`. A callable strategy without a `path` remains an ordinary dependency.

| Phase | What `Server` does |
|---|---|
| `@start` | Binds the port and starts serving. Everything it depends on has started |
| `@stop` | Stops accepting connections and waits for requests in flight |

Applications and their dependencies, such as a database, follow the usual
[lifecycle ordering rules](../lifecycle.md).

With a target beyond `start`, the port may already be bound while `App` still waits for graph readiness.
Check readiness before announcing the address. When shutdown begins the server signals long-lived connections
to close, so a custom exit stage draining a WebSocket can finish before `@stop`.

- A port in use makes `start()` raise `OSError`, and what had started is reclaimed as usual.
- `port = 0` lets the system pick one. While serving, `server.port` is the actual port; after
  stopping it is 0 again, so a new instance asks for a new one.
- Two applications with the same `path` make `start()` raise `LifecycleError`.
- One application unit can be depended on by two `Server`s — a public port and an internal
  one, say — and is still a single instance.

## Custom ASGI Units

A unit that is callable and declares a `path` is an application unit; there is nothing to
inherit:

```python
class Metrics(Canary):
    registry = dep(Registry)

    path = "/metrics"

    async def __call__(self, scope, receive, send) -> None:
        await self.registry.asgi_app(scope, receive, send)
```

## Third-Party ASGI Applications {#external-app}

Setting `self.app` in an `@init` callback explicitly selects the ASGI application to serve.
The server then forwards all requests to this object. Use [`dispatch`](#dispatch) to include
other applications obtained through dependency injection.

### ASGI Lifespan Protocol {#lifespan}

The default is `lifespan="off"`. The dependency graph already manages the lifecycle of Canary
applications declared as dependencies. An application that initializes a pool or other resources
in its own lifespan callbacks needs startup and shutdown messages. The following definition
enables the protocol for a FastAPI application.

```python
from fastapi import FastAPI

from canary_framework import init
from canary_framework.web.asgi.server import Server


class Gateway(Server, lifespan="on"):
    @init
    def configure(self) -> None:
        self.app = FastAPI()
```

The server waits for application startup in `@start`. A startup failure triggers rollback of
the graph. During normal shutdown, the server waits for the application to exit in `@stop`.
Only `self.app` receives the messages. The `dispatch` callable handles lifespan messages
itself, without forwarding them to individual applications. A Canary application that is
already running under the dependency graph does not start a second time.

See [Integrating FastAPI](../fastapi.md#server) for an example of managing shared services
with the server and accessing them from endpoint methods.

## Path Dispatch { #dispatch }

A request goes to the application with the **longest matching prefix**, and prefixes match
whole segments: `/api` answers `/api` and `/api/...`, not `/apix`; `/` answers everything else.
With no match, HTTP gets a 404.

Each application receives the full path, including the prefix, and must include that prefix in its routes.

The automatic assembly uses `canary_framework.web.asgi.dispatch`; use it directly to assemble
by hand:

```python
from canary_framework.web.asgi import dispatch


class Gateway(Server):
    api = dep(LibraryApi)
    port = 8010

    @init
    def build(self) -> None:
        self.app = dispatch({"/legacy": legacy_app, "/": self.api})
```

## Uvicorn Configuration

Canary uses `target` to select the lifecycle stage. Other server options go to `uvicorn.Config`.
A subclass inherits any options it does not override.

```python
class Gateway(Server, timeout_graceful_shutdown=10, proxy_headers=True):
    api = dep(LibraryApi)
```

### HTTP/1.1 Keep-Alive

When `http` is omitted and uvicorn selects h11, Canary combines adjacent writes of the
headers and first body chunk up to a total of 16 KiB. If the chunk takes longer, the
headers go out on the next event loop turn. WebSocket upgrades use the original transport.
Set `http="h11"` explicitly to use uvicorn's stock implementation.

Each idle connection reuses its own timer. Incoming data invalidates the old deadline.
When both sides finish and there is no queued input, a new idle period starts. Uvicorn
handles pipelining, incomplete uploads and closing connections. `timeout_keep_alive`
controls the idle time between requests. `App` owns the execution budget during a request.

When the only root application uses the original `App` entry point with lifespan off,
`App` registers the connection directly. The server still provides an outer context
for third-party applications and subclasses overriding `__call__`. Both paths keep
separate cleanup boundaries for the handler, the response and application shutdown.

### Shutdown and Protocol Options

`timeout_graceful_shutdown` limits how long the server waits for requests in flight.
Without a timeout, a long-lived connection can delay the completion of `@stop` and
the release of dependencies such as a database.

Use class attributes for `host` and `port`. Passing `app`, `host`, `port`, `uds`, `fd`,
`reload`, or `workers` as class parameters raises `TypeError` at class definition time.
See [ASGI Lifespan Protocol](#lifespan) for the default behavior of `lifespan`.

`canary-framework[server]` installs `wsproto` as the default WebSocket implementation.
With websockets-sansio, [rejecting a handshake with an HTTP response](app.md#websocket)
can generate a spurious `ASGI callable returned without completing handshake.` log entry.
The `ws` class parameter selects an alternative implementation.

## Process Lifecycle {#process}

The process entry point handles shutdown signals. `Server` does not install signal
handlers. Deployments that require `--reload` or `--workers` can pass the
[application unit](app.md) directly to the Uvicorn command line.

Waiting only for a signal can leave the process alive after its listener exits. For example,
with `limit_max_requests=1` the listener can return normally after its first request. This Unix
entry point waits for a signal or [completion of this listener](../lifecycle.md#entry). Either
event takes the application out of `async with`.

```python
import asyncio
import signal

from canary_framework import entry_of


async def main() -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    signals = (signal.SIGINT, signal.SIGTERM)
    for sig in signals:
        loop.add_signal_handler(sig, stop.set)
    try:
        async with Gateway() as gateway:
            listener = asyncio.create_task(entry_of(gateway).wait())
            signal_received = asyncio.create_task(stop.wait())
            try:
                await asyncio.wait(
                    {listener, signal_received}, return_when=asyncio.FIRST_COMPLETED
                )
                if listener.done():
                    await listener
            finally:
                listener.cancel()
                signal_received.cancel()
                await asyncio.gather(listener, signal_received, return_exceptions=True)
    finally:
        for sig in signals:
            loop.remove_signal_handler(sig)
```

The `listener` variable holds the observer. Cancelling it leaves the actual listener for
the server's stop hook to close. A listener failure propagates through `await listener`.

A `Server` need not be the root. A daemon that also opens an admin port is one more
`dep(AdminServer)` on its root.

## Testing

```python
class TestGateway(Gateway):
    port = 0


async with running(TestGateway) as gateway, httpx.AsyncClient() as client:
    response = await client.get(f"http://127.0.0.1:{gateway.port}/api/readers/7")
```
