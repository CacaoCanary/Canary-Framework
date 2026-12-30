# OpenAPI 3.1

`OpenAPI` extends `App` to generate an OpenAPI 3.1 document from the
[endpoint table](app.md#endpoints) built during initialization. Paths, parameters,
and return types come from endpoint declarations. `@operation` can supply descriptions
and additional responses. Subclassing `OpenAPI` adds the following GET routes.
The application's middleware and access controls apply to these routes as well.

| Path | Purpose |
| --- | --- |
| `/openapi.json` | OpenAPI 3.1 document for clients and tooling |
| `/docs` | Swagger UI |
| `/redoc` | ReDoc |

With `App.path = "/billing"` the built-in routes move to `/billing/openapi.json`,
`/billing/docs` and `/billing/redoc`. `Server` still forwards the original path. Declare
business routes in full, for example `@get("/billing/orders")`. Proxy `root_path` handling stays unchanged.

## Generating the Document

An initialized application can produce its document with `build_document()`. The following example uses `canary-framework[app]` to read the operation ID and response codes for `POST /readers` without starting a server.

<!-- verify -->
```python title="main.py"
import asyncio

from pydantic import BaseModel

from canary_framework import dep
from canary_framework.web.asgi.app import OpenAPI, Router, operation, post


class Reader(BaseModel):
    name: str


class Readers(Router, prefix="/readers"):
    @post(status=201)
    @operation(tags=["Readers"], operation_id="createReader", responses={409: "Reader already exists"})
    async def create(self, body: Reader) -> Reader:
        """Register a reader."""
        return body


class Library(OpenAPI):
    title = "Library"
    version = "1.0.0"
    description = "Loans and readers"
    readers = dep(Readers)


app = Library()


async def main():
    await app.init()
    schema = app.build_document()
    create = schema["paths"]["/readers"]["post"]
    print(schema["openapi"], create["operationId"])
    print(*sorted(create["responses"]))


if __name__ == "__main__":
    asyncio.run(main())
```

```text title="python main.py"
3.1.0 createReader
201 409 415 422
```

`@post` supplies `201`. An incompatible JSON media type gives `415`. Invalid data gives `422`. The author documents `409` with
`@operation`. Remove that declaration and run it again to get `201 415 422`. Returning `409`
on duplicates still requires a check in your code. Here `build_document()` regenerates a
dictionary for inspection. Live requests use the version cached at initialization.

Save this as `main.py` and run `uvicorn main:app` with uvicorn installed, or have a [Server](server.md) depend on `Library`. The application builds and caches the document during `@init` after assembling its endpoint table. A route that conflicts with one of the three documentation routes fails at initialization.

## Mapping the Schema to HTTP Messages

- The first line of the method's docstring supplies the summary. The rest supplies the description. Customize these with `@operation(summary=..., description=..., tags=[...], deprecated=True)`. This decorator adds metadata and leaves request handling unchanged.
- Path, query, header and cookie parameters use their external names. Injected arguments expose their providers' public inputs once per location and name. Framework objects, WebSockets, documentation endpoints and endpoints marked `@operation(include_in_schema=False)` are omitted. Hidden endpoints remain callable.
- Body parameters describe JSON, raw bytes, form fields or file uploads. Pydantic assigns reference names across all models at once, distinguishing input validation from output serialization and resolving model name collisions.
- A `-> None` endpoint with status 200 appears as 204. Use `responses` to describe specific media types and payloads for endpoints returning `Response` directly. An operation with request inputs includes a 422 response by default.
- Automatically generated operation IDs gain numeric suffixes when a method appears more than once. Explicit IDs must be unique. Use consistent parameter names for paths with the same shape, such as `/readers/{id}` for both reads and writes.
- Ordinary parameter defaults appear in the document. Keep secrets out of signature defaults.

### Multiple Constraints on a Single Field

```python
from typing import Annotated
from pydantic import Field
from canary_framework.web.asgi.app import Inject, Query, get


def page_size(n: Annotated[int, Query("limit"), Field(le=3)]) -> int:
    return n


class Search(OpenAPI):
    @get("/search")
    async def search(
        self,
        limit: Annotated[int, Field(ge=1, description="Page size", examples=[2])],
        size: Annotated[int, Inject(page_size)],
    ) -> int:
        return size
```

`GET /search?limit=2` returns `200` with `2`. Both `0` and `4` give `422`. The document
exposes one `limit`. Its `schema.allOf` includes `minimum: 1` and `maximum: 3`. If any
consumer requires a field, it is required. Only a common default is published. Header names
are case insensitive. Each shared provider contributes once. If consumers interpret one
input as both a single value and repeated values, export reports both declaration sites.
Canary does not solve arbitrary constraint combinations.

Annotate `body` with `Annotated[Reader, Field(description="New reader", examples=[{"name": "Ada"}])]`.
The description goes on this operation's `requestBody` and the examples stay on its schema.
Other uses of `Reader` remain independent. Customize named examples and media variants in
`build_document()`.

### Empty Bodies and JSON `null`

| Declaration or value | Wire and document |
| --- | --- |
| `-> Reader | None` with default status | 200 with a reader or 204 with no body. Nested nullable fields still accept `null` |
| Same annotation with `status=202` | Both variants use 202. The description mentions an optional body |
| `Response.json(None)` | 200 with the four bytes `null`. Declare content explicitly for `-> Response` |

## Errors and Security Requirements

Keys in `responses` can be HTTP status codes, ranges like `"5XX"` or `"default"`. Values can be descriptions, JSON model classes or complete OpenAPI Response objects. A string such as `responses={201: "Created"}` changes only the description and preserves inferred content. A model specifies JSON content. A complete object replaces the whole response. Document business errors and middleware replacements explicitly.

```python
from canary_framework.web.asgi.app import get


class Problem(BaseModel):
    detail: str


class Admin(OpenAPI):
    security_schemes = {"bearer": {"type": "http", "scheme": "bearer"}}

    @get("/report")
    @operation(
        security=[{"bearer": []}],
        responses={401: Problem, 503: {"description": "Temporarily unavailable"}},
    )
    async def report(self) -> str:
        return "ready"
```

`security` tells clients how to supply credentials. This example only documents the requirement. The application must enforce access checks separately. An unknown security scheme causes document generation to fail.

## Customization and Offline Use

Override `build_document()` to change the dictionary before publishing it.

```python
class InternalLibrary(Library):
    swagger_js = "/assets/swagger-ui-bundle.js"
    swagger_css = "/assets/swagger-ui.css"
    redoc_js = "/assets/redoc.standalone.js"

    def build_document(self):
        document = super().build_document()
        document["servers"] = [{"url": "/internal"}]
        return document
```

By default the browser loads Swagger UI 5 and ReDoc 2 assets from jsDelivr. Both pages load `./openapi.json` from the same site. Swagger UI's remote validator is disabled. For offline or internal deployments, serve the three files yourself through a reverse proxy or another application and configure the URLs as above.

To export a schema, serve your own UI or choose custom routes, generate a dictionary from a plain application's [endpoint table](app.md#endpoints). Only `init()` is needed.

```python
from canary_framework.web.asgi.app import App
from canary_framework.web.asgi.app.openapi import openapi


class Api(App):
    readers = dep(Readers)


async def export():
    api = Api()
    await api.init()
    return openapi(api.endpoints, title="Library", version="1.0.0")
```
