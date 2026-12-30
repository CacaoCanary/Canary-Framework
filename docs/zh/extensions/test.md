# 测试

`canary_framework.test` 是两个测试辅助。它只依赖核心，不需要额外安装，也不绑定某个测试
框架。安装 `canary-framework[test]` 可额外获得 pytest、pytest-asyncio、pytest-cov 和 Hypothesis。

```python
from canary_framework.test import running, unit
```

!!! note "暂行 API"
    扩展包在稳定之前可能在次版本中调整，见[版本与兼容性](../versioning.md#extensions)。

## 换掉时间来源 {#clock}

如果定时任务依赖系统时钟，测试就很难重现。这里把时钟换成固定值，同时检查测试与业务拿到的是否为同一个对象。

<!-- verify -->
```python title="fake_clock.py"
import asyncio

from canary_framework import Canary, dep
from canary_framework.test import running, unit


class Clock(Canary):
    def now(self):
        raise NotImplementedError


class ManualClock(Clock):
    def now(self):
        return 30


class Job(Canary):
    clock = dep(Clock)


async def main():
    clock = ManualClock()
    async with running(Job, {Clock: clock}) as job:
        print("time =", job.clock.now())
        print("same instance:", unit(job, Clock) is clock)


if __name__ == "__main__":
    asyncio.run(main())
```

```text title="python fake_clock.py"
time = 30
same instance: True
```

## `running`：带替身启动一张图

```python
async def test_alerts_fire_after_the_window() -> None:
    clock = ManualClock()
    async with running(TelemetryDaemon, {Clock: clock}) as daemon:
        clock.advance(30)
        ...
```

它构造一个新的根单元，把替身登记进作用域，启动整张图，退出时回收。每次调用都是一张新的图，
测试之间不共享任何实例。

替身经 [`Scope.provide`](../patterns.md#test-doubles) 登记，所以：

- 被替换的单元**不会被构造**，它的依赖也不会因此启动；
- 替身按自身的类型参与生命周期：运行自己的钩子，进入自己声明的依赖；
- 替身必须是被替换类型的实例，否则在任何单元启动之前抛出 `TypeError`。

在 `running(Worker)` 内用 `async with Context(worker) as job` 进入[单次执行](../context.md)。
同一张测试图可以并发执行多次，各自绑定数据和归还资源。

## `unit`：按类型取回单元

```python
async with running(TelemetryDaemon) as daemon:
    store = unit(daemon, MetricStore)
```

日常代码应当从声明依赖的单元上读（`daemon.collector.store`）。测试常常要够到一个自己没有
声明过依赖的单元，这时用 `unit`。第一个参数可以是图上的任意单元。

它做的只是"从一张图上按类型取回单元"，所以不限于测试：在别的 Web 框架的接口里取单元时用的
也是它，见 [Web 服务器](server.md)。

初始化前，`unit(root, T)` 只能找到根。此时读取候选替身也会抛出 `LookupError`。
如果最终计划不包含某个替换键，`running` 在执行首个钩子之前抛出 `DeclarationError`。
