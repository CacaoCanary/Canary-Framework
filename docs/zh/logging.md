# 日志

Canary 通过 Python 标准库的 `logging` 模块记录生命周期事件、Web 请求和出站调用。
日志配置由宿主应用管理。框架不会调用 `basicConfig`，也不会安装处理器或修改根日志器。
应用可以统一设置 `canary_framework` 日志器的级别，也可以为某一模块单独配置。

```python
import logging

logging.basicConfig(format="%(levelname)s %(name)s %(message)s")
logging.getLogger("canary_framework").setLevel(logging.INFO)
```

例如，`GET /orders/42?token=abc` 命中 `/orders/{order_id}` 时，访问日志记录路由模板。

```text
INFO canary_framework.core.lifecycle OrdersApp.start ok (0.08 ms)
INFO canary_framework.web.access GET /orders/{order_id} 200 ok (1.23 ms)
INFO canary_framework.core.lifecycle OrdersApp.stop ok (0.04 ms)
```

## 生命周期日志的记录范围

`canary_framework.core.lifecycle` 在单元完成一次阶段操作时记录执行结果。只有已经开始执行的
操作才会产生记录。在[启动失败的示例](lifecycle.md#rollback)中，日志包含 `Cache.start failed`
和 `Cache.stop ok`。此时 `Service` 仍在等待依赖，因而没有 `Service.start` 记录。
要区分尚未执行和因依赖失败而无法执行的单元，可以检查 `scope_of(service).phase_results()`。
此例中，`Service` 的 `enter_result` 为 `blocked`。

日志中的执行时间从单元开始执行相应阶段时算起，不包括等待依赖的时间。
由于[并发分支的执行时间可以重叠](architecture.md#timing)，各个单元耗时的总和通常不等于应用的启动时间。

## 日志器与级别

| 日志器 | 级别 | 记录时机和字段 |
| --- | --- | --- |
| `canary_framework.core.lifecycle` | INFO，失败时 ERROR | 每个实际执行的阶段结束时记录 `unit`、`phase`、`outcome`、`duration_seconds`。包含自定义阶段和失败回收。 |
| `canary_framework.web.server` | INFO | 服务器开始监听，显示实际端口。 |
| `canary_framework.web.access` | INFO | HTTP 或 WebSocket 处理结束，记录 `method`、`route`、`status`、`close_code`、`outcome`、`duration_seconds` 和 `request_id`。 |
| `canary_framework.web.asgi.app` | ERROR | 未处理的应用错误和 lifespan 失败，带异常堆栈。 |
| `canary_framework.cloud.client` | DEBUG | 出站请求钩子记录客户端类型、方法和当前 `request_id`，不写目标 URL。 |

只想看启动和停机时，加一行 `logging.getLogger("canary_framework.web.access").setLevel(logging.WARNING)`。
Uvicorn 和 HTTPX 使用各自的日志器，需单独配置。

访问日志使用路由模板，未匹配时写 `<unmatched>`。不记录实际路径参数、查询串、请求头或请求体。
仅开启访问日志不会创建请求 ID 或修改响应头。启用 [Monitor](extensions/observability.md#request-event)
后，访问记录与监控事件共用一次计时和同一请求 ID，流式响应也会等到发送和清理结束。
请求 ID 在 `LogRecord.request_id` 字段中，按需用格式器显示。业务日志可显式传入
`extra={"request_id": request_id()}`，其中 `request_id` 从 `canary_framework.web` 导入。

## 应用日志的附加字段

需要固定字段或业务方法时，继承 `CanaryLog`。下面把框架日志调到 WARNING，只观察一次付款。

<!-- verify -->
```python title="log_orders.py"
import asyncio
import logging
import sys

from canary_framework import Canary, CanaryLog

logging.basicConfig(stream=sys.stdout, level=logging.INFO, format="%(name)s %(message)s")
logging.getLogger("canary_framework").setLevel(logging.WARNING)

class OrderLog(CanaryLog):
    def paid(self, order_id):
        self.info("paid order %s", order_id, extra={"order_id": order_id})

class Checkout(Canary):
    log = OrderLog(logging.getLogger("orders"), {"service": "checkout"})

    def pay(self, order_id):
        self.log.paid(order_id)

async def main():
    async with Checkout() as checkout:
        checkout.pay(42)

asyncio.run(main())
```

```text title="python log_orders.py"
orders paid order 42
```

`CanaryLog` 继承 `logging.LoggerAdapter`。示例中的 `log` 是普通类属性。
`paid()` 产生的记录同时携带 `service="checkout"` 和 `order_id=42`。同名字段以本次调用的
`extra` 为准，共享字段不变。需要统一调整消息时覆写 `process(msg, kwargs)` 并调用 `super().process`。

`CanaryLog` 在写出日志时隔离普通异常，防止日志处理器故障打断资源回收或覆盖业务异常。
用标准库原生 `Logger` 的代码仍保留原有异常行为。
