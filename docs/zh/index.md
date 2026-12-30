---
landing: true
hide: [navigation, toc, footer]
---

<section class="cf-example" markdown="1">

## 谁负责关掉连接？

`Service` 只声明自己需要 `Database`。把示例保存为 `hello.py`，安装核心包后运行。
试着在 `service.db.query()` 之后加一句 `raise ValueError("bad query")`，猜猜还能不能看到 `close`。

<!-- verify -->
```python title="hello.py"
import asyncio

from canary_framework import Canary, dep, start, stop


class Database(Canary):
    @start
    def connect(self):
        print("open")

    def query(self):
        print("query")

    @stop
    def close(self):
        print("close")


class Service(Canary):
    db = dep(Database)


async def main():
    async with Service() as service:
        service.db.query()


asyncio.run(main())
```

```text title="python hello.py"
open
query
close
```

??? question "查询抛错时，谁来执行 close？"
    进入 `async with` 时，Canary 先启动 `Database`，再把控制权交给你。即使查询抛错，
    退出上下文时也会执行 `Database.close`。你会先看到 `close`，然后看到未捕获异常的回溯。
    如果连接动作本身失败，框架也会尝试回收已获取的资源。[在生命周期里试试启动失败](lifecycle.md#rollback)。

</section>

## 把规则用到自己的项目

| 你关心的问题 | 从这里开始 |
| --- | --- |
| 数据库连接放在哪里？ | [快速开始](quickstart.md)用 SQLite 运行第一次查询。 |
| 谁决定启动和回收顺序？ | [架构](architecture.md)解释哪些单元能并行，哪些必须等待。 |
| 网关会把用户凭据传给下游吗？ | 运行 [Web 与 Cloud 的网关示例](extensions/client.md#gateway)，检查下游实际收到的请求头。 |
| 测试时如何换掉外部服务？ | [常见用法](patterns.md)介绍替身和多实例。 |
| 想等后台任务处理完再关机？ | [分两步停机](patterns.md#two-step-shutdown)用自定义阶段停止接收新任务。 |
| 能和已有框架一起用吗？ | [为什么选 Canary](why-canary.md)讨论适用范围和接入成本。 |
| 哪些接口在 2.x 中保持稳定？ | 查阅 [API 参考](api-reference.md)与[兼容性承诺](versioning.md)。 |
