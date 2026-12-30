# FastAPI Integration

A FastAPI application can use `Depends` to supply Canary units to path operation functions.
The deployment model determines which component manages the root unit. This guide uses `library.py` from the [quick start](quickstart.md#library).

## Application-managed Lifecycle {#lifespan}

An existing FastAPI application typically uses `lifespan` to manage application resources.
The following example creates a `Loans` instance each time the application enters `lifespan` and stores it in the application state.
Install the example dependencies with `python -m pip install fastapi httpx`.

<!-- uses: quickstart.md#library.py -->
<!-- verify -->
```python title="existing_app.py"
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from library import Loans


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with Loans() as loans:
        app.state.loans = loans
        yield


app = FastAPI(lifespan=lifespan)


async def current_loans(request: Request) -> Loans:
    return request.app.state.loans


@app.post("/loans/{copy_id}", status_code=201)
async def borrow(copy_id: int, reader: str, loans: Annotated[Loans, Depends(current_loans)]):
    if not loans.borrow(copy_id, reader):
        raise HTTPException(409, "already on loan")
    return {"reader": reader}


if __name__ == "__main__":
    for _ in range(2):
        with TestClient(app) as client:
            for name in ("Ada", "Lin"):
                response = client.post("/loans/7", params={"reader": name})
                print(name, response.status_code)
```

```text title="python existing_app.py"
opened
Ada 201
Lin 409
closed
opened
Ada 201
Lin 409
closed
```

Each `TestClient` context starts the application once. During a run, `current_loans` returns the same instance for every request.
The second run uses a new instance. Constructing the root outside `lifespan` would cause subsequent runs to start an already closed root.

## Server-managed Lifecycle {#server}

When FastAPI needs to share a unit with other dependencies of the server, declare that unit as a dependency of `Server`.
The following example accesses the application over a local port. Install `python -m pip install "canary-framework[server]" fastapi httpx` before running it.

<!-- uses: quickstart.md#library.py -->
<!-- verify -->
```python title="gateway_loans.py"
import asyncio
from typing import Annotated

import httpx
from fastapi import Depends, FastAPI, Request

from canary_framework import dep, init
from canary_framework.test import unit
from canary_framework.web.asgi.server import Server
from library import Loans


async def current_loans(request: Request) -> Loans:
    return unit(request.app.state.root, Loans)


class Gateway(Server):
    loans = dep(Loans)
    port = 0

    @init
    def build(self):
        api = FastAPI()
        api.state.root = self

        @api.post("/loans/{copy_id}")
        async def borrow(
            copy_id: int, reader: str, loans: Annotated[Loans, Depends(current_loans)]
        ) -> bool:
            return loans.borrow(copy_id, reader)

        self.app = api


async def main():
    async with Gateway() as server:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{server.port}", trust_env=False
        ) as client:
            for reader in ("Ada", "Lin"):
                response = await client.post("/loans/7", params={"reader": reader})
                response.raise_for_status()
                print(reader, response.json())


if __name__ == "__main__":
    asyncio.run(main())
```

```text title="python gateway_loans.py"
opened
Ada True
Lin False
closed
```

The server stores the root in the application state during initialization. The database connection opens during startup.
`unit(request.app.state.root, Loans)` retrieves the running instance by its declared type.
The [`unit()`](extensions/test.md#lookup) helper ships with the core and works independently of a testing framework.

For applications that also require their own startup and shutdown callbacks, see [ASGI lifespan support](extensions/server.md#lifespan).
