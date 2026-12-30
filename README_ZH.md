<h1 align="center">Canary Framework</h1>

<p align="center">
  面向普通 Python 类的<strong>依赖注入</strong>与<strong>生命周期</strong>框架
  —— 纯标准库，零依赖。
</p>

<p align="center">
  <a href="https://github.com/CacaoCanary/Canary-Framework/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/CacaoCanary/Canary-Framework/actions/workflows/ci.yml/badge.svg"></a>
  <a href="https://pypi.org/project/canary-framework/"><img alt="PyPI" src="https://img.shields.io/pypi/v/canary-framework.svg"></a>
  <a href="https://pypi.org/project/canary-framework/"><img alt="Python" src="https://img.shields.io/pypi/pyversions/canary-framework.svg"></a>
  <a href="https://github.com/CacaoCanary/Canary-Framework/blob/main/LICENSE"><img alt="License" src="https://img.shields.io/pypi/l/canary-framework.svg"></a>
</p>

<p align="center">
  <a href="README.md">English</a> ·
  <a href="https://cacaocanary.github.io/Canary-Framework/">文档</a> ·
  <a href="CHANGELOG.md">变更日志</a>
</p>

## 安装

```bash
pip install canary-framework
```

需要 Python 3.12 或更高版本。默认安装等同于 `canary-framework[core]`，不引入任何第三方依赖。

## 模型

继承 `Canary` 即为一个**单元**：用 `dep()` 声明它依赖谁，用 `@init` / `@start` / `@stop`
声明它在各阶段做什么。启动一个单元，它的依赖按依赖顺序就位；退出时逆序回收。

```python
import asyncio

from canary_framework import Canary, dep, init, start, stop


class Config(Canary):
    @init
    def load(self) -> None:
        self.dsn = "postgresql://localhost/dev"


class Database(Canary):
    config = dep(Config)

    @start
    async def connect(self) -> None:
        print(f"连接 {self.config.dsn}")

    @stop
    async def close(self) -> None:
        print("断开连接")


class UserService(Canary):
    database = dep(Database)


async def main() -> None:
    async with UserService() as service:
        print(service.database.config.dsn)


asyncio.run(main())
```

```
连接 postgresql://localhost/dev
postgresql://localhost/dev
断开连接
```

## 两条规则

**进入**依赖在前：一个单元进入某个阶段之前，它的依赖已经完成该阶段。同一个单元的同一个
阶段只运行一次，无论有多少单元依赖它；互不依赖的单元同时进入。

**释放**时使用者先于依赖退出。一个根统一驱动整张图一次，启动失败会在抛错前释放已经获取的资源。
要再次运行，创建新的根实例。

