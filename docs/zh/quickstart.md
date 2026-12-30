# 快速开始

本指南介绍如何在 Python 应用中声明依赖、管理数据库连接以及在测试中替换配置。
示例实现一个借阅服务。服务使用 SQLite 存储借阅记录，并为成功的借阅计算到期日。

## 运行环境

示例需要 Python 3.12 或更高版本。SQLite 随 Python 标准库提供。使用以下命令安装 Canary。

```bash
python -m pip install canary-framework
```

## 定义数据访问单元 {#library}

将以下代码保存为 `library.py`。`Database` 管理 SQLite 连接，`Loans` 通过 `dep(Database)`
声明对它的依赖。两个类都继承 `Canary`。在文件所在的目录中运行 `python library.py`。

<!-- verify -->
```python title="library.py"
import asyncio
import sqlite3

from canary_framework import Canary, dep, start, stop


class Database(Canary):
    conn: sqlite3.Connection | None = None

    @start
    def open(self):
        self.conn = sqlite3.connect(":memory:", autocommit=True)
        self.conn.execute("CREATE TABLE loans (copy_id INTEGER PRIMARY KEY, reader TEXT)")
        print("opened")

    @stop
    def close(self):
        if self.conn is not None:
            self.conn.close()
            self.conn = None
            print("closed")


class Loans(Canary):
    db = dep(Database)

    def borrow(self, copy_id: int, reader: str) -> bool:
        conn = self.db.conn
        assert conn is not None
        result = conn.execute(
            "INSERT INTO loans VALUES (?, ?) ON CONFLICT(copy_id) DO NOTHING",
            (copy_id, reader),
        )
        return result.rowcount == 1


async def main():
    async with Loans() as loans:
        print("Ada", loans.borrow(7, "Ada"))
        print("Lin", loans.borrow(7, "Lin"))


if __name__ == "__main__":
    asyncio.run(main())
```

```text title="python library.py"
opened
Ada True
Lin False
closed
```

`async with` 语句以 `Loans` 实例作为根单元。进入代码块时，Canary 已经创建了 `Database` 实例，
并调用其 `@start` 方法打开连接和创建表。`borrow()` 通过 `self.db` 访问该实例。
离开代码块时，Canary 调用 `@stop` 方法关闭连接。

### 实例的共享范围 {#experiment}

两次方法调用使用同一个连接。`copy_id` 是表的主键，因此第二次插入没有修改任何记录，
`borrow()` 返回 `False`。如果分别使用两个 `async with Loans()` 代码块，每个根单元都会创建自己的连接。
由于示例使用 SQLite 内存数据库，这两个连接也各自拥有一份数据。使用持久化数据库时，
独立的连接可以访问同一组已提交的记录。

### 启动期间的异常 {#failure}

`open()` 在创建表之前就将连接保存到实例属性。这样，即使建表失败，`close()` 仍能访问并关闭连接。
如果建立连接本身失败，`conn` 保留初始值 `None`。有关部分启动时调用退出方法的条件，请参阅[启动失败与回滚](lifecycle.md#rollback)。

!!! note "SQLite 的使用范围"
    示例在事件循环线程上顺序执行短查询。需要并发处理请求的应用通常使用异步驱动和连接池，
    并为每个事务借用独立的连接。参见[请求资源的生命周期](extensions/injection.md#transactions)。

## 组合服务与配置

在同一目录中创建 `desk.py`。`Policy` 将借期的校验放在 `@init` 方法中。
`Desk` 使用 `Policy` 和 `Loans`，日期计算由普通函数完成。

<!-- uses: quickstart.md#library.py -->
<!-- verify -->
```python title="desk.py"
import asyncio
from datetime import date, timedelta

from canary_framework import Canary, dep, init
from library import Loans


def due_on(borrowed: date, days: int) -> date:
    return borrowed + timedelta(days=days)


class Policy(Canary):
    days = 14

    @init
    def validate(self):
        if self.days < 1:
            raise ValueError("loan period must be positive")


class Desk(Canary):
    policy = dep(Policy)
    loans = dep(Loans)

    def checkout(self, copy_id: int, reader: str, today: date) -> date | None:
        if self.loans.borrow(copy_id, reader):
            return due_on(today, self.policy.days)
        return None


async def main():
    async with Desk() as desk:
        today = date(2026, 1, 20)
        print("Ada", desk.checkout(7, "Ada", today))
        print("Lin", desk.checkout(7, "Lin", today))


if __name__ == "__main__":
    asyncio.run(main())
```

```text title="python desk.py"
opened
Ada 2026-02-03
Lin None
closed
```

当 `Desk` 作为根单元时，`Loans` 成为它的依赖。`Loans` 的声明无需修改。
Canary 先完成所有单元的初始化，再开始获取资源。如果 `Policy.validate()` 拒绝了借期设置，
`Database.open()` 就不会执行。

## 测试应用

以下测试为 `Desk` 提供一个借期为七天的 `Policy` 实例，沿用实际的数据访问代码。
将测试保存到同一目录，安装测试依赖并执行 pytest。

```bash
python -m pip install "canary-framework[test]"
python -m pytest -q test_library.py
```

```python title="test_library.py"
from datetime import date

import pytest
import pytest_asyncio

from canary_framework.test import running
from desk import Desk, Policy


@pytest_asyncio.fixture
async def desk():
    policy = Policy()
    policy.days = 7
    async with running(Desk, {Policy: policy}) as service:
        yield service


@pytest.mark.asyncio
async def test_loan_period(desk):
    today = date(2026, 1, 20)
    assert desk.checkout(7, "Ada", today) == date(2026, 1, 27)
    assert desk.checkout(7, "Lin", today) is None
```

`running()` 为每个测试创建一个根单元，并在初始化前登记替换实例。夹具退出时数据库连接随之关闭。
有关替换实例的类型要求和作用域，请参阅[测试](extensions/test.md)。

## 应用的包结构 {#layout}

Canary 通过类上的依赖声明解析单元。应用可以自行组织模块，无需配置包扫描。
下列目录结构将数据访问、业务服务和 Web 接口分别放在独立的模块中。

```text
library/
├── __init__.py
├── __main__.py
├── app.py
├── database.py
├── api/
│   ├── __init__.py
│   └── loans.py
└── services/
    ├── __init__.py
    └── loans.py
tests/
├── test_loans.py
└── test_api.py
```

使用上述结构时，需要将示例中的类移至相应模块并调整导入路径。
`app.py` 负责组合路由，`__main__.py` 用于配置日志和启动服务器。外部 ASGI 服务器也可以直接加载应用对象。

后续指南[开发 Web 服务](web-service.md)和[集成 FastAPI](fastapi.md)均使用本页原始的 `library.py`。
更多安装选项见[模块与安装](overview.md#modules)。从 1.x 升级请参阅[迁移指南](whats-new.md)。
