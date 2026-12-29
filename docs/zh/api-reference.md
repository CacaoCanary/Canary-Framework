# API 参考

核心的全部公开名字都从 `canary_framework` 导出，本页列的就是它们。扩展包的 API 在各自的页面：
[测试](extensions/test.md)、[配置](extensions/config.md)、[Web 应用](extensions/app.md)、
[Web 服务器](extensions/server.md)和 [HTTP 客户端](extensions/client.md)。

```python
from canary_framework import (
    Canary, dep,                                  # 声明
    Context, Key,                                 # 单次执行
    Running, Entry, entry_of,                     # 持续工作
    init, start, stop, Phase,                     # 阶段
    enter, leave, Scope, scope_of, deps_of,       # 引擎
    CanaryError, DeclarationError, ConstructionError,
    CircularDependencyError, LifecycleError,      # 异常
)
```

## [执行上下文](context.md)

| API | 语义 |
|---|---|
| `async with Context(unit, budget=None) as ctx` | 在已启动单元上登记一次执行。停机拒绝新执行，等待已有执行退出。省略单元时创建独立执行。 |
| `Context.current()` | 最内层有效执行，或 `None`。 |
| `ctx.child(owner=None, budget=None)` | 创建子执行，进入时才登记。可附加另一个已启动单元。 |
| `ctx.deadline` | 只读的事件循环截止时间。预算以秒计，到期不会自动取消。 |
| `ctx.remaining()` / `ctx.expired()` | 剩余秒数最低为零。无上限时截止时间和余量都是 `None`，到期检查返回 `False`。 |
| `key = Key[T]()` | 按对象身份区分的类型化键。 |
| `ctx.bind(key, value)` / `ctx.get(key)` | 本层写入，沿父链就近读取。缺失时返回 `None`。 |
| `await ctx.enter(manager)` | 借用同步或异步上下文管理器的值。退出时同任务逆序释放。 |

## 声明

### `class Canary`

单元基类。继承它即为一个单元。

| 成员 | 说明 |
|---|---|
| `async init()` | 沿依赖进入 `init` 阶段。 |
| `async start()` | 沿依赖进入 `start` 阶段。失败时先释放它启动的一切再抛出。未先 `init()` 时抛 `LifecycleError`。 |
| `async stop()` | 停止本单元（有依赖者正在启动、运行或停止时跳过），再以同样的方式尝试它的依赖。在根单元上即整张图。幂等。 |
| `async __aenter__()` | 依次调用 `init()` 与 `start()`，失败时回收并原样抛出。返回自身。 |
| `async __aexit__(...)` | 调用 `stop()`，不吞掉异常。 |

子类可以覆盖这些方法并用 `super()` 组合。阶段钩子的名字不得与它们冲突。

### `dep(cls)`

声明一条依赖，返回值标注为 `cls` 的实例类型。

```python
class UserService(Canary):
    database = dep(Database)
```

- 属性名由使用者决定，与被依赖的类名无关。
- 依赖在 `@init` 之后可用；在 `__init__` 中读取抛 `LifecycleError`。
- `cls` 不是 `Canary` 子类时抛 `DeclarationError`，检查发生在类体求值时。

## 阶段

### `init` / `start` / `stop`

框架提供的三个 `Phase` 实例，同时是标记方法用的装饰器。

```python
class Database(Canary):
    @start
    async def connect(self) -> None: ...
```

`start` 的前驱是 `init`，离开它时运行 `stop`：
`start = Phase("start", after=init, leave=stop)`。

### `class Phase(name, *, after=None, leave=None)`

一个阶段。可调用，调用的效果是给方法打上本阶段的标记。

| 参数 | 说明 |
|---|---|
| `name` | 阶段名。作用域以它为键记录每个单元在该阶段上的状态。 |
| `after` | 前驱阶段。尚未进入前驱时进入本阶段抛 `LifecycleError`。 |
| `leave` | 离开本阶段时运行的阶段：`leave()` 运行它的钩子，在本阶段进入失败或被取消的单元也立即运行。`start` 的是 `stop`。 |

```python
rollback = Phase("rollback")
migrate = Phase("migrate", after=init, leave=rollback)
```

## 引擎

`unit.init()`、`unit.start()` 分别调用 `enter(unit, init)` 和 `enter(unit, start)`，
仍返回 `None`。`unit.stop()` 调用 `leave(unit, start)`。直接调用 `enter` 可以取得本轮的执行句柄。

### `async enter(unit, phase) -> Entry`

