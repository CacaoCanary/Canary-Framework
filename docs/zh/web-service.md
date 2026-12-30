# 开发 Web 服务

本指南以[快速开始](quickstart.md#library)中的 `Loans` 为例，介绍如何将单元作为 ASGI 应用的一部分使用。
第一个示例将方法的返回值映射为 HTTP 响应。第二个示例使用请求依赖提供者为多个数据库操作划定事务范围。

将本页中的文件与 `library.py` 放在同一目录。两个示例均使用 HTTPX 在进程内调用应用。

```bash
python -m pip install "canary-framework[app]" httpx
```

## 定义路由 {#endpoint}

以下应用处理 `POST /api/loans/{copy_id}`。`copy_id` 来自路径，`reader` 来自 JSON 请求体。

<!-- uses: quickstart.md#library.py -->
<!-- verify -->
```python title="loan_api.py"
import asyncio

import httpx
from pydantic import BaseModel, Field

from canary_framework import dep
from canary_framework.web.asgi.app import App, HTTPError, Router, post
from library import Loans


class Borrower(BaseModel):
    reader: str = Field(min_length=1)


class LoanApi(Router, prefix="/loans"):
    loans = dep(Loans)

    @post("/{copy_id}", status=201)
    async def borrow(self, copy_id: int, body: Borrower) -> dict[str, str]:
        if not self.loans.borrow(copy_id, body.reader):
            raise HTTPError(409, "already on loan")
        return {"reader": body.reader}


class Api(Router, prefix="/api"):
    loans = dep(LoanApi)


class LibraryApi(App):
    api = dep(Api)


app = LibraryApi()


async def main():
    async with app, httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for reader in ("", "Ada", "Lin"):
            response = await client.post("/api/loans/7", json={"reader": reader})
            data = response.json()
            if response.status_code == 422:
                data = data["detail"][0]["loc"]
            print(response.status_code, data)


if __name__ == "__main__":
    asyncio.run(main())
```

```text title="python loan_api.py"
opened
422 ['body', 'reader']
201 {'reader': 'Ada'}
409 {'detail': 'already on loan'}
closed
```

`Api` 和 `LoanApi` 分别声明路由前缀 `/api` 和 `/loans`。Canary 将这两个前缀与方法声明的路径组合，
并在调用方法之前校验输入。因此，第一个请求返回 422，`loc` 指向请求体的 `reader` 字段。
其余两个请求使用同一个 `Loans` 实例。首次插入成功时返回 201，再次申请同一编号时返回 409。

!!! note "线程与连接"
    SQLite 默认要求连接在创建它的线程中使用。示例中的 `async def` 方法在打开连接的事件循环线程中执行。
    普通 `def` 处理方法在线程池中执行。生产应用应根据数据库驱动的并发模型选择连接池和调用方式。

## 运行 ASGI 应用 {#serve}

直接运行脚本时，`async with app` 负责应用的启动和关闭。也可以在示例目录中执行以下命令，由 Uvicorn 发送 ASGI lifespan 消息。

```bash
python -m pip install uvicorn
python -m uvicorn loan_api:app
```

在另一个终端执行两次以下请求。对于同一个应用进程，首次请求返回 201，第二次返回 409。

```bash
curl -i -X POST http://127.0.0.1:8000/api/loans/7 -H 'Content-Type: application/json' -d '{"reader":"Ada"}'
```

示例中的内存数据库只在当前连接存续期间保存数据。使用多个工作进程时，每个进程均有独立的数据库。
有关应用的其他部署方式，请参阅 [Web 服务器](extensions/server.md)。

## 声明事务范围 {#transactions}

批量借阅要求一组写入同时提交或回滚。下面的 `Transaction` 单元是一个[可调用的依赖提供者](extensions/injection.md#providers)。
每次请求进入提供者时开始一个事务。`scope="call"` 指定在发送响应之前退出提供者。

<!-- uses: quickstart.md#library.py -->
<!-- verify -->
```python title="batch.py"
import asyncio
from collections.abc import AsyncIterator
from typing import Annotated

import httpx

from canary_framework import Canary, dep, init
from canary_framework.web.asgi.app import App, HTTPError, Inject, Response, post
from library import Loans


class Transaction(Canary):
    loans = dep(Loans)

    @init
    def prepare(self):
        self.lock = asyncio.Lock()

    async def __call__(self) -> AsyncIterator[Loans]:
        async with self.lock:
            conn = self.loans.db.conn
            assert conn is not None
            conn.execute("BEGIN")
            try:
                yield self.loans
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise


class LibraryApi(App):
    transaction = dep(Transaction)

    @post("/loans")
    async def borrow(
        self,
        body: list[int],
        reader: str,
        loans: Annotated[Loans, Inject(Transaction, scope="call")],
    ) -> Response:
        for copy_id in body:
            if not loans.borrow(copy_id, reader):
                raise HTTPError(409, "already on loan")
        return Response(status=201)


async def main():
    async with LibraryApi() as app, httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for copies in ([7], [8, 7], [8]):
            response = await client.post("/loans?reader=Ada", json=copies)
            print(copies, response.status_code)


asyncio.run(main())
```

```text title="python batch.py"
opened
[7] 201
[8, 7] 409
[8] 201
closed
```

第二个请求先插入编号 8，再遇到编号 7 的冲突。`HTTPError` 传播至 `yield`，
提供者回滚并重新抛出异常。第三个请求可以插入编号 8，验证了前一个事务已经回滚。

若将异常改为 `return Response(status=409)`，提供者会从 `yield` 正常恢复并提交第一笔写入。
在这种情况下，第三个请求也返回 409。**事务管理器依据退出时的异常决定提交或回滚。HTTP 状态码只决定响应的含义。**

示例中的锁将同一连接上的事务串行化。使用异步连接池时，通常在提供者中为每次调用借用一个连接，
再由驱动的事务上下文管理器包围 `yield`。参见[请求资源的生命周期](extensions/injection.md#transactions)。
