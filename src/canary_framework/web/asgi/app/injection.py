"""Per-connection dependency providers and resource lifetimes.

提供者的调用计划在建接口表时解析。资源和已取得的值都归各自的 Context，
从不写入共享的路由单元。先退出 call，发送响应，再退出 request。
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from contextlib import (
    AbstractAsyncContextManager,
    AbstractContextManager,
    asynccontextmanager,
    contextmanager,
)
from dataclasses import KW_ONLY, dataclass
from typing import Any, Literal

from canary_framework.core import Canary, Context, DeclarationError
from canary_framework.web.asgi.app.sync import run_sync

type Lifetime = Literal["request", "call"]


@dataclass(frozen=True, slots=True)
class Inject:
    """Resolve a provider once per request or WebSocket connection.

    在形参上写 ``Annotated[User, Inject(current_user)]``。提供者可以是同步或异步函数、
    单次 yield 的生成器、上下文管理器工厂，或路由单元显式依赖的可调用单元的类型。
    同一提供者在本次请求内只运行一次。默认资源保持到响应发送完毕；指定
    ``scope="call"`` 则在调用完成、响应发出前回收，适合事务。
    """

    provider: Callable[..., Any]
    _: KW_ONLY
    scope: Lifetime = "request"

    def __post_init__(self) -> None:
        if not callable(self.provider):
            raise DeclarationError(f"Inject({self.provider!r}): expected a callable")
        if self.scope not in ("request", "call"):
            raise DeclarationError(f"Inject(): unknown scope {self.scope!r}")


type Resolver = Callable[[dict[str, Any], Context], Awaitable[Any]]


def resolver(call: Callable[..., Any]) -> Resolver:
    """Decide how to invoke this provider once, when the route table is built."""
    if inspect.isasyncgenfunction(call):
        factory: Callable[..., Any] = asynccontextmanager(call)
    elif inspect.isgeneratorfunction(call):
        factory = contextmanager(call)
    else:
        asynchronous = inspect.iscoroutinefunction(call)

        async def provide(arguments: dict[str, Any], ctx: Context) -> Any:
            if asynchronous:
                value = await call(**arguments)
            else:
                value = await run_sync(call, **arguments)
                if inspect.isawaitable(value):
                    value = await value
            # 已有的单元和执行都有明确归属，不能交给请求重新进入、提前释放。
            if isinstance(value, Canary | Context):
                return value
            if isinstance(value, AbstractAsyncContextManager | AbstractContextManager):
                return await ctx.enter(value)
            return value

        return provide

    async def borrow(arguments: dict[str, Any], ctx: Context) -> Any:
        return await ctx.enter(factory(**arguments))

    return borrow
