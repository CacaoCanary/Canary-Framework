"""Advance a root to the initialization barrier or its compiled target."""

from __future__ import annotations

import asyncio
from time import perf_counter
from weakref import ref

from canary_framework.common import LifecycleError
from canary_framework.core.flow.invoke import invoke
from canary_framework.core.flow.leave import _hook_scope, driver, shutdown
from canary_framework.core.flow.log import lifecycle
from canary_framework.core.graph.entry import FINISHED, Entry
from canary_framework.core.graph.progress import Timing
from canary_framework.core.graph.scope import Scope
from canary_framework.core.meta.introspect import hooks_of
from canary_framework.core.meta.phase import Phase


async def initialize(unit: object, default: Phase) -> None:
    scope = driver(unit)
    if scope._sealed or scope._depth > 1 or (scope._depth == 1 and scope._opening):
        raise LifecycleError("cannot initialize a started or finished graph")
    if scope._plan is None:
        scope._compile(default)
    if not scope._depth:
        await _advance(scope, 1)


async def launch(unit: object) -> None:
    scope = driver(unit)
    if scope._sealed:
        raise LifecycleError("lifecycle is closing or finished, construct a new root")
    if not scope._depth or not scope._plan:
        raise LifecycleError("@init has not run, call init() before start()")
    if not scope.ready:
        await _advance(scope, len(scope._plan.phases))


async def _advance(scope: Scope, limit: int) -> None:
    # 一个宿主调用负责推进。其他调用只观察，取消观察者不影响执行者。
    if (pending := scope._opening) is not None:
        await asyncio.wait([pending])
        if pending.exception() and scope._closing:
            await asyncio.wait([scope._closing])
        pending.result()
        return

    plan = scope._plan
    assert plan is not None
    done = scope._opening = asyncio.get_running_loop().create_future()
    try:
        while scope._depth < limit:
            if scope._sealed:
                raise LifecycleError("shutdown interrupted startup")
            phase = plan.phases[scope._depth]
            await _layer(scope, phase)
            # 空钩子层并不能证明其前驱的持续工作仍在运行。
            for entries in scope._entries.values():
                for entry in entries.values():
                    entry._require_active()
            scope._partial.clear()
            scope._depth += 1
    except BaseException as exc:
        done.set_exception(exc)
        done.exception()
        cleanup = shutdown(scope)
        if cleanup is not None:
            while not cleanup.done():
                try:
                    await asyncio.wait([cleanup])
                except asyncio.CancelledError:
                    continue
            scope._closing = None
            for issue in cleanup.result():
                exc.add_note(f"during rollback: {issue!r}")
                if isinstance(exc, asyncio.CancelledError):
                    asyncio.get_running_loop().call_exception_handler(
                        {"message": "error while cancelling startup", "exception": issue}
                    )
        raise
    else:
        done.set_result(None)
    finally:
        scope._opening = None


async def _layer(scope: Scope, phase: Phase) -> None:
    jobs: dict[type, asyncio.Task[Entry | None]] = {}
    for key, deps in scope.graph.items():
        waits = [jobs[dep] for dep in deps]
        jobs[key] = asyncio.create_task(_step(scope, phase, key, waits))

    interrupted = None
    try:
        await asyncio.wait(jobs.values())
    except asyncio.CancelledError as exc:
        interrupted = exc
        for job in jobs.values():
            job.cancel()
        while any(not job.done() for job in jobs.values()):
            try:
                await asyncio.wait(jobs.values())
            except asyncio.CancelledError:
                continue

    errors: dict[int, BaseException] = {}
    for job in jobs.values():
        if job.cancelled():
            interrupted = interrupted or asyncio.CancelledError()
        elif (error := job.exception()) is not None:
            errors[id(error)] = error
    if len(errors) == 1:
        raise next(iter(errors.values()))
    if errors:
        raise BaseExceptionGroup(f"{len(errors)} units failed", list(errors.values()))
    if interrupted is not None:
        raise interrupted


async def _step(
    scope: Scope, phase: Phase, key: type, waits: list[asyncio.Task[Entry | None]]
) -> Entry | None:
    _hook_scope.set(ref(scope))
    timing = scope._timings[key, phase] = Timing()
    started = None
    try:
        dependencies: list[Entry] = []
        if waits:
            await asyncio.wait(waits)
            for job in waits:
                # 失败由层统一收集。不沿每条下游路径重抛同一个异常、延长其 traceback。
                if (
                    job.cancelled()
                    or job.exception() is not None
                    or (entry := job.result()) is None
                ):
                    timing.enter_result = "blocked"
                    return None
                if entry is not FINISHED:
                    entry._require_active()
                    dependencies.append(entry)
        started = perf_counter()
        unit = scope._acquire(key)
        # 进入第一个钩子之前先认领回收责任，失败和取消也要归还已获取的资源。
        scope._partial[key] = False
        for hook in hooks_of(unit, phase):
            await invoke(hook, scope, key, phase)
        for dependency in dependencies:
            dependency._require_active()
        entry = scope._entries.get(key, {}).get(phase, FINISHED)
        entry._require_active()
    except BaseException as exc:
        timing.enter_result = "failed" if started is not None else "blocked"
        if isinstance(exc, asyncio.CancelledError):
            timing.enter_result = "cancelled"
        raise
    else:
        scope._partial[key] = True
        timing.enter_result = "ok"
        return entry
    finally:
        if started is not None:
            timing.enter_seconds = perf_counter() - started
            assert timing.enter_result is not None
            lifecycle.completed(key, phase.name, timing.enter_result, timing.enter_seconds)
