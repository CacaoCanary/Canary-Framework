"""One root, its instances, and the progress of a single lifetime."""

from __future__ import annotations

import asyncio
import inspect
from asyncio import Future
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from canary_framework.core.errors import ConstructionError, LifecycleError
from canary_framework.core.flow.entry import FINISHED, Entry
from canary_framework.core.flow.graph import Plan
from canary_framework.core.meta.dep import SCOPE
from canary_framework.core.meta.phase import Phase, start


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


class Scope:
    """A single run, owned by the root that created it.

    已完整进入的层由 depth 表示。只有正在变化的一层需要逐单元记录：
    partial 中存在该键即承担回收责任，值为真表示已局部就绪。
    """

    def __init__(self) -> None:
        self._instances: dict[type, object] = {}
        self._keys: dict[int, type] = {}
        self._root: object | None = None
        self._plan: Plan | None = None
        self._depth = 0
        self._partial: dict[type, bool] = {}
        self._opening: Future[None] | None = None
        self._managed = False
        self._sealed = False
        self._closing: asyncio.Task[list[Exception]] | None = None
        self._hooks: set[asyncio.Task[Any]] = set()
        self._finishing: set[asyncio.Task[Any]] = set()
        self._entries: dict[type, dict[Phase, Entry]] = {}
        self._users: dict[type, Users] = {}
        self._timings: dict[tuple[type, Phase], Timing] = {}

    @property
    def instances(self) -> Mapping[type, object]:
        """The graph's instances. Use provide() to install a replacement."""
        return MappingProxyType(self._instances)

    @property
    def root(self) -> object | None:
        """The only unit allowed to drive this scope."""
        return self._root

    @property
    def graph(self) -> Mapping[type, tuple[type, ...]]:
        """The read-only unit graph, in dependency order."""
        return self._plan.graph if self._plan else {}

    @property
    def ready(self) -> bool:
        """All stages have entered and shutdown has not begun."""
        return not self._sealed and self._plan is not None and self._depth == len(self._plan.phases)

    @property
    def closing(self) -> bool:
        """Shutdown has been requested. Admission never reopens."""
        return self._sealed

    def accepting(self, unit: object) -> bool:
        """Check admission without walking the graph or the phase chain."""
        return self._accepting(self.key_of(unit), unit)

    def _accepting(self, key: type, unit: object) -> bool:
        if not self.ready or key not in self.graph or self._instances.get(key) is not unit:
            return False
        entries = self._entries.get(key)
        return not entries or all(entry._active() for entry in entries.values())

    def entered(self, phase: Phase) -> dict[type, object]:
        """Units holding this stage, including partially acquired resources."""
        if not self._plan or (index := self._plan.positions.get(phase)) is None:
            return {}
        return {
            key: self._instances[key]
            for key in self.graph
            if index < self._depth or (index == self._depth and key in self._partial)
        }

    def phase_results(self) -> Iterator[tuple[type, str, dict[str, object]]]:
        """Read-only diagnostic snapshots. Observing an idle scope creates no records."""
        plan = self._plan
        if plan is None:
            return
        for (key, phase), timing in self._timings.items():
            index = plan.positions[phase]
            held = index < self._depth or (index == self._depth and self._partial.get(key, False))
            if held:
                state = "entered"
            elif timing.enter_result is None:
                state = "entering"
            elif timing.leave_started is not None and timing.leave_result is None:
                state = "leaving"
            elif (self._sealed and key not in self._partial) or index > self._depth:
                state = "finished"
            else:
                state = "failed"
            users = self._users.get(key) if phase is plan.phases[-1] else None
            yield (
                key,
                phase.name,
                {
                    "state": state,
                    "active_contexts": users.count if users else 0,
                    "draining": self._sealed and held,
                    "enter_result": timing.enter_result,
                    "enter_seconds": timing.enter_seconds,
                    "leave_result": timing.leave_result,
                    "leave_seconds": timing.leave_seconds,
                },
            )

    def instance(self, cls: type) -> object:
        """Return or construct the instance registered under this key."""
        if cls not in self._instances:
            if (self._sealed and (self._opening is None or self._opening.done())) or (
                self._plan and cls not in self.graph
            ):
                raise LifecycleError(f"{cls.__name__} is outside this lifecycle")
            unit = _construct(cls)
            self._register(cls, unit)
        return self._instances[cls]

    def _register(self, cls: type, unit: object) -> None:
        if cls in self._instances:
            raise LifecycleError(f"this scope already has a {cls.__name__}")
        if id(unit) in self._keys:
            raise LifecycleError("one instance cannot be registered under two keys")
        if getattr(unit, SCOPE, None) is not None:
            raise LifecycleError(f"{type(unit).__name__} already belongs to another scope")
        setattr(unit, SCOPE, self)
        self._instances[cls] = unit
        self._keys[id(unit)] = cls

    def adopt(self, unit: object) -> None:
        """Attach the root of a new scope."""
        if self._root is not None:
            raise LifecycleError("this scope already has a root")
        self._register(type(unit), unit)
        self._root = unit

    def provide[T](self, cls: type[T], unit: T) -> None:
        """Install a replacement before the graph is compiled."""
        if not isinstance(unit, cls):
            raise TypeError(f"provide({cls.__name__}, ...): {unit!r} is not a {cls.__name__}")
        if self._plan or self._sealed:
            raise LifecycleError("provide replacements before the lifecycle begins")
        self._register(cls, unit)

    def key_of(self, unit: object) -> type:
        """The declared type key, including for a provided subclass."""
        return self._keys.get(id(unit), type(unit))

    def resolve(self, cls: type) -> type:
        """Resolve a key without constructing the unit."""
        unit = self._instances.get(cls)
        return cls if unit is None else type(unit)


def scope_of(unit: object) -> Scope:
    """Return the existing scope or establish a fresh root."""
    scope: Scope | None = getattr(unit, SCOPE, None)
    if scope is None:
        scope = Scope()
        scope.adopt(unit)
    return scope


def entry_of(unit: object, phase: Phase = start) -> Entry:
    """Observe local completion. A retained handle remains valid after shutdown."""
    scope: Scope | None = getattr(unit, SCOPE, None)
    if scope is not None and (plan := scope._plan) is not None:
        key = scope.key_of(unit)
        index = plan.positions.get(phase)
        if (
            index is not None
            and key in plan.graph
            and scope.instances.get(key) is unit
            and (index < scope._depth or (index == scope._depth and scope._partial.get(key)))
        ):
            return scope._entries.get(key, {}).get(phase, FINISHED)
    raise LifecycleError(f"{type(unit).__name__} has no ready entry for {phase}")


def _construct(cls: type) -> object:
    """Instantiate *cls* with no arguments, turning an arity mismatch into a framework error.

    先行调用，出现 ``TypeError`` 后再检查签名，因此 ``inspect.signature`` 只在失败路径上
    执行。检查签名用于区分两种 ``TypeError``：签名无法无参调用时抛
    :class:`ConstructionError`，构造器自身抛出的则原样传播。
    """
    try:
        return cls()
    except TypeError as exc:
        detail = _arity_problem(cls)
        if detail is None:
            raise
        raise ConstructionError(cls, detail) from exc


def _arity_problem(cls: type) -> str | None:
    """Explain why *cls* cannot be called with no arguments, or return ``None`` if it can.

    返回无参调用不成立的原因；可以无参调用，或取不到签名（内建与 C 扩展类型）时返回
    ``None``。
    """
    try:
        signature = inspect.signature(cls)
    except (TypeError, ValueError):
        return None
    try:
        signature.bind()
    except TypeError as exc:
        return str(exc)
    return None
