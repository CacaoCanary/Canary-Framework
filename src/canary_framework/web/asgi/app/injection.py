"""Per-connection dependency providers and resource lifetimes.

提供者的调用计划在建接口表时解析。只有资源栈和已取得的值属于单次请求或连接，
从不写入共享的路由单元。先退出 call 栈，发送响应，再退出 request 栈。
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterator, Callable
from contextlib import (
    AbstractAsyncContextManager,
    AbstractContextManager,
    AsyncExitStack,
    asynccontextmanager,
    contextmanager,
)
from dataclasses import KW_ONLY, dataclass
from types import TracebackType
from typing import Any, Literal

from canary_framework.core import Canary, DeclarationError, LifecycleError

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


class Resources:
    """Manage the two nested resource lifetimes of one connection.

    资源按持有顺序逆序释放。退出钩子会收到失败或取消的原始异常，不能吞掉该异常。
    """

    __slots__ = ("_stacks",)

    def __init__(self) -> None:
        self._stacks: dict[Lifetime, AsyncExitStack] = {}

    async def enter[T](
        self,
        manager: AbstractAsyncContextManager[T] | AbstractContextManager[T],
        *,
        scope: Lifetime = "request",
    ) -> T:
        """Enter a context and release it when this call or request ends.

        异步上下文管理器和非阻塞的同步上下文管理器都在处理请求的任务里进出。
        """
        stack = self._stacks.get(scope)
        if stack is None:
            raise LifecycleError(f"cannot acquire a resource outside its {scope!r} scope")

        async def release(
            kind: type[BaseException] | None, error: BaseException | None, tb: TracebackType | None
        ) -> None:
            # 各层都应看到原异常。内层即使返回 True 或清理失败，也不能让外层事务误提交。
            try:
                if isinstance(manager, AbstractAsyncContextManager):
                    await manager.__aexit__(kind, error, tb)
                else:
                    manager.__exit__(kind, error, tb)
            except BaseException as failure:
                if error is None:
                    raise
                error.add_note(f"during {scope} cleanup: {failure!r}")

        value = (
            await manager.__aenter__()
            if isinstance(manager, AbstractAsyncContextManager)
            else manager.__enter__()
        )
        stack.push_async_exit(release)
        return value

    @asynccontextmanager
    async def _lifetime(self, scope: Lifetime) -> AsyncIterator[None]:
        stack = self._stacks[scope] = AsyncExitStack()
        try:
            yield
        except BaseException as exc:
            await stack.__aexit__(type(exc), exc, exc.__traceback__)
            raise
        else:
            await stack.aclose()
        finally:
            del self._stacks[scope]


async def run_sync[**P, T](call: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs) -> T:
    """Wait for a synchronous borrower to finish before releasing its dependencies.

    取消等待线程的任务不能中断线程。让线程正常归还借走的依赖，再向外抛出取消。
    """
    worker = asyncio.create_task(asyncio.to_thread(call, *args, **kwargs))
    cancelled = None
    while not worker.done():
        try:
            await asyncio.wait([worker])
        except asyncio.CancelledError as exc:
            cancelled = exc
    if cancelled is not None:
        if failure := worker.exception():
            cancelled.add_note(f"during synchronous call: {failure!r}")
        elif inspect.iscoroutine(value := worker.result()):
            value.close()
        raise cancelled
    return worker.result()


async def provide(
    call: Callable[..., Any], arguments: dict[str, Any], resources: Resources, scope: Lifetime
) -> Any:
    """Call a provider and enter any context it returned.

    生成器与上下文管理器共用 contextlib 的单次 yield 规则。
    """
    if inspect.isasyncgenfunction(call):
        value: Any = asynccontextmanager(call)(**arguments)
    elif inspect.isgeneratorfunction(call):
        value = contextmanager(call)(**arguments)
    elif inspect.iscoroutinefunction(call):
        value = await call(**arguments)
    else:
        value = await run_sync(call, **arguments)
        if inspect.isawaitable(value):
            value = await value
    # 单元本身支持 async with，但生命周期属于应用图，不能由单次请求提前释放。
    if isinstance(value, Canary):
        return value
    if isinstance(value, AbstractAsyncContextManager | AbstractContextManager):
        return await resources.enter(value, scope=scope)
    return value
