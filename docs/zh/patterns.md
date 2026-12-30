# 应用生命周期管理

宿主决定应用何时启动和关闭，单元声明各自的资源需求和生命周期回调。
对于独立运行的应用，宿主通常是调用 `asyncio.run()` 的入口模块。对于由服务器托管的 Web 应用，
服务器可以通过 ASGI lifespan 协议通知应用启动和关闭。

## 与宿主集成 {#hosting}

如果宿主支持异步上下文管理器，可以在宿主的生命周期内进入根单元，将返回的实例提供给请求处理程序。
每次应用启动都应创建新的根实例。参见 [FastAPI 集成](fastapi.md#lifespan)。

如果宿主使用独立的回调，应在启动回调中依次等待 `root.init()` 和 `root.start()`，
并在关闭回调中等待 `root.stop()`。需要在关闭前完成的工作可以通过 [`Context`](context.md) 登记。
在这两种集成方式下，框架都负责[启动失败时的回滚](lifecycle.md#rollback)。

## 根据配置选择实现

当数据库驱动由外部配置决定时，可以将驱动的创建和关闭封装在数据源单元中。以下代码中的 `Driver`、`PostgresDriver` 和 `SqliteDriver` 表示应用提供的驱动接口和实现。

```python
import os


class Settings(Canary):
    @init
    def load(self) -> None:
        self.backend = os.environ.get("DB_BACKEND", "sqlite")
        self.url = os.environ.get("DB_URL", "app.db")


class Database(Canary):
    settings = dep(Settings)
    driver: Driver | None = None

    @start
    async def connect(self) -> None:
        match self.settings.backend:
            case "postgres":
                self.driver = PostgresDriver(self.settings.url)
            case "sqlite":
                self.driver = SqliteDriver(self.settings.url)
            case other:
                raise ValueError(f"unknown DB_BACKEND: {other}")
        await self.driver.open()

    @stop
    async def close(self) -> None:
        if self.driver is not None:
            await self.driver.close()
```

其余单元只依赖 `Database`，不需要知道背后是哪个实现。

如果将两种驱动都声明为依赖，框架在启动时会同时处理它们。在回调中创建选定的驱动可以避免初始化未使用的实现。

### 在测试中选择实现 {#test-doubles}

当实现由测试预先确定时，可以在初始化之前使用 `Scope.provide()` 注册一个替换实例。
这样，框架在解析依赖图时就可以使用替换类型的声明。相比之下，前例中的驱动选择发生在 `@start` 回调中，
此时单元之间的依赖关系已经确定。有关如何在测试中控制作用域，请参阅[替换依赖](extensions/test.md#clock)。

## 同一基类的多个实例 {#several-instances-of-one-kind}

同一个作用域按声明类型共享实例。对于数量固定、用途不同的连接池，可以为每个连接池声明一个子类。
以下示例使用 `open_pool` 表示应用所用数据库驱动提供的异步建池函数。

```python
class Database(Canary):
    dsn = "postgresql://primary/app"
    pool = None

    @start
    async def connect(self) -> None:
        self.pool = await open_pool(self.dsn)

    @stop
    async def close(self) -> None:
        if self.pool is not None:
            await self.pool.close()
            self.pool = None


class Replica(Database):
    dsn = "postgresql://replica/app"


class ReportService(Canary):
    primary = dep(Database)
    replica = dep(Replica)
```

`Database` 与 `Replica` 是两个单元：各有一个实例，各自运行继承来的钩子，各自被回收。

### 动态数量的资源 {#dynamic}

当连接池的数量由运行时配置决定时，单元可以用标准库的 `AsyncExitStack` 管理这些资源。
示例使用区域名代表连接池，并模拟第三个池在创建时发生的异常。

<!-- verify -->
```python title="pools.py"
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager

from canary_framework import Canary, start, stop


@asynccontextmanager
async def open_pool(name):
    if name == "west":
        raise ConnectionError(name)
    print("open", name)
    try:
        yield name
    finally:
        print("close", name)


class Pools(Canary):
    def __init__(self):
        self.stack = AsyncExitStack()
        self.pools = {}

    @start
    async def connect(self):
        for name in ("north", "south", "west"):
            self.pools[name] = await self.stack.enter_async_context(open_pool(name))

    @stop
    async def close(self):
        await self.stack.aclose()


async def main():
    try:
        async with Pools():
            print("ready")
    except ConnectionError as exc:
        print("failed", exc)


asyncio.run(main())
```

```text title="python pools.py"
open north
open south
close south
close north
failed west
```

`Pools` 的启动回调已经开始执行，因而 `@stop` 会调用 `aclose()`。
栈中只包含成功进入的两个管理器，释放顺序与获取顺序相反。
如果管理器本身在进入期间抛出异常，由它负责清理尚未交给栈的资源。

## 回调中的阻塞操作 {#blocking-work-in-hooks}

同步生命周期回调在事件循环线程中执行。一个耗时的阻塞操作会推迟同一事件循环中其他任务的执行，
即使这些任务之间没有依赖关系。对于支持跨线程调用的同步 I/O 接口，可以使用 `asyncio.to_thread()`。

```python
class Index(Canary):
    corpus = dep(Corpus)

    @init
    async def build(self) -> None:
        self.index = await asyncio.to_thread(build_index, self.corpus.path)
```

很快就能完成的同步钩子——读一个配置、构造一个小对象——保持原样即可。

## 关闭超时 {#shutdown-timeout}

`stop()` 等待每个 `@stop` 完成——依赖者在前，互不依赖的单元同时进行——也会等待仍在进行的
`start()`。需要给关闭设期限时，用 `asyncio.timeout` 包住它：

```python
try:
    async with asyncio.timeout(10):
        await service.stop()
except TimeoutError:
    log.warning("shutdown timed out")
```

停机发起者超时会打断当时正在执行的退出钩子。内核继续排空并收回其余资源，再次调用 `stop()` 可等待同一次清理。

## 分阶段关闭应用 {#two-step-shutdown}

有些应用需要先停止接收新任务，等待已提交的工作结束，再释放底层资源。
可以在 `start` 之后定义一个 `serving` 阶段，将停止接收任务和等待任务完成的操作放入与之配对的 `drain` 阶段。

<!-- verify -->
```python title="shutdown.py"
import asyncio

from canary_framework import Canary, Phase, dep, start, stop

drain = Phase("drain")
serving = Phase("serving", after=start, leave=drain)


class Worker(Canary):
    @start
    def prepare(self):
        self.pending = []

    @drain
    async def finish(self):
        await asyncio.gather(*self.pending)
        print("worker drained")

    @stop
    def close(self):
        print("worker stopped")


class Daemon(Canary, target=serving):
    worker = dep(Worker)

    @serving
    def accept(self):
        self.accepting = True

    def submit(self, job):
        if self.accepting:
            self.worker.pending.append(asyncio.create_task(job()))

    @drain
    def refuse(self):
        self.accepting = False
        print("gate closed")


class Host(Canary):
    daemon = dep(Daemon)


async def main():
    async with Host() as host:
        host.daemon.submit(lambda: asyncio.sleep(0.01))
        print("job accepted")


asyncio.run(main())
```

```text title="python shutdown.py"
job accepted
gate closed
worker drained
worker stopped
```

`Daemon` 指定 `target=serving` 后，即使由 `Host` 驱动，框架也会在所有单元完成 `start` 之后进入 `serving`。
退出时，`Daemon.refuse()` 先停止接收任务，随后 `Worker.finish()` 等待已提交的任务结束。
在 `drain` 完成前，`start` 阶段获取的资源仍可用。长期运行的服务还应移除已完成的任务并处理失败和超时。

## 启动重试 {#retry}

若应用允许对暂时的连接失败进行重试，每次尝试都应创建新根。以下示例中的 `Service` 表示应用入口，
`serve()` 表示请求处理循环。将该循环放在重试逻辑之外，可以避免因业务异常而重复执行已经提交的操作。

```python
for attempt in range(3):
    service = Service()
    try:
        await service.init()
        await service.start()
    except ConnectionError:
        if attempt == 2:
            raise
        await asyncio.sleep(2**attempt)
    else:
        break

try:
    await serve(service)
finally:
    await service.stop()
```
