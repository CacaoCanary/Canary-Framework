# Patterns

Common tasks, written with nothing but `Canary`, `dep()` and phases.

## Test doubles

Subclass the unit you replace, and provide the instance to the scope before the lifecycle
begins. Every `dep(Database)` in the graph then returns the double:

```python
import pytest

from canary_framework import scope_of


class FakeDatabase(Database):
    @start
    async def connect(self) -> None:
        self.rows: list[dict] = []

    @stop
    async def close(self) -> None: ...


@pytest.fixture
async def service():
    service = UserService()
    scope_of(service).provide(Database, FakeDatabase())
    async with service:
        yield service


async def test_register(service: UserService) -> None:
    await service.register("ada")
    assert service.database.rows == [{"name": "ada"}]
```

The double runs its own hooks and enters the dependencies its own class declares. See
[Units › Substitutes](canary.md#substitutes) for the rules.

## Choosing an implementation from configuration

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

## Several instances of one kind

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

A number known only at run time — "start N of them from configuration" — cannot be written
this way, because dependencies are declared on the class. Have one unit create and hold them in
its own `@start` instead.

## Hooks that fail halfway

If `@start` fails halfway, independent branches finish their current stage before cleanup starts.
The failed unit runs `@stop` before its dependencies do. Write `@stop` to release only what was actually acquired — above,
`pool` defaults to `None` for exactly this reason.

## Blocking work in hooks

Synchronous hooks run on the event loop. A slow one holds up every unit entering alongside it,
not just its dependents. Move blocking calls to a thread:

```python
class Index(Canary):
    @init
    async def build(self) -> None:
        self.index = await asyncio.to_thread(build_index, self.corpus.path)
```

Quick synchronous hooks — reading a setting, building a small object — are fine as they are.

## Bounding shutdown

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

## Shutting down in two steps {#two-step-shutdown}

A daemon rarely stops in one step: it first stops taking new work and finishes what is in
flight, and only then gives its resources back. `@stop` expresses the second half. The first
is a pair of phases of your own, left unit-first — the root closes the gate, then the units
below it drain:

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

`Host` declares only a dependency. The engine reads `Daemon`'s `serving` target and waits for all
`start` hooks before taking jobs. On exit `Daemon.refuse` closes the gate before `Worker.finish` drains.
Resources acquired in `start` remain available until every `drain` completes. Running `Daemon()`
directly gives the same order. A long-lived service should also remove completed jobs, handle errors and bound the wait.

## Hosting

The framework knows nothing about shells. Hosts that take an async context manager:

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

Hosts that take start and stop callbacks get the unit's methods:

```python
service = UserService()
scheduler.on_startup(service.init, service.start)
scheduler.on_shutdown(service.stop)
```

Scripts and CLIs:

```python
async def main() -> None:
    async with UserService() as service:
        await service.run_once()


asyncio.run(main())
```

## Starting a fresh graph

A failed instance is finished. To retry startup only, keep business operations outside the retry loop.

```python
for attempt in range(3):
    service = UserService()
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
