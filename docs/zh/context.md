# 执行上下文

`canary_framework.Context` 表示一次执行的生命周期。应用可以用它保存与本次执行关联的值，
管理临时借用的资源，并在单元关闭时等待已开始的工作结束。一次 HTTP 请求、一条消息的处理或一项批处理任务
都可以构成一次执行。

`Scope` 和 `Context` 分别管理不同范围的状态。假设多个任务使用同一连接池。作用域保存连接池单元，
每个任务的执行上下文则负责归还该任务从池中借出的连接。创建新的执行上下文不会重新实例化单元。

## 将执行与单元关联

在异步上下文管理器中进入 `Context(worker)`，会在 `worker` 上登记一次执行。只有已就绪且仍接受工作的单元
才能用于新的执行。在以下示例中，`Worker` 依赖 `Pool`，连接的归还操作由上下文管理器的 `finally` 子句表示。

<!-- verify -->
```python title="context.py"
import asyncio
from contextlib import contextmanager

from canary_framework import Canary, Context, Key, dep, stop

label = Key[str]()


class Pool(Canary):
    @contextmanager
    def borrow(self):
        try:
            yield
        finally:
            print("returned")

    @stop
    def close(self):
        print("pool closed")


class Worker(Canary):
    pool = dep(Pool)


async def main():
    async with Worker() as worker:
        async with Context(worker) as job:
            job.bind(label, "import")
            await job.enter(worker.pool.borrow())
            async with job.child() as step:
                step.bind(label, "row 42")
                print(step.get(label))
            print(job.get(label))

            closing = asyncio.create_task(worker.stop())
            await asyncio.sleep(0)
            print("stopped?", closing.done())
        await closing


asyncio.run(main())
```

```text title="python context.py"
row 42
import
stopped? False
returned
pool closed
```

`worker.stop()` 在独立任务中发起关闭。`stopped? False` 表示关闭操作仍在等待已登记的执行。
退出 `job` 时，框架先归还连接，再允许关闭连接池。单元之间已经声明的依赖关系使这个顺序同样适用于共享资源。

!!! warning "在执行上下文中等待关闭"
    在 `Context(worker)` 内部直接等待 `worker.stop()` 会使当前任务等待自身退出，框架会抛出 `LifecycleError`。
    即使通过另一个任务发起关闭，在原上下文内部等待该任务仍可能造成死锁。应在退出上下文后等待关闭完成。

## 值绑定和资源管理

| 需要什么 | 写法 | 生命周期 |
|---|---|---|
| 跨任务共享的池 | `pool = dep(Pool)` | 一张图内按类型共享，随单元启停 |
| 一次任务借出的连接 | `await job.enter(pool.borrow())` | 在同一个任务内逆序归还 |
| 一次任务的标签 | `job.bind(label, value)` | 子执行沿父链读取，可以局部覆盖 |
| 额外使用独立单元 | `async with job.child(other)` | 同时保留父执行和已启动的 `other` |
| 没有单元的宿主 | `async with Context()` | 独立根，只管理本次绑定和资源 |

`Key[T]()` 按对象身份区分。声明一次，把同一个键交给读写双方。`get(key)` 找不到时
返回 `None`，显式绑定 `None` 也会遮住父值。`Context.current()` 返回最内层仍有效的执行，
在外部返回 `None`。根之间互相隔离，每个上下文只能进入一次。

普通函数调用没有隐式的执行边界。宿主在消息、任务或命令入口显式进入 `Context(unit)`。
只有已启动且尚未开始停机的单元接受新执行。进入只在这个单元上登记一次，
依赖图已有的边会保护它依赖的池。测试中可以直接组合 `running(Worker)` 和 `Context(worker)`。

## 并发与异常

- 只有进入上下文的任务可以写绑定、借资源和退出。派生任务和 `asyncio.to_thread`
  可以读取当前绑定。读取不会延长生命周期，关闭后旧引用的 `get()` 会报错。
- 并行操作在各自的任务里进入 `job.child()`。父执行等待已进入的子执行，
  创建协程或复制上下文都不算登记。用 `asyncio.TaskGroup` 让子任务在父执行内完成并传播错误。
- 先退出子执行，再按借用的逆序归还本层资源。同步管理器应避免阻塞。
  失败和取消会传到每层资源。若清理也失败，原异常保留，额外失败写入异常备注。
  如果业务成功而提交失败，提交错误会传给其余资源和调用方。

### 子上下文与任务所有权 {#children}

`asyncio` 创建任务时复制当前上下文变量，因此派生任务可以通过 `Context.current()` 获取父上下文。
只有进入该上下文的任务才能修改绑定。并发操作需要写入各自的值时，可以在每个任务内部进入独立的子上下文。

