---
lab: lifecycle
---

# Lifecycle

Canary distinguishes initialization, startup, and shutdown. An application drives the lifecycle through asynchronous
methods on the root unit. Individual units participate through lifecycle callbacks. These callbacks have the same semantics
whether a unit runs as a root or as a dependency. See [Lifecycle Methods and Callbacks](canary.md#hooks).

## Lifecycle Callbacks {#entering}

`init`, `start`, and `stop` are predefined `Phase` objects. A phase used as a decorator designates a method as a callback for that phase.

| Callback | Invocation condition | Typical use |
| --- | --- | --- |
| `@init` | The unit's direct dependencies have completed initialization | Validate configuration, compile routes, or build an in-memory index |
| `@start` | All units have initialized and this unit's dependencies have started | Open connections or start a listener |
| `@stop` | The corresponding startup phase has begun and consumers have left it | Stop listening or close connections |

Callbacks on the same class for a given phase run in definition order. A method can carry several phase markers.
Canary awaits an awaitable return value. Synchronous callbacks run on the event loop thread, so avoid [blocking operations](patterns.md#blocking-work-in-hooks) in them.

### Dependency Order and Phase Order

The following diagram illustrates a service with two dependencies, `Database` and `Cache`, both of which depend on `Config`.
It shows the order for normal shutdown and for a failure during startup.

<!-- canary-graph -->

Each unit participates in a phase once. After `Config` completes the current phase, both independent branches can run concurrently.
`Service` waits for both branches to complete the phase. On exit, `Service` releases its resources before either branch, and `Config` leaves last.
There is no ordering guarantee between the two branches.

The transition between phases imposes an additional constraint. Every unit must complete `init` before any `start` callback can run.
For example, invalid cache settings prevent the data source from opening a connection even if its own configuration is valid.

!!! important "Resources during initialization"
    `init` has no corresponding leave phase. Acquire long-lived resources in `@start` and release them in `@stop`.
    Resources used only for initialization can be managed with `with` or `async with` inside the `@init` method.

## Driving the Lifecycle

`async with root` invokes `init()` followed by `start()` on entry and `stop()` on exit.
A host with separate startup and shutdown events can invoke these methods explicitly.

```python
async def run(root, serve):
    await root.init()
    await root.start()
    try:
        await serve(root)
    finally:
        await root.stop()
```

Calling `start()` before initialization completes raises a `LifecycleError`. The `finally` block handles shutdown after successful startup.
If `start()` itself fails, Canary completes rollback before propagating the exception.

## Startup Failure and Rollback {#rollback}

Canary registers the corresponding cleanup operation before invoking the first startup callback of a unit.
Consequently, a unit whose startup callback only partially completed still receives its exit callback.
A unit prevented from starting by a failed dependency has no corresponding cleanup operation.

The following example uses `Scope.phase_results()` to retrieve the startup and exit outcomes of each unit.

<!-- verify -->
```python title="rollback.py"
import asyncio

from canary_framework import Canary, dep, scope_of, start, stop


class Config(Canary):
    pass


class Database(Canary):
    config = dep(Config)

    @start
    async def connect(self):
        await asyncio.sleep(0)
        self.connected = True

    @stop
    def close(self):
        self.connected = False


class Cache(Canary):
    config = dep(Config)

    @start
    def connect(self):
        self.buffer = bytearray(16)
        raise ConnectionError("cache offline")

    @stop
    def release(self):
        self.buffer = None


class Service(Canary):
    db = dep(Database)
    cache = dep(Cache)


async def main():
    service = Service()
    try:
        async with service:
            print("ready")
    except ConnectionError as exc:
        print(exc)
        print("connected:", service.db.connected)
        print("buffer:", service.cache.buffer)
        for unit, phase, result in scope_of(service).phase_results():
            if phase == "start":
                print(unit.__name__, result["enter_result"], result["leave_result"])


asyncio.run(main())
```

```text title="python rollback.py"
cache offline
connected: False
buffer: None
Config ok ok
Database ok ok
Cache failed ok
Service blocked None
```

`Cache` has an entry outcome of `failed` and a leave outcome of `ok`. Its `release()` method freed the buffer allocated before the exception.
The entry outcome of `blocked` for `Service` indicates that its dependencies prevented startup. Its leave outcome is `None`.

`Database` belongs to an independent branch. When a branch raises an ordinary exception, Canary lets independent branches complete
the current phase before starting cleanup. A connection timeout can therefore affect how soon the caller receives a startup error.
Phase records are grouped by unit. Their sequence does not establish the completion order of concurrent operations.

### Exception Propagation {#errors}

| Where it fails | What the caller sees |
| --- | --- |
| `@init` or `@start` | A single error propagates directly. The same error reached along multiple paths counts once. Independent errors form an exception group. |
| Cleanup during rollback | The startup error remains primary with cleanup errors in `__notes__`. |
| Both the `async with` body and a leave hook | The body exception carries a note about the ordinary shutdown error. |
| A leave hook on normal exit | Cleanup continues, then raises an `ExceptionGroup` even for one ordinary error. |

Cancelling the task driving startup cancels unfinished entry tasks. Canary waits for them before releasing partially acquired resources.
Rollback here means releasing resources. A [business transaction](extensions/injection.md#transactions) determines whether database writes stand.

## Readiness and Task Completion {#entry}

For a component such as a message listener, successful startup means that the component can accept work.
The task processing messages can continue until shutdown. Awaiting the receive loop in a startup callback would prevent
dependent units from starting.

Once subscription, binding, or other readiness requirements are satisfied, an entry callback can return `Running` to transfer a coroutine
or an existing task to the framework. `entry_of()` returns an `Entry` for observing completion on a particular unit and phase.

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

### Effects of Task Completion

Several callbacks on a unit can each return `Running`. When any one task finishes, the unit stops accepting new contexts.
Existing executions can finish. `Entry.wait()` waits for all tasks submitted by the unit in that phase.
Cancelling a waiter leaves those tasks running.

During startup, Canary checks ongoing tasks after a direct dependent's callbacks return and at each phase boundary.
Premature termination causes startup to roll back. Once the application is ready, the host decides whether task completion should initiate shutdown.

## Application Shutdown {#stopping}

The root's `stop()` method first prevents new execution contexts from entering and waits for phase operations already in progress.
Canary invokes leave callbacks in reverse phase order. Within a phase, each unit waits for its consumers to leave and then
for its own [execution contexts](context.md) to finish.

Leave callbacks can request orderly termination of ongoing tasks. Canary then cancels and awaits remaining tasks before releasing dependencies.
A message listener typically enters a separate `Context` for each message. Holding a context across the entire receive loop can cause a deadlock
if the loop depends on a leave callback to signal termination.

Concurrent calls to `stop()` share a cleanup operation. Subsequent calls neither invoke callbacks again nor replay earlier failures.
If the last waiter is cancelled, the event loop exception handler receives any subsequent cleanup errors. See [Shutdown Timeouts](patterns.md#shutdown-timeout).

### Starting Another Run {#starting-again}

A root instance supports a single run. After shutdown, startup failure, or cancellation, construct a new root and new replacement instances.
See [Startup Retries](patterns.md#retry) for separating retries from business operations.

## Custom Phases {#custom-phases}

An application can define additional phases with `Phase`. For example, service registration requires a listener to start before
the service publishes its address. During shutdown, the service should withdraw the address before closing the listener.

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

`after` specifies the predecessor of an entry phase. `leave` specifies its corresponding exit phase for both normal shutdown and partial startup.
`target=publish` declares the minimum readiness requirement for the unit. This requirement remains in effect when another application
embeds `Service` as a dependency. Decorating a method with `@publish` alone does not select the phase.

Canary selects the shortest chain of phases that satisfies every target in the graph.
Incompatible targets on separate predecessor chains result in a `DeclarationError` before initialization callbacks run.
Modules referring to the same phase should import the same `Phase` instance.
For a complete example, see [Phased Shutdown](patterns.md#two-step-shutdown).
