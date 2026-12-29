# HTTP 客户端

订单服务每次查询用户时，都需要连接同一个下游。连接池可以共享，租户信息、请求标识和剩余时间
只属于这一次查询。把服务写成 `Client` 的子类，用 `dep()` 引入它，就能沿用单元的启停顺序与测试替换。

安装 `pip install "canary-framework[web]"`。只需要出站 HTTP 的进程也可以单独安装
`canary-framework` 和 `httpx>=0.28`。客户端可以独立于 ASGI 工作。

## 跟踪一次下游调用

这个例子用 HTTPX 的内存传输模拟用户服务。它会返回收到的请求标识和时间预算。
两次查询使用同一个连接池，第二次进入独立的执行，观察它收到的标识。

<!-- verify -->
```python title="users.py"
import asyncio

import httpx

from canary_framework import Canary, Context, dep
from canary_framework.web import BUDGET_HEADER, REQUEST_ID
from canary_framework.web.client import Client


async def peer(request: httpx.Request) -> httpx.Response:
    left = int(request.headers[BUDGET_HEADER])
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
        pool = orders.users.http
        async with Context(orders, budget=5) as job:
            job.bind(REQUEST_ID, "order-42")
            print(await orders.users.name(7))
        async with Context(orders, budget=5):
            print(await orders.users.name(8))
        print("same pool", pool is orders.users.http)
    print("closed", pool.is_closed)


asyncio.run(main())
```

```text title="python users.py"
/users/7 order-42 True
Ada
/users/8 None True
Ada
same pool True
closed True
```

连接真实服务时，移除示例里的 `build()` 覆盖，换成真实的 `base_url` 即可。业务方法决定
怎样解释状态码和响应体。框架保留 HTTPX 的原生返回值与异常，不自动重试。

## 池归单元，请求归调用方

- 默认的 `build()` 在每轮 `@start` 创建新的 `httpx.AsyncClient`。用 `base_url`、`timeout`
  和 `limits` 配置它，也可以在 `@init` 从依赖的设置单元读取这些值。启动不会主动探测下游。
- 只读属性 `http` 返回原生客户端。启动前和停止后读取会抛出 `LifecycleError`。
  借用者不要自行关闭池或修改共享的 headers、cookies 和事件钩子。响应中的 `Set-Cookie`
  仍可从本次响应读取，框架禁止它自动写入共享的 Cookie 容器。
- 覆盖 `build()` 时，每次返回一个尚未打开的全新 `AsyncClient`，自行传入地址、超时、
  TLS 和传输等参数。Canary 会保留已有 HTTPX 钩子，并安装 Cookie 策略与请求钩子。
- 可覆盖 `async def prepare(self, request, ctx)`，只修改当前请求。它在每次发送前运行，
  包括重定向。没有活动执行时 `ctx` 为 `None`。业务凭据的目标校验由添加凭据的代码负责。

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

## 网络超时与执行预算

无论是否发送预算头，Client 都会在发送前读取当前[执行预算](../context.md)。
已经到期时抛出 `httpx.TimeoutException`。还有余量时，等待连接池、建连、读和写的上限分别
取自身配置与剩余时间的较小值，只作用于本次请求。持续返回数据的流可能经历多次读取。
想限制整个调用，使用 `asyncio.timeout_at(ctx.deadline)` 包住需要限制的工作。

## 流式转发

在普通任务里用 `async with client.http.stream(...)` 消费流。在 Web 接口里，发送响应时
`call` 已经结束。用 `request.enter()` 把下游响应交给更长的 `request` 执行。

```python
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
