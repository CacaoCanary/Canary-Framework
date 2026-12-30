# Canary Framework Overview

Canary Framework provides dependency injection and lifecycle management for asynchronous Python applications.
Standalone programs, background workers, and web applications hosted by an ASGI server can use the same programming model.
Canary requires Python 3.12 or later. The core depends only on the Python standard library.

An application typically consists of several objects that collaborate with one another. For example, a service
uses a repository to access data, and the repository in turn requires a data source. These dependencies also
impose an order on resource use. A repository needs an available data source before it can execute a query.
The data source must remain available until all repositories that use it have finished their work.

## Core Technologies

In Canary, an object that participates in dependency injection and lifecycle management is called a **unit**.
A unit class extends `Canary` and declares its dependencies on other units with `dep()`.
The following example illustrates the relationship between a service and a repository.

```python
from canary_framework import Canary, dep


class AccountRepository(Canary):
    def find_name(self, account_id: int) -> str | None:
        return {1: "Ada"}.get(account_id)


class AccountService(Canary):
    repository = dep(AccountRepository)

    def name_for(self, account_id: int) -> str | None:
        return self.repository.find_name(account_id)
```

`AccountService` specifies the type of repository it requires. The framework creates the repository,
determines which services share the instance, and coordinates initialization and shutdown.
The `name_for()` method accesses the repository through a regular Python attribute.
Domain objects and functions that perform calculations can remain independent of Canary.

An application starts with a **root unit**. Canary follows the dependencies of the root to build a dependency graph.
Each root has its own **scope** (`Scope`), which holds the instances for one run.
The following code can run inside an asynchronous function.

```python
async with AccountService() as accounts:
    name = accounts.name_for(1)
```

If `AccountRepository` subsequently requires a data source, you can declare that dependency on the repository.
The application entry point and the service method can remain unchanged.
See [Unit Definitions](canary.md) and [Dependency Injection](dependency-injection.md) for details on resolution and instance sharing.

## Resource Lifetimes

Resources used by a service often have different lifetimes. For example, all requests can share a connection pool,
whereas an individual transaction holds a connection only until it completes. Canary provides two complementary mechanisms.

[Unit lifecycle](lifecycle.md)
:   A unit uses lifecycle callbacks to initialize state, acquire resources, and release them.
    The framework invokes these callbacks in dependency order on entry and in reverse order on exit.
    The lifetime of the root bounds the availability of shared resources.

[Execution contexts](context.md)
:   A `Context` represents a request, message, or job. It holds values for that execution and returns borrowed resources
    when the execution ends. During shutdown, the framework waits for registered executions before releasing the resources of the corresponding units.

A web application typically declares a pool with `dep()` and borrows a connection in a [request dependency provider](extensions/injection.md).
A standalone worker can use `Context` directly. Both arrangements follow the same resource release rules.

## Modules and Installation {#modules}

Canary ships as a single Python distribution. Optional extras install the third-party dependencies of the modules you select.
For example, the following command installs the dependencies for an ASGI application and an outbound HTTP client.

```bash
python -m pip install "canary-framework[app,cloud]"
```

| Extra | Module | Purpose |
| --- | --- | --- |
| Default or `core` | `canary_framework` | Units, dependency injection, lifecycle management, execution contexts, and [logging](logging.md) |
| Included with core | `canary_framework.test` | [Starting units and replacing dependencies in tests](extensions/test.md) |
| `config` | `canary_framework.config` | [Externalized configuration](extensions/config.md) |
| `app` | `canary_framework.web.asgi.app` | [ASGI applications](extensions/app.md), request processing, and OpenAPI |
| `server` | `canary_framework.web.asgi.server` | [Hosting ASGI applications](extensions/server.md) |
| `cloud` | `canary_framework.cloud.client` | [Outbound HTTP requests](extensions/client.md) |

`web` combines `app` and `server`. `all` includes `web`, `config`, and `cloud`.
For the `test`, `dev`, and `docs` extras, see [Contributing](contributing.md).
[Versioning and Compatibility](versioning.md) specifies the stability guarantees for each module.

## Using This Documentation

[Getting Started](quickstart.md) includes executable examples for a standalone application,
a [web service](web-service.md), and [FastAPI integration](fastapi.md).
The chapters on core technologies can be read independently. The [API Reference](api-reference.md)
lists the public interfaces of the core package. For the scheduling algorithms, module dependencies, and extension internals, see [Architecture](architecture.md).
