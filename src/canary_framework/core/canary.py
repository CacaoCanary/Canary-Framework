"""The unit base class and the dependency declaration function.

单元基类与依赖声明函数。继承 :class:`Canary` 即为一个单元，用 :func:`dep` 声明它依赖谁，
用 ``@init`` / ``@start`` / ``@stop`` 声明它在各阶段的行为。

单元仍是普通 Python 类，可以继承、混入、嵌套，也可以覆盖本类的方法并以 ``super()`` 组合。
声明交给 meta 解析，由 graph 维护单元的所有权，flow 驱动生命周期。
"""

from __future__ import annotations

import types
from typing import Literal, Self

from canary_framework.common import DeclarationError, LifecycleError
from canary_framework.core.flow.enter import initialize, launch
from canary_framework.core.flow.leave import close, driver
from canary_framework.core.graph.scope import Scope
from canary_framework.core.meta.dep import Dep
from canary_framework.core.meta.phase import TARGET, Phase
from canary_framework.core.meta.phase import start as start_phase


class Canary:
    """A unit: it declares what it depends on, and it can run its own lifecycle.

    最小单元::

        class Database(Canary):
            config = dep(Config)

            @start
            async def connect(self) -> None:
                self.pool = await open_pool(self.config.dsn)

            @stop
            async def close(self) -> None:
                await self.pool.close()

    启动一个单元，它的依赖按依赖顺序就位；退出时逆序回收::

        async with UserService() as service:
            ...

    宿主通过根单元推进一次生命周期。target 声明额外的最低就绪阶段，
    加入其他单元的依赖图时仍然生效。
    """

    _canary_scope: Scope | None = None

    def __init_subclass__(cls, *, target: Phase | None = None) -> None:
        super().__init_subclass__()
        if target is not None:
            if not isinstance(target, Phase):
                raise DeclarationError(f"{cls.__name__}: target must be a Phase")
            setattr(cls, TARGET, target)

    async def init(self) -> None:
        """Validate the whole plan and initialize all units, dependencies first."""
        await initialize(self, start_phase)

    async def start(self) -> None:
        """Advance the initialized graph to the deepest required target."""
        await launch(self)

    async def stop(self) -> None:
        """Close admission permanently and release the graph in reverse order."""
        await close(self)

    async def __aenter__(self) -> Self:
        """Drive the root through its overridable host methods exactly once."""
        scope = driver(self)
        if scope._managed or scope._opening or scope.ready or scope.closing:
            raise LifecycleError("this root is already managed or finished")
        scope._managed = True
        try:
            await self.init()
            await self.start()
            if not scope.ready:
                raise LifecycleError("the graph did not reach readiness")
        except BaseException as exc:
            if scope._plan is None:
                scope._managed = False
            else:
                # 即使内核已经回收，宿主覆盖的 stop() 仍可能有自己的收尾工作。
                try:
                    await self.stop()
                except BaseException as cleanup:
                    exc.add_note(f"during rollback: {cleanup!r}")
            raise
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: types.TracebackType | None,
    ) -> Literal[False]:
        """Reclaim the graph on exit, never suppressing the exception.

        退出时回收整张图，不吞掉任何异常。
        """
        try:
            await self.stop()
        except Exception as cleanup:
            if exc is None:
                raise
            exc.add_note(f"during shutdown: {cleanup!r}")
        return False


def dep[T: Canary](cls: type[T]) -> T:
    """Declare a dependency on *cls*.

    声明一条依赖。返回值标注为 ``T``，因此 ``db = dep(Database)`` 直接推断为
    ``Database``，无需另写注解；属性名由使用者决定，与被依赖的类名无关::

        class AlertDispatcher(Canary):
            sink = dep(LoggingAlertSink)

    :param cls: 被依赖的单元类型。
    :raises DeclarationError: *cls* 不是 :class:`Canary` 的子类。该检查在类体求值时进行，
        错误指向写下 ``dep(...)`` 的那一行。
    """
    if not (isinstance(cls, type) and issubclass(cls, Canary)):
        raise DeclarationError(f"dep({cls!r}): not a Canary subclass")
    return Dep(cls)  # type: ignore[return-value]
