# Canary Framework 概述

Canary Framework 为 Python 异步应用提供依赖注入和生命周期管理。应用可以使用相同的编程模型来组织
独立运行的程序、后台任务以及由 ASGI 服务器托管的 Web 应用。Canary 需要 Python 3.12 或更高版本。
核心包仅依赖 Python 标准库。

一个典型的应用由若干协作的对象组成。例如，业务服务通过存储库访问数据，存储库又需要一个数据源。
这些对象的依赖关系也规定了资源的使用顺序。存储库必须在数据源可用后才能执行查询，
而数据源必须保持可用，直到所有使用它的存储库都已完成工作。

## 核心技术

Canary 将参与依赖注入和生命周期管理的对象称为**单元**。单元的类继承 `Canary`，通过 `dep()`
声明它所依赖的其他单元。以下示例说明业务服务与存储库之间的关系。

```python
from canary_framework import Canary, dep


class AccountRepository(Canary):
    def find_name(self, account_id: int) -> str | None:
        return {1: "Ada"}.get(account_id)


class AccountService(Canary):
    repository = dep(AccountRepository)

    def name_for(self, account_id: int) -> str | None:
        return self.repository.find_name(account_id)
```

在这个定义中，`AccountService` 指定了存储库的类型。创建存储库、确定哪些服务共享该实例，
以及协调这些对象的初始化和关闭，都由框架负责。`name_for()` 通过普通的 Python 属性访问存储库。
领域对象和只进行计算的函数可以独立于 Canary 定义。

应用从一个**根单元**启动。Canary 从根开始解析依赖，形成依赖图。每个根有自己的**作用域**（`Scope`），
用于保存这一次运行中的单元实例。以下代码可以在异步函数中执行。

```python
async with AccountService() as accounts:
    name = accounts.name_for(1)
```

如果以后需要为 `AccountRepository` 配置数据源，可以在存储库上声明新的依赖。
上述应用入口和服务方法均可保持不变。[单元定义](canary.md)和[依赖注入](dependency-injection.md)介绍声明的解析过程和实例的共享范围。

## 资源的生命周期

服务使用的资源通常具有不同的生命周期。例如，连接池可以供应用的所有请求共享，
而一次事务使用的连接只应保留到该事务完成。Canary 为这两种情形分别提供了以下机制。

[单元生命周期](lifecycle.md)
:   单元在生命周期回调中初始化状态、获取资源并释放资源。框架依据依赖关系调用这些回调。
    根单元的生命周期决定了共享资源可以使用的时间范围。

[执行上下文](context.md)
:   `Context` 标识一次请求、消息处理或任务执行。上下文可以保存本次执行的值，并在执行结束时
    归还所借用的资源。停机时，框架会先等待已登记的执行结束，再释放相应单元的资源。

典型的 Web 应用使用 `dep()` 引用连接池，在[请求依赖提供者](extensions/injection.md)中借用连接。
独立运行的任务可以直接使用 `Context`。这两种用法具有相同的资源归还语义。

## 模块与安装 {#modules}

`canary-framework` 以一个 Python 发行包提供。应用可以通过安装选项引入所需模块的第三方依赖。
例如，以下命令同时安装 ASGI 应用和出站 HTTP 客户端所需的依赖。

```bash
python -m pip install "canary-framework[app,cloud]"
```

| 安装选项 | 模块 | 用途 |
| --- | --- | --- |
| 默认或 `core` | `canary_framework` | 单元、依赖注入、生命周期、执行上下文和[日志](logging.md) |
| 随核心提供 | `canary_framework.test` | [在测试中启动单元和替换依赖](extensions/test.md) |
| `config` | `canary_framework.config` | [外部化配置](extensions/config.md) |
| `app` | `canary_framework.web.asgi.app` | [ASGI 应用](extensions/app.md)、请求处理和 OpenAPI |
| `server` | `canary_framework.web.asgi.server` | [托管 ASGI 应用](extensions/server.md) |
| `cloud` | `canary_framework.cloud.client` | [出站 HTTP 请求](extensions/client.md) |

`web` 组合了 `app` 和 `server`。`all` 包括 `web`、`config` 和 `cloud`。
`test`、`dev` 和 `docs` 用于测试、开发和文档构建，详见[贡献指南](contributing.md)。
各模块的稳定性承诺见[版本与兼容性](versioning.md)。

## 本文档的组织

[入门指南](quickstart.md)提供可运行的示例，涵盖独立应用、[Web 服务](web-service.md)和 [FastAPI 集成](fastapi.md)。
核心技术各章可以独立阅读。[API 参考](api-reference.md)列出核心包的公开接口。
有关调度算法、模块依赖和扩展的实现，请参阅[框架架构](architecture.md)。
