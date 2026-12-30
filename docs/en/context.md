# Execution Contexts

A `canary_framework.Context` represents the lifetime of one execution. An application can associate values with an execution,
manage borrowed resources, and allow work in progress to finish during shutdown. An HTTP request, the processing of a message,
or a batch job can each constitute an execution.

`Scope` and `Context` manage state with different lifetimes. For example, several jobs can share a connection pool.
The scope holds the pool unit, and each job's execution context returns the connection borrowed by that job.
Creating a context does not instantiate a new set of units.

## Associating an Execution with a Unit

Entering `Context(worker)` registers an execution on `worker`. A unit must be ready and accepting work for a new execution to enter.
In the following example, `Worker` depends on `Pool`. The context manager's `finally` clause represents returning a connection.

<!-- verify -->
```python title="context.py"
import asyncio
from contextlib import contextmanager

from canary_framework import Canary, Context, Key, dep, stop

label = Key[str]()


class Pool(Canary):
    @contextmanager
    def borrow(self):
        try:
            yield
        finally:
            print("returned")

    @stop
    def close(self):
        print("pool closed")


class Worker(Canary):
    pool = dep(Pool)


async def main():
    async with Worker() as worker:
        async with Context(worker) as job:
            job.bind(label, "import")
            await job.enter(worker.pool.borrow())
            async with job.child() as step:
                step.bind(label, "row 42")
                print(step.get(label))
            print(job.get(label))

            closing = asyncio.create_task(worker.stop())
            await asyncio.sleep(0)
            print("stopped?", closing.done())
        await closing


asyncio.run(main())
```

```text title="python context.py"
row 42
import
stopped? False
returned
pool closed
```

A separate task initiates shutdown with `worker.stop()`. The result `stopped? False` indicates that shutdown is waiting for a registered execution.
When `job` exits, the connection is returned before the pool can close. The declared dependency order extends this guarantee to shared resources.

!!! warning "Waiting for shutdown within a context"
    Awaiting `worker.stop()` from within `Context(worker)` would require the current task to wait for its own exit.
    Canary raises a `LifecycleError`. Scheduling shutdown in another task and awaiting it inside the original context can still deadlock.
    Wait for shutdown after leaving the context.

## Value Bindings and Resource Management

| Need | Expression | Lifetime |
|---|---|---|
| Shared pool | `pool = dep(Pool)` | One instance per type in the graph, started and stopped with its unit |
| Borrowed connection | `await job.enter(pool.borrow())` | Returned in reverse acquisition order in the same task |
| Job label | `job.bind(label, value)` | Children can read and locally override the value |
| Use another independent unit | `async with job.child(other)` | Keeps the parent and the running `other` unit alive |
| Host without a graph | `async with Context()` | Independent root with its own bindings and resources |

`Key[T]()` uses object identity. Declare it once and share the key. A missing `get(key)` returns
`None`. An explicit binding to `None` shadows an inherited value. `Context.current()` returns
the innermost active execution or `None` outside one. Roots are isolated. Enter each context once.

A host explicitly enters `Context(unit)` for a message, job or command. Ordinary method calls
create no boundary. Only a running unit accepting new work can be entered. Admission registers
one use on the entry unit. Existing dependency edges protect its pool. Tests can combine
`running(Worker)` with `Context(worker)` in the same way.

## Concurrency and Failure

- Only the entering task can bind values, acquire resources or exit. Child tasks and
  `asyncio.to_thread` can read inherited bindings. Reading never extends the lifetime.
  Calling `get()` on a closed context raises an error.
- Enter `job.child()` inside each concurrent task. A parent waits for children that have
  entered. Creating a coroutine or copying context variables does not register a child.
  Use `asyncio.TaskGroup` to finish the tasks inside the parent and propagate their failures.
- Children finish first. Resources then exit in reverse order. Keep synchronous managers
  nonblocking. Every manager sees the original failure or cancellation. Further cleanup
  errors become notes on that exception. If a commit fails after successful work, the
  remaining managers and the caller see the commit failure.

### Child Contexts and Task Ownership {#children}

An `asyncio` task inherits a copy of the current context variables and can retrieve the parent context through `Context.current()`.
Only the task that entered the context can change its bindings. Concurrent operations that need their own bindings can enter child contexts in their respective tasks.

