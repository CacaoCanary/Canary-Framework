# Request Dependency Injection

Dependencies in a web application often have different lifetimes. For example, a connection
pool is available for the lifetime of the application, while a connection participating in
a transaction belongs to a single request. An application can reference a pool unit with
[`dep()`](../dependency-injection.md). An endpoint method can declare an argument of type
`Annotated[T, Inject(provider)]` to obtain a value from a provider during request processing.

A provider can declare its own inputs and depend on other providers. During initialization,
Canary resolves these dependencies and includes all external inputs in the endpoint's
[parameter binding](app.md#parameters). Providers run only after those inputs pass validation.

## Provider Invocation and Result Sharing {#providers}

Within a request, multiple references to the same provider share the result of its first
invocation. For example, the following endpoint returns both a greeting and its language.
It depends on `Language` directly and indirectly through `greeting`. The example requires
`canary-framework[app]` and `httpx`.

<!-- verify -->
```python title="languages.py"
import asyncio
from typing import Annotated

import httpx

from canary_framework import Canary, dep
from canary_framework.web.asgi.app import App, Inject, Request, get


class Language(Canary):
    def __call__(self, request: Request) -> str:
        lang = request.headers.get("accept-language", "zh")
        print("resolve", lang)
        return lang


async def greeting(language: Annotated[str, Inject(Language)]) -> str:
    return "你好" if language.startswith("zh") else "Hello"


class Site(App):
    language = dep(Language)

    @get("/welcome/{name}")
    async def welcome(
        self,
        name: str,
        text: Annotated[str, Inject(greeting)],
        language: Annotated[str, Inject(Language)],
    ) -> dict[str, str]:
        return {"message": f"{text}, {name}", "language": language}


async def main():
    async with Site() as app:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            for lang in ("zh", "en"):
                headers = {"accept-language": lang}
                response = await client.get("/welcome/Ada", headers=headers)
                print(response.json()["message"])


if __name__ == "__main__":
    asyncio.run(main())
```

```text title="python languages.py"
resolve zh
你好, Ada
resolve en
Hello, Ada
```

The application owns the `Language` unit. Each request calls `Language.__call__` once and
shares the result between the endpoint and `greeting`. Declare a callable unit type with
`dep(Language)` directly on the `App` or `Router` that owns the endpoint. An instance supplied
through `provide` before startup works here too. A provider can also be a function, coroutine
function or callable object. Keep request data off shared unit attributes.

A provider may be the sole consumer of a path variable. Providers are responsible for returning
the declared types. In the endpoint table an injected parameter has `source="inject"` and
`param.inputs` lists its provider's parameters.

Cycles, duplicate markers, defaults on injected parameters and conflicting scopes for one
provider raise `DeclarationError`. Define providers and units at module scope so Python can
resolve postponed annotations.

## Request Resource Lifecycle {#transactions}

In a generator provider, `yield` separates acquisition from release. The choice of scope
depends on whether the last use occurs within the method or while sending the response body.
The [transaction example](../web-service.md#transactions) illustrates how the timing of a
commit affects error handling.

On WebSockets, the connection shares provider results across all of its messages.

Import `Context` from `canary_framework` and declare `ctx: Context` on a handler or provider.
OpenAPI omits this parameter. A handler receives `call`. A provider receives its declared
lifetime, defaulting to `request`. `Context.current()` always points to the innermost execution.
To keep a resource through transmission, use the request provider's `await ctx.enter(...)`
or `await request.enter(...)`. Both use [execution contexts](../context.md).

An ordinary `return` passes a value. A shared client or pool stays with its owner even when it
implements `__aenter__`. For a request resource, yield once or register it in an async provider.

```python
from canary_framework import Context


async def connection(ctx: Context):
    return await ctx.enter(pool.borrow())
```

Even a manager returning itself enters and exits exactly once. Each scope releases resources
in reverse order. For a single-yield provider, use the generator function directly without
`@contextmanager` or `@asynccontextmanager`.

| Declaration | Exit | Use for |
|---|---|---|
| `Inject(factory, scope="call")` | Before sending the HTTP response or when the WebSocket endpoint returns | Transactions that must commit before reporting success |
| `Inject(factory)` or `scope="request"` | After sending the complete HTTP response or when connection handling ends | Cursors backing streaming responses, subscriptions |

A `call` provider can depend on a `request` provider. The reverse dependency would release
a borrowed resource too early and fails at application initialization.

```python
from collections.abc import AsyncIterator

from canary_framework.web.asgi.app import Response


async def rows() -> AsyncIterator[AsyncIterator[str]]:
    async with database.stream_rows() as cursor:
        yield cursor


class Export(App):
    @get("/export")
    async def export(self, stream: Annotated[AsyncIterator[str], Inject(rows)]) -> Response:
        return Response(stream, media_type="text/csv")
```

Here your application supplies `database.stream_rows()`, an async context manager. The
streaming response keeps reading from the cursor after the endpoint returns. You can also
acquire resources explicitly in an async handler.

```python
cursor = await request.enter(database.stream_rows())
transaction = await request.enter(database.begin(), scope="call")
```

`socket.enter(...)` works the same way. Each explicit call to `enter` acquires a resource.
Use declarative injection to share one result by provider identity.

## Failure and Cancellation

When an endpoint or a provider raises an exception, cleanup receives the exception before
`@error` builds an error response. A failed commit can be handled the same way. On disconnect, resources receive
`ClientDisconnect` and the application finishes the request after cleanup. Other failures
after transmission starts propagate after cleanup. A second failure during cleanup adds a note to the original exception. Returning
a response with an error status still counts as a normal return. Raise an exception when a
transaction needs to roll back.

Ordinary synchronous functions run in the thread pool. Cancellation waits for the synchronous
call to finish before releasing its borrowed resources, so give blocking operations appropriate
timeouts. Generator entry and exit and synchronous context manager entry and exit happen on
the request task. Use async context managers for blocking I/O.
