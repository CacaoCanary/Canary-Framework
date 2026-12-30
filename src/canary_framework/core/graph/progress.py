"""Active users and per-phase timings for a unit."""

from __future__ import annotations

import asyncio
from asyncio import Future
from dataclasses import dataclass


class Users:
    """Count active executions. Only a drain needs a waiter."""

    __slots__ = ("_idle", "count")

    def __init__(self) -> None:
        self.count = 0
        self._idle: Future[None] | None = None

    def release(self) -> None:
        self.count -= 1
        if not self.count and self._idle is not None:
            self._idle.set_result(None)
            self._idle = None

    async def wait(self) -> None:
        if self.count:
            if self._idle is None:
                self._idle = asyncio.get_running_loop().create_future()
            await asyncio.shield(self._idle)


@dataclass(slots=True)
class Timing:
    """Only diagnostics. Never retain exceptions, tasks or resources here."""

    enter_result: str | None = None
    enter_seconds: float | None = None
    leave_started: float | None = None
    leave_result: str | None = None
    leave_seconds: float | None = None
