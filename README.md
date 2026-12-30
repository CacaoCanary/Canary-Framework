<h1 align="center">Canary Framework</h1>

<p align="center">
  <strong>Dependency injection</strong> and <strong>resource lifecycles</strong> for async Python applications. The core uses only the standard library.
</p>

<p align="center">
  <a href="https://github.com/CacaoCanary/Canary-Framework/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/CacaoCanary/Canary-Framework/actions/workflows/ci.yml/badge.svg"></a>
  <a href="https://pypi.org/project/canary-framework/"><img alt="PyPI" src="https://img.shields.io/pypi/v/canary-framework.svg"></a>
  <a href="https://pypi.org/project/canary-framework/"><img alt="Python" src="https://img.shields.io/pypi/pyversions/canary-framework.svg"></a>
  <a href="https://github.com/CacaoCanary/Canary-Framework/blob/main/LICENSE"><img alt="License" src="https://img.shields.io/pypi/l/canary-framework.svg"></a>
</p>

<p align="center">
  <a href="README_ZH.md">中文</a> ·
  <a href="https://cacaocanary.github.io/Canary-Framework/overview/">Documentation</a> ·
  <a href="CHANGELOG.md">Changelog</a>
</p>

Canary Framework provides dependency injection and lifecycle management for asynchronous
Python applications. An application consists of objects called **units**. Each unit declares
its dependencies and the operations it performs during initialization, startup, and shutdown.
Canary uses these declarations to create and share instances, order callbacks, and release
acquired resources if startup fails.

The core can be used independently in command-line programs, background services, and
existing asynchronous applications. Optional modules provide externalized configuration,
ASGI web applications, a server, and an HTTP client.

[Framework Overview](https://cacaocanary.github.io/Canary-Framework/overview/) · [Getting Started](https://cacaocanary.github.io/Canary-Framework/quickstart/) · [API Reference](https://cacaocanary.github.io/Canary-Framework/api-reference/) · [Versioning and Compatibility](https://cacaocanary.github.io/Canary-Framework/versioning/)

## Installation

Canary requires Python 3.12 or later. The default installation uses only the standard library.

```bash
python -m pip install canary-framework
```

## Programming Model

The following example defines a data source and an account repository. The data source
manages a connection to an in-memory SQLite database. The repository uses that connection
to look up an account by identifier. Save the example as `accounts.py` and run
`python accounts.py`. The program prints `Ada`.

```python
import asyncio
import sqlite3

from canary_framework import Canary, dep, start, stop


class DataSource(Canary):
    connection: sqlite3.Connection | None = None

    @start
    def open(self) -> None:
        self.connection = sqlite3.connect(":memory:")
        self.connection.execute("CREATE TABLE accounts (id INTEGER PRIMARY KEY, name TEXT)")
        self.connection.execute("INSERT INTO accounts VALUES (1, 'Ada')")

    @stop
    def close(self) -> None:
        if self.connection is not None:
            self.connection.close()
            self.connection = None


class AccountRepository(Canary):
    source = dep(DataSource)

    def find_name(self, account_id: int) -> str | None:
        db = self.source.connection
        assert db is not None
        row = db.execute("SELECT name FROM accounts WHERE id = ?", (account_id,)).fetchone()
        return row[0] if row else None


async def main() -> None:
    async with AccountRepository() as accounts:
        print(accounts.find_name(1))


if __name__ == "__main__":
    asyncio.run(main())
```

`AccountRepository` is the root of this run. On entry to the `async with` block, Canary
resolves `dep(DataSource)`, creates the data source, and invokes `open()`. Other units
under the same root that declare this dependency receive the same instance. On exit,
Canary invokes `close()` after all consumers have stopped. If table creation fails,
Canary also invokes `close()` to release the connection that was already opened.

## Reference Documentation

- [Unit Definitions](https://cacaocanary.github.io/Canary-Framework/canary/), [Dependency Injection](https://cacaocanary.github.io/Canary-Framework/dependency-injection/), and [Lifecycle](https://cacaocanary.github.io/Canary-Framework/lifecycle/) describe how objects are created, shared, and released.
- [Execution Contexts](https://cacaocanary.github.io/Canary-Framework/context/) and [Application Lifecycle Management](https://cacaocanary.github.io/Canary-Framework/patterns/) cover per-execution resources, host integration, and shutdown.
- [Developing a Web Service](https://cacaocanary.github.io/Canary-Framework/web-service/) and [Integrating FastAPI](https://cacaocanary.github.io/Canary-Framework/fastapi/) illustrate building an ASGI application and integrating with an existing one.
- [Framework Architecture](https://cacaocanary.github.io/Canary-Framework/architecture/) and [Framework Selection and Comparison](https://cacaocanary.github.io/Canary-Framework/why-canary/) discuss design choices and applicability.

## Extensions

Choose an extra with `pip install "canary-framework[web]"` or combine extras as in `canary-framework[web,cloud]`.

| Extra | What it provides |
|---|---|
| `core` (default) | Dependency injection, lifecycle, [execution contexts](https://cacaocanary.github.io/Canary-Framework/context/) and [test helpers](https://cacaocanary.github.io/Canary-Framework/extensions/test/) |
| `config` | [Configuration](https://cacaocanary.github.io/Canary-Framework/extensions/config/) |
| `app` | [ASGI application](https://cacaocanary.github.io/Canary-Framework/extensions/app/), including forms, uploads and OpenAPI |
| `server` | [ASGI server](https://cacaocanary.github.io/Canary-Framework/extensions/server/) with WebSocket support |
| `web` | `app` + `server` |
| `cloud` | Outbound HTTPX [Client](https://cacaocanary.github.io/Canary-Framework/extensions/client/), usable independently of Web |
| `all` | All runtime features, combining `config`, `web` and `cloud` |
| `docs` | MkDocs documentation tools |
| `test` | pytest, async testing, coverage and Hypothesis |
| `dev` | `all` + `test`, plus integration test clients, linting, type checking and commit hooks |

## Stability

Under the [compatibility policy](https://cacaocanary.github.io/Canary-Framework/versioning/),
minor releases preserve the stable public API of the core. Removals happen only in major
releases, after at least one minor release with a deprecation warning. Extension APIs are
provisional and may change in a minor release.

**2.0 exception.** This transition skips the advance warning release. See the
[1.x → 2.0 migration guide](https://cacaocanary.github.io/Canary-Framework/whats-new/) before upgrading.

[What's New in 2.1](https://cacaocanary.github.io/Canary-Framework/whats-new-2.1/) · [Upgrading from 0.9.x](https://cacaocanary.github.io/Canary-Framework/upgrading-from-0.9/)

## Community

Questions and ideas go to [Discussions](https://github.com/CacaoCanary/Canary-Framework/discussions),
bugs to [Issues](https://github.com/CacaoCanary/Canary-Framework/issues). See
[CONTRIBUTING](CONTRIBUTING.md), [GOVERNANCE](.github/GOVERNANCE.md) and [SECURITY](.github/SECURITY.md).

## License

Apache-2.0. See [LICENSE](LICENSE).
