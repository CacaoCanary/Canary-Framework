# HTTP Requests and Responses

An endpoint can declare inputs for [parameter binding](app.md#parameters) or access
the HTTP request through `Request`. Binding is convenient for structured data. Direct
access is useful for large uploads, incremental processing, and detecting disconnects.
A `Response` lets the endpoint specify a status, headers, and either bytes or an asynchronous stream.

## Reading and Limiting the Request Body

`await request.body()` reads and caches the full body. `request.stream()` provides chunks
of bytes for one-pass processing. Both apply `max_body_size` in bytes. The following
application sets a limit of six bytes to illustrate the distinction between characters
and bytes. The example requires `canary-framework[app]` and `httpx`.

<!-- verify -->
```python title="count_bytes.py"
import asyncio

import httpx

from canary_framework.web.asgi.app import App, Request, post


class Uploads(App):
    max_body_size = 6

    @post("/count")
    async def count(self, request: Request) -> int:
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
        return size


async def main():
    async with Uploads() as app:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            ok = await client.post("/count", content="你好".encode())
            print(ok.status_code, ok.json())
            large = await client.post("/count", content="你好呀".encode())
            print(large.status_code)


if __name__ == "__main__":
    asyncio.run(main())
```

```text title="python count_bytes.py"
200 6
413
```

Each of these characters takes three bytes in UTF-8. Two fit exactly and a third exceeds the limit.
Counting chunks avoids holding the entire payload. Choose `body()` if later code needs another read
and you can afford to cache the whole body.

- `max_body_size` counts bytes as they arrive and raises `HTTPError(413)` when the limit is exceeded. With `None`, ordinary bodies are unbounded and forms retain their separate default limit. Set an explicit limit on the application to cap large requests.
- A stream is single-use. Calling `body()` first makes the bytes replayable. Reading raw bytes after consuming the stream or parsing a form raises `RuntimeError`.
- A client leaving before the last chunk raises `ClientDisconnect`. The application ends the exchange without treating the partial body as complete.

## Reading an Upload While Sending a Response

When the handler returns, Canary cannot predict whether a response generator will ever
read the upload. By default, `request.stream()` grants access through the end of `call`.
During a streaming response Canary discards unread chunks to observe a disconnect even
mid-upload. Discarded bytes count toward the size limit. Monitoring stops as soon as the
response finishes.

If the response depends on more input, obtain an iterator with `scope="request"` before
returning. This reserves the only reader immediately. I/O starts on the first iteration.
If you previously called `request.stream()` inside `convert()`, move that call outside.

<!-- verify -->
```python title="preview.py"
import asyncio

import httpx

from canary_framework.web.asgi.app import App, Request, Response, post


class Imports(App):
    budget = 30

    @post("/preview")
    async def preview(self, request: Request) -> Response:
        source = request.stream(scope="request")

        async def convert():
            try:
                async for chunk in source:
                    yield chunk.upper()
            finally:
                await source.aclose()

        return Response(convert(), media_type="application/octet-stream")


async def main():
    async with Imports() as app:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post("/preview", content=b"canary")
            print(response.status_code, response.content)


if __name__ == "__main__":
    asyncio.run(main())
```

```text title="python preview.py"
200 b'CANARY'
```

- Give unread input crossing the end of `call` a finite `App.budget` or an inherited [execution budget](client.md). The 30 seconds here start when the request begins. A missing deadline raises `LifecycleError` before headers go out.
- The last chunk releases the input deadline before the application sees it. If you only need the first few chunks, call `await source.aclose()` promptly. This works even before iteration starts. A `break` alone cannot guarantee release.
- Only the borrower can read the upload. While it waits for another event, Canary cannot simultaneously read a disconnect. Expiry cancels transmission with `TimeoutError` and waits for cleanup. Once headers go out, a second error response is impossible. Cancellation still requires cooperation from the producer.
- Ordinary uploads, completed reads, cached replays, byte responses, `HEAD` and bodyless statuses need no extra budget. A client using `Expect: 100-continue` may wait for permission to upload. Read the first chunk before returning if needed.

## Forms and Uploads

Install `canary-framework[app]` to parse both URL-encoded and multipart forms.

```python
from canary_framework.web.asgi.app import App, Request, UploadFile, post


class ImportApi(App):
    @post("/import")
    async def inspect_files(self, request: Request) -> list[tuple[str, int]]:
        form = await request.form(max_fields=20, max_files=4)
        return [
            (item.filename, item.size)
            for item in form.getlist("files")
            if isinstance(item, UploadFile)
        ]
```

`form()` caches the first parsed `FormData`. Use `form[name]` for the last value and `form.getlist(name)` for every occurrence. Each value is UTF-8 text or an `UploadFile`. Defaults allow 1,000 fields, 100 files and 16 MiB in total. An explicit `max_body_size` replaces that byte limit and includes multipart boundaries and headers. Oversized forms return 413, malformed forms 400, and unsupported media types 415.

Files spill to temporary storage above 1 MiB. Treat `filename` and `content_type` as client metadata and choose your own local paths. `size` counts file bytes. Read chunks with `await item.read(65536)` and rewind with `await item.seek(0)`. Use `await item.close()` for early release. The application closes all uploads when the exchange ends. Copy data before then if another task will use it later.

## Headers and Cookies

HTTP and WebSocket connections expose `headers` and `cookies`. Header names are case-insensitive. Use `headers.getlist("link")` for repeated values. Assignment to `response.headers[name]` replaces previous values, and `response.headers.add(name, value)` appends one.

```python
from canary_framework.web.asgi.app import Response

response = Response.json({"ok": True})
response.set_cookie("theme", "dark", max_age=3600, secure=True, httponly=True)
response.delete_cookie("previous", path="/")
```

Each call appends a separate `Set-Cookie` field. Use the original path and domain when deleting a cookie. Read a value with `request.cookies.get("theme")`.

## Files and Events

Use `FileResponse` to stream a file from an application-selected path. `EventStream` encodes an async iterable as server-sent events (SSE).

```python
from collections.abc import AsyncIterator

from canary_framework.web.asgi.app import App, EventStream, FileResponse, ServerSentEvent, get


class Reports(App):
    @get("/download")
    async def download(self) -> FileResponse:
        return FileResponse("data/latest.csv", filename="report.csv")

    @get("/progress")
    async def progress(self) -> EventStream:
        async def events() -> AsyncIterator[str | ServerSentEvent]:
            yield "Started"
            yield ServerSentEvent("Done", event="progress", id="2", retry=3000)

        return EventStream(events())
```

`FileResponse` reads 64 KiB chunks by default and returns 404 for a missing file. `HEAD` sends only headers without consuming a file or event stream. Event data may span multiple lines. `retry` is measured in milliseconds.

The application closes iterators that support `aclose()` on completion, send failure, cancellation or client disconnect. Acquire and release subscriptions and cursors inside the generator with `try/finally`. Perform checks that may return an HTTP error before constructing the response. Once headers go out, the status cannot change.
