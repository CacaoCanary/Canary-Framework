---
lab: request
---

# Web 应用

`canary_framework.web.asgi.app` 模块提供对 HTTP 和 WebSocket 的支持。`App` 是实现了 ASGI
接口的单元。它既可以直接声明接口，也可以通过依赖注入将一组 `Router` 单元组合成一个应用。
这两种方式使用相同的参数绑定、返回值处理和异常处理机制。

## 应用与路由单元 {#a-complete-example}

将相关操作组织在同一个 `Router` 中，可以为这些操作指定共同的路径前缀和依赖。
以下应用定义了一个通过账户编号访问的资源。示例需要 `canary-framework[app]` 和 `httpx`。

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

应用初始化时，Canary 将 `AccountApi` 的前缀与方法上的路径合并，得到 `/accounts/{account_id}`。
两次请求都匹配同一个方法。只有第一个请求的路径参数可以转换为 `int`，因此 `get_account()` 只执行一次。
第二个响应中的 `path` 和 `account_id` 分别表示输入来源和参数名称。

### 应用的启动和关闭 {#serve}

示例使用异步上下文管理器控制应用的生命周期。`ASGITransport` 直接调用应用，无需建立网络连接。
部署到支持 ASGI lifespan 的服务器时，服务器可以通过启动和关闭消息管理同一个 `app` 对象。

```bash
uvicorn application:app --lifespan on
```

