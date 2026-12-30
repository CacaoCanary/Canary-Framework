# Canary 2.0 and the migration from 1.x

**One root drives one graph. Each instance runs once.** If you already use `async with Service()`,
check that each run constructs fresh instances. Review the changes below if you reuse a graph,
drive child units or invoke stages manually.

!!! warning "Compatibility exception"
    This upgrade goes directly from 1.x to 2.0 without a preceding minor release of deprecation
    warnings or a compatibility switch. Exercise startup, failure and shutdown in isolation before
    upgrading. The [version policy](versioning.md) applies to future releases.

## Following one order through the lifecycle

When the order service starts, its [Cloud client](extensions/client.md) opens a pool.
Each lookup gets an [execution context](context.md) with its own request ID and budget.
Shutdown closes admission, waits for active executions to return their resources, then closes the pool.

If the service also listens on a port, startup confirms that the listener is ready.
Await [`entry_of(server).wait()`](lifecycle.md#entry) to observe when it exits. The host can
handle startup failure and a later interruption separately.

## Migration checklist

| In 1.x | In 2.0 |
|---|---|
| Enter the same service repeatedly | Construct `Service()` inside the loop. Each graph initializes its dependencies. |
| Retry a cancelled or failed instance | Wait for automatic cleanup, then create a fresh root and doubles. See [startup retries](patterns.md). |
| Stop `root.db` or start a child independently | Let the root drive all units. Use separate roots for independent shutdown, each with its own resources. |
| `await enter(root, init)` | `await root.init()` |
| `await enter(root, start)` | Use `await root.start()` after initialization and `entry_of(unit)` for local completion. |
| `await leave(root, start)` | `await root.stop()`. Repeating it never reruns cleanup. |
| Manually enter and leave a custom stage | Declare `target=phase` with `after` and `leave` as shown below. |
| Create matching phase names in several modules | Import the same immutable object from a shared module. |
| Use `Scope.track()`, `Scope.tracks` or mutate the instance table | Use `ready`, `accepting(unit)`, `phase_results()` and `provide()` before initialization. |
| `Scope().adopt(root)` or `scope.instance(T)` | Establish the root with `scope_of(root)`. Declare `dep(T)` and read `scope.instances[T]` after initialization. |
| Register unused doubles or read a dependency before initialization | Provide only keys reachable in the final graph. Early reads raise `LifecycleError`. Unreachable doubles fail initialization. |
| Return a manager from an `Inject` provider expecting automatic entry | `return` passes a value. Remove `@contextmanager` or `@asynccontextmanager` from single-yield providers, or use `return await ctx.enter(factory())` in an async provider. |
| Save `call_next` for later or run it in another task | Directly `await call_next(connection)` in the middleware task. Use `asyncio.timeout` for a time limit. |
| Assign to fields of `Endpoint` or `Param` | Change the endpoint declaration and build a fresh app. |

The top-level package and `canary_framework.core` no longer export `enter` or `leave`.
`Context.enter(manager)` still borrows resources for a single execution. All three lifecycle methods return `None`.
Calling `stop()` even before initialization ends that instance.

### Repeating a call and starting a new run

Calling `init()` again before `start()` begins, or calling `start()` again while ready, never repeats hooks.
Concurrent callers share the outcome of the same operation. Returning to `init()` after startup, re-entering
`async with` or restarting a finished instance raises `LifecycleError`. Admission closes when `stop()` begins.
Await `stop()` to wait for resource release.

## Make a stage travel with its unit

In 1.x a host could call `enter(self, publish)` after `super().start()` and `leave(self, publish)`
before `super().stop()`. When another root starts this unit as a dependency, it never calls those overrides.
Declare the target on the unit so both arrangements follow the same sequence.

<!-- verify -->
```python title="publish.py"
import asyncio

from canary_framework import Canary, Phase, dep, start, stop

withdraw = Phase("withdraw")
publish = Phase("publish", after=start, leave=withdraw)


class Listener(Canary, target=publish):
    @start
    def listen(self):
        print("listen")

    @publish
    def register(self):
        print("publish")

    @withdraw
    def unregister(self):
        print("withdraw")

    @stop
    def close(self):
        print("close")


class Host(Canary):
    listener = dep(Listener)


async def main():
    async with Host():
        print("ready")


asyncio.run(main())
```

```text title="python publish.py"
listen
publish
ready
withdraw
close
```

Two independent successor targets of `start` raise `DeclarationError` during initialization.
Use `after` for required ordering. For concurrent work of the same lifetime, put the hooks on separate
units in one stage. Handle repeated leadership changes in a business loop. Commit durable migrations
inside the operation because `leave` runs on normal shutdown too.

### Updating existing stage declarations

- Every graph requires at least `init → start`. A standalone `Phase("publish")` has no predecessor.
  Use `Phase("publish", after=start)` to make it a valid target. A hook alone does not select its stage.
- `Phase("migrate", after=init)` branches off alongside `start`. It cannot insert a stage between the two defaults.
  Prepare pure configuration in `@init`. Run operations requiring an open connection in a dependent's `@start` or later.
- An exit action belongs to one entry stage. It cannot declare `after` or `leave` or serve as a target.
  Check which handles were acquired before releasing them. Independent branches may still be starting,
  so cleanup waits for the current layer to finish.
- Custom base classes implementing `__init_subclass__` should pass `target` through to `super().__init_subclass__`.
  Use `target` alongside a `Router` prefix or `Server` options.

## Resources and hosts

- **Test doubles** — `running(Root, doubles)` constructs a new root. Construct fresh doubles too, with one key per object.
- **Web** — ASGI lifespan drives a standalone App. An App owned by a Canary graph only acknowledges the messages. Use a factory for repeated application runs.
- **Readiness and completion** — `Context(unit)` opens after the graph is ready. Retain `entry_of(unit, publish)` to observe local completion after shutdown. Released phases report `finished`.
- **Shutdown** — Closing admission lets in-flight work finish. Cancelling observers leaves shared tasks intact. A deadline on the shutdown initiator can interrupt exit hooks while remaining cleanup continues.

## Other changes

[Execution contexts and budgets](context.md), [ongoing tasks](lifecycle.md#entry), the
[HTTPX client](extensions/client.md) and [streaming](extensions/http.md) follow the same ownership rules.
[OpenAPI](extensions/openapi.md) reflects merged parameter constraints. Check upload stream lifetimes,
mutable defaults and JSON Content-Type headers when upgrading.

### Moving outbound calls from the 2.0 development build

If you used `canary_framework.web.client`, update the imports.

```python
from canary_framework import REQUEST_ID
from canary_framework.cloud.client import Client
```

Install `[cloud]` for a worker or `[web,cloud]` for a gateway. `[web]` includes the app and server.
Existing `dep` declarations, `.http` access and forwarding settings are unchanged.
The core remains dependency-free. There are now ten [installation options](quickstart.md).
See [the 1.4 notes](whats-new-1.4.md) for the previous release.
