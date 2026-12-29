---
lab: lifecycle
---

# 生命周期

如果缓存连接失败，还要不要关数据库？先选「模拟失败」，再拖动进度条或按方向键。
箭头表示当前阶段的执行方向，黄色表示正在执行，对勾表示就绪，红叉表示启动失败。

<!-- canary-graph -->

这里演示一种可能的顺序，假设 `Database` 已经连接成功，且没有其他服务使用它。
两条分支谁先完成取决于实际 I/O。`Service` 要等两边都成功才会启动，释放时则要先于它们退出。
[直接运行失败示例](#rollback)。

## 阶段

一个阶段是一次遍历的名字。框架提供三个：

```python
from canary_framework import init, start, stop
```

它们既是标记方法用的装饰器，也是 `enter()` 与 `leave()` 的参数。

```python
class Database(Canary):
    @init
    def prepare(self) -> None: ...

    @start
    async def connect(self) -> None: ...

    @stop
    async def close(self) -> None: ...
```

同一个类的同一个阶段可以有多个钩子，按定义顺序执行；同一个方法可以同时属于多个阶段。
钩子可以是同步的，也可以是 `async def`——框架按返回值判断是否需要等待，因此返回协程的
同步函数同样成立。

## 进入：依赖在前 {#entering}

`await unit.init()` 在依赖图上进入一次 `init`：先进入依赖，再运行自身的钩子。

```python
class Config(Canary): ...


class Database(Canary):
    config = dep(Config)


class Service(Canary):
    database = dep(Database)


await Service().init()      # Config -> Database -> Service
```

三条性质：

- **同一个单元的同一个阶段只运行一次**，无论有多少单元依赖它。
- **互不依赖的单元同时进入**，因此耗时贴着依赖链的关键路径，而不是所有单元之和。
- **图检查通过之前不运行任何钩子。** 依赖图先于一切构建，因此环、或 `start()` 时某个单元的
  `@init` 尚未运行，都在任何钩子运行之前报告。

## 栅栏

`init()` 的返回是一道栅栏：全部 `@init` 完成之后，才有任何 `@start` 运行。

```
Config.init -> Database.init -> Service.init
          ↓ 栅栏
Config.start -> Database.start -> Service.start
```

这是 `@init` 与 `@start` 的实质区别。`@init` 不获取外部资源，所以它在整张图上跑一遍时，
失败不需要回收；`@start` 获取资源，所以它有配对的 `@stop`。

未调用 `init()` 就 `start()` 会抛出：

```
LifecycleError: Config: @init has not run, call it before @start
```

报出的是依赖链上第一个尚未 `init` 的单元，不一定是你调用的那个。

## 就绪和结束 {#entry}

假设接收器只处理一条消息。收件箱创建好，发送者就可以投递。如果 `@start` 一直等到
消息到达才返回，依赖它的发送者就没有机会启动。

让钩子在收件箱就绪时返回 `Running(self.receive())`。`enter()` 交回本轮的 `Entry`，
接收任务可以继续等待消息。运行下面的例子，注意 `closed` 出现的时机。

<!-- verify -->
```python title="entry.py"
import asyncio

from canary_framework import Canary, Running, enter, start, stop


class Receiver(Canary):
    @start
    def open(self) -> Running:
        self.inbox = asyncio.Queue()
        return Running(self.receive())

    async def receive(self) -> None:
        print("received", await self.inbox.get())

    @stop
    def close(self) -> None:
        print("closed")


async def main():
    receiver = Receiver()
    await receiver.init()
    entry = await enter(receiver, start)
    try:
        print("ready, done?", entry.done())
        receiver.inbox.put_nowait("hello")
        await entry.wait()
        print("done?", entry.done())
    finally:
        await receiver.stop()


asyncio.run(main())
```

```text title="python entry.py"
ready, done? False
received hello
done? True
closed
```

| 时点 | 发生了什么 |
|---|---|
| `await enter(receiver, start)` 返回 | 本单元的进入钩子已经成功，依赖者可以启动 |
| `await entry.wait()` 返回 | 本轮接收工作正常结束，资源仍由单元持有 |
| `await receiver.stop()` 返回 | 接收器及不再使用的依赖完成回收 |

普通连接池的 `@start` 在建立连接后直接返回，`entry.done()` 此时就是 `True`，连接池仍可用。
对于持续工作，钩子应先完成订阅、端口监听等就绪条件，再交出协程或已启动的任务。
`Running` 只适用于有配对离开阶段的进入钩子。

通过 `async with` 启动时可以用 `entry_of(receiver)` 取到同一份结果。它只包含接收器自己的任务。
如果根单元只声明了一个 `receiver = dep(Receiver)`，要等接收器结束就调用
`await entry_of(root.receiver).wait()`。[服务器入口](extensions/server.md#process) 演示了如何同时等信号和监听器退出。

**先结束的任务会影响谁？** 同一单元可以在多个钩子中返回 `Running`。任意一个结束后，
这个单元的 `start` 阶段就拒绝新的 `Context`，已有执行仍可收尾。`wait()` 会等全部本地任务结束。
尚在启动的直接依赖者会在钩子返回时检查依赖，发现任务已结束就回滚。已经就绪的依赖者由宿主决定如何处理。

**如何停机？** 单元先等待在途 `Context` 退出。离开钩子可以通知协议正常关闭并等候确认。
随后内核取消并等完剩余任务，再释放依赖。每条消息可以单独使用 `Context(receiver)`，
避免在整个监听循环里持有它，否则停止钩子可能一直等着循环先退出。

## 停止

单元从 `@start` **开始**时就持有它获取的东西，而不是等它完成——因此启动到一半失败的单元
同样会被回收。

`stop()` 是唯一的回收路径。它停止本单元（除非仍被使用），再以同样的方式尝试它的每个依赖：

| 调用时机 | 行为 |
|---|---|
| 从未启动 | 本单元无可停止；仍会尝试它的依赖 |
| 只 `init()` 过 | 没有单元进入过 `@start`，空操作 |
| 正常启动之后 | 停止本单元，再停止不再被其他单元使用的依赖 |
| 仍被使用——有依赖者正在启动、运行或停止 | 跳过本单元，不报错；仍会尝试它的依赖 |
| `start()` 仍在进行 | 等它结束，再作判断 |
| 重复调用 | 已无可回收，空操作 |

被多个单元共享的依赖，在最后一个使用者停止之后才停止。示例见
[单元 › `stop()` 是单元的动作](canary.md#stop-is-a-unit-action)。

由于 `stop()` 会等待进行中的 `start()`，不要在同一张图的 `@start` 钩子里调用它：那会等待
自身。需要限时关闭时，用 `asyncio.timeout` 包住这次调用。

## 再次启动 {#starting-again}

回收时，被回收单元在 `start` 上的进入记录一并撤销，因此停止之后可以再次启动。`@init`
没有配对的回收阶段，它的记录保留，重启时不会再次运行：

```python
async with service:     # init、start、stop
    ...
async with service:     # start、stop
    ...
```

所以要随停止一起归还、重启时重新获取的东西——连接、端口、后台任务——放在 `@start` 与 `@stop`
里；`@init` 里只放整个作用域内做一次就够的事。

以 `after=start` 声明的阶段随 `start` 一起撤销，重启之后需要重新进入。撤销的只是进入记录：
`stop()` 不运行那个阶段自己的离开钩子，要运行就在 `stop()` 之前先 `leave()` 它，见
[常见用法 › 分两步停机](patterns.md#two-step-shutdown)。

失败的 `start()` 已经释放了它获取的东西（见下文），因此重试就是再调用一次。失败那次启动的
单元都已停止，重试会重新启动它们；仍被别的单元使用、没有被回收的单元不会重复运行：

```python
try:
    await service.start()
except ConnectionError:
    await service.start()    # 失败的那次已经自行清理
```

## 失败

### 启动到一半失败，谁会收到停止通知？ {#rollback}

把图缩减到 `Service` 和 `Cache`。`Cache` 已经分配了缓冲区，随后连接失败。
先猜一下，`Service.shutdown` 和 `Cache.release` 哪一个会被调用？

<!-- verify -->
```python title="rollback.py"
import asyncio

from canary_framework import Canary, dep, start, stop


class Cache(Canary):
    @start
    def connect(self):
        self.buffer = bytearray(16)
        print("cache: allocated")
        raise ConnectionError("offline")

    @stop
    def release(self):
        self.buffer = None
        print("cache: released")


class Service(Canary):
    cache = dep(Cache)

    @start
    def serve(self):
        print("service: started")

    @stop
    def shutdown(self):
        print("service: stopped")


async def main():
    try:
        async with Service():
            print("ready")
    except ConnectionError as exc:
        print("caller:", exc)


asyncio.run(main())
```

```text title="python rollback.py"
cache: allocated
cache: released
caller: offline
```

`Cache` 已经进入过启动钩子，所以要释放缓冲区。`Service` 只是在等它，从未执行自己的启动钩子，
也就无需执行停止钩子。直到释放完成，调用方才收到 `ConnectionError`。重试逻辑可以放在这里。

**启动失败。** `start()` 自行清理：

- `@start` 抛出的单元立即执行自己的 `@stop`；
- 依赖它的单元不启动，并释放它们正在等待的依赖；
- 与它同时启动的单元不会被取消——它们执行完毕，若不再被其他单元使用则随即释放。

`start()` 抛出时，它启动的一切都已停止，仍被其他运行中单元使用的除外。以 `X → A、B`、
`A → C`、`B → C`、`B` 失败为例：

```
C.start → A.start → B.start ✗ → B.stop → A.stop → C.stop → start() 抛出 B 的异常
```

回滚中 `@stop` 抛出的异常作为 note 附在最初那个异常上。调用方取消 `start()` 时，同样的回滚
在取消传播之前完成；取消无法携带 `@stop` 的异常，因此它们交给事件循环的异常处理器。

**多个单元同时失败。** 一个失败不会取消其他单元。多个单元失败时合并为一个
`ExceptionGroup`；只有一个失败时原样抛出，经多条路径到达的同一个失败只报告一次。

**回收失败。** 单个 `@stop` 抛出不中断整轮回收，其余单元照常回收，最后合并为一个
`ExceptionGroup` 抛出，即使只有一个：

```
ExceptionGroup: 1 error(s) while leaving @start
  RuntimeError: 关闭失败
    raised by Database.close
```

## 自定义阶段

`Phase` 是公开的，加一个阶段不需要注册。`Canary` 的方法只是两个函数的薄包装——
`unit.start()` 即 `enter(unit, start)`，`unit.stop()` 即 `leave(unit, start)`——自定义阶段
直接使用它们：

```python
from canary_framework import Phase, enter, init, leave

rollback = Phase("rollback")
migrate = Phase("migrate", after=init, leave=rollback)


class Schema(Canary):
    @migrate
    async def apply(self) -> None: ...

    @rollback
    async def revert(self) -> None: ...


await unit.init()
await enter(unit, migrate)      # 运行 @migrate，依赖在前
await leave(unit, migrate)      # 运行 @rollback，本单元在前
```

`after` 声明前驱：尚未进入前驱时进入本阶段会抛 `LifecycleError`，而不是静默跳过。

`leave` 声明离开本阶段时运行的阶段，与 `start` 的 `stop` 完全相同：`leave()` 按与 `stop()`
相同的规则运行它们，`@migrate` 失败的单元也立即运行自己的 `@rollback`。

## 接入宿主

框架不认识任何外壳。宿主收异步上下文管理器时：

```python
@asynccontextmanager
async def lifespan(_app):
    async with service:
        yield
```

宿主收成对的启停回调时，直接给它 `service.init` / `service.start` / `service.stop`
三个方法。
