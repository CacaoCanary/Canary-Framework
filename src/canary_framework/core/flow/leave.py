"""One shared shutdown, unwinding stages and the unit DAG in reverse."""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from time import perf_counter
from weakref import ref

from canary_framework.common import LifecycleError
from canary_framework.core.context.wait import check_wait
from canary_framework.core.flow.invoke import invoke
from canary_framework.core.flow.log import lifecycle
from canary_framework.core.graph.scope import Scope, scope_of
from canary_framework.core.meta.introspect import hook_names
from canary_framework.core.meta.phase import Phase

# 钩子内的间接调用不能等待自己。子任务继承此标记时，不应由标记延长整张图的寿命。
_hook_scope: ContextVar[ref[Scope] | None] = ContextVar("canary.hook", default=None)


def driver(unit: object) -> Scope:
    scope = scope_of(unit)
    if scope.root is not unit:
        raise LifecycleError("only the root may drive the lifecycle")
    if (owner := _hook_scope.get()) is not None and owner() is scope:
        raise LifecycleError("a lifecycle hook cannot wait for itself")
    return scope


async def close(unit: object) -> None:
    scope = driver(unit)
    check_wait(scope)
    for entries in scope._entries.values():
        for entry in entries.values():
            entry._check_caller()
    owner = not scope._sealed
    task = shutdown(scope)
    if task is None:
        return
    scope._waiters += 1
    try:
        errors = await asyncio.shield(task)
        scope._closing = None
    except asyncio.CancelledError:
        if owner:
            # 宿主期限可打断正在执行的退出钩子。不能遗弃任务的 finally 或取消排空。
            for hook in scope._hooks:
                hook.cancel()
            if pending := scope._hooks | scope._finishing:
                await asyncio.wait(pending)
        raise
    finally:
        scope._waiters -= 1
        _retire(scope, task)
    if errors:
        raise ExceptionGroup(f"{len(errors)} error(s) during shutdown", errors)


def shutdown(scope: Scope) -> asyncio.Task[list[Exception]] | None:
    """Seal synchronously, before handing cleanup to another task."""
    if not scope._sealed:
        scope._sealed = True
        if scope._plan is None:
            scope._discard_candidates()
        elif scope._depth or scope._opening or scope._partial:
            scope._closing = asyncio.create_task(_release(scope))
            scope._closing.add_done_callback(lambda task: _retire(scope, task))
    return scope._closing


def _retire(scope: Scope, task: asyncio.Task[list[Exception]]) -> None:
    # 完成和最后一个等待者取消可能任意先后。正常返回的调用者已取走结果，
    # 启动回滚的错误则由推进者附到原始失败上。
    if scope._closing is not task or scope._waiters or not task.done():
        return
    scope._closing = None
    if scope._opening is None and not task.cancelled() and (errors := task.result()):
        task.get_loop().call_exception_handler(
            {
                "message": "Canary shutdown failed without a waiter",
                "exception": ExceptionGroup("errors during shutdown", errors),
            }
        )


async def _release(scope: Scope) -> list[Exception]:
    _hook_scope.set(ref(scope))
    if scope._opening is not None:
        await asyncio.wait([scope._opening])
    plan = scope._plan
    assert plan is not None
    errors: list[Exception] = []
    while scope._depth or scope._partial:
        if not scope._partial:
            scope._depth -= 1
            if not plan.phases[scope._depth].leave:
                continue
            scope._partial = dict.fromkeys(plan.graph, True)
        phase = plan.phases[scope._depth]
        if phase.leave:
            # 逆拓扑序保证所有使用者已有任务。共享依赖只创建一个释放任务。
            jobs: dict[type, asyncio.Task[None]] = {}
            for key in reversed(plan.graph):
                if key in scope._partial:
                    waits = [jobs[user] for user in plan.dependents.get(key, ()) if user in jobs]
                    jobs[key] = asyncio.create_task(_end(scope, key, phase, waits, errors))
            # 同步钩子取消自身时，任务可能直接以 cancelled 结束。其余清理仍须完成。
            await asyncio.wait(jobs.values())
            for job in jobs.values():
                if not job.cancelled():
                    job.result()
        scope._partial.clear()
    return list({id(exc): exc for exc in errors}.values())


async def _end(
    scope: Scope,
    key: type,
    phase: Phase,
    waits: list[asyncio.Task[None]],
    errors: list[Exception],
) -> None:
    if waits:
        await asyncio.wait(waits)
    if (users := scope._users.get(key)) is not None:
        await users.wait()
        del scope._users[key]
    del scope._partial[key]
    unit = scope.instances[key]
    timing = scope._timings[key, phase]
    started = timing.leave_started = perf_counter()
    task = asyncio.current_task()
    assert task is not None and phase.leave is not None
    result = "ok"
    scope._hooks.add(task)
    try:
        for name in hook_names(type(unit), phase.leave):
            try:
                await invoke(getattr(unit, name), scope, key, phase.leave)
            except asyncio.CancelledError:
                if result == "ok":
                    result = "cancelled"
            except Exception as exc:
                exc.add_note(f"raised by {type(unit).__name__}.{name}")
                errors.append(exc)
                result = "failed"
    finally:
        scope._hooks.remove(task)
        if (entries := scope._entries.get(key)) and (entry := entries.get(phase)):
            scope._finishing.add(task)
            try:
                await entry._finish()
                if failures := entry._unreported():
                    errors.extend(failures)
                    result = "failed"
            finally:
                scope._finishing.remove(task)
                del entries[phase]
        timing.leave_result = "cancelled" if task.cancelling() and result == "ok" else result
        timing.leave_seconds = perf_counter() - started
        lifecycle.completed(key, phase.leave.name, timing.leave_result, timing.leave_seconds)