在 `unit` 的依赖图上进入 `phase`：先依赖，再运行自身的钩子。同一个单元的同一个阶段只运行
一次；互不依赖的单元同时进入。依赖图先被检查——环、或尚未进入前驱阶段的单元，都在任何
钩子运行之前报告。一个失败不会取消其他单元；`phase` 声明了 `leave` 时，失败的单元立即运行
离开钩子，这次调用在释放它启动的一切之后才抛出。

### `Running(work)`、`Entry` 和 `entry_of(unit, phase=start)` {#entry}

| API | 含义 |
|---|---|
| `return Running(work)` | 进入钩子完成就绪条件后交出协程或当前事件循环上的独立 `asyncio.Task`。协程由内核启动，已有任务直接移交。阶段须声明 `leave`。 |
| `entry_of(unit, phase=start)` | 取当前已进入阶段的句柄。未就绪或已经离开时抛出 `LifecycleError`。可保留旧句柄跨重启读取。 |
| `entry.done()` | 本单元这一轮的全部持续工作已结束，包括失败和取消。没有持续工作时直接为 `True`。 |
| `await entry.wait()` | 等所有本地任务，可重复等待。取消等待者不会取消任务。正常结束返回 `None`，单个错误原样抛出，多个错误合并为异常组。只有取消而无失败时抛出 `asyncio.CancelledError`。 |

等待不触发回收。离开时，内核将尚未由 `wait()` 报告的任务错误与离开钩子的错误一并抛出。
[查看可运行的接收器示例](lifecycle.md#entry)。

### `async leave(unit, phase)`

离开 `unit` 的 `phase`：先本单元——有依赖者正在进入、已进入或正在离开时跳过，不报错——再
以同样的方式尝试它的每个依赖。运行的是 `phase.leave` 的钩子。在根单元上即整张图。本单元
仍在进入时先等进入结束。单个钩子失败不中断其余单元，异常合并为一个 `ExceptionGroup` 抛出。
`phase` 没有声明 `leave` 时抛 `LifecycleError`。

```python
await enter(unit, migrate)
await leave(unit, migrate)      # 运行 @rollback
```

### `class Scope`

一次运行共享的状态。

| 属性 | 说明 |
|---|---|
| `instances` | `dict[type, object]`，类型到共享实例。 |
| `graph` | `dict[type, tuple[type, ...]]`，依赖图：每个单元的依赖，按拓扑序。 |
| `dependents` | `dict[type, list[type]]`，依赖图的反向边。 |
| `tracks` | `dict[tuple[type, str], Track]`，每个单元在每个阶段上的状态。 |
| `known` | `dict[str, Phase]`，本作用域进入过的阶段。 |

`graph`、`dependents`、`tracks` 与 `known` 用于观察，其结构不在[兼容性承诺](versioning.md#public-api)范围内。

| 方法 | 说明 |
|---|---|
| `instance(cls)` | 返回该类型在本作用域内的唯一实例，首次取用时无参构造。 |
| `adopt(unit)` | 把实例登记进本作用域。 |
| `provide(cls, unit)` | 把 `unit` 登记为整张图上 `cls` 的实例。须在生命周期开始之前调用。 |
| `resolve(cls)` | `cls` 的实际类型：登记过替身时为替身的类型，否则为 `cls`。 |
| `key_of(unit)` | `unit` 在本作用域内登记的类型；替身为它所替换的类型。 |
| `entered(phase)` | 持有 `phase` 所获取东西的单元——已进入、尚未离开——以类型为键。 |

### `scope_of(unit)`

返回单元所在的作用域。根单元在第一次取用时得到一个新作用域。

### `deps_of(cls)`

返回 `cls` 声明的依赖，基类在前、按定义顺序、按类型去重。

## 异常

全部继承 `CanaryError`，因此可用一次 `except CanaryError` 统一捕获。

| 异常 | 何时抛出 |
|---|---|
| `CanaryError` | 基类，本身不抛出。 |
| `DeclarationError` | 声明本身有误：`dep()` 的参数不是 `Canary` 子类。扩展包对自己的声明也抛它，如 Web 应用里无法服务的路由。 |
| `ConstructionError` | 单元需要构造参数。携带 `unit`。 |
| `CircularDependencyError` | 依赖成环；在任何钩子运行之前抛出。携带 `cycle`，即走到环上的路径。 |
| `LifecycleError` | 在生命周期之外使用单元：`__init__` 中读取依赖，或前驱阶段未完成。 |

回收阶段的多个失败合并为标准库的 `ExceptionGroup`，不是 `CanaryError` 的子类。
