"""Run blocking web operations without releasing resources under a running thread."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable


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
