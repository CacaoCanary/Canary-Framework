# 框架选型与比较

依赖注入解决的一个常见问题是如何把对象的创建与使用分开。对于只有一个入口、按顺序打开和关闭资源的
程序，在入口函数中构造对象并使用 Python 上下文管理器，通常就可以清楚地表达每个资源的生命周期。

当多个服务共享资源，或者同一组服务需要以不同方式组合时，入口函数还需要知道每个服务的间接依赖、
初始化顺序和失败时的清理规则。Canary 允许各个单元在定义中声明直接依赖，框架从选定的根单元出发，
推导出本次运行需要的实例及其生命周期顺序。

## 应用边界的选择

以下示例假定 `AccountRepository` 和 `ObjectStorage` 分别是访问账户数据和对象存储的单元。
在线服务和审计导出都需要访问账户数据，只有导出需要对象存储。

```python
from canary_framework import Canary, dep


class AccountService(Canary):
    accounts = dep(AccountRepository)


class AuditExporter(Canary):
    accounts = dep(AccountRepository)
    storage = dep(ObjectStorage)


class Application(Canary):
    service = dep(AccountService)
    exporter = dep(AuditExporter)
```

以 `Application` 为根时，两个服务[共享同一个存储库](dependency-injection.md#sharing)。
存储库和对象存储没有相互依赖，可以并发启动。与此同时，对象存储也成为整个应用启动的必要条件。
如果对象存储启动失败，框架会在向调用方报告错误前[回收已获取的资源](lifecycle.md#rollback)。

如果在线服务需要在对象存储不可用时继续运行，可以将 `AccountService` 和 `AuditExporter`
分别作为根，由各自的入口独立启动。这样可以隔离启动失败，代价是两个根各自拥有存储库及其连接池。
部署时需要把两者的连接数都计入数据库的连接预算。

## 编程模型的适用范围

- **运行环境。** 生命周期由异步入口驱动。同步程序若只需管理局部资源，可以继续使用 `with`。
- **对象构造。** 自动创建的[单元](canary.md)继承 `Canary`，由框架无参构造。已有领域模型可以作为普通 Python 对象保留。
- **实例共享。** 同一个根按声明类型共享单元。每次执行独占的资源可以由 [`Context`](context.md) 管理。数量由配置决定的资源可以由[一个单元统一管理](patterns.md#dynamic)。
- **兼容性。** 核心与各扩展的稳定性承诺不同，详见[版本与兼容性](versioning.md#extensions)。

## 与 FastAPI 配合使用 {#fastapi}

已有 FastAPI 应用可以继续使用 `Depends` 处理请求参数和请求级依赖，并在应用的 lifespan 中
启动一个 Canary 根单元。多个接口和后台任务需要共享的服务可以由该根管理。
如果进程还要统一管理端口和其他服务，也可以将 Canary 的 `Server` 作为根。
[集成 FastAPI](fastapi.md) 给出了两种方式的完整配置。

## 历史对比数据（Canary 1.2） {#comparison}

测试使用一个配置单元 `Config`，两个互不依赖、各需 0.1 秒获取的资源 `Database` 和 `Cache`，以及同时依赖二者的 `Service`。

这张表保留了 2026-10-13 在 Python 3.13 上对 Canary 1.2.0 的实测结果。
[当时的对比脚本](https://github.com/CacaoCanary/Canary-Framework/blob/a2f27346b585ec1c47963654e108552d1fbaee93/benchmarks/comparison.py)记录了各库的版本和测试方法。
**表中的两项结论已经变化。** 2.x 提供[执行上下文](context.md)，关闭后再次运行需要[新建根实例](lifecycle.md#starting-again)。

| | Canary 1.2.0 | dishka 1.10.1 | dependency-injector 4.49.1 | injector 0.24.0 | FastAPI `Depends` 0.141.1 |
|---|---|---|---|---|---|
| 装配方式 | 类上的 `dep()` 属性 | `Provider` 类 | 由 provider 组成的容器 | module 与 binder | handler 签名中的 `Depends(...)` |
| 类型要求 | 继承 `Canary` | 普通类 | 普通类 | 普通类，`__init__` 上加 `@inject` | 普通函数 |
| `mypy --strict` 推断的类型 | `svc.db` 为 `Database` | `get(Service)` 为 `Service` | `service()` 为 `Service`¹ | `get(Service)` 为 `Service` | 取自参数注解 |
| 获取与释放 | `@start` / `@stop` 钩子 | 异步生成器工厂 | `Resource` provider | — | 生成器依赖 |
| 两个互不依赖的资源 | **0.10 秒**，并发 | 0.20 秒，串行 | **0.10 秒**，并发 | — | 0.20 秒，每个请求 |
| 有依赖的资源逆序释放 | 是 | 是 | 是 | — | 是，每个请求 |
| 启动中途失败 | **异常到达调用方之前已释放** | `close()` 时释放 | `shutdown_resources()` 时释放 | — | 每个请求 |
| 关闭后再次启动 | 是 | 是 | 是 | — | — |
| 测试中替换依赖 | `scope_of(root).provide(...)` | 后注册的 `Provider` | `provider.override(...)` | `binder.bind(...)` | `app.dependency_overrides` |
| 请求级或上下文作用域 | **无** | `Scope.REQUEST` | `ContextLocalSingleton` | `threadlocal` | 默认按请求 |
| 安装的第三方包 | 0 | 0 | 0 | 0 | 9 |

¹ 依赖链中有异步资源时，`service()` 在运行时返回一个可等待对象，而静态类型仍是 `Service`；
并且在 `--strict` 下，`await container.init_resources()` 会被报错，因为它的类型是
`Awaitable[None] | None`。

### 数据的适用范围

- **耗时**来自休眠 0.1 秒的资源。它只说明互不依赖的资源是否并发获取，不代表各库本身的快慢。
- **启动中途失败。** 所有带生命周期的库最终都会释放已获取的资源，区别在于由谁触发：Canary
  在 `start()` 内部回滚，只看到异常的调用方无需再清理；dishka 与 dependency-injector 由调用方
  调用 `close()` / `shutdown_resources()` 释放，通常写在 `finally` 里。
- **injector** 没有生命周期 API，生命周期相关的行不适用。
- **FastAPI `Depends`** 是请求级的：每个请求都会获取并释放两个资源。与应用同寿命的对象放在
  应用的 `lifespan` 中，需要自己编写。
- **零依赖并非 Canary 独有。** dishka、dependency-injector 与 injector 同样不安装任何其他包。
