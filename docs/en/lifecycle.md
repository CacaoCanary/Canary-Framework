---
lab: lifecycle
---

# Lifecycle

If the cache fails to connect, do you close the database? Choose **Simulate failure**, then
drag the slider or use the arrow keys. Arrows show execution order in this phase. Yellow
marks work in progress, a check means ready, and a red cross signals failure.

<!-- canary-graph -->

This example assumes `Database` has already connected and has no other users. Actual I/O
determines which branch finishes first. `Service` waits for both branches to succeed and
exits before either dependency. [Run the failure example](#rollback).

## Phases

A phase is the name of one pass. The framework ships three:

```python
from canary_framework import init, start, stop
```

Each phase doubles as a decorator. Import the same phase object wherever units share a stage.

```python
class Database(Canary):
    @init
    def prepare(self) -> None: ...

    @start
    async def connect(self) -> None: ...

    @stop
    async def close(self) -> None: ...
```

One class may have several hooks in one phase; they run in definition order. One method may
belong to several phases. Hooks may be synchronous or `async def` — the framework decides
whether to await by looking at the return value, so a synchronous function returning a
coroutine works too.

## Entering: dependencies first {#entering}

`await unit.init()` enters `init` across the graph: dependencies first, then the unit's own
hooks.

```python
class Config(Canary): ...


class Database(Canary):
    config = dep(Config)


class Service(Canary):
    database = dep(Database)


await Service().init()      # Config -> Database -> Service
```

Three properties:

- **One unit runs one phase exactly once**, no matter how many units depend on it.
- **Independent units enter concurrently**, so elapsed time tracks the graph's critical path
  rather than the sum of all units.
- **Nothing runs until the graph checks out.** The dependency graph is built first, so a cycle,
  or a unit whose `@init` has not run before `start()`, is reported before any hook runs.

## The barrier

The return of `init()` is a barrier: every `@init` completes before any `@start` runs.

```
Config.init -> Database.init -> Service.init
          ↓ barrier
Config.start -> Database.start -> Service.start
```

This is what actually separates `@init` from `@start`. `@init` acquires nothing external, so a
failure during its pass over the graph needs no reclamation; `@start` acquires, so it has a
matching `@stop`.

Calling `start()` without `init()` raises:

```
LifecycleError: @init has not run, call init() before start()
```

## Readiness and completion {#entry}

A receiver expects one message. A sender can post as soon as the inbox exists. If the start hook
waits for that message, a sender that depends on the receiver never gets to start.

Return `Running(self.receive())` when the inbox is ready. Use `entry_of(receiver)` to observe completion. Notice when `closed` appears.

<!-- verify -->
```python title="entry.py"
import asyncio

from canary_framework import Canary, Running, entry_of, start, stop


class Receiver(Canary):
    @start
    def open(self) -> Running:
        self.inbox = asyncio.Queue()
        return Running(self.receive())

    async def receive(self) -> None:
        print("received", await self.inbox.get())

    @stop
    def close(self) -> None:
        print("closed")


async def main():
    receiver = Receiver()
    await receiver.init()
    await receiver.start()
    entry = entry_of(receiver)
    try:
        print("ready, done?", entry.done())
        receiver.inbox.put_nowait("hello")
        await entry.wait()
        print("done?", entry.done())
    finally:
        await receiver.stop()


asyncio.run(main())
```

```text title="python entry.py"
ready, done? False
received hello
done? True
closed
```

| Milestone | What happened |
|---|---|
| `await receiver.start()` returns | The root has brought the entire graph to its target. |
| `await entry.wait()` returns | Local work completed successfully. The unit still holds its resources. |
| `await receiver.stop()` returns | The entire graph has released its resources. |

A pool that simply opens connections in `@start` has an immediately completed entry. The pool
remains usable. For ongoing work, finish the subscription or listener handshake before handing
over a coroutine or an existing task. Only entry hooks with a matching leave phase can return `Running`.

With `async with`, use `entry_of(receiver)` to get the same result. It covers this unit's own tasks.
If the root simply declares `receiver = dep(Receiver)`, use `await entry_of(root.receiver).wait()`
to observe the receiver. The [server entry point](extensions/server.md#process) waits for a
signal or the listener to exit.

**Who is affected when one task exits?** Several hooks on the same unit can return `Running`.
Once any one ends, the unit stops admitting new contexts. Existing work can finish.
`wait()` waits for all local tasks. A direct dependent still starting checks again after its hooks
and rolls back if that work ended. Each stage barrier checks all work handed over so far. Once the graph is ready, the host decides how to respond to a task ending.

**How does shutdown work?** The unit waits for active contexts to drain. Leave hooks can request
a graceful shutdown and wait for acknowledgement. The core then cancels and joins any remaining
tasks before releasing dependencies. Use a separate `Context(receiver)` per message. Holding one
for the listener's whole lifetime can leave the stop hook waiting on the listener itself.

## Stopping

Only the root may stop the graph. A unit takes responsibility for cleanup before its first entry hook.
Shutdown seals admission, waits for in-flight acquisition and releases stages in reverse order.
Within a stage, consumers release before their dependencies. Existing contexts keep their dependencies
alive. Concurrent stops share cleanup. Stopping again is safe.

| When | Outcome |
|---|---|
| Before or just after initialization | End the instance without running `@stop` |
| During registration | Wait for acquisition, unregister, then release lower stages |
| Already finished | Run no more hooks |
| Called on a child or from a hook waiting for itself | Raise `LifecycleError` |

If the last task awaiting `stop()` is cancelled, draining continues. The loop exception
handler receives any subsequent shutdown failures once. If waiters remain, they receive
the errors instead. Later calls to `stop()` never replay old failures.

## Starting again {#starting-again}

Each instance runs once. After shutdown, startup failure or cancellation, construct a new root and
fresh replacements. See [startup retries](patterns.md).

## Failure

### Who gets a stop hook after partial startup? {#rollback}

Reduce the graph to `Service` and `Cache`. The cache allocates a buffer before its connection
fails. Which of `Service.shutdown` and `Cache.release` will run?

<!-- verify -->
```python title="rollback.py"
import asyncio

from canary_framework import Canary, dep, start, stop


class Cache(Canary):
    @start
    def connect(self):
        self.buffer = bytearray(16)
        print("cache: allocated")
        raise ConnectionError("offline")

    @stop
    def release(self):
        self.buffer = None
        print("cache: released")


class Service(Canary):
    cache = dep(Cache)

    @start
    def serve(self):
        print("service: started")

    @stop
    def shutdown(self):
        print("service: stopped")


async def main():
    try:
        async with Service():
            print("ready")
    except ConnectionError as exc:
        print("caller:", exc)


asyncio.run(main())
```

```text title="python rollback.py"
cache: allocated
cache: released
caller: offline
```

`Cache` began acquisition while `Service` was still waiting. Only the cache needs matching cleanup.
Independent branches may finish acquiring resources before the graph unwinds. Cancelling startup cancels
unfinished entry tasks.

A failure reached by multiple paths is reported once. A single startup failure propagates directly.
Multiple failures form an exception group. Rollback errors become notes on the original failure.
During normal shutdown, cleanup continues after a failed hook and raises an `ExceptionGroup` at the end.

## Custom phases {#custom-phases}

A process can publish its address after startup and withdraw it before closing its listener.

```python
from canary_framework import Canary, Phase, start

withdraw = Phase("withdraw")
publish = Phase("publish", after=start, leave=withdraw)


class Service(Canary, target=publish):
    @publish
    async def register(self): ...

    @withdraw
    async def unregister(self): ...
```

`target` declares a minimum readiness stage. Canary follows `after` to select the longest required chain.
Each stage runs dependencies first and the entire stage finishes before the next one starts.
Unrelated targets fail before the first hook. Hooks outside the chosen chain stay dormant.
`leave` releases resources on both success and failure. Business code decides when to commit or compensate.

See the [nested daemon and drain example](patterns.md#two-step-shutdown).

## Hosting

The framework knows nothing about shells. When the host takes an async context manager:

```python
@asynccontextmanager
async def lifespan(_app):
    async with Service():
        yield
```

When the host takes paired start/stop callbacks, hand it `service.init`, `service.start` and
`service.stop` directly.
