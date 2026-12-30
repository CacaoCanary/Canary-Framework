# 集成 FastAPI

FastAPI 应用可以通过 `Depends` 将 Canary 单元提供给路径操作函数。应用应根据部署方式确定
由哪个组件管理根单元的生命周期。本指南使用[快速开始](quickstart.md#library)的 `library.py`。

## 由应用管理根单元 {#lifespan}

已有的 FastAPI 应用通常使用 `lifespan` 管理随应用启停的资源。
以下示例在每次进入 `lifespan` 时构造一个 `Loans` 实例，并将它保存在应用状态中。
运行示例需要 `python -m pip install fastapi httpx`。

<!-- uses: quickstart.md#library.py -->
<!-- verify -->
```python title="existing_app.py"
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from library import Loans


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with Loans() as loans:
        app.state.loans = loans
        yield


app = FastAPI(lifespan=lifespan)


async def current_loans(request: Request) -> Loans:
    return request.app.state.loans


@app.post("/loans/{copy_id}", status_code=201)
async def borrow(copy_id: int, reader: str, loans: Annotated[Loans, Depends(current_loans)]):
    if not loans.borrow(copy_id, reader):
        raise HTTPException(409, "already on loan")
    return {"reader": reader}


if __name__ == "__main__":
    for _ in range(2):
        with TestClient(app) as client:
            for name in ("Ada", "Lin"):
                response = client.post("/loans/7", params={"reader": name})
                print(name, response.status_code)
```

```text title="python existing_app.py"
opened
Ada 201
Lin 409
closed
opened
Ada 201
Lin 409
closed
```

每次进入 `TestClient` 的上下文都会启动一次应用。在同一次运行中，`current_loans` 为所有请求返回同一实例。
第二次运行使用新实例。将根单元的构造移到 `lifespan` 外部会导致后续运行尝试启动已经关闭的根。

## 由服务器管理根单元 {#server}

当 FastAPI 需要和服务器的其他依赖共享单元时，可以将该单元声明为 `Server` 的依赖。
以下示例通过本机端口访问应用。运行前安装 `python -m pip install "canary-framework[server]" fastapi httpx`。

<!-- uses: quickstart.md#library.py -->
<!-- verify -->
```python title="gateway_loans.py"
import asyncio
from typing import Annotated

import httpx
from fastapi import Depends, FastAPI, Request

from canary_framework import dep, init
from canary_framework.test import unit
from canary_framework.web.asgi.server import Server
from library import Loans


async def current_loans(request: Request) -> Loans:
    return unit(request.app.state.root, Loans)


class Gateway(Server):
    loans = dep(Loans)
    port = 0

    @init
    def build(self):
        api = FastAPI()
        api.state.root = self

        @api.post("/loans/{copy_id}")
        async def borrow(
            copy_id: int, reader: str, loans: Annotated[Loans, Depends(current_loans)]
        ) -> bool:
            return loans.borrow(copy_id, reader)

        self.app = api


async def main():
    async with Gateway() as server:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{server.port}", trust_env=False
        ) as client:
            for reader in ("Ada", "Lin"):
                response = await client.post("/loans/7", params={"reader": reader})
                response.raise_for_status()
                print(reader, response.json())


if __name__ == "__main__":
    asyncio.run(main())
```

```text title="python gateway_loans.py"
opened
Ada True
Lin False
closed
```

服务器在初始化时将根实例保存到应用状态。实际的数据库连接在启动阶段建立。
`unit(request.app.state.root, Loans)` 根据声明类型取得已经启动的实例。这里使用的
[`unit()`](extensions/test.md#lookup) 随核心一起提供，可以独立于测试框架使用。

如果已有应用还需要执行自己的启动和关闭回调，请参阅 [ASGI lifespan 支持](extensions/server.md#lifespan)。
