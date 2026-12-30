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

每个阶段对象也用作钩子装饰器。多个单元需要同一个阶段时，导入同一个对象。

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
LifecycleError: @init has not run, call init() before start()
```

## 就绪和结束 {#entry}

假设接收器只处理一条消息。收件箱创建好，发送者就可以投递。如果 `@start` 一直等到
消息到达才返回，依赖它的发送者就没有机会启动。

收件箱就绪时返回 `Running(self.receive())`。用 `entry_of(receiver)` 观察接收任务结束。观察 `closed` 出现的时机。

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
| `await receiver.start()` 返回 | 根已带领整张图到达目标阶段 |
| `await entry.wait()` 返回 | 接收器的本地工作正常结束，资源仍由单元持有 |
| `await receiver.stop()` 返回 | 整张图完成回收 |

普通连接池的 `@start` 在建立连接后直接返回，`entry.done()` 此时就是 `True`，连接池仍可用。
对于持续工作，钩子应先完成订阅、端口监听等就绪条件，再交出协程或已启动的任务。
`Running` 只适用于有配对离开阶段的进入钩子。

通过 `async with` 启动时可以用 `entry_of(receiver)` 取到同一份结果。它只包含接收器自己的任务。
如果根单元只声明了一个 `receiver = dep(Receiver)`，要等接收器结束就调用
`await entry_of(root.receiver).wait()`。[服务器入口](extensions/server.md#process) 演示了如何同时等信号和监听器退出。

**先结束的任务会影响谁？** 同一单元可以在多个钩子中返回 `Running`。任意一个结束后，
这个单元就拒绝新的 `Context`，已有执行仍可收尾。`wait()` 会等全部本地任务结束。
尚在启动的直接依赖者会在钩子返回时检查依赖，发现任务已结束就回滚。每层结束时也会检查此前接管的任务。整图就绪后的任务退出由宿主决定如何处理。

**如何停机？** 单元先等待在途 `Context` 退出。离开钩子可以通知协议正常关闭并等候确认。
随后内核取消并等完剩余任务，再释放依赖。每条消息可以单独使用 `Context(receiver)`，
避免在整个监听循环里持有它，否则停止钩子可能一直等着循环先退出。

## 停止

只有根可以调用 `stop()`。在进入钩子开始之前，内核已登记该单元的回收责任。
开始退出时关掉新准入，等待在途进入操作，按阶段逆序释放，每一层先释放使用者。
每个入口的 `Context` 归还之前，其依赖仍然有效。并发停止共享同一次回收，重复停止幂等。

| 调用时机 | 结果 |
|---|---|
| 尚未初始化，或只完成初始化 | 结束实例，不运行 `@stop` |
| 正在注册 | 等待已认领的操作，配对注销后才释放下层资源 |
| 已经结束 | 不再运行钩子 |
| 子单元调用，或钩子等待自身 | 抛出 `LifecycleError` |

如果最后一个等待 `stop()` 的任务被取消，图仍会排空。此后产生的停机错误由事件循环的
异常处理器接收一次。仍有等待者时由等待者接收，重复停止不会重放旧错误。

## 再次运行 {#starting-again}

每个实例只能运行一次。成功关闭、启动失败或取消后，重新构造根和替身。
参见[失败重试](patterns.md)。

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

`Cache` 已经开始获取资源，`Service` 仍在等待依赖。只有前者需要配对清理。
独立分支会完成自己的进入操作，随后内核统一回收。取消启动时，尚未完成的进入任务会收到取消。

同一个异常经多条依赖路径传播时只报告一次。单个启动错误原样抛出，多个错误汇总为异常组。
回收中的错误作为 note 附在原错误上。正常停机遇到退出钩子失败时继续清理，最后抛出 `ExceptionGroup`。

## 自定义阶段 {#custom-phases}

假设进程启动后要向注册中心发布地址，停机时要先撤销地址，再关闭监听器。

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

`target` 声明最低就绪目标。内核沿 `after` 找到整张图所需的最长链。
每层依赖先进入，上一层全部完成才进入下一层。两个目标互不为前驱时，初始化会在首个钩子前失败。
只有钩子、没有目标选择的阶段保持休眠。`leave` 在正常和失败路径上都负责释放，业务事务自行决定提交或补偿。

查看[嵌套守护进程与排空](patterns.md#two-step-shutdown)。

## 接入宿主

框架不认识任何外壳。宿主收异步上下文管理器时：

```python
@asynccontextmanager
async def lifespan(_app):
    async with Service():
        yield
```

宿主收成对的启停回调时，直接给它 `service.init` / `service.start` / `service.stop`
三个方法。
