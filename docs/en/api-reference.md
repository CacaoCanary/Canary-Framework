# API Reference

The `canary_framework` package exports the core API. This chapter groups the public interfaces by unit declaration, scope, lifecycle phase, execution context, logging, and exception type.
For extension APIs, see [Testing](extensions/test.md),
[Configuration](extensions/config.md), [Web Application](extensions/app.md),
[Web Server](extensions/server.md) and [HTTP Client](extensions/client.md).

```python
from canary_framework import (
    Canary, dep,                                  # declaration
    Scope, scope_of, deps_of,                     # scope and dependencies
    init, start, stop, Phase,                     # phases
    Running, Entry, entry_of,                     # ongoing work
    Context, Key, REQUEST_ID,                     # one execution
    CanaryLog,
    CanaryError, DeclarationError, ConstructionError,
    CircularDependencyError, LifecycleError,      # exceptions
)
```

## Unit Declarations

### `class Canary`

The unit base class. Subclass it and you have a unit.

| Member | Description |
|---|---|
| `async init()` | Validate the plan and initialize the graph in dependency order. |
| `async start()` | Advance to the target after initialization. Unwind on failure. |
| `async stop()` | Stops admitting executions, waits for ongoing work, and releases resources in reverse dependency order. Idempotent. |
| `async __aenter__()` | Calls `init()` then `start()`, reclaiming and re-raising on failure. Returns self. |
| `async __aexit__(...)` | Calls `stop()`; never suppresses the exception. |

Subclasses may override these and compose with `super()`. Phase hooks must not use these names.

### `dep(cls)`

[Declares a dependency](dependency-injection.md) on a unit. `dep(cls)` returns a read-only descriptor. The instance attribute has the static type `cls`.

```python
class AccountRepository(Canary):
    pass


class AccountService(Canary):
    repository = dep(AccountRepository)
```

- You choose the attribute name; it is unrelated to the dependency's class name.
- Dependencies exist from `@init` onward; reading one in `__init__` raises `LifecycleError`.
- Raises `DeclarationError` when `cls` is not a `Canary` subclass, while the class body is
  being evaluated.

## `class Scope` {#scope}

