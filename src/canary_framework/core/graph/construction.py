"""Construct a unit and distinguish invalid signatures from constructor failures."""

from __future__ import annotations

import inspect

from canary_framework.common import ConstructionError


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
