# 测试

`canary_framework.test` 提供两个用于测试单元的函数。`running()` 在独立的作用域内启动指定的根单元，
允许测试在初始化前提供依赖实例。`unit()` 按声明类型查找作用域中的实例。
这两个函数随核心包提供，可以在任意异步测试环境中使用。

## 替换依赖 {#clock}

例如，订阅在有效期的最后一天仍然可用。为了验证日期边界，测试需要在可控的时间点调用服务。
如果日期是函数的参数，可以直接传入两个日期。如果服务通过其他单元读取当前日期，
测试可以为整个依赖图提供同一个可调节的时钟。

<!-- verify -->
```python title="fake_clock.py"
import asyncio
from datetime import date, timedelta

from canary_framework import Canary, dep
from canary_framework.test import running, unit


class Clock(Canary):
    def today(self) -> date:
        return date.today()


class ManualClock(Clock):
    def __init__(self, day: date):
        self.day = day

    def today(self) -> date:
        return self.day

    def advance(self, days: int):
        self.day += timedelta(days=days)


class SubscriptionService(Canary):
    clock = dep(Clock)

    def expired(self, valid_until: date) -> bool:
        return self.clock.today() > valid_until


async def main():
    valid_until = date(2026, 2, 3)
    clock = ManualClock(valid_until)
    async with running(SubscriptionService, {Clock: clock}) as subscriptions:
        assert unit(subscriptions, Clock) is clock
        print("last valid day:", subscriptions.expired(valid_until))
        clock.advance(1)
        print("next day:", subscriptions.expired(valid_until))


if __name__ == "__main__":
    asyncio.run(main())
```

```text title="python fake_clock.py"
last valid day: False
next day: True
```

`SubscriptionService` 通过 `Clock` 类型声明依赖。`running()` 接收已经构造好的 `ManualClock`
实例，并在启动前调用 [`scope_of(root).provide()`](../canary.md#substitutes) 注册它。
测试推进时钟后，服务通过原有属性读取新的日期。系统时间以及其他作用域中的时钟都不受影响。

## 在 pytest 中管理生命周期 {#running}

`running()` 接收根单元的**类型**和可选的替换映射。进入异步上下文时，根单元已经就绪。
退出时会执行正常的关闭流程，包括断言失败的情形。以下测试复用前例中的类型定义。

```python title="test_expiration.py"
from datetime import date

import pytest

from canary_framework.test import running
from fake_clock import Clock, ManualClock, SubscriptionService


@pytest.mark.asyncio
async def test_expiration_boundary():
    valid_until = date(2026, 2, 3)
    clock = ManualClock(valid_until)
    async with running(SubscriptionService, {Clock: clock}) as subscriptions:
        assert not subscriptions.expired(valid_until)
        clock.advance(1)
        assert subscriptions.expired(valid_until)
```

将两个文件保存在同一目录，安装 `canary-framework[test]` 后运行 `python -m pytest -q test_expiration.py`。

每次测试都创建新的根和时钟。传入的实例可以有必填的构造参数，框架仍然会解析其类型上的依赖和
生命周期回调。使用子类替换真实客户端时，需要检查继承的回调是否仍会建立外部连接。

## 按类型查找单元 {#lookup}

`unit(root, Clock)` 的第一个参数可以是当前依赖图中的任意单元。第二个参数使用声明时的类型。
例如，`unit(root, Clock)` 返回已注册的 `ManualClock` 实例，而 `unit(root, ManualClock)`
使用另一个键，在本例中会抛出 `LookupError`。

| 异常 | 常见原因 |
| --- | --- |
| `TypeError` | 替换实例与声明的类型不兼容 |
| `DeclarationError` | 依赖图中没有相应的声明。替换上层单元可能移除一个间接依赖 |
| `LifecycleError` | 实例已经属于另一次运行，或根单元已完成初始化 |
| `LookupError` | 查找时使用了错误的键，或实例尚未创建。初始化前实例表中只有根 |

在并发测试中，可在同一 `running()` 内为每项工作创建独立的 [`Context`](../context.md)。
[FastAPI 集成指南](../fastapi.md#server)介绍如何在框架适配代码中使用 `unit()`。
测试辅助函数遵循[扩展兼容性约定](../versioning.md#extensions)。
