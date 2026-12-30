"""Compile the reachable unit DAG and its single stage chain before running hooks."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from types import MappingProxyType
from typing import NamedTuple

from canary_framework.core.errors import CircularDependencyError, DeclarationError
from canary_framework.core.meta.introspect import declaration_of
from canary_framework.core.meta.phase import TARGET, Phase


class Plan(NamedTuple):
    graph: MappingProxyType[type, tuple[type, ...]]
    dependents: Mapping[type, tuple[type, ...]]
    phases: tuple[Phase, ...]
    positions: Mapping[Phase, int]


def compile_plan(root: type, resolve: Callable[[type], type], default: Phase) -> Plan:
    """节点按 DFS 后序加入，插入顺序即拓扑序。替身保留原键，提供实际声明。"""
    graph: dict[type, tuple[type, ...]] = {}
    users: dict[type, list[type]] = {}
    path: dict[type, tuple[type, ...]] = {}
    stack: list[tuple[type, Iterator[type]]] = []
    targets = {default: root}
    marked: set[Phase] = set()

    def visit(key: type) -> None:
        cls = resolve(key)
        declaration = declaration_of(cls)
        marked.update(declaration.hooks)
        targets.setdefault(getattr(cls, TARGET, default), cls)
        path[key] = declaration.deps
        stack.append((key, iter(declaration.deps)))

    visit(root)
    while stack:
        key, pending = stack[-1]
        for dependency in pending:
            if dependency in path:
                raise CircularDependencyError((*path, dependency))
            if dependency not in graph:
                visit(dependency)
                break
        else:
            stack.pop()
            graph[key] = path.pop(key)
            for dependency in graph[key]:
                users.setdefault(dependency, []).append(key)

    phases = _chain(targets, marked)
    return Plan(
        MappingProxyType(graph),
        MappingProxyType({key: tuple(edges) for key, edges in users.items()}),
        phases,
        MappingProxyType({phase: i for i, phase in enumerate(phases)}),
    )


def _chain(targets: dict[Phase, type], marked: set[Phase]) -> tuple[Phase, ...]:
    """前驱唯一。记录每个阶段的深度一次，最深目标的祖先必须包含全部目标。"""
    names: dict[str, Phase] = {}
    depth: dict[Phase, int] = {}
    exits: dict[Phase, Phase] = {}

    def register(stage: Phase) -> None:
        if names.setdefault(stage.name, stage) is not stage:
            raise DeclarationError(f"conflicting declarations of {stage}")

    for stage in marked.union(targets):
        path: dict[Phase, None] = {}
        phase: Phase | None = stage
        while phase is not None and phase not in depth:
            if phase in path:
                raise DeclarationError(f"cycle in phase chain at {phase}")
            register(phase)
            path[phase] = None
            if (exit_phase := phase.leave) is not None:
                register(exit_phase)
                if exit_phase.after or exit_phase.leave or exit_phase in exits:
                    raise DeclarationError(f"{phase}: invalid or shared leave phase {exit_phase}")
                exits[exit_phase] = phase
            phase = phase.after
        size = depth[phase] if phase else 0
        for item in reversed(path):
            size += 1
            depth[item] = size

    for stage in depth:
        if stage.after in exits or (stage in exits and stage in targets):
            raise DeclarationError(f"{stage}: a leave phase cannot be entered")

    phase = max(targets, key=depth.__getitem__)
    chain: list[Phase] = []
    while phase is not None:
        chain.append(phase)
        phase = phase.after
    if targets.keys() - set(chain):
        detail = ", ".join(f"{cls.__name__} requires {p}" for p, cls in targets.items())
        raise DeclarationError(f"incompatible lifecycle targets: {detail}")
    return tuple(reversed(chain))
