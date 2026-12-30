# 可观测性

[访问日志](../logging.md)记录 HTTP 请求和 WebSocket 连接的处理结果。需要以编程方式处理完成事件、
聚合指标或公开健康检查时，可以使用 `Monitor`。业务应用和管理服务器通过 `dep()` 引用同一个
`Monitor` 单元，因此它们可以使用同一份指标和依赖图状态。

`Monitor` 随 `canary-framework[app]` 提供。如果还需要 [`Server`](server.md)，可以安装 `canary-framework[web]`。

## 请求完成事件 {#request-event}

请求标识用于关联一次请求产生的记录，路由模板用于将不同请求归入同一类操作。
以下应用为两个不同的图书编号处理查询，并通过 `observe()` 注册完成事件的接收函数。
示例使用 `httpx` 在进程内发送请求。

<!-- verify -->
```python title="watch_request.py"
import asyncio

import httpx

from canary_framework import dep, init
from canary_framework.web.asgi.app import App, Monitor, get


class Books(App):
    monitor = dep(Monitor)

    @init
    def instrument(self):
        self.app = self.monitor.wrap(self.app)

    @get("/books/{book_id}")
    async def book(self, book_id: int) -> int:
        return book_id


async def main():
    async with Books() as app:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            events = []
            app.monitor.observe(events.append)
            for number in (7, 8):
                headers = {"X-Request-ID": f"book-{number}"}
                await client.get(f"/books/{number}", headers=headers)
            for event in events:
                print(event.request_id, event.method, event.route, event.status, event.outcome)


if __name__ == "__main__":
    asyncio.run(main())
```

```text title="python watch_request.py"
book-7 GET /books/{book_id} 200 ok
book-8 GET /books/{book_id} 200 ok
```

用 `request_id` 找这一次请求的日志，用 `route` 统计同一接口的请求。
如果把图书编号也作为指标标签，每个新编号都可能产生一条新的时间序列。
这里两条事件共用 `/books/{book_id}`，图书数量增长时，路由标签的数量保持不变。
示例把事件放在列表里方便打印，常驻服务应把事件交给有容量限制的队列或日志系统。

## 独立的管理端口

`wrap` 负责观察请求。要开放探针和指标，显式把 `management()` 交给另一个 ASGI 服务器。
下面的应用只在 `127.0.0.1:9090` 开放管理接口，业务端口为 `8000`。

```python
import asyncio

from canary_framework import Canary, dep, init, start, stop
from canary_framework.web.asgi.app import App, Monitor, get, request_id
from canary_framework.web.asgi.server import Server


class Api(App):
    monitor = dep(Monitor)

    @init
    def instrument(self) -> None:
        self.app = self.monitor.wrap(self.app)

    @get("/books/{book_id}")
    async def book(self, book_id: int) -> dict[str, object]:
        return {"book_id": book_id, "request_id": request_id()}


class Public(Server):
    api = dep(Api)


class Admin(Server):
    monitor = dep(Monitor)
    host = "127.0.0.1"
    port = 9090

    @init
    def expose(self) -> None:
        self.app = self.monitor.management()


class Process(Canary):
    public = dep(Public)
    admin = dep(Admin)
    monitor = dep(Monitor)

    @init
    @stop
    def drain(self) -> None:
        self.monitor.set_ready(False)

    @start
    def ready(self) -> None:
        self.monitor.set_ready(True)


async def main() -> None:
    async with Process():
        await asyncio.Event().wait()


asyncio.run(main())
```

这里在根单元上控制就绪状态，确保两个端口都监听之后才就绪。主动摘流时，先调
`monitor.set_ready(False)`，等上游停止发送流量后再停机。这个开关只控制就绪探针，
应用仍需决定是否接收新任务。每个新实例拥有独立的开关。

| GET 或 HEAD | 行为 |
|---|---|
| `/health/live` | 管理端口能应答即返回 200 |
| `/health/ready` | Monitor 已启动、允许接流量且各项检查通过时返回 200，其余返回 503 |
| `/metrics` | Prometheus 文本格式 |
| `/management/units` | 仅 `management(graph=True)` 开放，依赖图、各阶段状态与耗时 |
| `/management/graph` | 仅 `management(graph=True)` 开放，单元编号、类名与依赖编号 |

