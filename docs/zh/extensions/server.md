# Web 服务器

`canary_framework.web.asgi.server` 模块提供基于 Uvicorn 的 `Server` 单元。将服务器作为单元
纳入依赖图后，应用可以在所有必要的依赖启动后开始监听，并在释放这些依赖前停止服务。
`Server` 可以托管 [Canary 应用](app.md)、[第三方 ASGI 应用](#external-app)，或按路径将请求分发给多个应用。

```bash
pip install "canary-framework[server]"
```

!!! note "暂行 API"
    扩展包在稳定之前可能在次版本中调整，见[版本与兼容性](../versioning.md#extensions)。

## 端口绑定 {#port}

先用 `pip install "canary-framework[web]" httpx` 安装应用、服务器和示例所用的测试客户端。
这里仅监听本机回环地址，`port = 0` 让操作系统选择空闲端口。程序发出一次真实的 HTTP 请求后自动退出。

<!-- verify -->
```python title="local_server.py"
import asyncio

import httpx

from canary_framework import dep
from canary_framework.web.asgi.app import App, get
from canary_framework.web.asgi.server import Server


class Health(App):
    @get("/ping")
    async def ping(self) -> dict[str, bool]:
        return {"ok": True}


class Local(Server):
    api = dep(Health)
    host = "127.0.0.1"
    port = 0


async def main():
    server = Local()
    async with server:
        print("bound:", server.port > 0)
        async with httpx.AsyncClient(trust_env=False) as client:
            response = await client.get(f"http://127.0.0.1:{server.port}/ping")
            print(response.status_code, response.json())
    print("after stop:", server.port)


asyncio.run(main())
```

```text title="python local_server.py"
bound: True
200 {'ok': True}
after stop: 0
```

进入上下文时已经可以向实际端口发送请求。退出后 `port` 恢复为声明值，创建新实例时需要重新读取。
涉及端口绑定、监听和停机行为的测试需要通过套接字访问服务。对于参数绑定测试，可以使用进程内的 [ASGITransport](app.md#trace)。

每个 HTTP 请求和 WebSocket 连接都有独立的[执行上下文](../context.md)，手写 ASGI 应用
也能用 `Context.current()`。服务器先通知长连接关闭，再由应用等待执行结束并归还资源。

## 在同一端口上托管多个应用

以下示例假定业务应用 `LibraryApi` 声明路径 `/`，指标应用 `Metrics` 声明路径 `/metrics`。
两个应用由同一个 `Gateway` 实例提供服务。

```python
from canary_framework import dep
from canary_framework.web.asgi.server import Server


class Gateway(Server):
    api = dep(LibraryApi)           # 一个应用单元，应答 /
    metrics = dep(Metrics)          # 另一个，应答 /metrics

    host = "0.0.0.0"
    port = 8010


async with Gateway():
    ...
```

`Server` 在直接依赖中查找可调用并且声明了 `path` 的单元，将它们注册为应用。
因此，可调用的策略单元若未声明 `path`，仍作为普通依赖参与生命周期管理。

| 阶段 | `Server` 做的事 |
|---|---|
| `@start` | 绑定端口并开始服务。它依赖的单元此时都已启动 |
| `@stop` | 停止接收新连接，等在途请求结束 |

应用和应用所依赖的数据库都按[单元生命周期](../lifecycle.md)的规则参与启动和关闭。

当图还要求 `start` 之后的阶段时，监听端口可能已经绑定，`App` 要等整图就绪后才接受请求。
对外发布地址前应检查整图就绪状态。停机开始后服务器会通知长连接关闭，避免自定义退出阶段
等待 WebSocket 归还时，连接还在等 `@stop` 发出关闭通知。

- 端口被占用时 `start()` 抛出 `OSError`，已启动的依赖照常回收。
- `port = 0` 由系统分配端口。服务期间 `server.port` 是实际端口，停止后还原成 0，所以新实例会
  重新分配。
- 两个应用的 `path` 相同时，`start()` 抛出 `LifecycleError`。
- 同一个应用单元可以被两个 `Server` 依赖，例如对外一个端口、对内一个端口；它仍然只有一个
  实例。

## 自定义 ASGI 单元

应用单元可以直接实现 ASGI 接口。以下单元通过 `path` 指定其负责处理的路径。

```python
class Metrics(Canary):
    registry = dep(Registry)

    path = "/metrics"

    async def __call__(self, scope, receive, send) -> None:
        await self.registry.asgi_app(scope, receive, send)
```

## 第三方 ASGI 应用 {#external-app}

在 `@init` 回调中设置 `self.app`，可以显式指定服务器使用的 ASGI 应用。此时服务器将全部请求
交给该对象处理。若还需要通过依赖注入得到的其他应用，可以使用 [`dispatch`](#dispatch) 组合它们。

### ASGI 生命周期协议 {#lifespan}

`Server` 默认使用 `lifespan="off"`。对于通过依赖关系启动的 Canary 单元，生命周期已由依赖图管理。
如果由第三方应用的 lifespan 回调初始化连接池等资源，则需要向该应用发送启动和关闭消息。
以下定义为 FastAPI 应用启用此协议。

```python
from fastapi import FastAPI

from canary_framework import init
from canary_framework.web.asgi.server import Server


class Gateway(Server, lifespan="on"):
    @init
    def configure(self) -> None:
        self.app = FastAPI()
```

服务器在 `@start` 阶段等待应用启动，启动失败会触发依赖图的回滚。正常关闭时，服务器在
`@stop` 阶段等待应用退出。消息只发送给 `self.app`。`dispatch` 自行应答 lifespan 消息，
不会将消息转发给它组合的应用。已经由依赖图启动的 Canary 应用收到启动消息时不会重复启动。

[集成 FastAPI](../fastapi.md#server) 介绍了如何将共享服务交给服务器管理，以及如何在接口中取得这些服务。

## 路径分发 { #dispatch }

请求按**最长前缀**交给应用，前缀按整段匹配：`/api` 应答 `/api` 与 `/api/...`，不应答
`/apix`；`/` 应答其余一切。没有匹配时 HTTP 得到 404。

应用收到的路径保留完整前缀，因此应用自己的路由也需要包含前缀。
服务器使用 `canary_framework.web.asgi.dispatch` 组合应用。以下示例显式配置分发规则。

```python
from canary_framework.web.asgi import dispatch


class Gateway(Server):
    api = dep(LibraryApi)
    port = 8010

    @init
    def build(self) -> None:
        self.app = dispatch({"/legacy": legacy_app, "/": self.api})
```

## Uvicorn 配置

`target` 由 Canary 用来选择生命周期阶段。其余服务器选项传给 `uvicorn.Config`，子类继承未覆盖的选项。

```python
class Gateway(Server, timeout_graceful_shutdown=10, proxy_headers=True):
    api = dep(LibraryApi)
```

### HTTP/1.1 长连接

没有指定 `http` 且 uvicorn 自动选择 h11 时，Canary 会把相邻的响应头和首块数据合并写入，
合计上限为 16 KiB。首块没有立即到达时，最迟在事件循环的下一轮发出响应头。
WebSocket 升级前会交还原始传输。显式指定 `http="h11"` 可使用 uvicorn 自带的实现。

空闲长连接共用本连接的一个计时器。收到新数据时，上一轮的空闲截止时间立即失效。
当请求和响应都已完整结束，且没有排队数据时，才开始计算新的空闲期。
流水线请求、尚未读完的上传和关闭中的连接仍由 uvicorn 处理。
`timeout_keep_alive` 控制两次请求之间的空闲时间，处理中请求的执行预算由 `App` 管理。

当唯一的根应用使用 `App` 原生入口且未启用 lifespan 时，连接由 `App` 直接登记。
第三方应用或覆盖了 `__call__` 的子类仍有服务器提供的外层上下文。
两种路径都保留调用结束、响应结束和应用停机各自的资源回收顺序。

### 停机与协议选项

`timeout_graceful_shutdown` 限制服务器等待在途请求完成的时间。未设置时，一个长期等待的连接
可能阻止 `@stop` 返回，从而延迟数据库等依赖的释放。

`host` 和 `port` 使用类属性配置。将 `app`、`host`、`port`、`uds`、`fd`、`reload` 或 `workers`
作为类参数传入会在定义类时触发 `TypeError`。有关 `lifespan` 的默认值，请参阅 [ASGI 生命周期协议](#lifespan)。

`canary-framework[server]` 安装 `wsproto` 并将其作为默认 WebSocket 实现。
使用 websockets-sansio 时，[通过 HTTP 响应拒绝握手](app.md#websocket)可能产生一条误报的
`ASGI callable returned without completing handshake.` 日志。可以通过类参数 `ws` 选择其他实现。

## 进程生命周期 {#process}

进程入口负责处理退出信号，`Server` 不安装信号处理器。需要使用 `--reload` 或 `--workers` 时，
可以将[应用单元](app.md)直接交给 Uvicorn 命令行运行。

只等系统信号时，监听器提前退出，主协程却可能还在等待。比如设置 `limit_max_requests=1` 后，
第一条请求处理完，监听任务就会正常返回。下面的 Unix 入口同时等待退出信号和
[本轮监听任务](../lifecycle.md#entry)，任何一方完成都会离开 `async with`。

```python
import asyncio
import signal

from canary_framework import entry_of


async def main() -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    signals = (signal.SIGINT, signal.SIGTERM)
    for sig in signals:
        loop.add_signal_handler(sig, stop.set)
    try:
        async with Gateway() as gateway:
            listener = asyncio.create_task(entry_of(gateway).wait())
            signal_received = asyncio.create_task(stop.wait())
            try:
                await asyncio.wait(
                    {listener, signal_received}, return_when=asyncio.FIRST_COMPLETED
                )
                if listener.done():
                    await listener
            finally:
                listener.cancel()
                signal_received.cancel()
                await asyncio.gather(listener, signal_received, return_exceptions=True)
    finally:
        for sig in signals:
            loop.remove_signal_handler(sig)
```

`listener` 是观察任务。取消它只停止等待，实际监听器仍由 `Server` 的停止钩子关闭。
监听失败时，`await listener` 会抛出原异常。

`Server` 也可以作为其他单元的依赖。例如，后台服务可以通过 `dep(AdminServer)` 公开管理端口。

## 测试

```python
class TestGateway(Gateway):
    port = 0


async with running(TestGateway) as gateway, httpx.AsyncClient() as client:
    response = await client.get(f"http://127.0.0.1:{gateway.port}/api/readers/7")
```
