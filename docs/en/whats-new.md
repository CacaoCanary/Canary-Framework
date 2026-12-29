# What's New in 1.4

Use `dep()` for the application pool and [`Inject`](extensions/injection.md) to acquire a
transaction or cursor for each request. A transaction can commit before transmission while a
streaming response can keep its cursor until the last chunk.

## Upgrading from 1.3

- `pip install -U canary-framework` is equivalent to installing `canary-framework[core]`.
  Both use only the standard library.
- For application units, run `pip install -U "canary-framework[app]"` to include the multipart
  parser. Choose `[web]` to add the server or `[all]` to include configuration too.
  See [installation](quickstart.md) for all options.
- Reading an interrupted HTTP body raises `ClientDisconnect`. The application releases its
  resources and ends the exchange. A 405 response now lists HEAD in `Allow` when GET handles HEAD.

## One declaration for inputs and documentation

```python
from typing import Annotated

from canary_framework.web.asgi.app import Header, Inject, OpenAPI, get


def language(x_language: Annotated[str, Header()] = "en") -> str:
    return x_language


class Greeting(OpenAPI):
    title = "Greeting API"

    @get("/hello/{name}")
    async def hello(self, name: str, lang: Annotated[str, Inject(language)]) -> str:
        return f"你好，{name}" if lang == "zh" else f"Hello, {name}"


app = Greeting()
```

Save this as `main.py`, install `[web]` and run `uvicorn main:app`. Open `/docs` to see
the `x-language` header read by the provider. Send `GET /hello/Canary` with this header set
to `zh` to receive `"你好，Canary"`. Subclass [`OpenAPI`](extensions/openapi.md) to enable
`/openapi.json`, `/docs` and `/redoc`. A plain `App` keeps its existing routes.

## Inside a request

- [Middleware and guards](extensions/middleware.md) run at the application, router or endpoint
  level. A guard can reject a request before any endpoint provider runs.
- Each provider runs once per request or WebSocket connection. Use `scope="call"` for cleanup
  before transmission. The default `scope="request"` releases resources after the last chunk
  or on disconnect.
- [HTTP](extensions/http.md) adds explicit input sources, form uploads, body limits, downloads and SSE.
- [`Monitor`](extensions/observability.md) supplies request IDs and metrics. Mount the separate
  management application explicitly and restrict access to health checks and dependency graphs.

See also [What's New in 1.3](whats-new-1.3.md).