<!-- verify -->
```python title="children.py"
import asyncio

from canary_framework import Context, Key, LifecycleError

region = Key[str]()


async def prepare(job, name):
    parent = Context.current()
    assert parent is job
    error = None
    try:
        parent.bind(region, name)
    except LifecycleError as exc:
        error = type(exc).__name__
    async with job.child() as local:
        local.bind(region, name)
        await asyncio.sleep(0)
        return error, local.get(region)


async def main():
    async with Context() as job:
        job.bind(region, "central")
        async with asyncio.TaskGroup() as group:
            north = group.create_task(prepare(job, "north"))
            south = group.create_task(prepare(job, "south"))
        print(north.result())
        print(south.result())
        print("parent", job.get(region))


asyncio.run(main())
```

```text title="python children.py"
('LifecycleError', 'north')
('LifecycleError', 'south')
parent central
```

两个任务对父上下文的写操作均引发 `LifecycleError`。进入 `job.child()` 后，各任务可以为同一个键绑定不同的值。
父上下文中 `region` 的值始终为 `"central"`。

`TaskGroup` 等待任务完成并传播错误。`Context` 等待已经进入的子上下文归还资源。
任务从创建到进入子上下文之间可能存在调度延迟。将任务组放在父上下文内部可以确保父上下文在这一期间仍然有效。

### 资源释放期间的取消

进入和退出管理器必须在同一任务中完成，例如进入时创建的 `ContextVar` 令牌只能在原上下文中重置。
若取消打断 `__aexit__`，框架给异常加上备注，继续退出外层管理器。它不会重试可能已经提交的操作。
因此，收到取消异常时不能据此判断事务究竟有没有提交。

如果驱动允许独立任务归还连接，可以让管理器自己等到归还操作结束，再传播取消。
这里的 `asyncio.wait` 只取消等待，保留工作任务。单独用一次 `shield` 会让外层在工作结束前退出。

<!-- verify -->
```python title="return_lease.py"
import asyncio
from contextlib import asynccontextmanager

from canary_framework import Canary, Context, stop


class Pool(Canary):
    @stop
    def close(self):
        print("pool closed")


async def put_back():
    await asyncio.sleep(0)
    print("returned")


@asynccontextmanager
async def lease():
    try:
        yield
    finally:
        work = asyncio.create_task(put_back())
        cancelled = None
        while not work.done():
            try:
                await asyncio.wait([work])
            except asyncio.CancelledError as exc:
                cancelled = exc
        work.result()
        if cancelled is not None:
            raise cancelled


async def request(pool):
    async with Context(pool) as ctx:
        await ctx.enter(lease())
        asyncio.get_running_loop().call_soon(asyncio.current_task().cancel)


async def main():
    async with Pool() as pool:
        try:
            await asyncio.create_task(request(pool))
        except asyncio.CancelledError:
            print("cancelled")


asyncio.run(main())
```

```text title="python return_lease.py"
returned
cancelled
pool closed
```

这个例子让归还失败直接可见。生产环境还要给驱动设置期限，归还失败时丢弃连接。
要求任务亲和性的驱动应使用其自身的取消和故障处理机制。

## Web 应用中的执行上下文

`App` 自动登记整条 HTTP 请求或 WebSocket 连接。一次 HTTP 处理先进入 `request`，再进入
`call`。返回响应后先关 `call`，流式发送结束后关 `request`。需要在发送之前提交的事务
适合放在 `call`，边读边发的游标适合放在 `request`。错误处理器重新进入这两层，
只继承连接层的值，例如请求 ID。WebSocket 的两层都覆盖消息收发循环。

详见[请求依赖注入](extensions/injection.md)和[可观测性](extensions/observability.md)。

## 执行预算

`budget` 是非负有限秒数，从进入执行时开始计算。独立根默认没有上限，子执行省略预算
就沿用父截止时间。指定预算只能提前截止时间。每层只在进入时计算一次。

<!-- verify -->
```python title="budget.py"
import asyncio

from canary_framework import Context


async def main():
    async with Context(budget=5) as job:
        async with job.child(budget=30) as step:
            print("same deadline", step.deadline == job.deadline)
        async with job.child(budget=0) as step:
            await asyncio.sleep(0)
            print("expired", step.expired(), step.remaining())
        print("parent active", Context.current() is job)


asyncio.run(main())
```

```text title="python budget.py"
same deadline True
expired True 0.0
parent active True
```

即使预算为零，子执行仍然完成了 `await`。内核记录时间，宿主决定是否取消。需要强制超时时，
把待限制的工作放在内层，给外层执行留出清理资源的机会。

```python
async with Context(worker, budget=3) as job:
    async with asyncio.timeout_at(job.deadline):
        await worker.collect()
```

`deadline` 使用进入时事件循环的时钟，只在本地有意义。跨服务只发送[剩余预算](extensions/client.md)。
