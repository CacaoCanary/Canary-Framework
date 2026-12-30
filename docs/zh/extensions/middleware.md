# 中间件与拦截器

Web 应用可以使用 `Guard` 在调用接口前检查访问条件，也可以使用 `Middleware` 包围下游调用，
在调用前后处理请求和响应。如果只需判断是否允许请求继续执行，`Guard` 可以直接表达这一约束。
需要检查或替换下游响应时，应使用 `Middleware`。

两者都作为单元参与依赖注入、生命周期管理和测试。`dep()` 声明应用或路由所依赖的单元，
`@use(...)` 指定在哪些应用、路由或接口上执行拦截。仅声明依赖不会启用拦截。

## 接口级和应用级拦截

维护期间，订单服务允许查询，暂停新建订单。以下应用将 `Writable` 限定在写接口上，
同时在应用级使用 `Stamp` 为正常返回的响应添加服务标识。示例需要 `canary-framework[app]` 和 `httpx`。

<!-- verify -->
```python title="maintenance.py"
import asyncio

import httpx

from canary_framework import Canary, dep
from canary_framework.web.asgi.app import (
    App, CallNext, Connection, Guard, HTTPError, Middleware,
    Request, Response, Router, get, post, use,
)


class Gate(Canary):
    accepting = True


class Writable(Guard):
    gate = dep(Gate)

    async def check(self, connection: Connection) -> None:
        if not self.gate.accepting:
            raise HTTPError(503, "maintenance", headers={"retry-after": "30"})


class Stamp(Middleware):
    async def handle(self, request: Request, call_next: CallNext) -> Response:
        response = await call_next(request)
        response.headers["x-service"] = "orders"
        return response


class Orders(Router, prefix="/orders"):
    writable = dep(Writable)

    @get
    async def listing(self) -> list[str]:
        return []

    @post(status=201)
    @use(Writable)
    async def create(self, body: dict[str, str]) -> dict[str, str]:
        return body


@use(Stamp)
class Api(App):
    stamp = dep(Stamp)
    orders = dep(Orders)


async def main():
    async with Api() as app:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            app.orders.writable.gate.accepting = False
            read = await client.get("/orders")
            write = await client.post("/orders")
            print(read.status_code, read.headers["x-service"])
            print(write.status_code, write.headers["retry-after"])


if __name__ == "__main__":
    asyncio.run(main())
```

```text title="python maintenance.py"
200 orders
503 30
```

读请求经过 `Stamp`，它在响应返回时补上了服务名。写请求触发 `Writable` 抛错，
`await call_next(request)` 后面的普通语句不会执行。这里的 `30` 由拦截器写入 `Retry-After`，单位是秒。

写操作缺少请求体，通常会导致 422。在本例中，`Writable` 在参数校验前拒绝了请求，
因此客户端收到 503。如果将 `@use(Writable)` 移到 `Orders` 类上，维护期间查询接口也会受到限制。

## 声明和执行顺序

- `@use` 列出的类型必须由标记所在的类直接用 `dep()` 声明，可以从基类继承。
  标记接口时，把依赖声明在该方法所属的类上。组装时会检查依赖、接口标记和异步方法签名。
- 先应用，再沿挂载路径从父路由进入子路由，最后进入接口方法。类上的标记按逆 MRO
  从基类到子类叠加，方法上的标记遵循普通的方法覆盖规则。
- 同一处的 `@use(A, B)` 与上面写 `@use(A)`、下面写 `@use(B)` 等价。
  进入顺序是 A、B、接口，返回时是 B、A。同一类型标记多次会调用多次，仍是同一实例。
- 拦截发生在路由匹配之后、参数校验和接口调用之前。可读取字符串形式的
  `connection.path_params` 和 `connection.scope["canary.route"]` 中的完整路径模板。
  同一路由挂载多处时，每条路径拥有独立的拦截顺序。
- 404 和 405 仅经过应用级拦截，此时没有已匹配的接口模板。由 GET 应答的 HEAD 沿用 GET 的拦截链。
- 所有请求共享单元实例。单次请求的数据放在局部变量或 `connection.scope` 里，
  避免写到中间件或路由的实例属性上。

## 放行、短路与异常

`Guard.check(connection)` 同时检查 HTTP 与 WebSocket。返回 `None` 或 `True` 放行，
`False` 触发 `HTTPError(403)`。可以直接抛出 `HTTPError` 自定义状态码、响应头和详情。

`Middleware.handle(request, call_next)` 中，`await call_next(request)` 得到下游的
`Response`。可以修改或替换它，也可以直接返回一个 `Response` 跳过后续层。
每层只能在自己的任务内，用原连接调用下一步一次。中间件返回或抛错，未使用的下一步也随即失效。
下游异常沿调用栈传出，未捕获的异常由应用的
`@error` 及默认处理器转换为响应。要在异常或取消时也执行清理，请使用 `try/finally`。

HTTP 的 `call_next` 返回时，响应尚未发送。需要观察实际发送的状态码、所有响应块、
映射后的错误响应，或处理 CORS 时，可继续在应用的 `@init` 里用原生 ASGI 中间件包装
`self.app`。这种包装位于 `@use` 外层。

## WebSocket

`Middleware` 默认放行两个协议。只覆盖 `handle` 不会拦截 WebSocket。
要围绕整个连接执行逻辑，覆盖 `handle_websocket`。

```python
from canary_framework.web.asgi.app import SocketNext, WebSocket


class RequireVersion(Middleware):
    async def handle_websocket(self, socket: WebSocket, call_next: SocketNext) -> None:
        if socket.query.get("version") != ["2"]:
            raise HTTPError(400, "version 2 required")
        await call_next(socket)
```

握手前拒绝时不要先收发消息或调用 `accept()`。此时抛出的 `HTTPError`
在支持拒绝响应的服务器上会给出对应的 HTTP 状态码，其余情况按握手失败处理。
握手后抛出的 `HTTPError` 导致连接以 1008 关闭，其他未处理异常以 1011 关闭。
WebSocket 沿用应用的连接错误处理，不进入 HTTP `@error`。连接结束时，外层中间件随之退出。
