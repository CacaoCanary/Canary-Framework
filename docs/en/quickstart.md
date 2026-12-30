# Quick Start

This guide introduces dependency declarations, database connection management, and configuration overrides in tests.
The example implements a lending service that records loans in SQLite and calculates the due date of a successful loan.

## Prerequisites

The example requires Python 3.12 or later and the SQLite module included in the Python standard library.
Install Canary with the following command.

```bash
python -m pip install canary-framework
```

## Defining a Data Access Unit {#library}

Save the following code as `library.py`. `Database` manages the SQLite connection, and `Loans` declares
a dependency on it with `dep(Database)`. Both classes extend `Canary`. Run `python library.py` from the directory containing the file.

<!-- verify -->
```python title="library.py"
import asyncio
import sqlite3

from canary_framework import Canary, dep, start, stop


class Database(Canary):
    conn: sqlite3.Connection | None = None

    @start
    def open(self):
        self.conn = sqlite3.connect(":memory:", autocommit=True)
        self.conn.execute("CREATE TABLE loans (copy_id INTEGER PRIMARY KEY, reader TEXT)")
        print("opened")

    @stop
    def close(self):
        if self.conn is not None:
            self.conn.close()
            self.conn = None
            print("closed")


class Loans(Canary):
    db = dep(Database)

    def borrow(self, copy_id: int, reader: str) -> bool:
        conn = self.db.conn
        assert conn is not None
        result = conn.execute(
            "INSERT INTO loans VALUES (?, ?) ON CONFLICT(copy_id) DO NOTHING",
            (copy_id, reader),
        )
        return result.rowcount == 1


async def main():
    async with Loans() as loans:
        print("Ada", loans.borrow(7, "Ada"))
        print("Lin", loans.borrow(7, "Lin"))


if __name__ == "__main__":
    asyncio.run(main())
```

```text title="python library.py"
opened
Ada True
Lin False
closed
```

The `async with` statement uses the `Loans` instance as the root unit. By the time the block begins,
Canary has created the `Database` instance and invoked its `@start` method to open a connection and create the table.
`borrow()` accesses that instance through `self.db`. On exit, Canary invokes the `@stop` method to close the connection.

### Instance Sharing {#experiment}

Both method calls use the same connection. Since `copy_id` is the primary key, the second insert affects no rows,
and `borrow()` returns `False`. Two separate `async with Loans()` blocks would each create a root with its own connection.
With SQLite's in-memory database, each connection also has its own data. With persistent storage, independent connections can access the same committed records.

### Exceptions During Startup {#failure}

`open()` assigns the connection to an instance attribute before creating the table. If table creation fails,
`close()` can still access and close the connection. If the connection itself fails, `conn` retains its initial value of `None`.
See [Startup Failure and Rollback](lifecycle.md#rollback) for the conditions under which Canary invokes exit methods during partial startup.

!!! note "SQLite in this example"
    The example runs short queries sequentially on the event loop thread. Applications that handle concurrent requests
    typically use an asynchronous driver and a pool, borrowing a separate connection for each transaction.
    See [Request Resource Lifetimes](extensions/injection.md#transactions).

## Composing Services and Configuration

Create `desk.py` in the same directory. `Policy` validates the loan period in an `@init` method.
`Desk` depends on both `Policy` and `Loans`. An ordinary function performs the date calculation.

<!-- uses: quickstart.md#library.py -->
<!-- verify -->
```python title="desk.py"
import asyncio
from datetime import date, timedelta

from canary_framework import Canary, dep, init
from library import Loans


def due_on(borrowed: date, days: int) -> date:
    return borrowed + timedelta(days=days)


class Policy(Canary):
    days = 14

    @init
    def validate(self):
        if self.days < 1:
            raise ValueError("loan period must be positive")


class Desk(Canary):
    policy = dep(Policy)
    loans = dep(Loans)

    def checkout(self, copy_id: int, reader: str, today: date) -> date | None:
        if self.loans.borrow(copy_id, reader):
            return due_on(today, self.policy.days)
        return None


async def main():
    async with Desk() as desk:
        today = date(2026, 1, 20)
        print("Ada", desk.checkout(7, "Ada", today))
        print("Lin", desk.checkout(7, "Lin", today))


if __name__ == "__main__":
    asyncio.run(main())
```

```text title="python desk.py"
opened
Ada 2026-02-03
Lin None
closed
```

When `Desk` is the root, `Loans` becomes one of its dependencies without any changes to its definition.
Canary completes initialization of all units before it starts acquiring resources.
If `Policy.validate()` rejects the configured period, `Database.open()` never runs.

## Testing the Application

The following test supplies a `Policy` instance with a seven-day period and retains the actual data access code.
Save the test in the same directory, install the test dependencies, and run pytest.

```bash
python -m pip install "canary-framework[test]"
python -m pytest -q test_library.py
```

```python title="test_library.py"
from datetime import date

import pytest
import pytest_asyncio

from canary_framework.test import running
from desk import Desk, Policy


@pytest_asyncio.fixture
async def desk():
    policy = Policy()
    policy.days = 7
    async with running(Desk, {Policy: policy}) as service:
        yield service


@pytest.mark.asyncio
async def test_loan_period(desk):
    today = date(2026, 1, 20)
    assert desk.checkout(7, "Ada", today) == date(2026, 1, 27)
    assert desk.checkout(7, "Lin", today) is None
```

`running()` creates a root for each test and registers the replacement before initialization.
The database connection closes when the fixture exits. See [Testing](extensions/test.md) for the type and scope requirements for replacements.

## Application Package Layout {#layout}

Canary resolves units from class declarations. Applications can organize their modules without configuring package scanning.
The following layout separates data access, business services, and web endpoints.

```text
library/
├── __init__.py
├── __main__.py
├── app.py
├── database.py
├── api/
│   ├── __init__.py
│   └── loans.py
└── services/
    ├── __init__.py
    └── loans.py
tests/
├── test_loans.py
└── test_api.py
```

This layout requires moving the example classes into the corresponding modules and updating their imports.
`app.py` assembles the routers, and `__main__.py` configures logging and starts the server.
An external ASGI server can also load the application object directly.

Both [Web Service](web-service.md) and [FastAPI Integration](fastapi.md) use the original `library.py` from this page.
For additional installation options, see [Modules and Installation](overview.md#modules). For upgrades from 1.x, see the [migration guide](whats-new.md).
