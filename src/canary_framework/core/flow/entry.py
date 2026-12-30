"""The work that continues after a phase is ready.

宿主完成启动时整张图就绪。仅在钩子显式交出持续工作时，才需要单独等它结束。
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Coroutine
from dataclasses import dataclass
from typing import Any
from weakref import WeakValueDictionary

from canary_framework.core.errors import LifecycleError

# 同一工作可能经 task 或它包装的协程交给不同根。索引不得延长任务的寿命。
_claimed: WeakValueDictionary[int, asyncio.Task[Any]] = WeakValueDictionary()


@dataclass(frozen=True, slots=True)
class Running:
    """Hand ongoing work to a phase that has a matching leave.

    进入钩子完成就绪条件后返回 Running(coroutine) 或 Running(task)。
    前者由引擎创建任务，后者直接移交。离开时引擎取消并等待仍在运行的任务。
    """

    work: Coroutine[Any, Any, object] | asyncio.Task[Any]

    async def _claim(self, *, paired: bool) -> asyncio.Task[Any]:
        work = self.work
        if isinstance(work, asyncio.Task):
            if work is asyncio.current_task() or work.get_loop() is not asyncio.get_running_loop():
                raise LifecycleError("Running needs a separate task on this event loop")
            coro = work.get_coro()
        else:
            coro = work
        identity = coro if coro is not None else work
        key = id(identity)
        owner = _claimed.get(key)
        if owner is not None and (owner is work or owner.get_coro() is identity):
            raise LifecycleError("Running work already belongs to a phase")
        if inspect.iscoroutine(work) and inspect.getcoroutinestate(work) != inspect.CORO_CREATED:
            raise LifecycleError("Running requires a fresh coroutine or its task")
        if not paired:
            # 先排除别人的任务，再清理本次错误移交的工作。
            if isinstance(work, asyncio.Task):
                work.cancel()
                await asyncio.gather(work, return_exceptions=True)
            else:
                work.close()
            raise LifecycleError("Running requires an entering phase with a leave phase")
        task = work if isinstance(work, asyncio.Task) else asyncio.create_task(work)
        _claimed[key] = task
        return task


class Entry:
    """Completion of one unit's work in one particular entry of a phase.

    只观察本阶段、本单元的持续工作。等待它不离开阶段，也不会取消工作。
    """

    __slots__ = ("_tasks",)

    def __init__(self) -> None:
        # 每个任务只接管一次，按声明顺序报告。值标记该任务的错误是否已交给调用者。
        self._tasks: dict[asyncio.Task[Any], bool] = {}

    def done(self) -> bool:
        """All local work has finished, including failure or cancellation."""
        return all(task.done() for task in self._tasks)

    async def wait(self) -> None:
        """Wait for all local work and report its outcome. Safe to await repeatedly."""
        if not self.done():
            self._check_caller()
            await asyncio.wait(self._tasks)
        failures = []
        for task in self._tasks:
            if not task.cancelled() and (error := task.exception()) is not None:
                self._tasks[task] = True
                failures.append(error)
        if failures:
            if len(failures) == 1:
                raise failures[0]
            raise BaseExceptionGroup("multiple tasks failed", failures)
        if any(task.cancelled() for task in self._tasks):
            raise asyncio.CancelledError

    def _check_caller(self) -> None:
        if asyncio.current_task() in self._tasks:
            raise LifecycleError("a running task cannot wait for itself")

    def _active(self) -> bool:
        return all(not task.done() for task in self._tasks)

    def _require_active(self) -> None:
        for task in self._tasks:
            if task.done():
                if not task.cancelled() and (error := task.exception()) is not None:
                    self._tasks[task] = True
                    raise error
                raise LifecycleError("a running task ended during startup")

    async def _finish(self) -> None:
        # 离开钩子可以先请求协议层正常退出。剩余工作必须在释放依赖之前结束。
        pending = [task for task in self._tasks if not task.done()]
        for task in pending:
            task.cancel()
        # 退出钩子可能在返回前取消自身，取消会在这里才送达。仍要等完所有 finally。
        while pending:
            try:
                await asyncio.wait(pending)
                return
            except asyncio.CancelledError:
                continue

    def _unreported(self) -> list[Exception]:
        return [
            exc
            for task, reported in self._tasks.items()
            if not reported
            and not task.cancelled()
            and isinstance(exc := task.exception(), Exception)
        ]


# 普通钩子返回即完成。所有此类进入共用一个空结果，无须额外调度。
FINISHED = Entry()
