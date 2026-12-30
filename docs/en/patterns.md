# Application Lifecycle Management

The host determines when an application starts and stops. Units declare their resource requirements and lifecycle callbacks.
A standalone application's host is typically the entry point that calls `asyncio.run()`. A web server can signal startup and shutdown
through the ASGI lifespan protocol.

## Host Integration {#hosting}

A host that supports asynchronous context managers can enter a root unit for the lifetime of the application and make the resulting
instance available to request handlers. Construct a fresh root for each application run. See [FastAPI Integration](fastapi.md#lifespan).

For a host with separate callbacks, await `root.init()` followed by `root.start()` at startup and `root.stop()` at shutdown.
Use [`Context`](context.md) to register work that should complete before shutdown. Both integration models support
[rollback on startup failure](lifecycle.md#rollback).

## Selecting an Implementation Through Configuration

A unit decides for itself what it connects to. Read the configuration from a dependency and
pick the implementation in `@start`:

```python
import os


class Settings(Canary):
    @init
    def load(self) -> None:
        self.backend = os.environ.get("DB_BACKEND", "sqlite")
        self.url = os.environ.get("DB_URL", "app.db")


class Database(Canary):
    settings = dep(Settings)
    driver: Driver | None = None

    @start
    async def connect(self) -> None:
        match self.settings.backend:
            case "postgres":
                self.driver = PostgresDriver(self.settings.url)
            case "sqlite":
                self.driver = SqliteDriver(self.settings.url)
            case other:
                raise ValueError(f"unknown DB_BACKEND: {other}")
        await self.driver.open()

    @stop
    async def close(self) -> None:
        if self.driver is not None:
            await self.driver.close()
```

Everything else depends on `Database` and never learns which backend is behind it.

Construct the backends inside the hook rather than declaring each one with `dep()`:
dependencies are static, so every declared unit is brought up whether it is used or not.

### Selecting an Implementation in Tests {#test-doubles}

When the test already knows which implementation to use, it can register an instance
with `Scope.provide()` before initialization. This lets Canary use the declarations on the
replacement type when resolving the graph. In the preceding example, the choice of
driver occurs in `@start`, after the graph has been resolved. See
[Substituting Dependencies](extensions/test.md#clock) for an example of a test-local scope.

## Multiple Instances of a Common Base Class {#several-instances-of-one-kind}

A graph has one instance per **type**, and a subclass is another type. When you need a fixed
few instances of the same kind, write a subclass for each:

In this fragment, `open_pool` stands for your database driver's asynchronous pool factory.

```python
class Database(Canary):
    dsn = "postgresql://primary/app"
    pool = None

    @start
    async def connect(self) -> None:
        self.pool = await open_pool(self.dsn)

    @stop
    async def close(self) -> None:
        if self.pool is not None:
            await self.pool.close()
            self.pool = None


class Replica(Database):
    dsn = "postgresql://replica/app"


class ReportService(Canary):
    primary = dep(Database)
    replica = dep(Replica)
```

`Database` and `Replica` are two units: one instance each, each running the hooks it inherits,
each reclaimed on its own.

### A Variable Number of Resources {#dynamic}

When configuration determines the number of connection pools at runtime, a unit can manage them with `AsyncExitStack` from the standard library.
This example represents each pool by a region name and simulates a failure while opening the third pool.

<!-- verify -->
```python title="pools.py"
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager

from canary_framework import Canary, start, stop


@asynccontextmanager
async def open_pool(name):
    if name == "west":
        raise ConnectionError(name)
    print("open", name)
    try:
        yield name
    finally:
        print("close", name)


class Pools(Canary):
    def __init__(self):
        self.stack = AsyncExitStack()
        self.pools = {}

    @start
    async def connect(self):
        for name in ("north", "south", "west"):
            self.pools[name] = await self.stack.enter_async_context(open_pool(name))

    @stop
    async def close(self):
        await self.stack.aclose()


async def main():
    try:
        async with Pools():
            print("ready")
    except ConnectionError as exc:
        print("failed", exc)


asyncio.run(main())
```

```text title="python pools.py"
open north
open south
close south
close north
failed west
```

Since the startup callback of `Pools` has begun, `@stop` invokes `aclose()`.
The stack holds the two successfully entered managers and releases them in reverse acquisition order.
A manager that fails during entry is responsible for cleaning up resources it has yet to transfer to the stack.

## Blocking Operations in Callbacks {#blocking-work-in-hooks}

Synchronous hooks run on the event loop. A slow one holds up every unit entering alongside it,
not just its dependents. Move blocking calls to a thread:

```python
class Index(Canary):
    corpus = dep(Corpus)

    @init
    async def build(self) -> None:
        self.index = await asyncio.to_thread(build_index, self.corpus.path)
```

Quick synchronous hooks — reading a setting, building a small object — are fine as they are.

## Shutdown Timeouts {#shutdown-timeout}

`stop()` waits for every `@stop` — dependents first, independent units concurrently — and for
any `start()` still in flight. To give shutdown a deadline, wrap it in `asyncio.timeout`:

```python
try:
    async with asyncio.timeout(10):
        await service.stop()
except TimeoutError:
    log.warning("shutdown timed out")
```

A deadline on the shutdown initiator interrupts active exit hooks. Cleanup continues. Calling `stop()` again joins the same cleanup.

## Phased Shutdown {#two-step-shutdown}

Some applications must stop accepting jobs, wait for submitted work to finish, and then release the underlying resources.
A `serving` phase following `start` can use a corresponding `drain` phase to stop admission and await outstanding jobs.

<!-- verify -->
```python title="shutdown.py"
import asyncio

from canary_framework import Canary, Phase, dep, start, stop

drain = Phase("drain")
serving = Phase("serving", after=start, leave=drain)


class Worker(Canary):
    @start
    def prepare(self):
        self.pending = []

    @drain
    async def finish(self):
        await asyncio.gather(*self.pending)
        print("worker drained")

    @stop
    def close(self):
        print("worker stopped")


class Daemon(Canary, target=serving):
    worker = dep(Worker)

    @serving
    def accept(self):
        self.accepting = True

    def submit(self, job):
        if self.accepting:
            self.worker.pending.append(asyncio.create_task(job()))

    @drain
    def refuse(self):
        self.accepting = False
        print("gate closed")


class Host(Canary):
    daemon = dep(Daemon)


async def main():
    async with Host() as host:
        host.daemon.submit(lambda: asyncio.sleep(0.01))
        print("job accepted")


asyncio.run(main())
```

```text title="python shutdown.py"
job accepted
gate closed
worker drained
worker stopped
```

The `target=serving` declaration on `Daemon` applies even when `Host` drives the graph. Canary enters `serving` after every unit has completed `start`.
On exit, `Daemon.refuse()` stops accepting jobs before `Worker.finish()` waits for submitted tasks.
Resources acquired during `start` remain available until `drain` completes. A long-running service should also remove completed tasks and handle failures and timeouts.

## Startup Retries {#retry}

If the application permits retries for transient connection failures, create a fresh root for each attempt.
In this example, `Service` represents the application entry point and `serve()` its request loop.
Keeping the loop outside the retry logic prevents a business exception from repeating committed operations.

```python
for attempt in range(3):
    service = Service()
    try:
        await service.init()
        await service.start()
    except ConnectionError:
        if attempt == 2:
            raise
        await asyncio.sleep(2**attempt)
    else:
        break

try:
    await serve(service)
finally:
    await service.stop()
```
