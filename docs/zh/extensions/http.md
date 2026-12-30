# HTTP 请求与响应

接口可以直接声明经[参数绑定](app.md#parameters)处理的输入，或通过 `Request` 访问原始 HTTP 请求。
前一种方式适合结构已知的输入。处理大文件、逐块转换内容或监测客户端断开时，应用可以直接控制读取过程。
返回 `Response` 可以指定状态码、响应头以及字节内容或异步数据流。

## 请求体的读取与大小限制

`await request.body()` 读取并缓存完整的请求体。`request.stream()` 逐块提供字节，适合一次性处理。
两种方式都按字节数计算 `max_body_size`。以下应用将上限设为 6 字节，以说明字符数与字节数的区别。
示例需要 `canary-framework[app]` 和 `httpx`。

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

这几个汉字各占三个 UTF-8 字节。前两个刚好达到上限，加一个字便会超限。
示例只累计长度，内存开销不会随整段内容一起增长。如果业务需要多次读取同一份内容，`body()` 更合适，代价是缓存完整请求体。

- `max_body_size` 按实际读取的字节累计，超限抛出 `HTTPError(413)`。设为 `None` 时普通请求体没有框架限制，表单仍有单独的默认上限。需要限制大请求时，在应用上显式设置。
- `stream()` 只消费一次。先读 `body()` 就能从缓存重放；直接消费流或解析表单后再读原始字节会抛出 `RuntimeError`。
- 请求体还没收完就断开会抛出 `ClientDisconnect`。应用结束这次调用，已读的半截数据不会作为正常请求体交给接口。

## 响应开始后继续读取上传

接口返回时，Canary 无法预知响应生成器将来是否还要读取上传数据。默认的 `request.stream()`
只借到 `call` 结束。发送流式响应时，框架逐块丢弃剩余输入，才能及时看到半途断开的消息。
丢弃的字节也计入上限。响应先结束时，框架立即停止监听。

若响应依赖后续输入，在接口返回前取得 `scope="request"` 的迭代器。取得时就锁定唯一读取者，
第一次迭代才读取数据。旧代码如果在 `convert()` 内首次调用 `request.stream()`，把这一步移到外面。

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

- 有未读输入要跨过 `call` 时，请设置 `App.budget` 或继承有效的[执行预算](client.md)。这里的 30 秒从请求开始计时。缺少预算会在响应头发出前抛出 `LifecycleError`。
- 最后一块交给业务之前，框架就解除对输入的限时。只看前几块时，及时调用 `await source.aclose()`，即使从未开始迭代也可以归还。单独的 `break` 无法保证这一步。
- 借用期间只有业务能读取上传。若它一直等别的事件，框架也无法同时读到断开消息。截止时按 `TimeoutError` 取消发送并等待清理。响应头发出后无法再发送另一条错误响应。阻塞代码仍需配合取消。
- 普通上传、已读完的输入、缓存重放、字节响应、`HEAD` 和无正文状态都不要求额外预算。使用 `Expect: 100-continue` 的客户端可能在等待服务器允许上传，需要时可在返回前先读一块。

## 表单与上传

安装 `canary-framework[app]` 即可解析 URL 编码表单和 multipart 表单。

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

`form()` 缓存第一次解析的 `FormData`。用 `form[name]` 取最后一个值，用 `form.getlist(name)` 取全部同名值。值是 UTF-8 文本或 `UploadFile`。字段默认最多 1000 项，文件最多 100 个，体积默认 16 MiB。显式配置 `max_body_size` 后采用该字节限制，包含表单边界和头部。超限返回 413，格式有误返回 400，不支持的媒体类型返回 415。

文件超过 1 MiB 时会转存临时文件。`filename` 和 `content_type` 来自客户端，不能直接拿文件名拼本地路径。`size` 是文件字节数。用 `await item.read(65536)` 分块读取，`await item.seek(0)` 回到开头。可提前 `await item.close()`，请求结束时应用也会关闭所有文件。需要稍后处理的内容应在此之前复制出去。

## 请求头与 Cookie

HTTP 和 WebSocket 都提供 `headers` 与 `cookies`。头名不区分大小写，`headers.getlist("link")` 保留重复项。`response.headers[name] = value` 替换同名头，`response.headers.add(name, value)` 追加一条。

```python
from canary_framework.web.asgi.app import Response

response = Response.json({"ok": True})
response.set_cookie("theme", "dark", max_age=3600, secure=True, httponly=True)
response.delete_cookie("previous", path="/")
```

每次调用都会追加独立的 `Set-Cookie`。删除时使用与原 Cookie 相同的路径和域名。读取请求中的值用 `request.cookies.get("theme")`。

## 文件与事件流

用 `FileResponse` 从应用指定的路径分块下载文件。用 `EventStream` 把异步可迭代对象编码成服务端发送事件（SSE）。

```python
from collections.abc import AsyncIterator

from canary_framework.web.asgi.app import App, EventStream, FileResponse, ServerSentEvent, get


class Reports(App):
    @get("/download")
    async def download(self) -> FileResponse:
        return FileResponse("data/latest.csv", filename="报告.csv")

    @get("/progress")
    async def progress(self) -> EventStream:
        async def events() -> AsyncIterator[str | ServerSentEvent]:
            yield "开始"
            yield ServerSentEvent("已完成", event="progress", id="2", retry=3000)

        return EventStream(events())
```

`FileResponse` 默认每次读取 64 KiB，文件不存在时返回 404。`HEAD` 只发送响应头，不消费文件或事件流。事件数据可包含多行，`retry` 单位为毫秒。

应用会在流式发送结束、发送失败、任务被取消或收到客户端断开时关闭支持 `aclose()` 的迭代器。把订阅和游标的获取与清理写在生成器的 `try/finally` 中。响应头一旦发出就无法改写状态码，需要返回 HTTP 错误的检查应在创建响应前完成。
