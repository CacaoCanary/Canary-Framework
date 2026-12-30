<h1 align="center">Canary Framework</h1>

<p align="center">
  <strong>Dependency injection</strong> and <strong>lifecycle</strong> for plain Python
  classes &mdash; standard library only, zero dependencies.
</p>

<p align="center">
  <a href="https://github.com/CacaoCanary/Canary-Framework/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/CacaoCanary/Canary-Framework/actions/workflows/ci.yml/badge.svg"></a>
  <a href="https://pypi.org/project/canary-framework/"><img alt="PyPI" src="https://img.shields.io/pypi/v/canary-framework.svg"></a>
  <a href="https://pypi.org/project/canary-framework/"><img alt="Python" src="https://img.shields.io/pypi/pyversions/canary-framework.svg"></a>
  <a href="https://github.com/CacaoCanary/Canary-Framework/blob/main/LICENSE"><img alt="License" src="https://img.shields.io/pypi/l/canary-framework.svg"></a>
</p>

<p align="center">
  <a href="README_ZH.md">中文</a> ·
  <a href="https://cacaocanary.github.io/Canary-Framework/">Documentation</a> ·
  <a href="CHANGELOG.md">Changelog</a>
</p>

## Install

```bash
pip install canary-framework
```

Requires Python 3.12 or newer. A plain install is equivalent to `canary-framework[core]` and has no third-party dependencies.

## The model

Subclass `Canary` and you have a **unit**: it declares what it depends on with `dep()`, and
what it does in each phase with `@init` / `@start` / `@stop`. Start one unit and its
dependencies come up in dependency order; leaving reclaims them in reverse.

```python
import asyncio

from canary_framework import Canary, dep, init, start, stop


class Config(Canary):
    @init
    def load(self) -> None:
        self.dsn = "postgresql://localhost/dev"


class Database(Canary):
    config = dep(Config)

    @start
    async def connect(self) -> None:
        print(f"connecting to {self.config.dsn}")

    @stop
    async def close(self) -> None:
        print("disconnected")


class UserService(Canary):
    database = dep(Database)


async def main() -> None:
    async with UserService() as service:
        print(service.database.config.dsn)


asyncio.run(main())
```

```
connecting to postgresql://localhost/dev
postgresql://localhost/dev
disconnected
```

## Two rules

**Entering** runs dependencies first: a unit enters a phase only after its dependencies have
completed it. One unit runs one phase exactly once no matter how many units depend on it, and
independent units enter concurrently.

**Releasing** runs consumers before dependencies. One root drives the whole graph once.
A failed startup releases partially acquired resources before raising. To run again, create a fresh root.

