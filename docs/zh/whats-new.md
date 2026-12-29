# 1.4 新特性

在 1.4 中，可以用 `dep()` 共享应用的连接池，用 [`Inject`](extensions/injection.md)
在每次请求中获取事务或游标。事务可以在响应发送前提交，流式响应需要的游标则可以保留到最后一块数据发完。

## 从 1.3 升级

- `pip install -U canary-framework` 与安装 `canary-framework[core]` 等价，核心仍只依赖标准库。
- 使用应用单元时，运行 `pip install -U "canary-framework[app]"`。它会一并安装 multipart 解析器。
  同时需要服务器时用 `[web]`，还要配置管理时用 `[all]`。更多组合见[安装](quickstart.md)。
- 客户端中途断开时，读取请求体会抛出 `ClientDisconnect`，应用回收资源并结束调用。
  当 GET 代为应答 HEAD 时，405 响应的 `Allow` 头也会列出 HEAD。

## 让请求参数和文档共用一份声明

```python
from typing import Annotated

from canary_framework.web.asgi.app import Header, Inject, OpenAPI, get


def language(x_language: Annotated[str, Header()] = "en") -> str:
    return x_language


class Greeting(OpenAPI):
    title = "Greeting API"

    @get("/hello/{name}")
    async def hello(self, name: str, lang: Annotated[str, Inject(language)]) -> str:
        return f"你好，{name}" if lang == "zh" else f"Hello, {name}"


app = Greeting()
```

将代码保存为 `main.py`，安装 `[web]` 后运行 `uvicorn main:app`。打开 `/docs`，
可以看到 `language` 读取的 `x-language` 请求头。发送 `GET /hello/Canary` 并将该头设为 `zh`，
接口返回 `"你好，Canary"`。只有继承 [`OpenAPI`](extensions/openapi.md) 的应用会自动提供
`/openapi.json`、`/docs` 和 `/redoc`。

## 请求从进入到结束

- [中间件与拦截器](extensions/middleware.md)可在应用、路由和接口上声明。拦截器能在解析依赖前拒绝请求。
- 同一提供者在一次请求或一条 WebSocket 连接内只执行一次。`scope="call"` 在发送前回收资源，
  默认的 `scope="request"` 在发送完毕或断开时回收资源。
- [HTTP](extensions/http.md) 支持显式参数来源、表单上传、请求体限额、文件下载和 SSE。
- [`Monitor`](extensions/observability.md) 提供请求标识和指标。健康检查与依赖图使用独立的管理应用，
  需要显式挂载并限制访问。

上一版见 [1.3 新特性](whats-new-1.3.md)。