<!-- verify -->
```python title="children.py"
import asyncio

from canary_framework import Context, Key, LifecycleError

region = Key[str]()


async def prepare(job, name):
    parent = Context.current()
    assert parent is job
    error = None
    try:
        parent.bind(region, name)
    except LifecycleError as exc:
        error = type(exc).__name__
    async with job.child() as local:
        local.bind(region, name)
        await asyncio.sleep(0)
        return error, local.get(region)


async def main():
    async with Context() as job:
        job.bind(region, "central")
        async with asyncio.TaskGroup() as group:
            north = group.create_task(prepare(job, "north"))
            south = group.create_task(prepare(job, "south"))
        print(north.result())
        print(south.result())
        print("parent", job.get(region))


asyncio.run(main())
```

```text title="python children.py"
('LifecycleError', 'north')
('LifecycleError', 'south')
parent central
```

Both attempts to update the parent raise a `LifecycleError`. After entering `job.child()`, each task can bind its own value to the same key.
The value of `region` in the parent remains `"central"`.

`TaskGroup` waits for tasks and propagates errors. `Context` waits for child contexts that have already entered to release resources.
Scheduling can delay entry into a child context after task creation. Placing the task group inside the parent context keeps the parent active during that interval.

### Cancellation During Release

Managers enter and exit in the owning task. For example, a `ContextVar` token must be reset
in the original context. If cancellation interrupts `__aexit__`, Canary annotates the exception
and continues unwinding outer managers. It never retries a possible commit. Cancellation alone
cannot tell you whether that commit took effect.

When a driver allows another task to return a lease, the manager can wait for the return to
finish before propagating cancellation. Cancelling `asyncio.wait` leaves the work intact.
A single `shield` would let the outer scope exit while work was still running.

<!-- verify -->
```python title="return_lease.py"
import asyncio
from contextlib import asynccontextmanager

from canary_framework import Canary, Context, stop


class Pool(Canary):
    @stop
    def close(self):
        print("pool closed")


async def put_back():
    await asyncio.sleep(0)
    print("returned")


@asynccontextmanager
async def lease():
    try:
        yield
    finally:
        work = asyncio.create_task(put_back())
        cancelled = None
        while not work.done():
            try:
                await asyncio.wait([work])
            except asyncio.CancelledError as exc:
                cancelled = exc
        work.result()
        if cancelled is not None:
            raise cancelled


async def request(pool):
    async with Context(pool) as ctx:
        await ctx.enter(lease())
        asyncio.get_running_loop().call_soon(asyncio.current_task().cancel)


async def main():
    async with Pool() as pool:
        try:
            await asyncio.create_task(request(pool))
        except asyncio.CancelledError:
            print("cancelled")


asyncio.run(main())
```

```text title="python return_lease.py"
returned
cancelled
pool closed
```

A failed return surfaces through `work.result()`. Set a driver timeout and discard a broken
connection. Task-affine drivers need their own cancellation and failure handling.

## Execution Contexts in Web Applications

`App` registers the entire HTTP request or WebSocket connection. HTTP handling enters
`request`, then `call`. The call ends before sending the response. The request ends after
streaming finishes. Put a transaction that must commit before sending in `call` and a
streaming cursor in `request`. Error handlers get a fresh pair inheriting connection data
such as the request ID. Both WebSocket lifetimes cover the message loop.

See [request injection](extensions/injection.md) and [observability](extensions/observability.md).

## Execution Budgets

`budget` is a finite, non-negative duration in seconds starting on entry. An independent root
is unbounded by default. A child inherits its parent's deadline and can only shorten it.
Each level computes its deadline once on entry.

<!-- verify -->
```python title="budget.py"
import asyncio

from canary_framework import Context


async def main():
    async with Context(budget=5) as job:
        async with job.child(budget=30) as step:
            print("same deadline", step.deadline == job.deadline)
        async with job.child(budget=0) as step:
            await asyncio.sleep(0)
            print("expired", step.expired(), step.remaining())
        print("parent active", Context.current() is job)


asyncio.run(main())
```

```text title="python budget.py"
same deadline True
expired True 0.0
parent active True
```

Even with zero budget, the child completed its `await`. The core tracks time and the host
decides when to cancel. To enforce a timeout, surround the work inside the execution so
that its cleanup runs outside that timeout.

```python
async with Context(worker, budget=3) as job:
    async with asyncio.timeout_at(job.deadline):
        await worker.collect()
```

`deadline` uses the entering event loop's clock. It has only local meaning. Across services,
send just the [remaining budget](extensions/client.md).