The root checks the plan before any hook runs. Declare `class Service(Canary, target=serving)`
to require an additional [stage](docs/en/lifecycle.md#custom-phases), even inside another graph.

## Highlights

- **Typed end to end.** `self.config` is a `Config`, `async with service` yields your type, and
  `dep(SomethingElse)` is a type error. No plugin required.
- **Plain classes.** Decorators only mark methods; units stay subclassable, mixable, nestable,
  and lifecycle methods can be overridden with `super()`.
- **Failure paths are part of the design.** A failing `start()` releases what it started; `stop()`
  is the single reclamation path, shared by success and failure, and is idempotent. Each new run
  creates a fresh graph.
- **Test doubles without mocks.** `scope_of(service).provide(Database, FakeDatabase())` swaps a
  dependency across the whole graph, and the double runs its own lifecycle.
- **[Readiness and completion](docs/en/lifecycle.md#entry).** A start hook can return
  `Running(work)` to let dependents start. Observe completion with `await entry_of(unit).wait()`.
- **Concurrent by default.** Independent units start together and stop together, scheduled by
  the dependency graph.
- **Zero dependencies.** A test asserts that `import canary_framework` loads no third-party
  package, and none of the extensions.

## Hosting

The core knows nothing about shells — HTTP, CLI, schedulers and consumers are all yours:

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

## Extensions

Choose an extra with `pip install "canary-framework[web]"` or combine extras as in `canary-framework[web,cloud]`.

| Extra | What it provides |
|---|---|
| `core` (default) | Dependency injection, lifecycle, [execution contexts](docs/en/context.md) and [test helpers](https://cacaocanary.github.io/Canary-Framework/extensions/test/) |
| `config` | [Configuration](https://cacaocanary.github.io/Canary-Framework/extensions/config/) |
| `app` | [ASGI application](https://cacaocanary.github.io/Canary-Framework/extensions/app/), including forms, uploads and OpenAPI |
| `server` | [ASGI server](https://cacaocanary.github.io/Canary-Framework/extensions/server/) with WebSocket support |
| `web` | `app` + `server` |
| `cloud` | Outbound HTTPX [Client](docs/en/extensions/client.md), usable independently of Web |
| `all` | All runtime features, combining `config`, `web` and `cloud` |
| `docs` | MkDocs documentation tools |
| `test` | pytest, async testing, coverage and Hypothesis |
| `dev` | `all` + `test`, plus integration test clients, linting, type checking and commit hooks |

Use `dep()` for a shared connection pool and [`Inject`](docs/en/extensions/injection.md) for
a transaction that closes before the response is sent. The same endpoints support
[HTTP streams and files](docs/en/extensions/http.md), [middleware and guards](docs/en/extensions/middleware.md),
[OpenAPI](docs/en/extensions/openapi.md) and [request metrics](docs/en/extensions/observability.md).

```python
from canary_framework import dep
from canary_framework.web.asgi.app import App, Router, get
from canary_framework.web.asgi.server import Server


class ReaderApi(Router, prefix="/readers"):
    readers = dep(ReaderService)

    @get("/{reader_id}")
    async def show(self, reader_id: int) -> Reader:
        return await self.readers.get(reader_id)


class LibraryApi(App):
    readers = dep(ReaderApi)


class Gateway(Server):
    api = dep(LibraryApi)  # another application unit here would share the port
    port = 8010


async with Gateway():  # dependencies start, then it listens
    ...
```

The application and the server know only the ASGI protocol, so they also work apart:
`app = LibraryApi()` then `uvicorn main:app`, or a `Server` serving a FastAPI application.

## Stability

Under the [compatibility policy](https://cacaocanary.github.io/Canary-Framework/versioning/),
minor releases preserve the stable public API of the core. Removals happen only in major
releases, after at least one minor release with a deprecation warning. Extension APIs are
provisional and may change in a minor release.

**2.0 exception.** This transition skips the advance warning release. See the
[1.x → 2.0 migration guide](docs/en/whats-new.md) before upgrading.

## Documentation

- [Why Canary](https://cacaocanary.github.io/Canary-Framework/why-canary/) — where it fits,
  where it does not, and a measured comparison with dishka, dependency-injector, injector and
  FastAPI `Depends`
- [Documentation](https://cacaocanary.github.io/Canary-Framework/) —
  [quickstart](https://cacaocanary.github.io/Canary-Framework/quickstart/),
  [What's new in 2.1](https://cacaocanary.github.io/Canary-Framework/whats-new-2.1/),
  [What's new in 2.0](https://cacaocanary.github.io/Canary-Framework/whats-new/),
  [patterns](https://cacaocanary.github.io/Canary-Framework/patterns/),
  [upgrading from 0.9.x](https://cacaocanary.github.io/Canary-Framework/upgrading-from-0.9/)

## Community

Questions and ideas go to [Discussions](https://github.com/CacaoCanary/Canary-Framework/discussions),
bugs to [Issues](https://github.com/CacaoCanary/Canary-Framework/issues). See
[CONTRIBUTING](CONTRIBUTING.md), [GOVERNANCE](.github/GOVERNANCE.md) and [SECURITY](.github/SECURITY.md).

## License

Apache-2.0. See [LICENSE](LICENSE).
