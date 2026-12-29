# 快速开始

这一页会打开一个内存数据库，算出 `6 × 7`，然后关闭连接。只需 Python 3.12 或更高版本，
无需安装数据库服务。运行时留意一件事，程序只创建了 `UserService`，谁创建并关闭了数据库？

## 安装

```bash
pip install canary-framework
```

默认安装等同于 `[core]`，只用标准库。`running()` 和 `unit()` 等[测试辅助](extensions/test.md)也随核心提供。

??? info "怎么选其他安装项？"
    | 安装项 | 适合的任务 |
    | --- | --- |
    | `[config]` | 从环境变量和配置文件读取[设置](extensions/config.md)。 |
    | `[app]` | 编写 [ASGI 应用](extensions/app.md)，包含表单上传和 OpenAPI。 |
    | `[server]` | 用 [Server](extensions/server.md) 运行已有 ASGI 应用。 |
    | `[web]` | 同时使用 `app` 和 `server`。 |
    | `[all]` | 安装全部运行时功能，即 `web` 加 `config`。 |
    | `[docs]` | 在本地构建文档。 |
    | `[test]` | 运行核心测试。 |
    | `[dev]` | 使用 `all`、`test` 与开发工具。文档工具单独选择。 |

    ```bash
    pip install "canary-framework[web]"
    pip install "canary-framework[dev,docs]"
    ```

## 第一个单元

把整段保存为 `main.py`，然后运行 `python main.py`。先从最后的 `async with` 看起。
`UserService` 的 `database = dep(Database)` 引出一条依赖，`Database` 又需要 `Config`。

<!-- verify -->
```python title="main.py"
import asyncio
import sqlite3

from canary_framework import Canary, dep, init, start, stop


class Config(Canary):
    @init
    def load(self):
        self.path = ":memory:"
        print("1  config loaded")


class Database(Canary):
    config = dep(Config)
    conn = None

    @start
    def connect(self):
        self.conn = sqlite3.connect(self.config.path)
        print("2  database opened")

    @stop
    def close(self):
        if self.conn is not None:
            self.conn.close()
            self.conn = None
            print("4  database closed")


class UserService(Canary):
    database = dep(Database)

    def answer(self):
        row = self.database.conn.execute("SELECT 6 * 7").fetchone()
        return row[0]


async def main():
    async with UserService() as service:
        print("3  answer =", service.answer())


asyncio.run(main())
```

```text title="python main.py"
1  config loaded
2  database opened
3  answer = 42
4  database closed
```

## 声明依赖

`dep(Config)` 让 Canary 在当前作用域里寻找 `Config`。属性名 `config` 是你取的。
同一张图的另一个单元也可以把它叫作 `settings`，两处拿到的仍是[同一个对象](dependency-injection.md#sharing)。

## 运行

按输出的编号读一次执行过程。

1. `@init` 设置路径。图中所有单元都初始化成功，Canary 才允许打开连接。
2. `@start` 打开数据库。`self.config.path` 正是第一步写入的值。
3. `async with` 的主体开始执行，此时连接已经可用。
4. 主体结束时，`UserService` 先退出，随后 `Database` 关闭连接。内存库也随之消失。

??? question "删掉 SELECT 里的 7，会漏关连接吗？"
    把 SQL 改成 `"SELECT 6 *"`。第 3 行输出会消失，SQLite 抛出 `OperationalError`，
    第 4 行仍会打印。再试着让 `sqlite3.connect` 抛错。这次 `close` 仍会执行，
    但 `conn` 是 `None`，所以没有连接需要关闭。这就是保留条件判断的原因。

!!! note "为什么用同步的 SQLite？"
    这里用内存查询让示例只依赖标准库。同步钩子会占用事件循环线程。
    有较长 I/O 的服务应使用异步驱动，在 `async def` 钩子里等待连接和关闭。

## 四个动作

宿主需要控制时机时，可以把构造、初始化、启动和停止分开。在上面的程序中用以下内容替换 `main`。

```python
async def main():
    service = UserService()
    await service.init()
    await service.start()
    try:
        print("3  answer =", service.answer())
    finally:
        await service.stop()
```

`start()` 失败时已经完成回滚。启动成功后，`finally` 负责业务代码抛错时的回收。
跳过 `init()` 会得到 `LifecycleError`。[逐步观察回滚](lifecycle.md#rollback)。

## 在哪个阶段做什么

| 问自己 | 放在哪里 | 为什么 |
| --- | --- | --- |
| 只需要默认值吗？ | 无参构造 | 此时还不能读取依赖。 |
| 结果在重启后还能用吗？ | `@init` | 同一张图重启时保留初始化结果。 |
| 每次运行都要重新拿到资源吗？ | `@start` | 连接随停机关闭，下次需要重建。 |
| 启动只完成了一半怎么办？ | `@stop` | 只释放真正拿到的资源，清空句柄。 |

## 完整示例

[Canary-Framework-Example](https://github.com/CacaoCanary/Canary-Framework-Example) 收录了五个
形态刻意不同的项目，并以子模块的形式挂在本仓库的 `examples/`。

- **library**：智能图书馆管理系统 + RAG，请求驱动的 HTTP API。
- **telemetry**：设备遥测采集与告警，只用核心的常驻守护进程。
- **relay**：门店边缘中继，一个进程两个端口、多个应用。
- **pipeline**：对账单导入流水线，HTTP 与队列消费者同进程，两步停机。
- **shop**：把一个已有的 FastAPI 应用分两步迁到 Canary 上。

有 Web 服务的项目把 HTTP 层写了两版——[应用单元](extensions/app.md)一版、原生 FastAPI 一版——
业务代码只有一份。

```bash
git clone https://github.com/CacaoCanary/Canary-Framework-Example.git
cd Canary-Framework-Example/library
uv sync && uv run pytest && uv run python main.py
```

## 接入宿主

框架不认识任何外壳。接进 ASGI、CLI 或消息消费者都是同一种写法：

```python
from contextlib import asynccontextmanager

from fastapi import FastAPI

service = UserService()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    async with service:
        yield


app = FastAPI(lifespan=lifespan)
```

更多宿主、测试替身与重试的写法见[常见用法](patterns.md)。
