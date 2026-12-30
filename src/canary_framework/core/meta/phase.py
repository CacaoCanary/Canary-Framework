"""Immutable stage declarations and hook markers."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import KW_ONLY, dataclass

from canary_framework.core.errors import DeclarationError

PHASES = "__canary_phases__"
TARGET = "__canary_target__"


@dataclass(frozen=True, slots=True, eq=False)
class Phase:
    """A stage, shared by identity across all its hooks.

    after 指向唯一前驱。leave 指向配对释放动作，在正常退出和部分获取失败时都执行。
    多个单元协作时应导入同一个阶段对象。名字只用于诊断。
    """

    name: str
    _: KW_ONLY
    after: Phase | None = None
    leave: Phase | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise DeclarationError("a phase needs a non-empty name")
        for link in (self.after, self.leave):
            if link is not None and not isinstance(link, Phase):
                raise DeclarationError(f"{self}: after and leave must be phases")

    def __call__[F: Callable[..., object]](self, fn: F) -> F:
        """Mark a hook without wrapping it."""
        phases = getattr(fn, PHASES, ())
        if self in phases:
            raise DeclarationError(f"duplicate {self} hook on {fn!r}")
        setattr(fn, PHASES, (*phases, self))
        return fn

    def __repr__(self) -> str:
        return f"@{self.name}"


init = Phase("init")
stop = Phase("stop")
start = Phase("start", after=init, leave=stop)
