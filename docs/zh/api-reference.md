# API 参考

`canary_framework` 导出以下核心 API。本章按单元声明、作用域、生命周期阶段、执行上下文、日志和异常分类列出公开接口。
有关扩展模块的 API，请参阅
[测试](extensions/test.md)、[配置](extensions/config.md)、[Web 应用](extensions/app.md)、
[Web 服务器](extensions/server.md)和 [HTTP 客户端](extensions/client.md)。

```python
from canary_framework import (
    Canary, dep,                                  # 声明
    Scope, scope_of, deps_of,                     # 作用域和依赖
    init, start, stop, Phase,                     # 阶段
    Running, Entry, entry_of,                     # 持续工作
    Context, Key, REQUEST_ID,                     # 单次执行
    CanaryLog,
    CanaryError, DeclarationError, ConstructionError,
    CircularDependencyError, LifecycleError,      # 异常
)
```

## 单元声明

### `class Canary`

所有[单元](canary.md)的基类。应用通过根实例调用以下方法，框架将相应的阶段应用于整个依赖图。

| 成员 | 说明 |
|---|---|
| `async init()` | 编译整图并按依赖顺序完成初始化。 |
| `async start()` | 逐层到达选定目标。须先初始化，失败时完成回收。 |
| `async stop()` | 停止接受新的执行，等待在途工作结束，并按依赖顺序的逆序释放资源。该方法是幂等的。 |
| `async __aenter__()` | 依次调用 `init()` 与 `start()`，失败时回收并原样抛出。返回自身。 |
| `async __aexit__(...)` | 调用 `stop()`，并继续传播上下文中的异常。 |

子类可以覆盖这些方法并用 `super()` 组合。阶段钩子的名字不得与它们冲突。

### `dep(cls)`

在单元上[声明依赖](dependency-injection.md)。`dep(cls)` 返回一个只读描述符，实例属性的静态类型为 `cls`。

```python
class AccountRepository(Canary):
    pass


class AccountService(Canary):
    repository = dep(AccountRepository)
```

- 属性名由使用者决定，与被依赖的类名无关。
- 在自己的 `@init` 中就可以读取依赖；在 `__init__` 中读取抛 `LifecycleError`。
- `cls` 不是 `Canary` 子类时抛 `DeclarationError`，检查发生在类体求值时。

## `class Scope` {#scope}