管理端点不自带鉴权。建议只监听内部地址，在管理入口限制访问。指标可能包含路由模板，
依赖图会公开类名和阶段名。

## 就绪检查

在一次性的 `@init` 中用 `self.monitor.add_check(self.db.ping)` 注册无参检查函数。
每次就绪探测并发运行所有检查，普通函数在线程池中运行，异步函数直接等待。全部返回
`True` 才能通过。超时或抛出异常时只公开 `{"ready": false}`。统一超时由
`monitor.check_timeout` 指定，默认 1 秒。阻塞式驱动也应自行设置超时，取消等待无法终止运行中的线程。

每个检查在 `Context(scope.root)` 中运行。这样检查 `self.db.ping` 时，哪怕数据库与监控单元
同属一个根、互相没有直接依赖，根也会等检查结束才开始回收。独立根的资源需要另行登记。
超时立即返回未就绪。旧检查仍在退出时，后续探针也返回未就绪，避免堆积更多检查。
停机要等同步线程实际返回，因此驱动超时也决定了最慢的停机路径。

## 请求标识和完成事件

`canary_framework.web` 和 `canary_framework.web.asgi.app` 导出同一个 `request_id()`，
读取核心 `REQUEST_ID` 的当前绑定。
[HTTP 客户端](client.md)可以按目标服务选择是否转发这个标识。

HTTP 请求与 WebSocket 连接都可以通过 `request_id()` 和 `scope["canary.request_id"]`
取到关联标识。请求上下文之外 `request_id()` 返回 `None`。
派生任务可以读取继承的[执行上下文](../context.md)，该执行结束后再读取只会得到 `None`。
请求只携带一个符合 `[A-Za-z0-9._:-]{1,128}` 的 `X-Request-ID` 时会沿用它，其余情况生成新标识。
标识只用于关联日志。HTTP 响应和支持自定义响应头的 WebSocket 握手都会带上这个头。

可以在 `@init` 里注册 `self.monitor.observe(queue.put_nowait)`，向日志或链路跟踪组件转发
不可变的 `RequestEvent`。监听器是同步函数，应快速返回。一个监听器抛出异常会记日志，
后面的监听器仍会运行。事件包含：

- `request_id`、`protocol`、`method`、`route`，其中路由来自 `scope["canary.route"]` 的模板。
- `status` 和 `close_code`，分别是 HTTP 或握手状态码和 WebSocket 关闭码，未知时为 `None`。
- `started_at` 是 Unix 时间戳，`duration_seconds` 从进入包装层算到应用退出，包含流式发送和清理。
- `outcome` 为 `ok`、`rejected`、`error`、`disconnected` 或 `cancelled`。

## 指标和快照

`monitor.metrics()` 返回与管理端口相同的文本。按协议统计在途数量
`canary_requests_in_flight` 和服务端错误数 `canary_request_errors_total`。请求数
`canary_requests_total` 和耗时 `canary_request_duration_seconds`（`_count`、`_sum`）
按协议、方法、路由模板、状态码和结果分组。未应答的状态码记为 0，未匹配路由用
`<unmatched>`。每个 Monitor 默认保留 1024 个组合，达到 `max_series` 后新增组合按协议归入
`<overflow>`。数据保留到作用域销毁，多进程部署时每个进程有各自的统计。

快照中的 `active_contexts` 是直接登记到该单元的执行数，依赖不会重复计数。
`draining` 表示单元已拒绝新执行，正在等待现有执行结束。

`monitor.snapshot()` 返回按依赖在前排列的单元列表，图内编号可区分同名类。每个阶段记录当前
`state`，最近一次的 `enter_result`、`leave_result` 和对应的 `enter_seconds`、`leave_seconds`。
计时只包含本单元的构造与钩子执行，排除等待依赖的时间。回滚后结果仍可见，下一次进入时清空。
结果为 `ok`、`failed`、`blocked`（依赖失败）或 `cancelled`，尚未执行的字段为 `None`。
