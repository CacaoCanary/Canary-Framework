---
lab: request
---

# Web Applications

The `canary_framework.web.asgi.app` module provides support for HTTP and WebSocket.
An `App` is a unit that implements the ASGI interface. It can declare endpoints directly
and include groups of endpoints by declaring dependencies on `Router` units. Both forms
use the same facilities for binding parameters, processing return values, and handling exceptions.

## Applications and Routers {#a-complete-example}

A `Router` groups related operations under a common path prefix and lets them share dependencies.
The following application exposes a resource identified by an account number.
The example requires `canary-framework[app]` and `httpx`.

<!-- verify -->
```python title="application.py"
import asyncio

import httpx

from canary_framework import dep
from canary_framework.web.asgi.app import App, Router, get


class AccountApi(Router, prefix="/accounts"):
    @get("/{account_id}")
    async def get_account(self, account_id: int) -> dict[str, int]:
        return {"id": account_id}


class AccountApplication(App):
    accounts = dep(AccountApi)


app = AccountApplication()


async def main() -> None:
    async with app:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/accounts/7")
            print(response.status_code, response.json())
            response = await client.get("/accounts/invalid")
            print(response.status_code, response.json()["detail"][0]["loc"])


if __name__ == "__main__":
    asyncio.run(main())
```

```text title="python application.py"
200 {'id': 7}
422 ['path', 'account_id']
```

During initialization, Canary combines the prefix of `AccountApi` with the path on the method
to form `/accounts/{account_id}`. Both requests match the same method. Only the first path
variable can be converted to an `int`, so `get_account()` runs once. In the second response,
`path` and `account_id` identify the source and name of the invalid input.

### Application Lifecycle {#serve}

In the example, an asynchronous context manager controls the application lifecycle.
`ASGITransport` invokes the application in process. An ASGI server that supports the lifespan
protocol can manage the same `app` object by sending startup and shutdown messages.

```bash
uvicorn application:app --lifespan on
```

