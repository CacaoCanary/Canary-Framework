"""Calling one hook.

调用一个钩子。按返回值而非函数声明判断是否需要 ``await``，因此同时覆盖 ``async def``
与返回协程的同步函数。
"""

from __future__ import annotations

import inspect
from collections.abc import Callable

from canary_framework.core.graph.entry import Entry, Running
from canary_framework.core.graph.scope import Scope
from canary_framework.core.meta.phase import Phase


async def invoke(hook: Callable[[], object], scope: Scope, key: type, phase: Phase) -> None:
    """Run *hook*, awaiting the result when it is awaitable.

    调用 *hook*，返回值可等待时 ``await`` 它。
    """
    result = hook()
    if inspect.isawaitable(result):
        result = await result
    if not isinstance(result, Running):
        return
    task = await result._claim(paired=phase.leave is not None)
    entries = scope._entries.setdefault(key, {})
    if phase not in entries:
        entries[phase] = Entry()
    entries[phase]._tasks[task] = False
