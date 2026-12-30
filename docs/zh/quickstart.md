# 快速开始

这一页会打开一个内存数据库，算出 `6 × 7`，然后关闭连接。只需 Python 3.12 或更高版本，
无需安装数据库服务。运行时留意一件事，程序只创建了 `UserService`，谁创建并关闭了数据库？

## 安装

```bash
pip install canary-framework
```

升级已有项目时，先看 [1.x → 2.0 迁移清单](whats-new.md)。已经停止的实例不能再次启动。

默认安装等同于 `[core]`，只用标准库。`running()` 和 `unit()` 等[测试辅助](extensions/test.md)也随核心提供。

??? info "怎么选其他安装项？"
    从 2.0 源码运行示例时，在仓库根目录执行 `pip install .`。需要扩展时保留方括号，例如 `pip install ".[web,cloud]"`。

    | 安装项 | 适合的任务 |
    | --- | --- |
    | `[config]` | 从环境变量和配置文件读取[设置](extensions/config.md)。 |
    | `[app]` | 编写 [ASGI 应用](extensions/app.md)，包含表单上传和 OpenAPI。 |
    | `[server]` | 用 [Server](extensions/server.md) 运行已有 ASGI 应用。 |
    | `[web]` | 同时安装 `app` 和 `server`，提供入站服务。 |
    | `[cloud]` | 使用[出站 HTTP 客户端](extensions/client.md)，无需 ASGI。 |
    | `[all]` | 安装全部运行时功能，包括 `web`、`cloud` 和 `config`。 |
    | `[docs]` | 在本地构建文档。 |
    | `[test]` | 运行核心测试。 |
    | `[dev]` | 使用 `all`、`test` 与开发工具。文档工具单独选择。 |

    这些安装项可以组合。用 Canary 启动服务器并调用下游时选择 `[web,cloud]`。
    只需 ASGI 应用和客户端时，选择 `[app,cloud]` 即可。参见[网关示例](extensions/client.md#gateway)。

    ```bash
    pip install "canary-framework[web,cloud]"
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
| 配置该何时读取？ | `@init` | 每个新根会重新初始化其依赖。 |
| 每次运行都要重新拿到资源吗？ | `@start` | 连接随停机关闭，下次需要重建。 |
| 启动只完成了一半怎么办？ | `@stop` | 只释放真正拿到的资源，清空句柄。 |

## 项目长大后，文件放在哪里？ {#layout}

上面的三个单元放在一个 `main.py` 就够了。等到 Web 接口、业务逻辑和下游调用需要分开测试时，
再按变更原因拆开。以一个向支付服务发起请求的订单应用为例，安装 `canary-framework[web,cloud]`。

```text
pyproject.toml
orders/
├── __init__.py
├── __main__.py
├── app.py
├── config.py
├── api/
│   ├── __init__.py
│   └── orders.py
├── services/
│   ├── __init__.py
│   └── checkout.py
└── client/
    ├── __init__.py
    └── billing.py
tests/
├── test_checkout.py
└── test_orders.py
```

沿着一笔订单读这些文件。

1. `app.py` 组合 `Gateway(Server) → OrdersApp(App) → OrdersApi(Router)`，用 `dep()` 逐层声明。
   `config.py` 放配置单元，需要它的组件直接依赖它。
2. `api/orders.py` 里的 `OrdersApi` 校验输入，用 `checkout = dep(Checkout)` 取得业务单元。
   路径、请求头、HTTP 错误留在这里。
3. `services/checkout.py` 决定何时扣款，声明 `billing = dep(Billing)`。把 `Billing(Client)`
   和支付服务的 URL、认证放在 `client/billing.py`。测试扣款规则时可以[替换它](patterns.md#test-doubles)，无需监听端口。

入口负责配置[日志](logging.md)、启动根并等待服务器结束。下面是 `Gateway` 已经组装好时的入口，
在包含 `pyproject.toml` 的目录运行 `python -m orders`。

```python title="orders/__main__.py"
import asyncio
import logging

from canary_framework import entry_of
from orders.app import Gateway


async def main():
    logging.basicConfig()
    logging.getLogger("canary_framework").setLevel(logging.INFO)
    async with Gateway() as server:
        await entry_of(server).wait()


if __name__ == "__main__":
    asyncio.run(main())
```

Canary 只沿 `dep()` 解析依赖，不扫描目录。没有下游调用就省掉 `client/`。
如果由外部 ASGI 服务器驱动，在 `app.py` 暴露 `app = OrdersApp()`，由它的
[lifespan](extensions/app.md) 启停应用，省掉 `Gateway` 和上面的入口。

## 接入宿主

框架不认识任何外壳。接进 ASGI、CLI 或消息消费者都是同一种写法：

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

更多宿主、测试替身与重试的写法见[常见用法](patterns.md)。