该命令需要单独安装 Uvicorn。如果监听端口也由应用管理，可以将 `AccountApplication` 声明为
[`Server`](server.md#port) 的依赖。有关完整的应用配置，请参阅[开发 Web 服务](../web-service.md)。
Web 模块的兼容性约定见[版本与兼容性](../versioning.md#extensions)。

## 路由

`Router` 是带前缀的单元，`get` / `post` / `put` / `patch` / `delete` / `head` / `options` 把它的方法标记为接口。
当应用或父路由通过 `dep()` 引入一个路由时，Canary 会把它的前缀接在父路径后面。

- 省略路径时，接口使用所在单元的前缀。例如，`AccountApi` 上使用 `@get` 的方法处理 `GET /accounts`。
- `{name}` 声明路径参数。每个路径参数必须占据完整的路径段。
- 装饰器的 `status` 参数指定成功响应的状态码，例如 `@post(status=201)`。
- 应用只挂载 `App` 或其他路由单元直接依赖的路由。如果两个父路由都声明了同一依赖，
  该路由会出现在两个前缀下，且使用同一个实例。
- 接口方法也可以直接调用。例如，`await app.accounts.get_account(7)` 会跳过 HTTP 参数绑定和访问检查。

!!! note "类中的名称解析"
    Python 按定义顺序解析类体内的名称。名为 `get` 的方法会遮蔽后续装饰器使用的 `get` 函数。
    可以使用 `get_account` 等具体的方法名，或为导入的装饰器指定别名。

### 匹配规则

应用在 `@init` 阶段构建接口表，并按以下规则匹配请求。

- 不含参数的路径优先于含参数的：`/books/new` 先于 `/books/{book_id}`。
- 都含参数时，静态段靠左的优先：`/a/b/{y}` 先于 `/a/{x}/c`。
- 尾斜杠严格区分，不做重定向。
- `HEAD` 没有自己的接口时由 `GET` 应答。

## 请求处理顺序 {#trace}

对于匹配到接口的 HTTP 请求，Canary 先执行该接口的[拦截器](middleware.md)，再绑定和校验接口及其
[依赖提供者](injection.md)的输入。校验成功后，框架按依赖顺序调用提供者，最后调用接口方法。
其中任何一步抛出异常，都会中止后续调用，转入[异常处理](#errors)。

<!-- canary-trace -->

例如，下面的接口要求调用者具有会员资格，且图书编号必须是整数。`Member` 根据一个请求头模拟
访问检查，`language` 为接口提供语言参数。示例中的请求头仅用于说明调用顺序。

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

后两个请求的路径相同。第二个请求通过了访问检查，参数绑定失败，应用返回 422。
第三个请求在访问检查时就被拒绝，因此返回 403。只有第一个请求调用了 `language`。

拦截器适合只需请求头或原始路径参数就能作出的判断。依赖输入校验的操作（例如借用数据库连接）
可以放在提供者中。要同时记录未通过检查的请求，可以在路由外层配置 [`Monitor`](observability.md)。

## 参数绑定 {#parameters}

默认按 `Request` / `WebSocket`、路径同名参数、名为 `body` 的请求体、其余为查询参数的次序推断。
接口和注入提供者可以用 `Annotated` 显式选择来源，保留 Pydantic 的校验约束。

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

### 参数默认值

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

## 同步方法与异步方法

`async def` 接口在事件循环线程中执行。普通 `def` 接口通过 `asyncio.to_thread` 在线程池中执行，
因此同步数据库驱动和文件读写等阻塞操作可以放在同步接口中。

`@error` 标记的处理器也遵循上述规则。异步方法中的阻塞调用会阻塞事件循环。
同步方法可能与其他调用并发执行，访问共享状态时需要考虑线程安全。

## 返回值与响应

| 返回 | 应答 |
|---|---|
| `Response` | 原样发出 |
| `None` | 空响应，204（标记上另写了 `status` 时用它） |
| 其余 | 按返回注解序列化成 JSON |

默认按返回注解序列化。指定 `validate_response=True` 时会先校验，返回值不符合声明时默认应答 500。显式返回的 `Response` 仍原样发送。

以下三种返回值分别指定纯文本响应、带有 `Location` 头的 JSON 响应和事件流。

```python
return Response("pong")                                     # 纯文本
return Response.json({"id": 7}, status=201, headers={"location": "/readers/7"})
return Response(self.events(), media_type="text/event-stream")   # 异步迭代器：流式
```

## 异常处理 {#errors}

```python
raise HTTPError(404, "no such reader")
```

接口或其调用的服务可以抛出 `HTTPError`，默认响应体的格式为 `{"detail": ...}`。
框架也使用 `HTTPError` 处理路由未匹配（404）、方法不允许（405）和参数校验失败（422）。

应用可以通过 `@error(异常类型)` 注册自定义异常处理器。存在多个匹配项时，Canary 选择最接近实际异常类型的处理器。
处理器的返回值与接口方法的返回值遵循相同的转换规则。

```python
from canary_framework.web.asgi.app import App, HTTPError, Request, Response, error


class LibraryApi(App):
    @error(HTTPError)
    def envelope(self, request: Request, exc: HTTPError) -> Response:
        body = {"code": exc.status, "msg": exc.detail}
        return Response.json(body, status=exc.status, headers=exc.headers)
```

示例保留了 `exc.headers`。这对 405 等响应尤为重要，因为客户端通过 `Allow` 头获知支持的方法。
异常处理器属于应用。同一个路由单元挂载到多个应用时，每个应用可以使用自己的处理器。

对于没有匹配处理器的其他异常，应用返回 500，并通过 `canary_framework.web.asgi.app` 记录异常。
响应中不包含异常的内部细节。

## 中间件

`App` 完成初始化后，`self.app` 指向处理请求的 ASGI 应用。子类可以在自己的 `@init` 回调中使用
ASGI 中间件包装它。例如，以下配置使用 Starlette 的 `CORSMiddleware` 处理跨域请求。
有关如何在中间件中引用单元，请参阅[中间件与拦截器](middleware.md)。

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

路由单元可以同时声明 HTTP 接口和 WebSocket 接口。以下接口通过 `@websocket` 注册一个处理聊天消息的异步方法。

```python
from canary_framework.web.asgi.app import Router, WebSocket, websocket


class RoomApi(Router, prefix="/rooms"):
    @websocket("/{room}")
    async def chat(self, socket: WebSocket, room: str, name: str = "guest") -> None:
        async for message in socket:
            await socket.send(f"{name}@{room}: {message}")
```

- 路径和形参的写法与 HTTP 接口相同：路径参数、查询参数照常绑定和校验；注解为 `WebSocket`
  的形参是连接本身。没有请求体，也不能有 `Request` 形参——请求头可用 `Header` 或 `socket.headers` 读取。
- 必须是 `async def`，返回值被忽略。
- 同一路径上的 HTTP 接口和 WebSocket 接口根据连接类型分别匹配。

`WebSocket` 提供以下操作。

| 方法或属性 | 说明 |
| --- | --- |
| `await socket.receive()` | 下一条消息：文本帧是 `str`，二进制帧是 `bytes` |
| `async for message in socket` | 逐条收消息，对端离开时正常结束 |
| `await socket.send(data)` | `str` 发文本帧，`bytes` 发二进制帧 |
| `await socket.send_json(data)` | 将数据序列化为 JSON 文本帧，支持 Pydantic 模型和数据类 |
| `await socket.accept(subprotocol, headers=...)` | 接受握手 |
| `await socket.close(code, reason)` | 关闭连接。握手完成前调用会拒绝握手 |
| `headers`、`query`、`path_params`、`closed` | 前三个与 `Request` 相同；`closed` 表示已经关闭 |

首次收发消息时，框架自动接受握手。如需选择子协议或附加响应头，可以显式调用 `accept()`。
JSON 消息由应用解析，例如 `Note.model_validate_json(await socket.receive())`。

对端断开后，直接调用收发方法会抛出 `WebSocketClosedError`。Canary 将其视为连接正常结束。
应用可以在 `finally` 代码块中释放与连接关联的资源。

### 握手与异常处理

接受握手前，应用可以通过抛出 `HTTPError` 拒绝连接。服务器支持 WebSocket 握手拒绝响应时，
客户端可以收到具体的 HTTP 错误（例如 404 或 422），否则客户端收到 403。
由于首次收发消息会接受握手，访问检查应在此之前完成。

```python
@websocket("/admin")
async def admin(self, socket: WebSocket, token: str) -> None:
    if not self.auth.check(token):
        raise HTTPError(403, "bad token")
    ...
```

接受握手后，`HTTPError` 会以状态码 1008 关闭连接。其他异常会被记录，并以 1011 关闭连接。
接口正常返回时，框架以 1000 关闭仍然打开的连接。`@error` 处理器仅适用于 HTTP。

服务器停止时，Uvicorn 以 1012 关闭现有连接。正在等待其他操作的接口仍有可能延迟 `@stop` 返回。
可以在 [Web 服务器](server.md)上设置 `timeout_graceful_shutdown` 限制等待时间。

`canary-framework[server]` 包含 `wsproto`。使用独立安装的 Uvicorn 时，可以安装 `wsproto` 并指定
`--ws wsproto`。有关协议实现的选择，请参阅 [Web 服务器](server.md)。

## 接口表 { #endpoints }

`@init` 之后，`App.endpoints` 包含应用的全部接口，且为只读属性。每个 `Endpoint` 包含以下信息。

| 属性 | 含义 |
| --- | --- |
| `method`、`path` | HTTP 方法（WebSocket 接口是 `"WEBSOCKET"`）与完整的路径模板（已带上逐层叠加的前缀） |
| `status` | 成功时的状态码；方法返回 `None` 而这里是 200 时，实际应答 204 |
| `call`、`name` | 绑定方法本身（可以取它的文档字符串），与它的限定名，如 `AccountApi.get_account` |
| `params` | 形参的 `name`、外部名称 `alias`、来源 `source`、`annotation`、`default` 和 `required`。注入参数通过 `inputs` 提供嵌套参数。 |
| `returns` | 返回注解；没有写时是 `Any`，`-> None` 是 `type(None)` |

顺序是应用单元自己的接口在前，然后是它依赖的路由单元的，按声明顺序。由 GET 应答的 HEAD
不单列。

[`OpenAPI`](openapi.md) 使用这张表生成文档。若只需导出文档，可调用
`canary_framework.web.asgi.app.openapi.openapi(app.endpoints, "Library")`。

## 声明校验

以下问题在 `@init` 或定义类时抛出 `DeclarationError`，不会留到请求到来时：

- 同一个方法与路径有两个接口；
- 路径参数没有对应的形参；
- 看起来是请求体的形参（pydantic 模型、dataclass、`dict`）没有命名为 `body` 且未显式指定来源；
- `*args` / `**kwargs`，或注解无法解析、无法校验；
- 前缀不以 `/` 开头，或以 `/` 结尾；
- WebSocket 接口不是 `async def`，或有 `body`、`Request` 形参；HTTP 接口有 `WebSocket` 形参。

静态文件目录与后台调度仍由宿主应用管理。

## 测试

测试可以使用 [`running`](test.md) 管理应用，使用 `ASGITransport` 验证参数绑定和响应。

```python
async with running(AccountApplication) as api:
    transport = httpx.ASGITransport(app=api)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/accounts/7")
        assert response.json() == {"id": 7}
```

对于需要套接字的测试，可以在 [Web 服务器](server.md) 子类中指定 `port = 0`。

以下片段假定 `Gateway` 托管了包含 `RoomApi` 的应用，客户端使用 `websockets` 连接。

```python
async with running(Gateway) as gateway:     # Gateway 的子类，port = 0
    async with websockets.connect(f"ws://127.0.0.1:{gateway.port}/rooms/a") as client:
        await client.send("hi")
        assert await client.recv() == "guest@a: hi"
```
