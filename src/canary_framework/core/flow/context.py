"""One execution, its local bindings and the resources it borrows.

依赖图记录长期使用关系。一次执行只需登记入口单元，依赖由图保护。
ContextVar 负责定位当前执行；复制上下文不会复制资源所有权。
"""

from __future__ import annotations

import asyncio
import math
from contextlib import AbstractAsyncContextManager, AbstractContextManager
from contextvars import ContextVar, Token
from types import TracebackType
from typing import Any, Self, cast

from canary_framework.core.errors import LifecycleError
from canary_framework.core.flow.scope import Scope, Users
from canary_framework.core.meta.dep import SCOPE

_current: ContextVar[Context | None] = ContextVar("canary.context", default=None)


class Key[T]:
    """Identify a typed binding by identity. Declare once and share the key."""

    __slots__ = ()


#: An optional correlation ID. Protocols decide how to populate and propagate it.
REQUEST_ID = Key[str]()


class Context:
    """A single execution. Enter it once, in the task that will close it.

    Context(unit) 在已启动的单元上登记一次使用。Context() 可用于没有单元的宿主。
    每个根独立；只有 child() 沿父链读绑定。子任务可以读取当前值，需要自己的
    资源和绑定时显式进入子上下文。退出时先等子执行，再逆序释放本层资源。
    budget 以秒计，从进入开始，子执行只能收紧父执行的预算。到期不自动取消任务。
    """

    __slots__ = (
        "_bindings",
        "_budget",
        "_children",
        "_closing",
        "_deadline",
        "_owner",
        "_parent",
        "_resources",
        "_task",
        "_token",
        "_users",
    )

    def __init__(self, owner: object | None = None, *, budget: float | None = None) -> None:
        if budget is not None:
            if isinstance(budget, bool) or not isinstance(budget, int | float):
                raise TypeError("budget must be a number of seconds or None")
            if budget < 0 or not math.isfinite(budget):
                raise ValueError("budget must be finite and non-negative")
        self._budget = budget
        self._deadline: float | None = None
        self._owner = owner
        self._parent: Context | None = None
        self._task: asyncio.Task[Any] | None = None
        self._token: Token[Context | None] | None = None
        self._closing = False
        self._users: Users | None = None
        self._children: Users | None = None
        self._bindings: dict[Key[Any], object] | None = None
        self._resources: (
            list[AbstractAsyncContextManager[Any] | AbstractContextManager[Any]] | None
        ) = None

    @staticmethod
    def current() -> Context | None:
        """Return the active execution, including in a synchronous worker thread."""
        ctx = _current.get()
        return ctx if ctx is not None and ctx._task is not None else None

    def child(self, owner: object | None = None, *, budget: float | None = None) -> Context:
        """Inherit bindings and the deadline, optionally using another running unit."""
        self._check_open()
        child = Context(owner, budget=budget)
        child._parent = self
        return child

    @property
    def deadline(self) -> float | None:
        """Absolute time on the entering loop's clock, suitable for asyncio.timeout_at()."""
        if self._task is None:
            raise LifecycleError("Context is not active")
        return self._deadline

    def remaining(self) -> float | None:
        """Seconds left, clamped at zero, or None for an unbounded execution."""
        task = self._task
        if task is None:
            raise LifecycleError("Context is not active")
        if self._deadline is None:
            return None
        # 同步工作线程也能读预算，时钟始终取自进入时的事件循环。
        return max(0.0, self._deadline - task.get_loop().time())

    def expired(self) -> bool:
        """Return whether the execution has used up its budget."""
        return self.remaining() == 0.0

    def _check_open(self) -> None:
        if self._task is None or self._closing:
            raise LifecycleError("outside an open Context")

    def _check_writer(self) -> None:
        self._check_open()
        try:
            task = asyncio.current_task()
        except RuntimeError:  # 同步工作线程没有事件循环。
            task = None
        if task is not self._task:
            raise LifecycleError("only the owning task may change a Context; enter a child()")

    def bind[T](self, key: Key[T], value: T) -> None:
        """Bind a value locally, shadowing any inherited value."""
        self._check_writer()
        if self._bindings is None:
            self._bindings = {}
        self._bindings[key] = value

    def get[T](self, key: Key[T]) -> T | None:
        """Read the closest binding, or None. A bound None also shadows the parent."""
        if self._task is None:
            raise LifecycleError("Context is not active")
        ctx: Context | None = self
        while ctx is not None:
            if ctx._bindings is not None and key in ctx._bindings:
                return cast(T, ctx._bindings[key])
            ctx = ctx._parent
        return None

    async def enter[T](
        self, manager: AbstractAsyncContextManager[T] | AbstractContextManager[T]
    ) -> T:
        """Acquire a resource in this task and release it when this execution ends."""
        self._check_writer()
        if isinstance(manager, Context) or hasattr(manager, SCOPE):
            raise LifecycleError("use child() for nesting and dep() for shared units")
        if isinstance(manager, AbstractAsyncContextManager):
            value = await manager.__aenter__()
        else:
            value = manager.__enter__()
        if self._resources is None:
            self._resources = []
        self._resources.append(manager)
        return value

    async def __aenter__(self) -> Self:
        if self._task is not None or self._closing:
            raise LifecycleError("a Context can only be entered once")
        task = asyncio.current_task()
        if task is None:
            raise LifecycleError("a Context needs an asyncio task")
        deadline = None
        if (parent := self._parent) is not None:
            parent._check_open()
            deadline = parent._deadline
        # 只在进入时合并一次。无本地预算时连读时钟也省去。
        if self._budget is not None:
            local = task.get_loop().time() + self._budget
            deadline = local if deadline is None else min(deadline, local)
        if self._owner is not None:
            scope: Scope | None = getattr(self._owner, SCOPE, None)
            if scope is None:
                raise LifecycleError("Context requires a started unit")
            key = scope.key_of(self._owner)
            if not scope._accepting(key, self._owner):
                raise LifecycleError("unit is not running or is stopping")
            if (users := scope._users.get(key)) is None:
                users = scope._users[key] = Users()
            self._users = users
            self._users.count += 1
        # 同任务靠词法嵌套确定离开顺序。并发子执行才需要等待计数。
        if parent is not None and parent._task is not task:
            if parent._children is None:
                parent._children = Users()
            parent._children.count += 1
        self._deadline = deadline
        self._task = task
        self._token = _current.set(self)
        return self

    async def __aexit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._check_writer()
        if _current.get() is not self:
            raise LifecycleError("contexts must exit in reverse order")
        self._closing = True
        failure = error
        try:
            if self._children is not None:
                while self._children.count:
                    try:
                        await self._children.wait()
                    except asyncio.CancelledError as exc:
                        # 取消不能把仍被子执行使用的资源提前归还。
                        if failure is None:
                            failure = exc
            if self._resources:
                failure = await self._release(failure)
            if failure is not None and error is None:
                raise failure
        finally:
            assert self._token is not None
            _current.reset(self._token)
            if self._users is not None:
                self._users.release()
            if self._parent is not None and self._parent._task is not self._task:
                assert self._parent._children is not None
                self._parent._children.release()
            # 继承 ContextVar 的任务可能活得更久，不能让它保留整张图。
            self._token = self._task = self._parent = self._owner = None
            self._bindings = self._resources = self._children = self._users = None

    async def _release(self, error: BaseException | None) -> BaseException | None:
        # 所有外层都看到最初的失败。不能让内层吞掉异常，导致事务误提交。
        assert self._resources is not None
        while self._resources:
            manager = self._resources.pop()
            try:
                kind = type(error) if error is not None else None
                tb = error.__traceback__ if error is not None else None
                if isinstance(manager, AbstractAsyncContextManager):
                    await manager.__aexit__(kind, error, tb)
                else:
                    manager.__exit__(kind, error, tb)
            except BaseException as exc:
                if exc is error:
                    continue
                # 不能重放可能已提交的 __aexit__，也不能把任务绑定的管理器移到其他任务。
                if isinstance(exc, asyncio.CancelledError):
                    (error if error is not None else exc).add_note(
                        f"Context cleanup cancelled in {type(manager).__qualname__}, exit not retried"
                    )
                if error is None:
                    error = exc
                else:
                    error.add_note(f"during Context cleanup: {exc!r}")
        return error


def check_wait(scope: Scope) -> None:
    """Reject a lifecycle call that would wait for the caller to leave."""
    current = Context.current()
    task = asyncio.current_task()
    if current is None or current._task is not task:
        return
    # 同任务看词法嵌套，跨任务只跟显式父链。
    pending = [current]
    seen: set[Context] = set()
    while pending:
        ctx = pending.pop()
        if ctx in seen:
            continue
        seen.add(ctx)
        if ctx._owner is not None and getattr(ctx._owner, SCOPE) is scope:
            raise LifecycleError("stop would wait for its own Context")
        if ctx._parent is not None:
            pending.append(ctx._parent)
        if ctx._task is task and ctx._token is not None:
            previous = ctx._token.old_value
            if isinstance(previous, Context) and previous._task is task:
                pending.append(previous)
