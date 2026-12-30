# Execution contexts

A batch of jobs shares one database pool. Each job borrows a connection. When can shutdown
close the pool?

`Scope` records which units share the pool. Entering `Context(worker)` tells the engine that
one job is using the worker. Even when shutdown has started, the job can commit or roll back
and return its connection before the pool runs its `@stop` hook. This works with the core alone.

## Watch a shutdown

A context manager prints when the job returns its connection. The child uses a temporary
label and the parent keeps its own. Watch the order of the last two lines.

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

A separate task starts shutdown. The job leaves its context before awaiting that task.
Calling `await worker.stop()` directly inside the job would make the job wait for itself,
so the engine raises `LifecycleError`. Awaiting a separate shutdown task inside the job
can also deadlock. Join that task outside the execution.

## Choose a lifetime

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

## Concurrency and failure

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

### Cancellation during release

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

## Web lifetimes

`App` registers the entire HTTP request or WebSocket connection. HTTP handling enters
`request`, then `call`. The call ends before sending the response. The request ends after
streaming finishes. Put a transaction that must commit before sending in `call` and a
streaming cursor in `request`. Error handlers get a fresh pair inheriting connection data
such as the request ID. Both WebSocket lifetimes cover the message loop.

See [request injection](extensions/injection.md) and [observability](extensions/observability.md).

## Execution budgets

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
