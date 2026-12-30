---
lab: lifecycle
---

# 生命周期

Canary 在单元的生命周期中区分初始化、启动和关闭。应用通过根单元的异步方法驱动这一过程。
单元通过生命周期回调参与各个阶段。一个单元作为根运行或作为另一个单元的依赖运行时，其回调具有相同的语义。
有关方法覆盖和回调继承的区别，请参阅[生命周期方法与回调](canary.md#hooks)。

## 生命周期回调 {#entering}

`init`、`start` 和 `stop` 是预定义的 `Phase` 对象。将阶段对象用作装饰器，可以将方法声明为该阶段的回调。

| 回调 | 调用条件 | 典型用途 |
| --- | --- | --- |
| `@init` | 该单元的直接依赖已完成初始化 | 校验配置、编译路由或建立内存索引 |
| `@start` | 所有单元已完成初始化，且该单元的依赖已完成启动 | 建立连接、启动监听器 |
| `@stop` | 对应的启动阶段已经开始，使用者已退出该阶段 | 停止监听、关闭连接 |

同一类中属于同一阶段的多个回调按定义顺序执行。一个方法可以带有多个阶段标记。
如果回调返回可等待对象，Canary 会等待其完成。同步回调在事件循环线程中执行，
因此应避免在其中进行[阻塞操作](patterns.md#blocking-work-in-hooks)。

### 依赖顺序与阶段顺序

下图表示一个服务及其依赖。`Database` 和 `Cache` 共享 `Config`，`Service` 同时依赖前两者。
图中可以分别查看正常关闭和启动失败时的执行顺序。

<!-- canary-graph -->

每个单元在同一阶段只执行一次。`Config` 完成当前阶段后，两个独立分支可以并发执行。
`Service` 必须等两个分支都完成该阶段才能继续。退出时，`Service` 先于两个分支释放资源，
`Config` 最后退出。两个分支之间的相对顺序没有保证。

阶段之间还存在一项全局约束。只有所有单元都完成 `init`，框架才会执行第一个 `start` 回调。
例如，即使数据源的配置有效，独立的缓存配置校验失败也会阻止数据源打开连接。

!!! important "初始化期间的资源管理"
    `init` 没有配对的退出阶段。对于需要一直持有到应用关闭的资源，建议在 `@start` 中获取，在 `@stop` 中释放。
    仅在初始化期间使用的临时资源可以在 `@init` 方法内部使用 `with` 或 `async with` 管理。

## 驱动生命周期

`async with root` 在进入时依次调用 `init()` 和 `start()`，在退出时调用 `stop()`。
需要分别处理启动和关闭事件的宿主也可以显式调用这些方法。

```python
async def run(root, serve):
    await root.init()
    await root.start()
    try:
        await serve(root)
    finally:
        await root.stop()
```

调用 `start()` 之前必须完成初始化，否则框架会抛出 `LifecycleError`。此处的 `finally`
负责启动成功后的关闭。`start()` 自身失败时，框架会在传播异常之前完成回滚。

## 启动失败与回滚 {#rollback}

框架在调用单元的第一个启动回调之前就为其登记相应的清理操作。因此，一个启动回调可能只完成了部分工作，
相应的退出回调仍会执行。因依赖失败而没有开始启动的单元则没有对应的清理操作。

以下示例通过 `Scope.phase_results()` 取得图中各个单元的启动和退出结果。

<!-- verify -->
```python title="rollback.py"
import asyncio

from canary_framework import Canary, dep, scope_of, start, stop


class Config(Canary):
    pass


class Database(Canary):
    config = dep(Config)

    @start
    async def connect(self):
        await asyncio.sleep(0)
        self.connected = True

    @stop
    def close(self):
        self.connected = False


class Cache(Canary):
    config = dep(Config)

    @start
    def connect(self):
        self.buffer = bytearray(16)
        raise ConnectionError("cache offline")

    @stop
    def release(self):
        self.buffer = None


class Service(Canary):
    db = dep(Database)
    cache = dep(Cache)


async def main():
    service = Service()
    try:
        async with service:
            print("ready")
    except ConnectionError as exc:
        print(exc)
        print("connected:", service.db.connected)
        print("buffer:", service.cache.buffer)
        for unit, phase, result in scope_of(service).phase_results():
            if phase == "start":
                print(unit.__name__, result["enter_result"], result["leave_result"])


asyncio.run(main())
```

```text title="python rollback.py"
cache offline
connected: False
buffer: None
Config ok ok
Database ok ok
Cache failed ok
Service blocked None
```

`Cache` 的进入结果为 `failed`，退出结果为 `ok`。在抛出异常之前分配的缓冲区已由 `release()` 释放。
`Service` 的进入结果为 `blocked`，表示它在等待依赖时就已确定无法启动。它的退出结果为 `None`。

`Database` 属于独立分支。一个分支发生普通异常时，框架等待其他独立分支完成当前阶段，再统一回收。
因此，建立连接的超时设置也会影响启动失败传递到调用方的时间。
阶段记录按单元列出，记录的排列顺序不能用于确定并发操作的完成顺序。

### 异常传播 {#errors}

| 出错位置 | 调用方看到的结果 |
| --- | --- |
| `@init` 或 `@start` | 单个异常原样抛出。多条路径遇到同一个异常只算一次，多个独立错误组成异常组。 |
| 启动回滚又失败 | 启动错误仍是主异常，清理错误附在它的 `__notes__` 里。 |
| `async with` 主体和退出钩子都失败 | 保留主体异常，停机的普通异常作为备注附上。 |
| 正常离开时退出钩子失败 | 其余清理继续执行，最后抛出 `ExceptionGroup`。只有一个普通错误也会分组。 |

取消启动与某个分支自行报错有所不同。驱动启动的任务被取消时，Canary 会取消尚未完成的进入任务，等它们结束，再回收已经开始获取的资源。
这里的“回滚”只指释放资源。已经写进数据库的数据由[业务事务](extensions/injection.md#transactions)决定是否撤销。

## 持续任务的就绪与完成 {#entry}

对于消息监听器一类的组件，完成启动表示组件可以接受工作。负责处理消息的任务可能持续运行到应用关闭。
如果在启动回调中直接等待接收循环结束，依赖该监听器的单元将一直等待。

完成订阅、监听或其他就绪条件后，进入回调可以返回 `Running`，将协程或已经运行的任务交由框架管理。
`entry_of()` 返回该单元在指定阶段的 `Entry`，用于观察任务的完成情况。

<!-- verify -->
```python title="entry.py"
import asyncio

from canary_framework import Canary, Running, entry_of, start, stop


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
    await receiver.start()
    entry = entry_of(receiver)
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
| `await receiver.start()` 返回 | 所有单元都已达到就绪目标 |
| `await entry.wait()` 返回 | 接收器的本地工作正常结束，资源仍由单元持有 |
| `await receiver.stop()` 返回 | 整张图完成回收 |

普通连接池的 `@start` 在建立连接后直接返回，`entry.done()` 此时就是 `True`，连接池仍可用。
对于持续工作，钩子应先完成订阅、端口监听等就绪条件，再交出协程或已启动的任务。
`Running` 只适用于有配对离开阶段的进入钩子。

通过 `async with` 启动时可以用 `entry_of(receiver)` 取到同一份结果。它只包含接收器自己的任务。
如果根单元只声明了一个 `receiver = dep(Receiver)`，要等接收器结束就调用
`await entry_of(root.receiver).wait()`。[服务器入口](extensions/server.md#process) 演示了如何同时等信号和监听器退出。

### 任务完成对应用的影响

同一单元的多个回调可以分别返回 `Running`。其中任何一个任务完成后，单元停止接受新的 `Context`，
已经开始的执行可以继续。`Entry.wait()` 等待该单元在相应阶段提交的全部任务。取消等待者不会取消这些任务。

在启动期间，框架在直接依赖者的回调完成后以及每个阶段结束时检查持续任务。
任务提前结束会导致启动回滚。应用就绪后，由宿主决定任务结束时是否关闭应用。

## 关闭应用 {#stopping}

根单元的 `stop()` 方法首先禁止新的执行上下文进入，随后等待已经开始的阶段操作完成。
框架按阶段的逆序调用退出回调。在每个阶段中，单元先等待使用者退出，再等待自身的[执行上下文](context.md)结束。

退出回调可以请求持续任务正常结束。回调返回后，框架取消并等待剩余任务，随后才释放该单元的依赖。
例如，消息监听器通常为每条消息创建一个 `Context`。如果整个接收循环一直持有上下文，
而循环又要等退出回调通知才会结束，两者就会相互等待。

并发调用 `stop()` 会等待同一次清理。清理结束后重复调用不会再次执行回调，也不会重放先前的错误。
若最后一个等待者被取消，后续清理中的错误交给事件循环的异常处理器。参见[关闭超时](patterns.md#shutdown-timeout)。

### 再次启动 {#starting-again}

根单元只能用于一次运行。关闭、启动失败或取消后，应用应创建新的根和替换实例。
[启动重试](patterns.md#retry)介绍如何将启动重试与业务操作分开。

## 自定义阶段 {#custom-phases}

应用可以使用 `Phase` 定义附加的生命周期阶段。例如，服务注册要求先启动监听器，再发布服务地址。
关闭时，服务应当先撤销注册，再关闭监听器。

```python
from canary_framework import Canary, Phase, start

withdraw = Phase("withdraw")
publish = Phase("publish", after=start, leave=withdraw)


class Service(Canary, target=publish):
    @publish
    async def register(self): ...

    @withdraw
    async def unregister(self): ...
```

`after` 指定进入阶段的前驱。`leave` 指定正常关闭或部分进入失败时的退出阶段。
`target=publish` 将 `publish` 声明为该单元的最低就绪要求。即使将 `Service` 作为依赖嵌入其他应用，
这一要求仍然有效。仅在方法上标记 `@publish` 不会将该阶段加入就绪目标。

框架为整张图选择能够覆盖全部目标的最短阶段链。如果两个目标无法位于同一条前驱链上，初始化在执行回调之前
抛出 `DeclarationError`。多个模块引用同一阶段时，应导入同一个 `Phase` 对象。
有关完整示例，请参阅[分阶段关闭应用](patterns.md#two-step-shutdown)。