Each root has a [scope](dependency-injection.md#sharing). The following properties and methods expose the state of the current run.

| Inspection | Meaning |
|---|---|
| `root` | The sole driver of this scope. |
| `instances`, `graph` | Read-only instance table and dependency graph in topological order. |
| `ready` | The final target has been reached and shutdown has not begun. |
| `closing` | Shutdown has been requested. Stays true after cleanup. |
| `accepting(unit)` | Whether `Context` can start on this unit, including local task checks. |
| `phase_results()` | Iterate over unit keys, stage names and diagnostic snapshots without exception objects. |

| Method | Description |
|---|---|
| `provide(cls, unit)` | Propose a replacement before initialization. Ownership transfers after plan validation. An unreachable key raises `DeclarationError`. |
| `resolve(cls)` | The type standing in for `cls`: a provided unit's type, or `cls`. |
| `key_of(unit)` | The type `unit` is registered under: for a provided unit, the type it replaces. |
| `entered(phase)` | Returns units that have entered `phase` and have yet to leave it, keyed by declared type. Includes partially acquired resources. |

### `scope_of(unit)`

The scope a unit belongs to. A root unit gets a fresh one on first use.

### `deps_of(cls)`

The dependencies `cls` declares: base class first, in definition order, deduplicated by type.

## Lifecycle Phases

### `init` / `start` / `stop`

The three `Phase` instances the framework ships, which are also the decorators that mark hooks.

```python
class Database(Canary):
    @start
    async def connect(self) -> None: ...
```

`start`'s predecessor is `init`, and leaving it runs `stop`:
`start = Phase("start", after=init, leave=stop)`.

### `class Phase(name, *, after=None, leave=None)`

A phase. Calling it marks a method as one of its hooks.

| Parameter | Description |
|---|---|
| `name` | Diagnostic label. A name identifies a single phase object per graph. |
| `after` | The unique predecessor. All units finish it before this stage. |
| `leave` | A matching exit action for normal shutdown, partial failure and cancellation. |

### `class Service(Canary, target=phase)`

`target` is an inherited minimum readiness stage, defaulting to `start`. The actual graph selects the deepest compatible target.
Only the root drives the lifecycle. `init()`, `start()` and `stop()` return `None`.
Conflicting declarations raise `DeclarationError`. Driving a child, reusing a finished root or skipping initialization raises `LifecycleError`.

### `Running(work)`, `Entry` and `entry_of(unit, phase=start)` {#entry}

| API | Meaning |
|---|---|
| `return Running(work)` | After establishing readiness, an entry hook hands over a coroutine or a separate `asyncio.Task` on this loop. The engine schedules the coroutine or adopts the task. The phase must declare `leave`. Transfer each task or coroutine only once. |
| `entry_of(unit, phase=start)` | Get the current ready entry. Raises `LifecycleError` before readiness or after leaving. A saved handle keeps its original result after shutdown. |
| `entry.done()` | All local work for this round has ended, including failure and cancellation. Immediately true without ongoing work. |
| `await entry.wait()` | Wait for all local tasks, repeatedly if needed. Cancelling a waiter leaves the tasks alone. Returns `None` on success, raises a single failure directly or groups multiple failures. Cancellation without failure raises `asyncio.CancelledError`. |

Waiting leaves resources in place. On exit, the engine includes task failures that `wait()`
has yet to report alongside any leave hook errors. [Run the receiver example](lifecycle.md#entry).

## [Execution Contexts](context.md)

| API | Meaning |
|---|---|
| `async with Context(unit, budget=None) as ctx` | Register one execution on a running unit. Shutdown refuses new work and waits for existing executions. Omit the unit for an independent execution. |
| `Context.current()` | Innermost active execution or `None`. |
| `ctx.child(owner=None, budget=None)` | Create a child. Entry registers it and can hold another running unit. |
| `ctx.deadline` | Read-only event loop deadline. The budget is in seconds. Expiry does not cancel the task. |
| `ctx.remaining()` / `ctx.expired()` | Seconds left, clamped to zero. Unbounded executions return `None` for deadline and remaining time and `False` for expiry. |
| `key = Key[T]()` | Typed key compared by identity. |
| `REQUEST_ID` | Shared `Key[str]` for correlation. The host can bind it. The core never generates or transmits an ID. |
| `ctx.bind(key, value)` / `ctx.get(key)` | Write locally and read the nearest binding along the parent chain. A miss returns `None`. |
| `await ctx.enter(manager)` | Borrow from a sync or async context manager. Release in reverse order in the same task. |

## [Logging](logging.md)

`CanaryLog(logger, extra=None)` accepts a standard `logging.Logger` and optional shared fields.
Per-call `extra` overrides matching fields. Subclasses can override `process`.

## Exceptions

The framework exceptions below inherit from `CanaryError`. Hooks keep their own exception types. Catch a driver’s `ConnectionError` separately.

| Exception | Raised when |
|---|---|
| `CanaryError` | Base class; never raised directly. |
| `DeclarationError` | A declaration is wrong: `dep()` was given something that is not a `Canary` subclass. Extensions raise it for their own declarations too, such as a route the web application cannot serve. |
| `ConstructionError` | A unit requires constructor arguments. Carries `unit`. |
| `CircularDependencyError` | The dependency graph has a cycle; raised before any hook runs. Carries `cycle`, the path that reaches it. |
| `LifecycleError` | A unit used outside its lifecycle: a dependency read in `__init__`, or a phase entered before its predecessor. |

On normal shutdown, even a single ordinary exception from a leave hook reaches the caller in an `ExceptionGroup` after cleanup. See [how failures reach the caller](lifecycle.md#errors) for startup and business errors.
