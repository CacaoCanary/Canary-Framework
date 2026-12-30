---
lab: request
---

# Web 应用

`canary_framework.web.asgi.app` 是一个小的 Web 框架：路由是单元，应用也是单元，而且应用单元
**自己就是一个 ASGI 应用**。它站在 ASGI 协议的应用一侧，依赖 Pydantic 和 python-multipart。

```bash
pip install "canary-framework[app]"        # 只要应用
pip install "canary-framework[web]"        # 应用和服务器单元
```

连接池、客户端等长寿命单元用 `dep()` 声明。每个请求及 WebSocket 连接独有的资源用
[`Inject`](injection.md) 获取。`[app]` 包含[文件上传](http.md)、[中间件与拦截器](middleware.md)、
[OpenAPI](openapi.md) 和[可观测性](observability.md)。

如果处理请求时还要访问其他服务，用 `dep()` 声明 [Cloud 客户端](client.md#gateway)。
应用负责接收请求，客户端负责发起调用。两者共用本次执行的 `Context`，各自管理自己的资源。

## 一个请求会经过哪些检查？ {#trace}

想象读者访问 `/books/x`。图书编号应该是整数，但来访者还没有会员资格。
应该先告诉他编号有误，还是先拒绝访问？选择下面任意一条请求，看框架在哪一步做出决定。

<!-- canary-trace -->

### 不开端口，运行三次请求

安装 `pip install "canary-framework[app]" httpx`，保存为 `requests_demo.py`。
`httpx` 是这里的测试客户端。它把请求直接交给 ASGI 应用，`async with LibraryApi()`
负责初始化和回收。示例用一个请求头演示顺序，正式应用需要校验真实凭据。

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

`provider` 只出现一次。第一条请求通过会员检查和参数校验，`book_id` 从字符串转成整数。
第二条请求在校验时结束，输出只摘取错误位置。第三条的路径同样无效，`Member` 更早拒绝访问，
连参数校验都跳过了。把 `"x"` 换成 `"7"` 再试，第三条仍会得到 `403`。

**顺序影响成本。** [拦截器](middleware.md)可以在读取请求体前拒绝访问，但拿到的是原始路径参数。
依赖已校验业务字段的查询适合放到[提供者](injection.md)里，避免无效输入也借出数据库连接。
如果要观察整次请求，包括被拒绝的请求，可以在路由外包一层 [Monitor](observability.md)。

## 谁来服务它

ASGI 的两侧只认协议，所以可以任意组合：

| 应用 | 服务器 | 怎么写 |
|---|---|---|
| 本包的 `App` | 本框架的 [`Server`](server.md) | `class Gateway(Server): api = dep(LibraryApi)` |
| 本包的 `App` | uvicorn、hypercorn …… | `app = LibraryApi()`，然后 `uvicorn main:app` |
| FastAPI 等别的框架 | 本框架的 [`Server`](server.md) | 在 `Server` 的 `@init` 里 `self.app = fastapi_app` |

第一种，图由 Canary 驱动，监听是生命周期的一部分。第二种，图由服务器的 lifespan 消息驱动：
启动时应用单元连同它的依赖按序 `init`、`start`，停止时逆序回收——于是 `--reload` 与
`--workers` 照常可用：

```python
# main.py
app = LibraryApi()
```

```bash
uvicorn main:app --reload
```

!!! note "暂行 API"
    扩展包在稳定之前可能在次版本中调整，见[版本与兼容性](../versioning.md#extensions)。

## 图书馆的路由如何组合 {#a-complete-example}

下面是较大服务的**结构片段**。`ReaderService`、`LoanApi`、领域模型和异常由业务项目提供。
从 `Gateway.library` 沿 `dep()` 读到 `ReaderApi.show`，沿途的前缀组成 `/api/readers/{reader_id}`。

```python
import asyncio

from canary_framework import dep
from canary_framework.web.asgi.app import App, Request, Response, Router, error, get, post
from canary_framework.web.asgi.server import Server


class ReaderApi(Router, prefix="/readers"):
    readers = dep(ReaderService)

    @get
    async def search(self, keyword: str | None = None, limit: int = 20) -> list[Reader]:
        return await self.readers.search(keyword, limit)

    @get("/{reader_id}")
    async def show(self, reader_id: int) -> Reader:
        return await self.readers.get(reader_id)

    @post(status=201)
    async def create(self, body: NewReader) -> Reader:
        return await self.readers.create(body)


class Api(Router, prefix="/api"):
    readers = dep(ReaderApi)
    loans = dep(LoanApi)


class LibraryApi(App):
    api = dep(Api)

    @error(DomainError)
    async def on_domain_error(self, request: Request, exc: DomainError) -> Response:
        return Response.json({"msg": exc.message}, status=exc.code)


class Gateway(Server):
    library = dep(LibraryApi)
    port = 8010


async def main() -> None:
    async with Gateway():
        await asyncio.Event().wait()


asyncio.run(main())
```

## 路由

`Router` 是带前缀的单元，`get` / `post` / `put` / `patch` / `delete` / `head` / `options` 把它的方法标记为接口。
**聚合就是依赖**：`dep()` 一个路由单元，它就挂在自己之下，前缀逐层叠加。

- 路径省略时即所在单元的前缀本身：上例的 `@get` 对应 `GET /api/readers`。
- `{name}` 是路径参数，必须占一整段。
- 成功时的状态码写在标记上：`@post(status=201)`。
- 路由单元只有被 `App` 或另一个路由单元**直接**依赖时才会被挂载；被两处依赖则出现在两处
  前缀之下，背后是同一个实例。
- 接口方法是普通方法，测试里可以不经 HTTP 直接 `await api.show(3)`。

!!! warning "方法别叫 `get`"
    在类体里定义一个叫 `get` 的方法，会遮住它后面的 `@get`。给方法起别的名字。

### 匹配规则

应用在 `@init` 时把所有接口拍平成一张表：

- 不含参数的路径优先于含参数的：`/books/new` 先于 `/books/{book_id}`。
- 都含参数时，静态段靠左的优先：`/a/b/{y}` 先于 `/a/{x}/c`。
- 尾斜杠严格区分，不做重定向。
- `HEAD` 没有自己的接口时由 `GET` 应答。

## 形参怎么绑定

默认按 `Request` / `WebSocket`、路径同名参数、名为 `body` 的请求体、其余为查询参数的次序推断。
接口和注入提供者可以用 `Annotated` 显式选择来源，保留 Pydantic 的校验约束。

```python
from typing import Annotated
from pydantic import Field
from canary_framework.web.asgi.app import Body, Cookie, Header, Path, Query

class Readers(Router):
    @post("/{reader_id}", validate_response=True)
    async def rename(
        self,
        number: Annotated[int, Path("reader_id")],
        data: Annotated[NewReader, Body()],
        x_team: Annotated[str, Header()],
        page: Annotated[int, Query("p"), Field(gt=0)] = 1,
        lang: Annotated[str, Cookie()] = "zh",
    ) -> dict[str, str]:
        return {"name": data.name, "team": x_team, "lang": lang}
```

- `Path`、`Query`、`Header`、`Cookie`、`Form`、`File` 接受外部名称，默认使用形参名。`Header()` 还会把下划线转为连字符。路径参数必填。
- 查询、请求头、表单可用 `list[T]` 接收重复值。`File()` 配合 `UploadFile` 或 `list[UploadFile]`，文件由请求关闭。见 [HTTP](http.md)。
- `Body()` 读取整个 JSON 请求体，`bytes` 读取原始字节。没有注解的 `body` 接受任意 JSON。一个接口连同所有提供者最多声明一个请求体，不能与表单混用。
- WebSocket 握手支持路径、查询、请求头与 Cookie。

非空 JSON 请求体接受 `application/json` 和 `application/…+json`，可以带 `charset` 等参数。
省略 `Content-Type` 时仍按 JSON 解析。显式指定其他类型或重复该头时返回 415。
原始 `bytes` 不受此限制。空请求体按缺少输入处理。

### 省略参数时，谁创建默认值

输入缺省时，Canary 省略对应关键字，由 Python 使用函数默认值。Python 在定义函数时创建默认值，
两个请求可能修改同一个列表。HTTP、WebSocket 和提供者的外部参数直接引用 `list`、`dict`、
`set` 或 `bytearray` 默认值时，应用会在装配时报 `DeclarationError`，通过变量引用也一样。

| 需求 | 写法 |
| --- | --- |
| 只读的重复查询参数 | `tag: tuple[str, ...] = ()` |
| 请求内要修改列表 | `tag: list[str] | None = None`，函数内创建列表或复制输入 |
| 本次请求内共享状态 | [Inject](injection.md) 或 `Context` |
| Pydantic 模型字段 | `Field(default_factory=list)` |

检查只看直接声明的默认值。嵌套对象和自定义实例的共享由应用负责。

校验失败应答 422，一次报告全部出错的形参：

```json
{"detail": [{"loc": ["query", "limit"], "msg": "Input should be a valid integer, ...", "type": "int_parsing"}]}
```

## 同步与异步

- `async def` 的接口在事件循环里运行。
- 普通 `def` 的接口放进线程池（`asyncio.to_thread`），里面的阻塞调用——同步的数据库驱动、
  `requests`、文件读写——不会卡住别的请求。

`@error` 标记的处理器同样如此。两点要留意：`async def` 里的阻塞调用仍然会卡住整个进程；
线程池里的方法与事件循环并发运行，读写单元上的状态时要自己保证线程安全。

## 返回值与响应

| 返回 | 应答 |
|---|---|
| `Response` | 原样发出 |
| `None` | 空响应，204（标记上另写了 `status` 时用它） |
| 其余 | 按返回注解序列化成 JSON |

默认按返回注解序列化。指定 `validate_response=True` 时会先校验，返回值不符合声明时默认应答 500。显式返回的 `Response` 仍原样发送。

`Response` 用来自己决定状态码、响应头与内容类型：

```python
return Response("pong")                                     # 纯文本
return Response.json({"id": 7}, status=201, headers={"location": "/readers/7"})
return Response(self.events(), media_type="text/event-stream")   # 异步迭代器：流式
```

## 异常

```python
raise HTTPError(404, "no such reader")
```

`HTTPError` 在接口、服务或任何被调用到的地方抛出都可以，应答 `{"detail": ...}`。路由不匹配
（404）、方法不允许（405，带 `Allow` 头）、校验失败（422）也是它。

`@error(异常类型)` 把应用单元的方法标记为处理器。异常交给类型最贴近的那个，返回值与接口的
返回值同样处理：

```python
class LibraryApi(App):
    @error(HTTPError)
    def envelope(self, request: Request, exc: HTTPError) -> Response:
        body = {"code": exc.status, "msg": exc.detail}
        return Response.json(body, status=exc.status, headers=exc.headers)
```

`HTTPError` 可能带着头——405 的 `Allow` 就在 `exc.headers` 里——自己处理它时要一并带上。

处理器属于应用单元。同一个路由单元挂在两个应用之下时，它抛出的异常由各个应用自己的处理器
处理，没有处理器的那个应用按默认方式应答。

没有处理器的异常应答 500 并记到 `canary_framework.web.asgi.app` 这个日志器，响应里不带内部细节。

## 中间件

`App` 的 `self.app` 就是一个 ASGI 应用。子类的 `@init` 在它建好之后运行，包一层即可，任何
ASGI 中间件都能用。使用单元拦截请求见[中间件与拦截器](middleware.md)。跨域（CORS）等需求可以使用
Starlette 的 `CORSMiddleware`：

```python
class LibraryApi(App):
    api = dep(Api)

    @init
    def wrap(self) -> None:
        self.app = CORSMiddleware(self.app, allow_origins=["*"])
```

## WebSocket

`@websocket` 把方法标记为 WebSocket 接口，和 HTTP 接口写在同一个路由单元里：

```python
from canary_framework.web.asgi.app import Router, WebSocket, websocket


class RoomApi(Router, prefix="/rooms"):
    rooms = dep(RoomService)

    @websocket("/{room}")
    async def chat(self, socket: WebSocket, room: str, name: str = "guest") -> None:
        async for message in socket:
            await socket.send(f"{name}@{room}: {message}")
```

- 路径和形参的写法与 HTTP 接口相同：路径参数、查询参数照常绑定和校验；注解为 `WebSocket`
  的形参是连接本身。没有请求体，也不能有 `Request` 形参——请求头可用 `Header` 或 `socket.headers` 读取。
- 必须是 `async def`，返回值被忽略。
- 同一路径可以同时有 HTTP 接口和 WebSocket 接口，各走各的。

连接上能做的事：

| | |
| --- | --- |
| `await socket.receive()` | 下一条消息：文本帧是 `str`，二进制帧是 `bytes` |
| `async for message in socket` | 逐条收消息，对端离开时正常结束 |
| `await socket.send(data)` | `str` 发文本帧，`bytes` 发二进制帧 |
| `await socket.send_json(data)` | 序列化成 JSON 发文本帧，pydantic 模型、dataclass 都行 |
| `await socket.accept(subprotocol, headers=...)` | 接受握手 |
| `await socket.close(code, reason)` | 关闭；还没接受时就是拒绝握手 |
| `headers`、`query`、`path_params`、`closed` | 前三个与 `Request` 相同；`closed` 表示已经关闭 |

第一次收发时自动接受握手，只有要选子协议或附加响应头时才需要自己调用 `accept`。JSON 消息
自己解析，比如 `Note.model_validate_json(await socket.receive())`。

对端离开后，收发会抛出 `WebSocketClosedError`。接口里不必捕获它，框架把它当作正常结束；
离开时要清理什么，用 `try` / `finally`。

### 握手与出错

接受握手之前抛出的异常——路径不匹配（404）、形参校验失败（422）、你自己抛的 `HTTPError`——
在服务器支持时（uvicorn 支持）应答和 HTTP 接口一样的错误响应，否则拒绝握手（客户端看到
403）。所以鉴权就是在第一次收发之前检查、不通过就抛：

```python
@websocket("/admin")
async def admin(self, socket: WebSocket, token: str) -> None:
    if not self.auth.check(token):
        raise HTTPError(403, "bad token")
    ...
```

接受之后，`HTTPError` 以 1008 关闭连接，其余异常以 1011 关闭并记日志。接口返回时连接若还
开着，以 1000 关闭。`@error` 处理器只处理 HTTP 接口。

服务器单元停止时，uvicorn 以 1012 关闭还连着的客户端，正在收发的接口因此结束。接口若长时间
在等别的东西，`@stop` 会一直等它，所以给服务器设上 `timeout_graceful_shutdown`，见
[Web 服务器](server.md)。

服务器要有 WebSocket 实现：`canary-framework[server]` 已经带上 `wsproto`。把应用交给你自己装的
uvicorn 时，装上 `wsproto` 并用 `--ws wsproto`——uvicorn 默认的 websockets-sansio 在拒绝握手时
会误报一条错误日志，见 [Web 服务器](server.md)。

## 接口表 { #endpoints }

`@init` 之后，`App.endpoints` 是拍平之后的全部接口，只读。每个 `Endpoint` 说明一个接口：

| 属性 | 含义 |
| --- | --- |
| `method`、`path` | HTTP 方法（WebSocket 接口是 `"WEBSOCKET"`）与完整的路径模板（已带上逐层叠加的前缀） |
| `status` | 成功时的状态码；方法返回 `None` 而这里是 200 时，实际应答 204 |
| `call`、`name` | 绑定方法本身（可以取它的文档字符串），与它的限定名，如 `ReaderApi.show` |
| `params` | 形参的 `name`、外部名称 `alias`、来源 `source`、`annotation`、`default` 和 `required`。注入参数通过 `inputs` 提供嵌套参数。 |
| `returns` | 返回注解；没有写时是 `Any`，`-> None` 是 `type(None)` |

顺序是应用单元自己的接口在前，然后是它依赖的路由单元的，按声明顺序。由 GET 应答的 HEAD
不单列。

[`OpenAPI`](openapi.md) 使用这张表生成文档。若只需导出文档，可调用
`canary_framework.web.asgi.app.openapi.openapi(app.endpoints, "Library")`。

## 启动时就报错的事

以下问题在 `@init` 或定义类时抛出 `DeclarationError`，不会留到请求到来时：

- 同一个方法与路径有两个接口；
- 路径参数没有对应的形参；
- 看起来是请求体的形参（pydantic 模型、dataclass、`dict`）没有命名为 `body` 且未显式指定来源；
- `*args` / `**kwargs`，或注解无法解析、无法校验；
- 前缀不以 `/` 开头，或以 `/` 结尾；
- WebSocket 接口不是 `async def`，或有 `body`、`Request` 形参；HTTP 接口有 `WebSocket` 形参。

静态文件目录与后台调度仍由宿主应用管理。

## 测试

与其他单元一样用 [`running`](test.md)。不经网络：

```python
async with running(LibraryApi) as api:
    transport = httpx.ASGITransport(app=api)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/api/readers/7")
```

走真实的套接字：给 `Gateway` 的子类写 `port = 0`，见 [Web 服务器](server.md)。

httpx 不支持 WebSocket，WebSocket 接口走真实的套接字测，客户端用 `websockets`：

```python
async with running(Gateway) as gateway:     # Gateway 的子类，port = 0
    async with websockets.connect(f"ws://127.0.0.1:{gateway.port}/rooms/a") as client:
        await client.send("hi")
        assert await client.recv() == "guest@a: hi"
```
