# Canary 2.0 与 1.x 迁移指南

**一个根驱动一张图，每个实例只运行一次。** 如果你一直使用 `async with Service()`，通常只需要确认每次运行都会创建新实例。
如果你曾单独停止共享依赖、复用根或手动进入阶段，请先检查下表。

!!! warning "兼容性例外"
    本次从 1.x 直接升级到 2.0，没有提前一个次版本发出弃用警告，也没有兼容开关。
    升级前请在独立环境验证启动、失败和停机路径。其他版本遵循[版本策略](versioning.md)。

## 从一笔订单看资源何时释放

订单服务启动时，[Cloud 客户端](extensions/client.md)创建连接池。每笔订单进入独立的[执行上下文](context.md)，只在本次查询中借用连接，携带自己的请求标识和剩余时间。停机时，根单元先停止接受新工作，等在途执行归还资源，最后关闭连接池。

如果服务还在监听端口，启动成功只说明监听已经就绪。要知道监听任务后来有没有退出，可以等待 [`entry_of(server).wait()`](lifecycle.md#entry)。这样，宿主能分别处理启动失败和运行中断。

## 迁移清单

| 1.x 用法 | 2.0 替代方式 |
|---|---|
| 在循环外创建 `service`，重复进入 | 在循环内创建 `Service()`，每次重新初始化 |
| 对启动失败或被取消的原实例重试 | 等自动清理完成后重新构造根和替身，参见[启动重试](patterns.md) |
| `await root.db.stop()` 或单独启动子图 | 由根统一启停。需要独立关闭的服务分别创建根，不能共享同一托管实例 |
| `await enter(root, init)` | `await root.init()` |
| `await enter(root, start)` | 初始化后 `await root.start()`。观察持续工作用 `entry_of(unit)` |
| `await leave(root, start)` | `await root.stop()`，重复停止不会重跑清理 |
| 手动进入和离开自定义阶段 | 单元声明 `target=阶段`，通过 `after`、`leave` 配对，见下例 |
| 从多个模块分别创建同名 Phase | 从公共模块导入同一个不可变对象 |
| 使用 `Scope.track()`、`Scope.tracks` 或修改实例字典 | 使用 `ready`、`accepting(unit)`、`phase_results()` 和初始化前的 `provide()` |
| `Scope().adopt(root)`、`scope.instance(T)` | 用 `scope_of(root)` 建立根。用 `dep(T)` 声明依赖，初始化后从 `scope.instances[T]` 读取 |
| 预先登记未使用的替身，或在初始化前通过 `dep` 读取 | 只提供最终依赖图能到达的键。启动前读依赖会抛出 `LifecycleError`，不可达的替身会让初始化失败 |
| `Inject` 提供者直接返回管理器，期待框架自动进入 | 普通 `return` 传值。移除提供者的 `@contextmanager` 或 `@asynccontextmanager`，保留单次 `yield`，或在异步提供者中 `return await ctx.enter(factory())` |
| 保存 `call_next`，在其他任务或中间件返回后使用 | 在当前中间件任务中直接 `await call_next(connection)`。限制超时可以用 `asyncio.timeout` |
| 修改 `Endpoint` 或 `Param` 字段 | 在接口声明中修改参数、状态码或文档元数据，再构造新应用 |

`enter` 和 `leave` 已从顶层和 `canary_framework.core` 移除。`Context.enter(manager)` 继续负责执行内的资源。
`init()`、`start()`、`stop()` 均返回 `None`。即使在初始化前调用 `stop()`，这个实例也会结束。

### 区分重复调用和再次运行

`init()` 完成后、`start()` 开始前再次调用 `init()`，或在就绪时再次调用 `start()`，都不会重复执行钩子。
同一操作进行中，其他调用方共享结果。已启动后退回 `init()`、重复进入 `async with` 或结束后重启会抛出
`LifecycleError`。`stop()` 开始时立即关闭准入。要等回收结束，请等待 `stop()` 返回。

## 让阶段随单元一起嵌入

以前，宿主常在 `super().start()` 之后调用 `enter(self, publish)`，在 `super().stop()` 之前调用 `leave(self, publish)`。
成为依赖后，单元自己的宿主方法不会被上层调用。把要求写在声明中，独立运行和嵌套运行即可共用实现。

<!-- verify -->
```python title="publish.py"
import asyncio

from canary_framework import Canary, Phase, dep, start, stop

withdraw = Phase("withdraw")
publish = Phase("publish", after=start, leave=withdraw)


class Listener(Canary, target=publish):
    @start
    def listen(self):
        print("listen")

    @publish
    def register(self):
        print("publish")

    @withdraw
    def unregister(self):
        print("withdraw")

    @stop
    def close(self):
        print("close")


class Host(Canary):
    listener = dep(Listener)


async def main():
    async with Host():
        print("ready")


asyncio.run(main())
```

```text title="python publish.py"
listen
publish
ready
withdraw
close
```

如果两个单元分别要求 `start` 后的两个平行目标，初始化会抛出 `DeclarationError`。
有先后要求时用 `after` 串联。可以并行且同寿命的工作可放在同一阶段的不同单元里。
反复获得领导权等运行期事件交给业务循环。持久化迁移在操作内提交，`leave` 在正常退出时也会执行。

### 旧的阶段声明怎样改

- 每张图至少走完 `init → start`。独立的 `Phase("publish")` 只有名字，无法接到这条链上。
  作为目标时写成 `Phase("publish", after=start)`。只标记钩子不会选中阶段。
- `Phase("migrate", after=init)` 与 `start` 是两个分支，不能把它插在两者之间。
  需要在连接前完成的纯配置放进 `@init`。需要先拿到连接的操作放进依赖者的 `@start` 或后续阶段。
- 一个进入阶段独占一个配对的退出动作。退出动作不能声明 `after`、`leave`，也不能作为 `target`。
  钩子可能只获取了部分资源，释放前请检查实际取得的句柄。独立分支可能还在启动，回收会等同层结束。
- 自定义基类若实现了 `__init_subclass__`，需把 `target` 转交给 `super().__init_subclass__`。
  `Router` 的 `prefix` 与 `Server` 的服务器选项可和 `target` 同时使用。

## 检查资源和宿主

- **测试替身**　`running(Root, doubles)` 每次创建新的根。替身也要重新构造，不能把同一个对象登记在两个键下。
- **Web**　外部 ASGI 服务器可通过 lifespan 驱动独立 App。已加入 Canary 图的 App 只应答消息。重复创建应用时使用工厂。
- **就绪与结束**　`Context(unit)` 等整图就绪后才允许进入。`entry_of(unit, publish)` 观察本地阶段，即使保留到退出后也能等待结果。监控中已回收的阶段为 `finished`。
- **停机**　关闭准入后等待在途执行。取消一个观察者不会取消共享任务。停机发起者的期限可打断退出钩子，其他清理继续执行。

## 同期扩展

[执行上下文和预算](context.md)、[持续任务](lifecycle.md#entry)、[HTTPX 客户端](extensions/client.md)
与 [Web 流式响应](extensions/http.md) 都使用同一套资源归属规则。
[OpenAPI](extensions/openapi.md) 读取合并后的参数约束。升级后检查上传流的使用范围、可变默认值与 JSON Content-Type。

### 从 2.0 开发版迁移出站调用

已使用 `canary_framework.web.client` 的项目，请将导入改为下面的写法。

```python
from canary_framework import REQUEST_ID
from canary_framework.cloud.client import Client
```

后台任务安装 `[cloud]`，网关安装 `[web,cloud]`。`[web]` 只包含应用和服务器。
保留原来的 `dep` 声明、`.http` 访问方式和传播开关。默认安装仍然零第三方依赖。
[安装选项](quickstart.md)共十项。上一版见 [1.4 新特性](whats-new-1.4.md)。
