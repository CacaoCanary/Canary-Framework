# Framework Selection and Comparison

Dependency injection separates the construction of collaborating objects from their use.
In a program with one entry point and a fixed sequence of resource acquisitions, constructing
objects in the entry function and using Python context managers often expresses the lifetime
of each resource directly.

When multiple services share resources or run in different combinations, the entry function
also needs to account for transitive dependencies, initialization order, and cleanup after
partial failure. In Canary, each unit declares its direct dependencies. The choice of root
determines which instances participate in a run and how their lifecycles are coordinated.

## Choosing the Application Boundary

In the following example, `AccountRepository` and `ObjectStorage` represent units for
account data and object storage. The online service and the audit export both require
access to account data. Only the export requires object storage.

```python
from canary_framework import Canary, dep


class AccountService(Canary):
    accounts = dep(AccountRepository)


class AuditExporter(Canary):
    accounts = dep(AccountRepository)
    storage = dep(ObjectStorage)


class Application(Canary):
    service = dep(AccountService)
    exporter = dep(AuditExporter)
```

With `Application` as the root, both services [share a repository](dependency-injection.md#sharing).
The repository and object storage can start concurrently, as neither depends on the other.
Object storage is now a prerequisite for the entire application. If it fails to start, the
framework [releases acquired resources](lifecycle.md#rollback) before reporting the failure.

If the online service must remain available during an object storage outage, separate entry
points can start `AccountService` and `AuditExporter` as independent roots. This isolates
startup failures. Each root then has its own repository and pool, so the database connection
budget must accommodate both pools.

## Programming Model Considerations

- **Runtime.** An asynchronous entry point drives the lifecycle. Synchronous programs that manage local resources can continue to use `with`.
- **Construction.** Automatically constructed [units](canary.md) extend `Canary` and accept no required constructor arguments. Existing domain models can remain ordinary Python objects.
- **Sharing.** A root shares units by declared type. [`Context`](context.md) can manage per-execution resources. A [single unit](patterns.md#dynamic) can manage a collection whose size depends on configuration.
- **Compatibility.** See [Versioning and Compatibility](versioning.md#extensions) for the separate stability guarantees of the core and extensions.

## Integration with FastAPI {#fastapi}

An existing FastAPI application can keep using `Depends` for request parameters and
request-scoped dependencies and start a Canary root in its lifespan callback. The root
can manage services shared by endpoints and background tasks. A process that coordinates
the listening port with other services can use Canary's `Server` as its root instead.
[Integrating FastAPI](fastapi.md) shows both configurations.

## Historical Comparison (Canary 1.2) {#comparison}

The scenario: `Config`, two independent resources `Database` and `Cache` that each take 0.1 s to
acquire, and a `Service` that needs both.

The table reports measurements from 2026-10-13 with Canary 1.2.0 and Python 3.13.
The [original comparison script](https://github.com/CacaoCanary/Canary-Framework/blob/a2f27346b585ec1c47963654e108552d1fbaee93/benchmarks/comparison.py) records the library versions and methodology.
**Two results have changed.** Canary 2.x supports [execution contexts](context.md) and requires [a fresh root](lifecycle.md#starting-again) after shutdown.

| | Canary 1.2.0 | dishka 1.10.1 | dependency-injector 4.49.1 | injector 0.24.0 | FastAPI `Depends` 0.141.1 |
|---|---|---|---|---|---|
| Wiring | `dep()` attributes on the class | `Provider` classes | a container of providers | modules and binders | `Depends(...)` in handler signatures |
| Type requirements | subclass `Canary` | plain classes | plain classes | plain classes, `@inject` on `__init__` | plain functions |
| Type from `mypy --strict` | `svc.db` is `Database` | `get(Service)` is `Service` | `service()` is `Service`¹ | `get(Service)` is `Service` | from the parameter annotation |
| Acquire and release | `@start` / `@stop` hooks | async generator factories | `Resource` providers | — | generator dependencies |
| Two independent resources | **0.10 s**, concurrent | 0.20 s, sequential | **0.10 s**, concurrent | — | 0.20 s, per request |
| Dependent resources released in reverse | yes | yes | yes | — | yes, per request |
| A failure midway through startup | **released before the exception reaches you** | released on `close()` | released on `shutdown_resources()` | — | per request |
| Start again after shutdown | yes | yes | yes | — | — |
| Replace a dependency in tests | `scope_of(root).provide(...)` | a later `Provider` | `provider.override(...)` | `binder.bind(...)` | `app.dependency_overrides` |
| Per-request or context scope | **no** | `Scope.REQUEST` | `ContextLocalSingleton` | `threadlocal` | per request by default |
| Third-party packages installed | 0 | 0 | 0 | 0 | 9 |

¹ When any resource in the chain is async, `service()` returns an awaitable at runtime while its
static type is still `Service`; and under `--strict`, `await container.init_resources()` is
reported as an error because it is typed `Awaitable[None] | None`.

What the table does and does not say:

- **Timings** come from resources that sleep for 0.1 s. They show whether independent resources
  are acquired concurrently, not how fast each library is.
- **Failure midway through startup.** In every library with a lifecycle, what was acquired gets
  released. The difference is who triggers it: Canary rolls back inside `start()`, so a caller
  that only sees the exception has nothing left to clean up; with dishka and dependency-injector
  the caller releases by calling `close()` / `shutdown_resources()`, typically in a `finally`.
- **injector** has no lifecycle API, so the lifecycle rows do not apply.
- **FastAPI `Depends`** is request-scoped: both resources are acquired and released on every
  request. Objects that live as long as the application go in the app's `lifespan`, which you
  write yourself.
- **Zero dependencies is not unique to Canary.** dishka, dependency-injector and injector install
  nothing else either.