根在钩子执行前检查完整计划。声明 `class Service(Canary, target=serving)` 即可选择额外的
[就绪阶段](docs/zh/lifecycle.md#custom-phases)，嵌入其他宿主时依然生效。

## 亮点

- **类型完整。** `self.config` 就是 `Config`，`async with service` 交出你自己的类型，
  `dep(不是单元的类)` 是一个类型错误。不需要任何插件。
- **普通类。** 装饰器只在方法上打标记；单元可继承、可混入、可嵌套，生命周期方法也可以
  覆盖并用 `super()` 组合。
- **失败路径是设计的一部分。** `start()` 失败会先释放它启动的单元再抛出；`stop()` 是唯一的回收
  路径，正常结束与失败结束共用，重复调用幂等。重试使用新实例。
- **不靠 mock 的测试替身。** `scope_of(service).provide(Database, FakeDatabase())` 在整张图上
  替换一个依赖，替身走自己的生命周期。
- **[就绪和结束](docs/zh/lifecycle.md#entry)。** `@start` 返回 `Running(work)` 后，依赖者可以启动。
  用 `await entry_of(unit).wait()` 观察这轮工作的结束。
- **默认并发。** 互不依赖的单元同时启动、同时停止，由依赖图调度。
- **零依赖。** 有一条测试断言：`import canary_framework` 不会带入任何第三方包，也不会带入扩展包。

## 接入宿主

核心不认识任何外壳 —— HTTP、CLI、定时任务、消息消费者都由你决定：

```python
from contextlib import asynccontextmanager

from fastapi import FastAPI


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with UserService() as service:
        app.state.service = service
        yield


app = FastAPI(lifespan=lifespan)
```

## 扩展包

根据用途选择安装项，例如 `pip install "canary-framework[web]"`。也可以组合安装，如 `canary-framework[web,cloud]`。

| 安装项 | 包含的能力 |
|---|---|
| `core`（默认） | 依赖注入、生命周期、[执行上下文](docs/zh/context.md)和[测试辅助](https://cacaocanary.github.io/Canary-Framework/zh/extensions/test/) |
| `config` | [配置管理](https://cacaocanary.github.io/Canary-Framework/zh/extensions/config/) |
| `app` | [ASGI 应用](https://cacaocanary.github.io/Canary-Framework/zh/extensions/app/)，含表单、文件上传和 OpenAPI |
| `server` | [ASGI 服务器](https://cacaocanary.github.io/Canary-Framework/zh/extensions/server/)，含 WebSocket 支持 |
| `web` | `app` + `server` |
| `cloud` | 基于 HTTPX 的出站 [Client](docs/zh/extensions/client.md)，可独立于 Web 使用 |
| `all` | 全部运行时功能，即 `config` + `web` + `cloud` |
| `docs` | MkDocs 文档构建工具 |
| `test` | pytest、异步测试、覆盖率和 Hypothesis |
| `dev` | `all` + `test`，另含跨框架测试、代码检查和提交钩子工具 |

用 `dep()` 共享连接池，用 [`Inject`](docs/zh/extensions/injection.md) 在每次请求时获取事务，
在发送响应前提交或回滚。同一组接口还支持 [HTTP 流与文件](docs/zh/extensions/http.md)、
[中间件与拦截器](docs/zh/extensions/middleware.md)、[OpenAPI](docs/zh/extensions/openapi.md)
和[请求指标](docs/zh/extensions/observability.md)。

```python
from canary_framework import dep
from canary_framework.web.asgi.app import App, Router, get
from canary_framework.web.asgi.server import Server


class ReaderApi(Router, prefix="/readers"):
    readers = dep(ReaderService)

    @get("/{reader_id}")
    async def show(self, reader_id: int) -> Reader:
        return await self.readers.get(reader_id)


class LibraryApi(App):
    readers = dep(ReaderApi)


class Gateway(Server):
    api = dep(LibraryApi)  # 再依赖一个应用单元，它就共用这个端口
    port = 8010


async with Gateway():  # 依赖先启动，然后开始监听
    ...
```

应用与服务器只认 ASGI 协议，所以也可以拆开用：`app = LibraryApi()` 之后 `uvicorn main:app`，
或者让 `Server` 服务一个 FastAPI 应用。

## 稳定性

根据[兼容性约定](https://cacaocanary.github.io/Canary-Framework/zh/versioning/)，
核心的稳定公开 API 在次版本中保持兼容。Canary 只在主版本升级时移除这些 API，
并至少提前一个次版本发出弃用警告。扩展包的 API 目前是暂行的，可能在次版本中调整。

**2.0 兼容性例外。** 本次升级不经过提前告警版本，请先阅读 [1.x → 2.0 迁移指南](docs/zh/whats-new.md)。

## 文档

- [为什么选 Canary](https://cacaocanary.github.io/Canary-Framework/zh/why-canary/)——适合与不适合的
  场景，以及与 dishka、dependency-injector、injector、FastAPI `Depends` 的实测对比
- [文档站](https://cacaocanary.github.io/Canary-Framework/zh/)——
  [快速开始](https://cacaocanary.github.io/Canary-Framework/zh/quickstart/)、
  [2.1 新特性](https://cacaocanary.github.io/Canary-Framework/zh/whats-new-2.1/)、
  [2.0 新特性与迁移](https://cacaocanary.github.io/Canary-Framework/zh/whats-new/)、
  [常见用法](https://cacaocanary.github.io/Canary-Framework/zh/patterns/)、
  [从 0.9.x 升级](https://cacaocanary.github.io/Canary-Framework/zh/upgrading-from-0.9/)

## 社区

提问与想法请到 [Discussions](https://github.com/CacaoCanary/Canary-Framework/discussions)，
bug 请提 [Issues](https://github.com/CacaoCanary/Canary-Framework/issues)。另见
[贡献指南](CONTRIBUTING.md)、[项目治理](.github/GOVERNANCE.md) 与 [安全策略](.github/SECURITY.md)。

## 许可证

Apache-2.0，见 [LICENSE](LICENSE)。
