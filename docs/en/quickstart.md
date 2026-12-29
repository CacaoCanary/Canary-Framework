# Quick Start

Open an in-memory database, compute `6 × 7`, and close the connection. All you need is
Python 3.12 or newer. The program only constructs `UserService`. As you run it, look for
what creates the database and what closes it.

## Install

```bash
pip install canary-framework
```

The default install is equivalent to `[core]`. It uses only the standard library and includes
the [testing helpers](extensions/test.md) `running()` and `unit()`.

??? info "Which extra should I install?"
    | Extra | Use it to |
    | --- | --- |
    | `[config]` | Load [settings](extensions/config.md) from files and environment variables. |
    | `[app]` | Build an [ASGI application](extensions/app.md) with uploads and OpenAPI. |
    | `[server]` | Run an existing ASGI app with [Server](extensions/server.md). |
    | `[web]` | Use `app` and `server` together. |
    | `[all]` | Install every runtime feature, `web` plus `config`. |
    | `[docs]` | Build this documentation locally. |
    | `[test]` | Run core tests. |
    | `[dev]` | Install `all`, `test` and development tools. Add `docs` for documentation. |

    ```bash
    pip install "canary-framework[web]"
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
| Is this value valid after a restart? | `@init` | The graph retains initialization results across restarts. |
| Do I need to acquire the resource on every run? | `@start` | A closed connection needs replacing. |
| What happens if startup fails halfway? | `@stop` | Release only acquired resources and clear their handles. |

## Complete examples

[Canary-Framework-Example](https://github.com/CacaoCanary/Canary-Framework-Example) holds five
projects, deliberately different in shape. It is also checked out at `examples/` as a
submodule of this repository.

- **library** — a library management system with RAG: a request-driven HTTP API.
- **telemetry** — device telemetry and alerting: a long-running daemon on the core alone.
- **relay** — a store's edge relay: one process, two ports, several applications.
- **pipeline** — a statement import pipeline: HTTP and queue consumers in one process, with a
  two-step shutdown.
- **shop** — moving an existing FastAPI application onto Canary in two steps.

The projects with a web service write their HTTP layer twice — once as
[application units](extensions/app.md), once in plain FastAPI — over a single copy of the
business code.

```bash
git clone https://github.com/CacaoCanary/Canary-Framework-Example.git
cd Canary-Framework-Example/library
uv sync && uv run pytest && uv run python main.py
```

## Hosting

The framework knows nothing about shells. ASGI, a CLI or a message consumer all wire up the
same way:

```python
from contextlib import asynccontextmanager

from fastapi import FastAPI

service = UserService()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    async with service:
        yield


app = FastAPI(lifespan=lifespan)
```

More hosts, test doubles and retry: see [Patterns](patterns.md).