This command requires a separate installation of Uvicorn. Applications that manage their own
listening socket can declare `AccountApplication` as a dependency of [`Server`](server.md#port).
See [Developing a Web Service](../web-service.md) for a complete example and
[Versioning and Compatibility](../versioning.md#extensions) for the status of the web module.

## Routing

A `Router` is a unit with a prefix, and `get` / `post` / `put` / `patch` / `delete` / `head` / `options` mark its
methods as endpoints. When an app or a parent router declares a child router with `dep()`, Canary appends the child prefix to the parent path.

- An endpoint with no explicit path uses its router's prefix. A method annotated with `@get` on `AccountApi` would handle `GET /accounts`.
- A path variable such as `{name}` occupies an entire segment.
- The `status` argument specifies the success status, as in `@post(status=201)`.
- Only direct dependencies of an `App` or another router are mounted. A router declared by two parents appears under both prefixes and uses the same instance.
- Calling `await app.accounts.get_account(7)` directly bypasses HTTP input binding and access checks.

!!! note "Class namespace"
    Python resolves names in a class body in definition order. A method named `get` shadows
    subsequent uses of the `get` decorator. Use a descriptive method name such as `get_account`
    or import the decorator under an alias.

### Matching

At `@init` the application flattens every endpoint into one table:

- a path without parameters wins over one with: `/books/new` before `/books/{book_id}`;
- between two with parameters, the leftmost static segment wins: `/a/b/{y}` before
  `/a/{x}/c`;
- a trailing slash matters, and nothing is redirected;
- `HEAD` is answered by `GET` when it has no endpoint of its own.

## Request Processing {#trace}

Once an HTTP request matches an endpoint, Canary invokes its [guards](middleware.md) and
then binds and validates input for the endpoint and all its [providers](injection.md).
After validation, Canary invokes the providers in dependency order and calls the endpoint method.
An exception at any of these steps transfers control to [exception handling](#errors).

<!-- canary-trace -->

The following endpoint requires membership and an integer book identifier. For the purpose
of illustrating the invocation order, `Member` uses a single request header to simulate
an access check. The `language` provider supplies the language argument.

<!-- verify -->
```python title="requests_demo.py"
import asyncio
from typing import Annotated

import httpx

from canary_framework import dep
from canary_framework.web.asgi.app import App, Connection, Guard, Inject, get, use


class Member(Guard):
    async def check(self, connection: Connection) -> bool:
        return connection.headers.get("x-member") == "yes"


def language() -> str:
    print("provider")
    return "en"


class LibraryApi(App):
    member = dep(Member)

    @get("/books/{book_id}")
    @use(Member)
    async def book(
        self, book_id: int, lang: Annotated[str, Inject(language)]
    ) -> dict[str, object]:
        return {"id": book_id, "lang": lang}


async def main() -> None:
    async with LibraryApi() as api:
        transport = httpx.ASGITransport(app=api)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            for path, member in [("7", "yes"), ("x", "yes"), ("x", "no")]:
                r = await client.get(f"/books/{path}", headers={"x-member": member})
                data = r.json()
                if r.status_code == 422:
                    data = data["detail"][0]["loc"]
                print(r.status_code, data)


asyncio.run(main())
```

```text title="python requests_demo.py"
provider
200 {'id': 7, 'lang': 'en'}
422 ['path', 'book_id']
403 {'detail': 'Forbidden'}
```

The last two requests have identical paths. The second passes the access check and fails
parameter binding, resulting in a 422 response. The guard rejects the third request with
403 before binding occurs. Only the first request results in a call to `language`.

A guard is appropriate for decisions based on headers or raw path variables. A provider
can defer an operation such as obtaining a database connection until input is valid.
A [`Monitor`](observability.md) around the router can also record rejected requests.

## Parameter Binding {#parameters}

By default the binder recognizes `Request` and `WebSocket`, path parameter names, the
parameter named `body`, then query values. Endpoints and dependency providers can select a
source explicitly with `Annotated`. Pydantic constraints still apply.

```python
from typing import Annotated

from pydantic import BaseModel, Field

from canary_framework.web.asgi.app import Body, Cookie, Header, Path, Query, Router, post


class NewReader(BaseModel):
    name: str


class Readers(Router):
    @post("/{reader_id}", validate_response=True)
    async def rename(
        self,
        number: Annotated[int, Path("reader_id")],
        data: Annotated[NewReader, Body()],
        x_team: Annotated[str, Header()],
        page: Annotated[int, Query("p"), Field(gt=0)] = 1,
        lang: Annotated[str, Cookie()] = "en",
    ) -> dict[str, str]:
        return {"name": data.name, "team": x_team, "lang": lang}
```

- `Path`, `Query`, `Header`, `Cookie`, `Form` and `File` take an optional external name. The default
  is the parameter name. `Header()` also converts underscores to hyphens. Path values are required.
- Use `list[T]` for repeated query values, headers and form fields. Use `UploadFile` or
  `list[UploadFile]` with `File()`. The request closes uploaded files. See [HTTP](http.md).
- `Body()` reads the entire JSON body or raw data for `bytes`. An unannotated `body` accepts
  any JSON. An endpoint and all its providers can declare one body or any number of form fields.
- WebSocket handshakes accept path, query, header and cookie inputs.

Nonempty JSON bodies accept `application/json` and `application/…+json` with optional media
parameters. An absent `Content-Type` still allows JSON parsing. A different explicit type or
multiple values give 415. Raw `bytes` are unrestricted. An empty body counts as missing.

### Default Values

Canary omits a missing optional keyword. Python creates function defaults at definition time,
so two requests could mutate the same list. During assembly Canary raises `DeclarationError`
for direct `list`, `dict`, `set` and `bytearray` defaults on external HTTP, WebSocket and
provider inputs, even through a variable.

| Need | Declaration |
| --- | --- |
| Read-only repeated query parameters | `tag: tuple[str, ...] = ()` |
| A mutable list for this call | `tag: list[str] | None = None`, then create a list or copy the input inside the function |
| State shared during one request | [Inject](injection.md) or `Context` |
| A Pydantic model field | `Field(default_factory=list)` |

The check looks only at direct defaults. Applications control sharing inside nested objects
and custom instances.

A failed validation is answered with 422, reporting every failed parameter at once:

```json
{"detail": [{"loc": ["query", "limit"], "msg": "Input should be a valid integer, ...", "type": "int_parsing"}]}
```

## Synchronous and Asynchronous Methods

- An `async def` endpoint runs on the event loop.
- A plain `def` endpoint runs in a thread pool (`asyncio.to_thread`), so the blocking calls
  inside it — a synchronous database driver, `requests`, file access — do not hold other
  requests.

These rules also apply to `@error` handlers. Blocking operations in asynchronous methods
block the event loop. Synchronous methods can execute concurrently with other calls,
so access to mutable state on a shared unit must be thread-safe.

## Return Values and Responses

| Returned | Answer |
|---|---|
| a `Response` | sent as it is |
| `None` | empty, 204 (or the `status` written on the mark) |
| anything else | serialised to JSON by the return annotation |

By default the return annotation controls serialization. Set `validate_response=True` to
validate first. Invalid results produce a 500 by default. Explicit `Response` values pass through.

An explicit `Response` controls the status code, headers, and content type. The following examples return plain text, JSON with a `Location` header, and an event stream.

```python
return Response("pong")                                     # plain text
return Response.json({"id": 7}, status=201, headers={"location": "/readers/7"})
return Response(self.events(), media_type="text/event-stream")   # an async iterator: streamed
```

## Exception Handling {#errors}

```python
raise HTTPError(404, "no such reader")
```

An endpoint or a service it calls can raise `HTTPError`. The default response body has
the form `{"detail": ...}`. The framework also uses `HTTPError` for an unmatched path (404),
an unsupported method (405), or a validation failure (422).

The `@error(ExceptionType)` decorator registers an exception handler on the application.
If more than one handler matches, Canary selects the handler whose declared type is
closest to the exception type. Handler return values follow the same conversion rules
as endpoint return values.

```python
from canary_framework.web.asgi.app import App, HTTPError, Request, Response, error


class LibraryApi(App):
    @error(HTTPError)
    def envelope(self, request: Request, exc: HTTPError) -> Response:
        body = {"code": exc.status, "msg": exc.detail}
        return Response.json(body, status=exc.status, headers=exc.headers)
```

The example preserves `exc.headers`. This matters for responses such as 405, which
use the `Allow` header to identify the supported methods. Handlers belong to the
application. Two applications mounting the same router can handle its exceptions differently.

For other exceptions with no matching handler, the application responds with 500
and logs the exception through `canary_framework.web.asgi.app`. The response contains
no internal error details.

## Middleware

An `App`'s `self.app` is an ASGI application. A subclass's `@init` runs after it is built, so
wrapping it is enough, and any ASGI middleware works. See [middleware and guards](middleware.md) for unit-based interception. For CORS you can use Starlette's `CORSMiddleware`.

```python
from starlette.middleware.cors import CORSMiddleware

from application import AccountApplication
from canary_framework import init


class CorsApplication(AccountApplication):
    @init
    def wrap(self) -> None:
        self.app = CORSMiddleware(self.app, allow_origins=["*"])
```

## WebSocket

`@websocket` marks a method as a WebSocket endpoint, written in the same router as HTTP
endpoints:

```python
from canary_framework.web.asgi.app import Router, WebSocket, websocket


class RoomApi(Router, prefix="/rooms"):
    @websocket("/{room}")
    async def chat(self, socket: WebSocket, room: str, name: str = "guest") -> None:
        async for message in socket:
            await socket.send(f"{name}@{room}: {message}")
```

- Handshakes bind and validate path, query, header and cookie inputs. A parameter annotated
  `WebSocket` is the connection itself. Use `Header` or `socket.headers` to read request headers.
  Body, form, file and `Request` parameters are unavailable.
- It must be `async def`; its return value is ignored.
- One path may have both an HTTP endpoint and a WebSocket endpoint; each answers its own kind.

The connection:

| Method or property | Description |
| --- | --- |
| `await socket.receive()` | the next message: `str` for a text frame, `bytes` for a binary one |
| `async for message in socket` | every message, ending normally when the client leaves |
| `await socket.send(data)` | a `str` as a text frame, `bytes` as a binary one |
| `await socket.send_json(data)` | JSON in a text frame; pydantic models and dataclasses work |
| `await socket.accept(subprotocol, headers=...)` | accept the handshake |
| `await socket.close(code, reason)` | close; before accepting, this refuses the handshake |
| `headers`, `query`, `path_params`, `closed` | the first three as on `Request`; `closed` once it is closed |

The first send or receive accepts the handshake automatically. Call `accept()` explicitly
to select a subprotocol or add response headers. The application parses JSON messages,
for example with `Note.model_validate_json(await socket.receive())`.

Once the peer disconnects, direct send and receive calls raise `WebSocketClosedError`.
Canary treats this as normal termination. An endpoint can release connection resources
in a `finally` block.

### Handshake and Error Handling

Before accepting the handshake, an endpoint can reject the connection by raising
`HTTPError`. If the server supports WebSocket denial responses, the client receives
the specific HTTP error, such as 404 or 422. Otherwise, the client receives 403.
Since the initial send or receive accepts the handshake, access checks should precede it.

```python
@websocket("/admin")
async def admin(self, socket: WebSocket, token: str) -> None:
    if not self.auth.check(token):
        raise HTTPError(403, "bad token")
    ...
```

After accepting, an `HTTPError` closes with 1008, and any other exception closes with 1011 and
is logged. If the endpoint returns with the connection still open, it is closed with 1000.
`@error` handlers apply to HTTP endpoints only.

On shutdown, Uvicorn closes active connections with code 1012. An endpoint waiting
on an unrelated operation can still delay shutdown. The [web server](server.md)
option `timeout_graceful_shutdown` limits this wait.

`canary-framework[server]` includes `wsproto`. For an independent Uvicorn installation,
install `wsproto` and pass `--ws wsproto`. See [Web Server](server.md) for protocol options.

## Endpoint Table { #endpoints }

After initialization, `App.endpoints` provides a read-only collection of all endpoints.
Each `Endpoint` exposes the following attributes.

| Attribute | Meaning |
| --- | --- |
| `method`, `path` | the HTTP method (`"WEBSOCKET"` for a WebSocket endpoint) and the full path template, prefixes included |
| `status` | the status of a successful answer; a method returning `None` is answered with 204 when this is 200 |
| `call`, `name` | the bound method itself — its docstring is there — and its qualified name, such as `AccountApi.get_account` |
| `params` | Each `Param` has a `name`, external `alias`, `source`, `annotation`, `default` and `required`. Injected parameters expose provider parameters as `inputs`. |
| `returns` | the return annotation; `Any` when there is none, `type(None)` for `-> None` |

The application's own endpoints come first, then those of the routers it depends on, in
declaration order. The HEAD that a GET answers is not listed separately.

[`OpenAPI`](openapi.md) reads this table. To generate just the document, call
`canary_framework.web.asgi.app.openapi.openapi(app.endpoints, "Library")`.

## Declaration Validation

These raise `DeclarationError` at `@init` or when the class is defined, rather than when a
request arrives:

- two endpoints for the same method and path;
- a path parameter with no parameter to receive it;
- a parameter that looks like a request body (a pydantic model, a dataclass, a `dict`) and
  has neither the name `body` nor an explicit source;
- `*args` / `**kwargs`, or an annotation that cannot be resolved or validated;
- a prefix that does not start with `/`, or ends with one;
- a WebSocket endpoint that is not `async def`, or has a `body` or `Request` parameter; an HTTP
  endpoint with a `WebSocket` parameter.

The host application manages static directories and background scheduling.

## Testing

Use [`running`](test.md) as for any unit. Without a network:

```python
async with running(AccountApplication) as api:
    transport = httpx.ASGITransport(app=api)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/accounts/7")
        assert response.json() == {"id": 7}
```

Over a real socket: write `port = 0` on a subclass of `Gateway`; see [Web server](server.md).

httpx does not speak WebSocket, so test WebSocket endpoints over a real socket, with
`websockets` as the client:

```python
async with running(Gateway) as gateway:     # a subclass of Gateway with port = 0
    async with websockets.connect(f"ws://127.0.0.1:{gateway.port}/rooms/a") as client:
        await client.send("hi")
        assert await client.recv() == "guest@a: hi"
```