每个根单元有一个[作用域](dependency-injection.md#sharing)。以下属性和方法可以用于检查本次运行的状态。

| 观察接口 | 说明 |
|---|---|
| `root` | 唯一有权驱动的根实例。 |
| `instances`、`graph` | 只读实例表、按拓扑顺序排列的依赖图。 |
| `ready` | 已到达最终目标，且尚未开始退出。 |
| `closing` | 已请求停机，结束后仍为真。 |
| `accepting(unit)` | 当前是否允许在该单元上进入 `Context`，包含本地持续工作的检查。 |
| `phase_results()` | 迭代单元键、阶段名及观测快照，不返回异常对象。 |

| 方法 | 说明 |
|---|---|
| `provide(cls, unit)` | 初始化前指定候选替身。仅当整张图校验通过后才取得所有权。不可达的键抛出 `DeclarationError`。 |
| `resolve(cls)` | `cls` 的实际类型：登记过替身时为替身的类型，否则为 `cls`。 |
| `key_of(unit)` | `unit` 在本作用域内登记的类型；替身为它所替换的类型。 |
| `entered(phase)` | 返回以声明类型为键的实例映射，包含已进入且尚未退出 `phase` 的单元，包括只完成部分资源获取的单元。 |

### `scope_of(unit)`

返回单元所在的作用域。根单元在第一次取用时得到一个新作用域。

### `deps_of(cls)`

返回 `cls` 声明的依赖，基类在前、按定义顺序、按类型去重。

## 生命周期阶段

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
| `name` | 诊断名称，同一张图中的同名阶段必须引用同一对象。 |
| `after` | 唯一前驱，决定整图的阶段顺序。 |
| `leave` | 正常关闭、部分进入失败及取消时的配对释放动作，只用于退出。 |

### `class Service(Canary, target=phase)`

`target` 指定最低就绪阶段，省略时继承，默认目标为 `start`。在整个实际依赖图中选择最深的兼容目标。
只有根可以驱动生命周期。`init()`、`start()`、`stop()` 均返回 `None`。
阶段冲突抛出 `DeclarationError`，越权、重复使用已结束实例或提前启动抛出 `LifecycleError`。

### `Running(work)`、`Entry` 和 `entry_of(unit, phase=start)` {#entry}

| API | 含义 |
|---|---|
| `return Running(work)` | 进入钩子完成就绪条件后交出协程或当前事件循环上的独立 `asyncio.Task`。协程由内核启动，已有任务直接移交。阶段须声明 `leave`。同一任务或协程只能交出一次。 |
| `entry_of(unit, phase=start)` | 取当前已进入阶段的句柄。未就绪或已经离开时抛出 `LifecycleError`。保留的句柄在退出后仍可观察。 |
| `entry.done()` | 本单元这一轮的全部持续工作已结束，包括失败和取消。没有持续工作时直接为 `True`。 |
| `await entry.wait()` | 等所有本地任务，可重复等待。取消等待者不会取消任务。正常结束返回 `None`，单个错误原样抛出，多个错误合并为异常组。只有取消而无失败时抛出 `asyncio.CancelledError`。 |

等待不触发回收。离开时，内核将尚未由 `wait()` 报告的任务错误与离开钩子的错误一并抛出。
[查看可运行的接收器示例](lifecycle.md#entry)。

## [执行上下文](context.md)

| API | 语义 |
|---|---|
| `async with Context(unit, budget=None) as ctx` | 在已启动单元上登记一次执行。停机拒绝新执行，等待已有执行退出。省略单元时创建独立执行。 |
| `Context.current()` | 最内层有效执行，或 `None`。 |
| `ctx.child(owner=None, budget=None)` | 创建子执行，进入时才登记。可附加另一个已启动单元。 |
| `ctx.deadline` | 只读的事件循环截止时间。预算以秒计，到期不会自动取消。 |
| `ctx.remaining()` / `ctx.expired()` | 剩余秒数最低为零。无上限时截止时间和余量都是 `None`，到期检查返回 `False`。 |
| `key = Key[T]()` | 按对象身份区分的类型化键。 |
| `REQUEST_ID` | 关联同一次执行的共享 `Key[str]`。宿主可主动绑定，内核不会生成或发送标识。 |
| `ctx.bind(key, value)` / `ctx.get(key)` | 本层写入，沿父链就近读取。缺失时返回 `None`。 |
| `await ctx.enter(manager)` | 借用同步或异步上下文管理器的值。退出时同任务逆序释放。 |

## [日志](logging.md)

`CanaryLog(logger, extra=None)` 接受标准库的 `logging.Logger` 和可选共享字段。
调用时传入的 `extra` 可以覆盖同名字段。支持继承并覆写 `process`。

## 异常

下表中的框架异常都继承 `CanaryError`。钩子抛出的业务异常会保留原类型，例如数据库驱动的 `ConnectionError` 需要单独处理。

| 异常 | 何时抛出 |
|---|---|
| `CanaryError` | 基类，本身不抛出。 |
| `DeclarationError` | 声明本身有误：`dep()` 的参数不是 `Canary` 子类。扩展包对自己的声明也抛它，如 Web 应用里无法服务的路由。 |
| `ConstructionError` | 单元需要构造参数。携带 `unit`。 |
| `CircularDependencyError` | 依赖成环；在任何钩子运行之前抛出。携带 `cycle`，即走到环上的路径。 |
| `LifecycleError` | 在生命周期之外使用单元：`__init__` 中读取依赖，或前驱阶段未完成。 |

正常停机时，即使只有一个退出钩子抛出普通异常，`stop()` 也会在清理完成后抛出 `ExceptionGroup`。启动失败和业务异常的处理方式见[错误如何传给调用方](lifecycle.md#errors)。
