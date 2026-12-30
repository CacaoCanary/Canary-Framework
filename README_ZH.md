<h1 align="center">Canary Framework</h1>

<p align="center">
  为 Python 异步应用管理<strong>依赖注入</strong>和<strong>资源生命周期</strong>。核心只用标准库。
</p>

<p align="center">
  <a href="https://github.com/CacaoCanary/Canary-Framework/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/CacaoCanary/Canary-Framework/actions/workflows/ci.yml/badge.svg"></a>
  <a href="https://pypi.org/project/canary-framework/"><img alt="PyPI" src="https://img.shields.io/pypi/v/canary-framework.svg"></a>
  <a href="https://pypi.org/project/canary-framework/"><img alt="Python" src="https://img.shields.io/pypi/pyversions/canary-framework.svg"></a>
  <a href="https://github.com/CacaoCanary/Canary-Framework/blob/main/LICENSE"><img alt="License" src="https://img.shields.io/pypi/l/canary-framework.svg"></a>
</p>

<p align="center">
  <a href="README.md">English</a> ·
  <a href="https://cacaocanary.github.io/Canary-Framework/zh/overview/">文档</a> ·
  <a href="CHANGELOG.md">变更日志</a>
</p>

Canary Framework 为 Python 异步应用提供统一的依赖注入和生命周期管理机制。
应用由一组称为**单元**的对象组成。每个单元声明自己使用的其他单元，以及初始化、启动和关闭时需要执行的操作。
框架根据这些声明创建并共享实例，安排回调顺序，在启动失败时回收已经获取的资源。

核心包可独立用于命令行程序、后台服务和现有的异步应用。可选模块提供外部化配置、ASGI Web 应用、服务器和 HTTP 客户端。

[框架概述](https://cacaocanary.github.io/Canary-Framework/zh/overview/) · [入门指南](https://cacaocanary.github.io/Canary-Framework/zh/quickstart/) · [API 参考](https://cacaocanary.github.io/Canary-Framework/zh/api-reference/) · [版本与兼容性](https://cacaocanary.github.io/Canary-Framework/zh/versioning/)

## 安装

Canary 需要 Python 3.12 或更高版本。默认安装仅依赖标准库。

```bash
python -m pip install canary-framework
```

## 编程模型

以下示例定义一个数据源和一个账户存储库。数据源负责管理 SQLite 内存数据库的连接，
存储库使用该连接按编号查询账户。将示例保存为 `accounts.py` 并执行 `python accounts.py`，程序输出 `Ada`。

```python
import asyncio
import sqlite3

from canary_framework import Canary, dep, start, stop


class DataSource(Canary):
    connection: sqlite3.Connection | None = None

    @start
    def open(self) -> None:
        self.connection = sqlite3.connect(":memory:")
        self.connection.execute("CREATE TABLE accounts (id INTEGER PRIMARY KEY, name TEXT)")
        self.connection.execute("INSERT INTO accounts VALUES (1, 'Ada')")

    @stop
    def close(self) -> None:
        if self.connection is not None:
            self.connection.close()
            self.connection = None


class AccountRepository(Canary):
    source = dep(DataSource)

    def find_name(self, account_id: int) -> str | None:
        db = self.source.connection
        assert db is not None
        row = db.execute("SELECT name FROM accounts WHERE id = ?", (account_id,)).fetchone()
        return row[0] if row else None


async def main() -> None:
    async with AccountRepository() as accounts:
        print(accounts.find_name(1))


if __name__ == "__main__":
    asyncio.run(main())
```

`AccountRepository` 是本次运行的根单元。进入 `async with` 时，框架解析 `dep(DataSource)`，
创建数据源并调用 `open()`。在同一个根下，其他声明了相同依赖的单元也会得到这个数据源实例。
退出上下文时，Canary 在所有使用者停止后调用 `close()`。
如果创建表时出错，框架也会调用 `close()` 释放已经打开的连接。

## 参考文档

- [单元定义](https://cacaocanary.github.io/Canary-Framework/zh/canary/)、[依赖注入](https://cacaocanary.github.io/Canary-Framework/zh/dependency-injection/)和[生命周期](https://cacaocanary.github.io/Canary-Framework/zh/lifecycle/)介绍对象的创建、共享和回收。
- [执行上下文](https://cacaocanary.github.io/Canary-Framework/zh/context/)和[应用生命周期管理](https://cacaocanary.github.io/Canary-Framework/zh/patterns/)介绍单次执行的资源管理、宿主集成和停机处理。
- [开发 Web 服务](https://cacaocanary.github.io/Canary-Framework/zh/web-service/)和[集成 FastAPI](https://cacaocanary.github.io/Canary-Framework/zh/fastapi/)分别演示如何构建 ASGI 应用和接入已有应用。
- [框架架构](https://cacaocanary.github.io/Canary-Framework/zh/architecture/)与[框架选型与比较](https://cacaocanary.github.io/Canary-Framework/zh/why-canary/)介绍设计取舍和适用范围。

## 扩展包

根据用途选择安装项，例如 `pip install "canary-framework[web]"`。也可以组合安装，如 `canary-framework[web,cloud]`。

| 安装项 | 包含的能力 |
|---|---|
| `core`（默认） | 依赖注入、生命周期、[执行上下文](https://cacaocanary.github.io/Canary-Framework/zh/context/)和[测试辅助](https://cacaocanary.github.io/Canary-Framework/zh/extensions/test/) |
| `config` | [配置管理](https://cacaocanary.github.io/Canary-Framework/zh/extensions/config/) |
| `app` | [ASGI 应用](https://cacaocanary.github.io/Canary-Framework/zh/extensions/app/)，含表单、文件上传和 OpenAPI |
| `server` | [ASGI 服务器](https://cacaocanary.github.io/Canary-Framework/zh/extensions/server/)，含 WebSocket 支持 |
| `web` | `app` + `server` |
| `cloud` | 基于 HTTPX 的出站 [Client](https://cacaocanary.github.io/Canary-Framework/zh/extensions/client/)，可独立于 Web 使用 |
| `all` | 全部运行时功能，即 `config` + `web` + `cloud` |
| `docs` | MkDocs 文档构建工具 |
| `test` | pytest、异步测试、覆盖率和 Hypothesis |
| `dev` | `all` + `test`，另含跨框架测试、代码检查和提交钩子工具 |

## 稳定性

根据[兼容性约定](https://cacaocanary.github.io/Canary-Framework/zh/versioning/)，
核心的稳定公开 API 在次版本中保持兼容。Canary 只在主版本升级时移除这些 API，
并至少提前一个次版本发出弃用警告。扩展包的 API 目前是暂行的，可能在次版本中调整。

**2.0 兼容性例外。** 本次升级不经过提前告警版本，请先阅读 [1.x → 2.0 迁移指南](https://cacaocanary.github.io/Canary-Framework/zh/whats-new/)。

[2.1 新特性](https://cacaocanary.github.io/Canary-Framework/zh/whats-new-2.1/) · [从 0.9.x 升级](https://cacaocanary.github.io/Canary-Framework/zh/upgrading-from-0.9/)

## 社区

提问与想法请到 [Discussions](https://github.com/CacaoCanary/Canary-Framework/discussions)，
bug 请提 [Issues](https://github.com/CacaoCanary/Canary-Framework/issues)。另见
[贡献指南](CONTRIBUTING.md)、[项目治理](.github/GOVERNANCE.md) 与 [安全策略](.github/SECURITY.md)。

## 许可证

Apache-2.0，见 [LICENSE](LICENSE)。
