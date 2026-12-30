# Quick Start

Open an in-memory database, compute `6 × 7`, and close the connection. All you need is
Python 3.12 or newer. The program only constructs `UserService`. As you run it, look for
what creates the database and what closes it.

## Install

```bash
pip install canary-framework
```

Upgrading an existing project? Check the [1.x → 2.0 migration guide](whats-new.md). A stopped instance cannot be restarted.

The default install is equivalent to `[core]`. It uses only the standard library and includes
the [testing helpers](extensions/test.md) `running()` and `unit()`.

??? info "Which extra should I install?"
    To run the examples from a source checkout, run `pip install .` in the repository root. Keep the extras when installing locally, as in `pip install ".[web,cloud]"`.

    | Extra | Use it to |
    | --- | --- |
    | `[config]` | Load [settings](extensions/config.md) from files and environment variables. |
    | `[app]` | Build an [ASGI application](extensions/app.md) with uploads and OpenAPI. |
    | `[server]` | Run an existing ASGI app with [Server](extensions/server.md). |
    | `[web]` | Serve incoming requests with `app` and `server`. |
    | `[cloud]` | Make [outbound HTTP calls](extensions/client.md) without ASGI. |
    | `[all]` | Install every runtime feature, including `web`, `cloud` and `config`. |
    | `[docs]` | Build this documentation locally. |
    | `[test]` | Run core tests. |
    | `[dev]` | Install `all`, `test` and development tools. Add `docs` for documentation. |

    Combine extras as needed. Use `[web,cloud]` to run a server and call peers, or
    `[app,cloud]` for the ASGI app and client alone. Try the [gateway example](extensions/client.md#gateway).

    ```bash
    pip install "canary-framework[web,cloud]"
    pip install "canary-framework[dev,docs]"
    ```

## Your first unit

Save the whole block as `main.py` and run `python main.py`. Read from the `async with` at
the bottom. Follow `UserService.database = dep(Database)` to `Database` and from there to `Config`.

<!-- verify -->
```python title="main.py"
import asyncio
import sqlite3

from canary_framework import Canary, dep, init, start, stop


class Config(Canary):
    @init
    def load(self):
        self.path = ":memory:"
        print("1  config loaded")


class Database(Canary):
    config = dep(Config)
    conn = None

    @start
    def connect(self):
        self.conn = sqlite3.connect(self.config.path)
        print("2  database opened")

    @stop
    def close(self):
        if self.conn is not None:
            self.conn.close()
            self.conn = None
            print("4  database closed")


class UserService(Canary):
    database = dep(Database)

    def answer(self):
        row = self.database.conn.execute("SELECT 6 * 7").fetchone()
        return row[0]


async def main():
    async with UserService() as service:
        print("3  answer =", service.answer())


asyncio.run(main())
```

```text title="python main.py"
1  config loaded
2  database opened
3  answer = 42
4  database closed
```

## Declare dependencies

`dep(Config)` asks Canary for the `Config` instance in this scope. You choose the name
`config`. Another unit can call it `settings` and still receive [the same object](dependency-injection.md#sharing).

## Run it

Follow the numbered lines in the output.

1. `@init` sets the path. Every unit in this graph must finish initialization before any connection opens.
2. `@start` opens the database using the path written in step one.
3. The body of `async with` can now query the open connection.
4. When the block ends, `UserService` exits first, followed by `Database`. Closing the connection discards the in-memory database.

??? question "If you remove the 7 from SELECT, will the connection leak?"
    Change the SQL to `"SELECT 6 *"`. Line 3 disappears and SQLite raises `OperationalError`.
    You still get line 4. Now make `sqlite3.connect` raise. Canary still calls `close`,
    but `conn` is `None`. The guard avoids trying to close a connection you never acquired.

!!! note "Why synchronous SQLite?"
    An in-memory query keeps the example within the standard library. Synchronous hooks occupy
    the event loop thread. For longer I/O, use an asynchronous driver and await connection and
    cleanup inside `async def` hooks.

## The four actions

When the host controls timing, split construction, initialization, startup and shutdown.
Replace `main` in the program above with this function.

```python
async def main():
    service = UserService()
    await service.init()
    await service.start()
    try:
        print("3  answer =", service.answer())
    finally:
        await service.stop()
```

A failed `start()` handles its own rollback. After successful startup, `finally` ensures
cleanup if your query raises. Skipping `init()` raises `LifecycleError`.
[Step through a rollback](lifecycle.md#rollback).

## What belongs in which phase

| Ask yourself | Where | Why |
| --- | --- | --- |
| Do I only need default values? | No-argument construction | Dependencies are still unavailable. |
| When do I load settings? | `@init` | Every fresh graph initializes its dependencies. |
| Do I need to acquire the resource on every run? | `@start` | A closed connection needs replacing. |
| What happens if startup fails halfway? | `@stop` | Release only acquired resources and clear their handles. |

## How to split a growing project {#layout}

The three units above fit in `main.py`. Split the files when the HTTP interface, checkout rules
and billing client need independent tests. For an order service that calls a payment provider,
install `canary-framework[web,cloud]`. One possible layout follows.

```text
pyproject.toml
orders/
├── __init__.py
├── __main__.py
├── app.py
├── config.py
├── api/
│   ├── __init__.py
│   └── orders.py
├── services/
│   ├── __init__.py
│   └── checkout.py
└── client/
    ├── __init__.py
    └── billing.py
tests/
├── test_checkout.py
└── test_orders.py
```

Follow one order through the files.

1. `app.py` wires `Gateway(Server) → OrdersApp(App) → OrdersApi(Router)` with `dep()`.
   Put settings in `config.py`. Each consumer declares its own dependency on them.
2. `OrdersApi` in `api/orders.py` validates inputs and declares `checkout = dep(Checkout)`.
   Keep paths, request headers and HTTP errors here.
3. `services/checkout.py` decides when to charge and declares `billing = dep(Billing)`.
   Keep `Billing(Client)`, its URL and credentials in `client/billing.py`.
   [Replace it](patterns.md#test-doubles) to test checkout rules without opening a port.

The entry point is where you configure [logging](logging.md), start the root and wait for
the server to stop. Once `Gateway` is assembled, use this entry point and run `python -m orders`
from the directory containing `pyproject.toml`.

```python title="orders/__main__.py"
import asyncio
import logging

from canary_framework import entry_of
from orders.app import Gateway


async def main():
    logging.basicConfig()
    logging.getLogger("canary_framework").setLevel(logging.INFO)
    async with Gateway() as server:
        await entry_of(server).wait()


if __name__ == "__main__":
    asyncio.run(main())
```

Canary follows `dep()` declarations without scanning folders. Skip `client/` if there is no upstream.
For an external ASGI server, expose `app = OrdersApp()` in `app.py` and let
[lifespan](extensions/app.md) manage it. You can then omit `Gateway` and this entry point.

## Hosting

The framework knows nothing about shells. ASGI, a CLI or a message consumer all wire up the
same way:

```python
from contextlib import asynccontextmanager

from fastapi import FastAPI


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with UserService() as service:
        app.state.service = service
        yield


app = FastAPI(lifespan=lifespan)
```

More hosts, test doubles and retry: see [Patterns](patterns.md).
