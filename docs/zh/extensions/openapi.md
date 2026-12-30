# OpenAPI 3.1

`OpenAPI` 是 `App` 的子类。它根据应用初始化时构建的[接口表](app.md#endpoints)生成 OpenAPI 3.1 文档。
路径、参数和返回类型来自接口声明，操作说明和额外的响应可以通过 `@operation` 补充。
应用继承 `OpenAPI` 后会增加以下 GET 路由。这些路由与业务接口共用应用的中间件和访问控制。

| 路径 | 用途 |
| --- | --- |
| `/openapi.json` | OpenAPI 3.1 契约，可用于生成客户端 |
| `/docs` | Swagger UI |
| `/redoc` | ReDoc |

设置 `App.path = "/billing"` 后，三条内置路由分别位于 `/billing/openapi.json`、`/billing/docs`
和 `/billing/redoc`。`Server` 仍按前缀分发原始路径，业务路由继续声明完整路径，例如 `@get("/billing/orders")`。
反向代理的 `root_path` 语义保持原样。

## 生成接口文档

应用完成初始化后即可通过 `build_document()` 取得文档。以下示例使用 `canary-framework[app]`，无需启动服务器。它从文档中读取 `POST /readers` 的操作标识和响应状态码。

<!-- verify -->
```python title="main.py"
import asyncio

from pydantic import BaseModel

from canary_framework import dep
from canary_framework.web.asgi.app import OpenAPI, Router, operation, post


class Reader(BaseModel):
    name: str


class Readers(Router, prefix="/readers"):
    @post(status=201)
    @operation(tags=["读者"], operation_id="createReader", responses={409: "读者已存在"})
    async def create(self, body: Reader) -> Reader:
        """登记读者。"""
        return body


class Library(OpenAPI):
    title = "图书馆"
    version = "1.0.0"
    description = "借阅与读者管理"
    readers = dep(Readers)


app = Library()


async def main():
    await app.init()
    schema = app.build_document()
    create = schema["paths"]["/readers"]["post"]
    print(schema["openapi"], create["operationId"])
    print(*sorted(create["responses"]))


if __name__ == "__main__":
    asyncio.run(main())
```

```text title="python main.py"
3.1.0 createReader
201 409 415 422
```

`201` 来自 `@post`。JSON 媒体类型不兼容时返回 `415`，内容校验失败时返回 `422`。`409` 是作者用 `@operation` 声明的可能结果。
删掉这个声明再运行，输出里就只剩下 `201 415 422`。要在重名时真正返回 `409`，还得自己编写检查逻辑。
`build_document()` 在这里显式重新生成一份便于检查的字典，线上请求会读取初始化时缓存的版本。

将以上内容保存为 `main.py`，在已安装 uvicorn 的环境里运行 `uvicorn main:app`。也可以让 [Server](server.md) 依赖 `Library`。应用在 `@init` 组装接口表后生成并缓存文档。若业务接口占用了以上某条路由，初始化时会报告冲突。

## 文档与实际报文

- 接口方法文档字符串的首行是摘要，其余是说明。用 `@operation(summary=..., description=..., tags=[...], deprecated=True)` 覆盖。装饰器只添加元数据，不改变请求处理。
- 路径、查询、请求头和 Cookie 使用外部参数名。注入参数展开成提供者需要的外部输入，相同位置和名称的参数只列一次。框架对象、WebSocket、文档自身和 `@operation(include_in_schema=False)` 的接口不进入文档。隐藏接口仍然可以被访问。
- 请求体按形参生成 JSON、原始字节、表单或文件上传的说明。模型统一生成引用，区分输入校验和输出序列化。同名模型由 Pydantic 分配不同的引用名。
- `-> None` 且状态码为 200 时写作 204。直接返回 `Response` 的接口可用 `responses` 指定具体媒体类型和内容。需要绑定请求参数时默认列出 422。
- 同一接口挂载多次，自动生成的 `operationId` 会追加数字后缀。显式指定的 ID 必须唯一。同一形状的路径模板请统一参数名，例如读写两种方法都用 `/readers/{id}`。
- 普通形参的默认值会出现在文档中。避免使用密钥作为函数默认值。

### 一个字段，多处校验

```python
from typing import Annotated
from pydantic import Field
from canary_framework.web.asgi.app import Inject, Query, get


def page_size(n: Annotated[int, Query("limit"), Field(le=3)]) -> int:
    return n


class Search(OpenAPI):
    @get("/search")
    async def search(
        self,
        limit: Annotated[int, Field(ge=1, description="Page size", examples=[2])],
        size: Annotated[int, Inject(page_size)],
    ) -> int:
        return size
```

`GET /search?limit=2` 返回 `200` 和 `2`。改为 `0` 或 `4` 都会得到 `422`。文档只有一个
`limit`，它的 `schema.allOf` 同时包含 `minimum: 1` 和 `maximum: 3`。任一消费者必填，
这个字段就必填。只有所有消费者的缺省值一致时才公开公共默认值。请求头名称忽略大小写。
同一个提供者在图中只访问一次。不同消费者若把同名输入分别当作单值和重复值，
导出文档时会报告两个声明位置。框架不求解任意约束能否同时满足。

`Annotated[Reader, Field(description="新读者", examples=[{"name": "七"}])]`
可以直接用于 `body`。说明进入当前接口的 `requestBody.description`，示例保留在对应的 schema 中。
其他接口复用 `Reader` 时不会带上这段说明。命名示例或多种媒体的细节可在 `build_document()` 中补充。

### 分清空正文与 JSON null

| 方法声明或返回值 | 实际报文与文档 |
| --- | --- |
| `-> Reader | None`，默认状态 | 200 携带读者，或 204 无正文。模型内可空字段仍可传 `null` |
| 同一注解，`status=202` | 两种结果都用 202，说明中提示可能无正文 |
| `Response.json(None)` | 200 和四字节的 `null`。仅凭 `-> Response` 无法推断内容，需要显式声明 |

## 错误响应与鉴权声明

`responses` 的键为 HTTP 状态码、范围如 `"5XX"` 或 `"default"`。值可为说明文字、JSON 模型类型或完整的 OpenAPI Response 对象。文字只改说明，例如 `responses={201: "已创建"}` 保留推导出的响应模型。模型类型指定 JSON 内容，完整对象替换整条响应。业务异常和中间件替换的响应由作者声明。

```python
from canary_framework.web.asgi.app import get


class Problem(BaseModel):
    detail: str


class Admin(OpenAPI):
    security_schemes = {"bearer": {"type": "http", "scheme": "bearer"}}

    @get("/report")
    @operation(
        security=[{"bearer": []}],
        responses={401: Problem, 503: {"description": "暂时不可用"}},
    )
    async def report(self) -> str:
        return "ready"
```

`security` 描述客户端应如何提供凭证。示例只演示文档声明，实际鉴权必须由应用执行。引用未声明的方案会使文档生成失败。

## 自定义与离线使用

覆盖 `build_document()` 可以修改准备发布的字典。

```python
class InternalLibrary(Library):
    swagger_js = "/assets/swagger-ui-bundle.js"
    swagger_css = "/assets/swagger-ui.css"
    redoc_js = "/assets/redoc.standalone.js"

    def build_document(self):
        document = super().build_document()
        document["servers"] = [{"url": "/internal"}]
        return document
```

默认情况下浏览器从 jsDelivr 获取 Swagger UI 5 和 ReDoc 2 的前端资源，文档从同站点的 `./openapi.json` 读取。Swagger UI 的远程校验器已关闭。内网或离线部署可像上例一样自行托管这三个文件，静态资源由反向代理或其他应用提供。

只需导出契约、已有自己的文档页面或需要自定义 URL 时，直接从普通应用的[接口表](app.md#endpoints)生成字典即可。这个过程只需要 `init()`。

```python
from canary_framework.web.asgi.app import App
from canary_framework.web.asgi.app.openapi import openapi


class Api(App):
    readers = dep(Readers)


async def export():
    api = Api()
    await api.init()
    return openapi(api.endpoints, title="图书馆", version="1.0.0")
```
