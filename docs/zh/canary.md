# 单元

单元是继承了 `Canary` 的普通类。`Canary` 做两件事：把这个类纳入依赖图（于是别人可以
`dep()` 它），并给它四个生命周期动作。

同一个类运行两遍，为什么每次计数都是 1？观察根实例的创建位置。

<!-- verify -->
```python title="counter.py"
import asyncio

from canary_framework import Canary, init, start, stop


class Counter(Canary):
    @init
    def prepare(self):
        self.runs = 0
        print("init")

    @start
    def begin(self):
        self.runs += 1
        print("start", self.runs)

    @stop
    def finish(self):
        print("stop", self.runs)


async def main():
    for _ in range(2):
        async with Counter():
            pass


asyncio.run(main())
```

```text title="python counter.py"
init
start 1
stop 1
init
start 1
stop 1
```

每个新根拥有独立的[作用域](dependency-injection.md#sharing)。如果把 `Counter()` 移到循环外，第二次进入会抛出 `LifecycleError`。

## 四个动作

| 动作 | 做什么 |
|---|---|
| `Unit()` | 无参构造。不运行任何钩子，依赖此时尚不可用。 |
| `await unit.init()` | 沿依赖进入 `init` 阶段。 |
| `await unit.start()` | 在初始化后逐层推进到整图目标。 |
| `await unit.stop()` | 永久关闭准入，等待在途操作并逐层回收整张图。 |

`async with unit` 是便利写法：进入时依次调用 `init()` 与 `start()`，退出时调用
`stop()`。三个动作都经由本类的方法，因此子类的覆盖在这条路径上同样生效。

## 无参构造

单元一律由框架无参构造，因此 `__init__` 不能有必填参数：

```python
class Database(Canary):
    def __init__(self, dsn: str) -> None:   # 不可以
        self.dsn = dsn
```

```
ConstructionError: cannot construct Database: missing a required argument: 'dsn'.
Units are always constructed with no arguments. Declare what it needs with dep(...)
and read the values from those dependencies in @init or @start.
```

正确写法是把构造参数改写成依赖，值在钩子里从协作者读取：

```python
import sqlite3

from canary_framework import Canary, dep, start, stop


class Config(Canary):
    dsn = ":memory:"


class Database(Canary):
    config = dep(Config)
    conn = None

    @start
    def connect(self) -> None:
        self.conn = sqlite3.connect(self.config.dsn)

    @stop
    def close(self) -> None:
        if self.conn is not None:
            self.conn.close()
            self.conn = None
```

这条约束是有意的：`@start` 有配对的 `@stop`，而构造没有配对的析构。把需要外界输入的
事情推迟到生命周期钩子，等于让每一件事都落进一个在单元停止时回收的阶段。

## 任何单元都能当入口

新建任意单元都可以独立运行。

```python
async with BookRepository() as books:      # 连同它的 Database 与 Config 一起就位
    ...
```

## 覆盖与组合

生命周期方法是普通方法，可以覆盖并用 `super()` 组合：

```python
class Traced(Canary):
    async def start(self) -> None:
        log.info("starting %s", type(self).__name__)
        await super().start()
        log.info("started %s", type(self).__name__)


class Service(Traced):
    @start
    async def go(self) -> None: ...
```

阶段钩子的名字由你决定，只要不与 `init` / `start` / `stop` / `__aenter__` /
`__aexit__` 这五个名字冲突。

## 替身 {#substitutes}

测试替身继承被替换的类型即可。覆盖一个钩子时要重新写上标记——不带标记的同名方法不再是钩子：

```python
class FakeDatabase(Database):
    @start
    async def connect(self) -> None:
        self.pool = InMemoryPool()
```

在生命周期开始之前把替身登记进作用域，它就替换了图中的那个实例：

```python
from canary_framework import scope_of

service = UserService()
scope_of(service).provide(Database, FakeDatabase())

async with service:
    ...
```

之后图中所有 `dep(Database)` 都取回这个实例，它按自身的类型参与生命周期：运行自己的钩子，
自己声明的依赖先进入。

`provide` 只接受尚未归属的实例，每个键和实例都只能登记一次。只有整张计划校验通过后，
替身才出现在 `scope.instances` 中。不可达的替换会抛出 `DeclarationError`，根就此结束。
初始化前不要对候选替身调用 `scope_of(fake)`，这会将它确定为另一张图的根。

给依赖属性赋值
（`service.database = ...`）会抛 `AttributeError`：赋值只会改到这一个属性，图中其余单元
仍然取回原来的实例。

## 谁负责停止？ {#stop-is-a-unit-action}

把 `Database` 作为根独立运行，与从 `Service` 读取 `service.database`，产生两种归属。
在后一种情况下，`Service` 的其他依赖可能仍在借用这个池。只有根能推进和停止整张图。
对 `service.database` 调用 `init()`、`start()`、`stop()` 或 `async with` 都会抛出 `LifecycleError`。

需要两个能独立停机的服务时，分别创建根。需要共享一个池时，在同一个根声明两个依赖。
嵌入另一个宿主时也要运行的逻辑，用阶段钩子和 [`target`](lifecycle.md#custom-phases) 声明。
