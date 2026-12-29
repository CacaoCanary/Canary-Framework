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

They are both the decorators that mark hooks and the arguments to `enter()` and `leave()`.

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
LifecycleError: Config: @init has not run, call it before @start
```

It names the first unit along the dependencies whose `@init` has not run, which need not be
the one you called.

## Readiness and completion {#entry}

A receiver expects one message. A sender can post as soon as the inbox exists. If the start hook
waits for that message, a sender that depends on the receiver never gets to start.

Return `Running(self.receive())` once the inbox is ready. `enter()` returns an `Entry` for this
round while the receiver keeps waiting. Look for the point where `closed` appears.

<!-- verify -->
```python title="entry.py"
import asyncio

from canary_framework import Canary, Running, enter, start, stop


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
    entry = await enter(receiver, start)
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
| `await enter(receiver, start)` returns | The unit's entry hooks succeeded. Dependents may start. |
| `await entry.wait()` returns | This round of local work completed successfully. The unit still holds its resources. |
| `await receiver.stop()` returns | The receiver and any unused dependencies have released their resources. |

A pool that simply opens connections in `@start` has an immediately completed entry. The pool
remains usable. For ongoing work, finish the subscription or listener handshake before handing
over a coroutine or an existing task. Only entry hooks with a matching leave phase can return `Running`.

With `async with`, use `entry_of(receiver)` to get the same result. It covers this unit's own tasks.
If the root simply declares `receiver = dep(Receiver)`, use `await entry_of(root.receiver).wait()`
to observe the receiver. The [server entry point](extensions/server.md#process) waits for a
signal or the listener to exit.

**Who is affected when one task exits?** Several hooks on the same unit can return `Running`.
Once any one ends, the unit's `start` phase stops admitting new contexts. Existing work can finish.
`wait()` waits for all local tasks. A direct dependent still starting checks again after its hooks
and rolls back if that work ended. The host chooses how already started dependents respond.

**How does shutdown work?** The unit waits for active contexts to drain. Leave hooks can request
a graceful shutdown and wait for acknowledgement. The core then cancels and joins any remaining
tasks before releasing dependencies. Use a separate `Context(receiver)` per message. Holding one
for the listener's whole lifetime can leave the stop hook waiting on the listener itself.

## Stopping

A unit holds what `@start` acquired from the moment its `@start` **begins**, not when it
completes — so a unit that fails halfway is reclaimed too.

`stop()` is the single reclamation path. It stops the unit unless something still uses it, then
tries each of its dependencies the same way:

| When called | Behaviour |
|---|---|
| Never started | Nothing to stop; its dependencies are still tried |
| Only `init()` ran | Nothing entered `@start`, no-op |
| After a normal start | Stops the unit, then the dependencies nothing else uses |
| Still in use — a dependent is starting, running or stopping | Skips the unit, no error; its dependencies are still tried |
| `start()` still running | Waits for it to finish, then decides |
| Called again | Nothing left, no-op |

A dependency shared by several units stops once the last of them has stopped. See
[Units › `stop()` is a unit action](canary.md#stop-is-a-unit-action) for examples.

Because `stop()` waits for an in-flight `start()`, do not call it from inside a `@start` hook of
the same graph: it would wait for itself. To bound shutdown, wrap the call in `asyncio.timeout`.

## Starting again

Reclamation also undoes the record of `start` for each unit it reclaims, so a stopped graph
can start again. `@init` has no reclamation phase, so its record stays and it does not run a
second time:

```python
async with service:     # init, start, stop
    ...
async with service:     # start, stop
    ...
```

So whatever must be given back on stop and acquired again on restart — connections, ports,
background tasks — belongs in `@start` and `@stop`; `@init` is for what needs doing once per
scope.

A phase declared with `after=start` is undone along with `start`, and has to be entered
again after the restart. Only the record is undone: `stop()` does not run that phase's own
leave hooks. To run them, `leave()` the phase before `stop()`; see
[Patterns › Shutting down in two steps](patterns.md#two-step-shutdown).

A failed `start()` has already released what it acquired (see below), so retrying is simply
calling it again. The units that attempt started have all been stopped, so the retry starts
them again; a unit something else still uses was not reclaimed and is not run twice:

```python
try:
    await service.start()
except ConnectionError:
    await service.start()    # the failed attempt already cleaned up after itself
```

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

The cache entered its startup hook, so it must release the buffer. The service was waiting
and never reached its own startup hook. Its stop hook is skipped. By the time the caller
sees `ConnectionError`, cleanup is complete. This is where a retry can begin.

**Startup failure.** `start()` cleans up after itself:

- a unit whose `@start` raises runs its own `@stop` at once;
- units that depend on it do not start, and release the dependencies they were waiting on;
- units starting alongside it are not cancelled — they finish, then are released if nothing
  else uses them.

When `start()` raises, everything it brought up has been stopped, except what other running
units still use. With `X → A, B`, `A → C`, `B → C` and `B` failing:

```
C.start → A.start → B.start ✗ → B.stop → A.stop → C.stop → start() raises B's error
```

Errors raised by `@stop` during this rollback are attached as notes on the original exception.
If the caller cancels `start()`, the same rollback runs before the cancellation propagates; a
cancellation cannot carry `@stop` errors, so they go to the event loop's exception handler.

**Several units failing at once.** A failure does not cancel other units. When several fail,
the failures are combined into one `ExceptionGroup`; a lone failure is re-raised as-is, and one
failure reached through several paths is reported once.

**Reclamation failure.** One failing `@stop` does not abort the pass; the remaining units are
reclaimed and everything is raised at the end as one `ExceptionGroup`, even for a single error:

```
ExceptionGroup: 1 error(s) while leaving @start
  RuntimeError: could not close
    raised by Database.close
```

## Custom phases

`Phase` is public, and adding a phase requires no registration. `Canary`'s methods are thin
wrappers over two functions — `unit.start()` is `enter(unit, start)`, `unit.stop()` is
`leave(unit, start)` — so a phase of your own uses them directly:

```python
from canary_framework import Phase, enter, init, leave

rollback = Phase("rollback")
migrate = Phase("migrate", after=init, leave=rollback)


class Schema(Canary):
    @migrate
    async def apply(self) -> None: ...

    @rollback
    async def revert(self) -> None: ...


await unit.init()
await enter(unit, migrate)      # runs @migrate, dependencies first
await leave(unit, migrate)      # runs @rollback, the unit first
```

`after` declares a predecessor: entering a phase whose predecessor has not been entered raises
`LifecycleError` instead of silently skipping it.

`leave` names the phase whose hooks run when this one is left, exactly as `stop` for `start`:
`leave()` runs them with the same rules as `stop()`, and a unit whose `@migrate` fails runs its
`@rollback` at once.

## Hosting

The framework knows nothing about shells. When the host takes an async context manager:

```python
@asynccontextmanager
async def lifespan(_app):
    async with service:
        yield
```

When the host takes paired start/stop callbacks, hand it `service.init`, `service.start` and
`service.stop` directly.
