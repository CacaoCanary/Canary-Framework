# 依赖声明

## `dep()`

用 `dep()` 在类体里声明一条依赖：

```python
from canary_framework import Canary, dep


class UserService(Canary):
    database = dep(Database)
    cache = dep(Cache)
```

它是一个描述符，读取时从所在作用域取回共享实例。四条性质：

**属性名由你决定。** 注入名不来自被依赖的类名，因此可以为实现类起一个抽象的名字：

```python
class AlertDispatcher(Canary):
    sink = dep(LoggingAlertSink)     # self.sink，不是 self.logging_alert_sink
```

**类型是推断出来的。** `dep()` 的返回值标注为被依赖的类型，所以 `database` 的类型就是
`Database`，不必另写注解，类型检查器与 IDE 都能识别。

**子类可以换掉一条依赖。** 依赖和钩子一样按属性名解析：子类用同名属性再写一条 `dep()`，
基类那条就被替换，原先的那个类型不会被构造，也不会启动。

```python
class Importer(Canary):
    queue = dep(Queue)


class BulkImporter(Importer):
    queue = dep(BulkQueue)          # 只依赖 BulkQueue，不再依赖 Queue
```

用同名的非 `dep()` 值覆盖（如 `queue = None`），这条依赖就被去掉。

**声明不需要求值。** 描述符持有的是类对象本身而非名字，因此不受
`from __future__ import annotations`、`if TYPE_CHECKING` 或函数作用域的影响。

## 只能依赖单元

```python
class Plain: ...


class Broken(Canary):
    thing = dep(Plain)
```

```
DeclarationError: dep(<class '__main__.Plain'>): not a Canary subclass
```

检查发生在类体求值的那一刻，错误指向写下 `dep(...)` 的那一行。类型检查器也会拒绝它，
因为 `dep()` 的类型参数以 `Canary` 为界。

## 依赖何时可用

依赖在 `@init` 之后可用，在 `__init__` 中不可用：

```python
class Broken(Canary):
    config = dep(Config)

    def __init__(self) -> None:
        print(self.config)      # LifecycleError
```

```
LifecycleError: Broken.config is unavailable before the lifecycle begins.
Dependencies exist from @init onward, not in __init__.
```

## 作用域：一个作用域就是一张图

一次运行共享的状态保存在 `Scope` 里。对未归属的单元调用 `scope_of(root)` 或驱动其生命周期，
都会将它确定为根。读取 `dep` 不构造对象。初始化时，调度器根据可达计划接管替身，并按依赖顺序
构造其余单元。仅建立作用域还不能读取依赖。

### 两条路径会拿到几份配置？ {#sharing}

`Root` 下挂着 `Left` 和 `Right`，两边都声明了 `dep(Config)`。再构造一个 `Root`，
现在一共有四条访问配置的路径。用 `is` 比较对象身份，排除“值相等，实例不同”的情形。

<!-- verify -->
```python title="scope.py"
import asyncio

from canary_framework import Canary, dep


class Config(Canary):
    pass


class Left(Canary):
    config = dep(Config)


class Right(Canary):
    config = dep(Config)


class Root(Canary):
    left = dep(Left)
    right = dep(Right)


async def main():
    async with Root() as a, Root() as b:
        print("same root:", a.left.config is a.right.config)
        print("two roots:", a.left.config is b.left.config)


asyncio.run(main())
```

```text title="python scope.py"
same root: True
two roots: False
```

四条路径，两个实例。`a` 内的两个分支共享配置，`b` 的配置完全独立。
如果 `Config` 换成连接池，这意味着同一张图不会重复建池。测试可以各启动一个根，
避免相互污染。反过来，如果你把两个独立构造的根放进同一个事件循环，它们也不会自动共享连接。

以类型为键还有一个代价。给 `dep(Database)` 起名 `primary` 和 `replica` 只会得到同一个实例。
固定的两套库可以用[两个子类](patterns.md#several-instances-of-one-kind)分别声明；
运行中才知道租户数量时，考虑让一个单元持有并回收按租户索引的连接池。

下面的片段可放在 `async with` 内，把 `root` 换成 `a`。

需要观察作用域时用 `scope_of()`：

```python
from canary_framework import scope_of, start

scope = scope_of(root)
scope.instances          # 类型 -> 实例
scope.entered(start)   # 类型 -> 进入 start 阶段的单元，依赖在前
```

## 依赖成环

```python
class A(Canary): ...


class B(Canary):
    a = dep(A)


A.b = dep(B)
```

```
CircularDependencyError: circular dependency: A -> B -> A
```

依赖图在任何钩子运行之前构建，因此环会在一切开始之前被报告——连无关分支上的单元也不会
运行。异常携带的是走到环上的路径。实践中环很难写出来：`dep(B)` 在类体求值时 `B`
必须已经存在，所以直接的相互依赖写不出来。
