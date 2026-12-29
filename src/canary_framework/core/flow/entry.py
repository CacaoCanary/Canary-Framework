"""The work that continues after a phase is ready.

一次进入的就绪由 enter 报告。仅在钩子显式交出持续工作时，才需要单独等它结束。
"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from dataclasses import dataclass
from typing import Any

from canary_framework.core.errors import LifecycleError


@dataclass(frozen=True, slots=True)
class Running:
    """Hand ongoing work to a phase that has a matching leave.

    进入钩子完成就绪条件后返回 Running(coroutine) 或 Running(task)。
    前者由引擎创建任务，后者直接移交。离开时引擎取消并等待仍在运行的任务。
    """

    work: Coroutine[Any, Any, object] | asyncio.Task[Any]


class Entry:
    """Completion of one unit's work in one particular entry of a phase.

    只观察这一轮、本单元的持续工作。等待它不离开阶段，也不会取消工作。
    """

    __slots__ = ("_tasks",)

    def __init__(self) -> None:
        # 每个任务只接管一次，按声明顺序报告。值标记该任务的错误是否已交给调用者。
        self._tasks: dict[asyncio.Task[Any], bool] = {}

    def _add(self, work: Coroutine[Any, Any, object] | asyncio.Task[Any]) -> None:
        task = work if isinstance(work, asyncio.Task) else asyncio.create_task(work)
        self._tasks[task] = False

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

    async def _finish(self) -> asyncio.CancelledError | None:
        # 离开钩子可以先请求协议层正常退出。剩余工作必须在释放依赖之前结束。
        pending = [task for task in self._tasks if not task.done()]
        for task in pending:
            task.cancel()
        # 停机被取消时仍须等任务的 finally 完成，调用者重置本轮记录后再传播取消。
        interrupted = None
        while pending:
            try:
                await asyncio.wait(pending)
                break
            except asyncio.CancelledError as exc:
                interrupted = exc
        return interrupted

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
