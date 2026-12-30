# Developing a Web Service

This guide uses `Loans` from the [quick start](quickstart.md#library) to illustrate how a unit participates in an ASGI application.
The first example maps a method result to an HTTP response. The second uses a request dependency provider to define a transaction around several database operations.

Place the files in the same directory as `library.py`. Both examples use HTTPX to call the application in process.

```bash
python -m pip install "canary-framework[app]" httpx
```

## Defining a Route {#endpoint}

The following application handles `POST /api/loans/{copy_id}`. The path supplies `copy_id`, and the JSON request body supplies `reader`.

<!-- uses: quickstart.md#library.py -->
<!-- verify -->
```python title="loan_api.py"
import asyncio

import httpx
from pydantic import BaseModel, Field

from canary_framework import dep
from canary_framework.web.asgi.app import App, HTTPError, Router, post
from library import Loans


class Borrower(BaseModel):
    reader: str = Field(min_length=1)


class LoanApi(Router, prefix="/loans"):
    loans = dep(Loans)

    @post("/{copy_id}", status=201)
    async def borrow(self, copy_id: int, body: Borrower) -> dict[str, str]:
        if not self.loans.borrow(copy_id, body.reader):
            raise HTTPError(409, "already on loan")
        return {"reader": body.reader}


class Api(Router, prefix="/api"):
    loans = dep(LoanApi)


class LibraryApi(App):
    api = dep(Api)


app = LibraryApi()


async def main():
    async with app, httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for reader in ("", "Ada", "Lin"):
            response = await client.post("/api/loans/7", json={"reader": reader})
            data = response.json()
            if response.status_code == 422:
                data = data["detail"][0]["loc"]
            print(response.status_code, data)


if __name__ == "__main__":
    asyncio.run(main())
```

```text title="python loan_api.py"
opened
422 ['body', 'reader']
201 {'reader': 'Ada'}
409 {'detail': 'already on loan'}
closed
```

`Api` and `LoanApi` declare the prefixes `/api` and `/loans`. Canary combines the prefixes with the method path and validates inputs before invoking the method.
The first request returns 422 with a `loc` that identifies the `reader` field in the body.
The remaining requests use the same `Loans` instance. A successful insert produces 201, and a second loan for the same copy produces 409.

!!! note "Threads and connections"
    By default SQLite requires a connection to be used on the thread that created it. The `async def` method runs on the event loop thread that opened the connection.
    A plain `def` handler runs in a thread pool. Select a connection pool and invocation model appropriate for your database driver in production.

## Running the ASGI Application {#serve}

When you run the script directly, `async with app` starts and stops the application. Alternatively, run the following commands in the example directory to let Uvicorn send ASGI lifespan messages.

```bash
python -m pip install uvicorn
python -m uvicorn loan_api:app
```

In a separate terminal, issue the following request twice. Within the same application process, the first request returns 201 and the second returns 409.

```bash
curl -i -X POST http://127.0.0.1:8000/api/loans/7 -H 'Content-Type: application/json' -d '{"reader":"Ada"}'
```

The in-memory database retains data only for the lifetime of the connection. Each worker process has its own database.
For other deployment options, see [Web Server](extensions/server.md).

## Defining a Transaction Boundary {#transactions}

A batch of loans requires a group of writes to commit or roll back together. The following `Transaction` unit is a
[callable dependency provider](extensions/injection.md#providers). Each request starts a transaction on entering the provider.
`scope="call"` specifies that the provider exits before the response is sent.

<!-- uses: quickstart.md#library.py -->
<!-- verify -->
```python title="batch.py"
import asyncio
from collections.abc import AsyncIterator
from typing import Annotated

import httpx

from canary_framework import Canary, dep, init
from canary_framework.web.asgi.app import App, HTTPError, Inject, Response, post
from library import Loans


class Transaction(Canary):
    loans = dep(Loans)

    @init
    def prepare(self):
        self.lock = asyncio.Lock()

    async def __call__(self) -> AsyncIterator[Loans]:
        async with self.lock:
            conn = self.loans.db.conn
            assert conn is not None
            conn.execute("BEGIN")
            try:
                yield self.loans
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise


class LibraryApi(App):
    transaction = dep(Transaction)

    @post("/loans")
    async def borrow(
        self,
        body: list[int],
        reader: str,
        loans: Annotated[Loans, Inject(Transaction, scope="call")],
    ) -> Response:
        for copy_id in body:
            if not loans.borrow(copy_id, reader):
                raise HTTPError(409, "already on loan")
        return Response(status=201)


async def main():
    async with LibraryApi() as app, httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for copies in ([7], [8, 7], [8]):
            response = await client.post("/loans?reader=Ada", json=copies)
            print(copies, response.status_code)


asyncio.run(main())
```

```text title="python batch.py"
opened
[7] 201
[8, 7] 409
[8] 201
closed
```

The second request inserts copy 8 before encountering a conflict on copy 7. The `HTTPError` propagates to the `yield`,
where the provider rolls back and re-raises the exception. The third request can insert copy 8, confirming the rollback.

Replacing the exception with `return Response(status=409)` causes the provider to resume normally after `yield` and commit the first write.
The third request then also returns 409. **The transaction manager bases its decision on the exception at exit. The status code determines the HTTP response.**

The lock serializes transactions on one connection. With an asynchronous pool, a provider typically borrows a connection per call
and encloses `yield` in the driver's transaction context manager. See [Request Resource Lifetimes](extensions/injection.md#transactions).
