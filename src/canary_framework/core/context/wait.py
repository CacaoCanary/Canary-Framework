"""Detect a shutdown waiting for the current execution."""

from __future__ import annotations

import asyncio

from canary_framework.common import LifecycleError
from canary_framework.core.context.execution import Context
from canary_framework.core.graph.scope import Scope
from canary_framework.core.meta.dep import SCOPE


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
