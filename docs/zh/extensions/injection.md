# 请求依赖注入

Web 应用中的依赖通常具有两种不同的生命周期。例如，连接池的生命周期与应用相同，而事务中的
连接只供当前请求使用。应用通过 [`dep()`](../dependency-injection.md) 引用连接池单元。
接口方法可以通过 `Annotated[T, Inject(provider)]` 声明一个参数，由提供者（provider）在处理请求时取得值。

提供者可以声明自己的输入，也可以依赖其他提供者。应用初始化时，Canary 解析提供者之间的关系，
并将所有外部输入纳入接口的[参数绑定](app.md#parameters)。每次请求通过校验后，框架才开始调用提供者。

## 提供者的调用与结果共享 {#providers}

在同一个请求中，多处引用同一个提供者时，Canary 会复用第一次调用的结果。例如，以下接口需要
返回问候语和所用的语言。接口直接依赖 `Language`，同时又通过 `greeting` 间接依赖它。
示例使用 `canary-framework[app]` 和 `httpx`。

<!-- verify -->
```python title="languages.py"
import asyncio
from typing import Annotated

import httpx

from canary_framework import Canary, dep
from canary_framework.web.asgi.app import App, Inject, Request, get


class Language(Canary):
    def __call__(self, request: Request) -> str:
        lang = request.headers.get("accept-language", "zh")
        print("resolve", lang)
        return lang


async def greeting(language: Annotated[str, Inject(Language)]) -> str:
    return "你好" if language.startswith("zh") else "Hello"


class Site(App):
    language = dep(Language)

    @get("/welcome/{name}")
    async def welcome(
        self,
        name: str,
        text: Annotated[str, Inject(greeting)],
        language: Annotated[str, Inject(Language)],
    ) -> dict[str, str]:
        return {"message": f"{text}, {name}", "language": language}


async def main():
    async with Site() as app:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            for lang in ("zh", "en"):
                headers = {"accept-language": lang}
                response = await client.get("/welcome/Ada", headers=headers)
                print(response.json()["message"])


if __name__ == "__main__":
    asyncio.run(main())
```

```text title="python languages.py"
resolve zh
你好, Ada
resolve en
Hello, Ada
```

`Language` 由应用管理，`Language.__call__` 在一次请求中只调用一次。接口和
`greeting` 用到同一个结果。可调用的单元类型需要在接口所属的 `Router` 或 `App` 上
直接声明 `dep(Language)`。启动前通过 `provide` 注册的替身同样生效。提供者也可以是
普通函数、异步函数或可调用对象。不要在共享实例的属性里保存请求数据。

路径参数可以仅由提供者接收。提供者应保证返回值符合声明的类型。接口表中的注入参数标为 `source="inject"`，
`param.inputs` 给出这个提供者的形参。

循环依赖、重复标记、给注入形参指定默认值、同一提供者声明两个作用域，都会触发
`DeclarationError`。单元和提供者应放在模块级，方便 Python 解析延迟求值的注解。

## 请求资源的生命周期 {#transactions}

生成器提供者的 `yield` 将资源的获取和释放分开。选择作用域时，需要确定最后一次使用资源发生在
接口方法返回之前，还是响应正文发送期间。[事务示例](../web-service.md#transactions)展示了提交时机及其对异常处理的影响。

WebSocket 以整条连接为单位，同一批提供者结果可以在多条消息之间共享。

接口或提供者可以直接声明 `ctx: Context`，从 `canary_framework` 导入。这个形参不会出现在
OpenAPI 中。接口拿到 `call`，提供者拿到它声明的作用域，默认是 `request`。
`Context.current()` 始终指向当前最内层，因此提供者要把资源留到发送结束时，使用传入的
`ctx.enter()` 或 `request.enter()`。两者都由[执行上下文](../context.md)回收。

普通 `return` 只传值。返回共享的客户端或池时，即使它有 `__aenter__`，请求也不会进入或关闭它。
需要随请求归还的资源，可以用一次 `yield` 提供，或在异步提供者中显式登记。

```python
from canary_framework import Context


async def connection(ctx: Context):
    return await ctx.enter(pool.borrow())
```

即使管理器返回自身，也只进入、退出各一次。每个作用域内后获取的资源先回收。
提供者本身使用 `yield` 时，直接写生成器函数，去掉 `@contextmanager` 或 `@asynccontextmanager`。

| 声明 | 何时退出 | 适合的资源 |
|---|---|---|
| `Inject(factory, scope="call")` | HTTP 响应开始发送之前，或 WebSocket 接口返回时 | 需要在成功应答前完成提交的事务 |
| `Inject(factory)` 或 `scope="request"` | 整个 HTTP 响应发送完毕，或 WebSocket 连接处理结束时 | 为流式响应提供数据的游标、订阅 |

`call` 提供者可以依赖 `request` 提供者。反过来会让被借用的资源过早释放，应用会在
初始化时拒绝这种声明。

```python
from collections.abc import AsyncIterator

from canary_framework.web.asgi.app import Response


async def rows() -> AsyncIterator[AsyncIterator[str]]:
    async with database.stream_rows() as cursor:
        yield cursor


class Export(App):
    @get("/export")
    async def export(self, stream: Annotated[AsyncIterator[str], Inject(rows)]) -> Response:
        return Response(stream, media_type="text/csv")
```

这里的 `database.stream_rows()` 由业务提供，它返回一个异步上下文管理器。流式响应会在
接口方法返回后继续读取游标。也可以在异步接口里按需要显式取得资源。

```python
cursor = await request.enter(database.stream_rows())
transaction = await request.enter(database.begin(), scope="call")
```

`socket.enter(...)` 用法相同。显式调用 `enter` 每次都取得一个资源，声明式注入按提供者
身份缓存。同一资源按需要选择一种方式。

## 失败和取消

接口或提供者抛出异常时，回收逻辑先收到原异常，再由 `@error` 生成响应。事务提交失败
也可以这样处理。客户端断开时，资源会收到 `ClientDisconnect`，应用完成清理后结束请求。
开始发送后发生的其他错误在清理后继续抛出。清理失败会将原因附在原异常的 note 中。
直接返回一条带失败状态码的响应仍属于正常返回。
需要回滚事务时请抛出异常。

普通同步函数在线程池中运行。任务被取消时，框架等同步调用返回后再回收它借用的资源，
因此阻塞操作需要设置适当的超时。生成器的进入和退出、同步上下文管理器的进入和退出
都发生在请求任务中，阻塞的 I/O 请改用异步上下文管理器。
