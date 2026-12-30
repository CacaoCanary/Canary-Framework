---
lab: client
---

# HTTP 客户端

`canary_framework.cloud.client.Client` 将 HTTPX 异步客户端作为单元纳入应用的生命周期。
使用同一客户端单元的服务共享连接池。每次出站调用的请求标识和剩余时间取自当时的
[执行上下文](../context.md)。这使得各次调用可以复用网络连接，同时保留各自的请求信息。

## 安装 {#install}

只发请求的后台任务用 `[cloud]`。网关还要接收请求，加上 ASGI 应用即可。需要 Canary 同时监听端口时，再选择带服务器的组合。

=== "后台任务"

    ```bash
    pip install "canary-framework[cloud]"
    ```

=== "ASGI 网关"

    ```bash
    pip install "canary-framework[app,cloud]"
    ```

=== "含服务器"

    ```bash
    pip install "canary-framework[web,cloud]"
    ```

Cloud 只依赖核心和 HTTPX，可以单独使用。下面的[网关示例](#gateway)只需要 `[app,cloud]`。
Cloud 与 Web 的接口都遵循[扩展兼容性约定](../versioning.md#extensions)。

??? info "从源码运行示例"
    在仓库根目录执行 `pip install ".[cloud]"`。要同时运行网关示例，执行 `pip install ".[app,cloud]"`。

## 客户端配置与生命周期

应用可以为每个上游服务定义一个 `Client` 子类，将公共地址和网络选项与该服务的操作声明在一起。
以下示例假定目录服务为每个商品返回一个 JSON 对象。

```python
from canary_framework.cloud.client import Client


class CatalogClient(Client):
    base_url = "https://catalog.example"
    timeout = 5.0

    async def product(self, product_id: int) -> dict:
        response = await self.http.get(f"/products/{product_id}")
        response.raise_for_status()
        return response.json()
```

业务单元通过 `catalog = dep(CatalogClient)` 引用客户端。`product()` 决定如何处理错误状态码和响应正文。
在此例中，`raise_for_status()` 将失败响应转换为 HTTPX 异常。框架不会自动重试请求。

- 默认的 `build()` 在 `@start` 创建新的 `httpx.AsyncClient`。用 `base_url`、`timeout`
  和 `limits` 配置它，也可以在 `@init` 从依赖的设置单元读取这些值。启动不会主动探测下游。
- 只读属性 `http` 返回原生客户端。启动前和停止后读取会抛出 `LifecycleError`。
  借用者不要自行关闭池或修改共享的 headers、cookies 和事件钩子。响应中的 `Set-Cookie`
  仍可从本次响应读取，框架禁止它自动写入共享的 Cookie 容器。
- 覆盖 `build()` 时，每次返回一个尚未打开的全新 `AsyncClient`，自行传入地址、超时、
  TLS 和传输等参数。Canary 会保留已有 HTTPX 钩子，并安装 Cookie 策略与请求钩子。
- 可覆盖 `async def prepare(self, request, ctx)`，只修改当前请求。它在每次发送前运行，
  包括重定向。没有活动执行时 `ctx` 为 `None`。业务凭据的目标校验由添加凭据的代码负责。

## 连接池共享与请求隔离 {#calls}

以下两次查询使用同一个 `Client` 实例，分别在两个 `Context` 中执行。只有第一次查询绑定了 `REQUEST_ID`。

<!-- canary-calls -->

示例使用 HTTPX 的 `MockTransport` 在进程内模拟上游服务。`peer` 输出收到的路径、请求标识，
以及预算是否在五秒以内。

<!-- verify -->
```python title="users.py"
import asyncio

import httpx

from canary_framework import REQUEST_ID, Canary, Context, dep
from canary_framework.cloud.client import Client


async def peer(request: httpx.Request) -> httpx.Response:
    left = int(request.headers["X-Canary-Budget-Ms"])
    print(request.url.path, request.headers.get("X-Request-ID"), 0 < left <= 5000)
    return httpx.Response(200, json={"name": "Ada"})


class Users(Client):
    base_url = "https://users.example"
    forward_request_id = True
    forward_budget = True

    def build(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.base_url, transport=httpx.MockTransport(peer)
        )

    async def name(self, uid: int) -> str:
        response = await self.http.get(f"/users/{uid}")
        response.raise_for_status()
        return response.json()["name"]


class Orders(Canary):
    users = dep(Users)


async def main():
    async with Orders() as orders:
        client = orders.users.http
        async with Context(orders, budget=5) as job:
            job.bind(REQUEST_ID, "order-42")
            print(await orders.users.name(7))
        async with Context(orders, budget=5):
            print(await orders.users.name(8))
        print("same client", client is orders.users.http)
    print("closed", client.is_closed)


asyncio.run(main())
```

```text title="python users.py"
/users/7 order-42 True
Ada
/users/8 None True
Ada
same client True
closed True
```

第二次输出 `None`，因为前一个上下文的绑定已经结束。`same client True` 说明两个调用借用同一个客户端，
`closed True` 说明根单元退出后它已关闭。内存传输没有建立 TCP 连接，不能据此判断实际复用了哪条连接。

## 跨服务传播

默认不复制入站请求头。按下游服务逐项选择传播内容。打开任一选项都需要绝对的 HTTP(S)
基地址。启动时固定协议、主机和端口。跨源绝对地址和重定向会在发送前抛出
`httpx.RequestError`。

| 选项 | 出站行为 | 接收端 |
|---|---|---|
| `forward_request_id = True` | 有标识才填入 `X-Request-ID`，保留显式指定的值 | [Monitor](observability.md) 校验后把标识绑定到 `REQUEST_ID` |
| `forward_budget = True` | 发送 `X-Canary-Budget-Ms`，只传向下取整的剩余毫秒数 | 可信入口设置 `App.accept_budget = True` 才采纳 |

`App.budget` 可为每个 HTTP 请求或 WebSocket 连接设置本地秒数上限。只有一个由 1 至 15 位
十进制数字组成的预算头才有效。多值、负数、空值或格式错误都保留本地策略。超大的出站值
截断到 15 位可表示的最大毫秒数。接收端取上游与本地限制中更短的一个。网络传输有耗时，
调用方仍要自行约束整体等待时间。

## 网关中的请求头传播 {#gateway}

以下网关只启用了请求标识传播。示例使用 `canary-framework[app,cloud]`，由 `ASGITransport`
调用网关，`MockTransport` 记录用户服务接收的请求头。

<!-- verify -->
```python title="gateway.py"
import asyncio

import httpx

from canary_framework import dep, init
from canary_framework.cloud.client import Client
from canary_framework.web.asgi.app import App, Monitor, get


async def peer(request: httpx.Request) -> httpx.Response:
    print("id", request.headers.get("X-Request-ID"))
    print("budget", "X-Canary-Budget-Ms" in request.headers)
    print("auth", "Authorization" in request.headers)
    return httpx.Response(200, json={"name": "Ada"})


class Users(Client):
    base_url = "https://users.example"
    forward_request_id = True

    def build(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.base_url, transport=httpx.MockTransport(peer)
        )


class Gateway(App):
    monitor = dep(Monitor)
    users = dep(Users)
    budget = 5.0

    @init
    def instrument(self):
        self.app = self.monitor.wrap(self.app)

    @get("/profile")
    async def profile(self) -> dict[str, str]:
        response = await self.users.http.get("/me")
        response.raise_for_status()
        return response.json()


async def main():
    async with Gateway() as app, httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as browser:
        headers = {"X-Request-ID": "order-42", "Authorization": "Bearer demo"}
        response = await browser.get("/profile", headers=headers)
        response.raise_for_status()
        print(response.json()["name"])


asyncio.run(main())
```

```text title="python gateway.py"
id order-42
budget False
auth False
Ada
```

[Monitor](observability.md) 将入站标识绑定到 `REQUEST_ID`，`Users` 显式开启了标识传播。
网关的 5 秒预算仍会限制本地网络操作，但下游没有收到预算头，也没有收到用户凭据。
在 `Users` 上设置 `forward_budget = True` 会额外发送预算头。用户凭据的转发仍需由应用单独处理。

## 网络超时与执行预算

无论是否发送预算头，Client 都会在发送前读取当前[执行预算](../context.md)。
已经到期时抛出 `httpx.TimeoutException`。还有余量时，等待连接池、建连、读和写的上限分别
取自身配置与剩余时间的较小值，只作用于本次请求。持续返回数据的流可能经历多次读取。
如需限制整个调用的时间，可以使用 `asyncio.timeout_at(ctx.deadline)` 指定整体截止时间。

## 流式转发

在普通任务里用 `async with client.http.stream(...)` 消费流。在 Web 接口里，发送响应时
`call` 已经结束。用 `request.enter()` 把下游响应交给更长的 `request` 执行。

```python
from canary_framework import dep
from canary_framework.cloud.client import Client
from canary_framework.web.asgi.app import App, Request, Response, get


class FileClient(Client):
    base_url = "https://files.example"


class Download(App):
    files = dep(FileClient)

    @get("/download/{file_id}")
    async def download(self, file_id: int, request: Request) -> Response:
        stream = self.files.http.stream("GET", f"/files/{file_id}")
        upstream = await request.enter(stream)
        upstream.raise_for_status()
        return Response(upstream.aiter_bytes())
```

正常结束、断连、任务取消和只取响应头的 `HEAD` 都会关闭上游响应。入口已经在图上登记
执行，依赖边会保护连接池直至请求完成。独立后台任务应自行进入 `Context(入口单元)`。
