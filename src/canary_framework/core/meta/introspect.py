"""Reading a class's declarations back.

自省：读回一个类声明过的依赖与钩子。两者写在同一批类属性里，因此一次 MRO 遍历同时
收集，结果按类缓存——声明在类创建之后不再变化。

依赖与钩子都按属性名解析，语义与普通类属性一致：子类用同名属性覆盖即替换——换一条
``dep()`` 就换掉那条依赖，换成别的东西就不再是依赖；钩子需要叠加时使用 ``super()``。
不同名的各自成立，基类在前。
"""

from __future__ import annotations

from collections.abc import Callable
from types import FunctionType
from typing import NamedTuple, cast
from weakref import WeakKeyDictionary

from canary_framework.core.meta.dep import Dep
from canary_framework.core.meta.phase import PHASES, Phase

_Bound = Callable[[], object]


class Declaration(NamedTuple):
    """Everything one class declares.

    一个类声明的全部内容。

    :ivar deps: 它依赖的类型。基类在前，按定义顺序，按类型去重；被子类同名属性覆盖掉的不算。
    :ivar hooks: 阶段对象到该阶段钩子属性名的映射。基类在前。
    """

    deps: tuple[type, ...]
    hooks: dict[Phase, tuple[str, ...]]


# 以弱引用为键，动态创建的类仍可被回收。
_cache: WeakKeyDictionary[type, Declaration] = WeakKeyDictionary()


def declaration_of(cls: type) -> Declaration:
    """Return what *cls* declares, scanning once and caching the result.

    返回 *cls* 的声明内容，首次调用时扫描，之后取缓存。
    """
    found = _cache.get(cls)
    if found is None:
        found = _cache[cls] = _scan(cls)
    return found


def deps_of(cls: type) -> tuple[type, ...]:
    """Return the dependencies *cls* declares.

    返回 *cls* 声明的依赖。两个属性指向同一个类只计一条，因为它们取回同一个实例。
    """
    return declaration_of(cls).deps


def hook_names(cls: type, phase: Phase) -> tuple[str, ...]:
    """Return the attribute names of *cls*'s hooks for *phase*.

    返回 *cls* 在 *phase* 上的钩子属性名。空元组表示该阶段在此单元上无事可做。
    """
    return declaration_of(cls).hooks.get(phase, ())


def hooks_of(unit: object, phase: Phase) -> list[_Bound]:
    """Return the bound methods of *unit* belonging to *phase*, base-first.

    返回 *unit* 属于 *phase* 的绑定方法，基类在前。
    """
    return [cast("_Bound", getattr(unit, name)) for name in hook_names(type(unit), phase)]


def _scan(cls: type) -> Declaration:
    """Walk the MRO once, collecting dependencies and marked names together.

    逆序遍历 ``__mro__``（基类到派生类）。首次声明决定名字的顺序，后续覆盖决定最终值。
    直接读类字典，无须对每个依赖重新遍历继承链，也不会触发依赖描述符。
    基类里的 ``thing = dep(Default)`` 被子类的 ``thing = dep(Replacement)`` 覆盖后，
    ``Default`` 不再是依赖——否则它会被白白构造、启动一遍。
    """
    declared: dict[str, object] = {}
    marked: dict[str, object] = {}
    for owner in reversed(cls.__mro__):
        if owner is object:
            continue
        for name, value in vars(owner).items():
            if isinstance(value, Dep) or name in declared:
                declared[name] = value
            if name in marked or (callable(value) and _phases_of(value)):
                marked[name] = value

    deps = {item.cls: None for item in declared.values() if isinstance(item, Dep)}
    hooks: dict[Phase, list[str]] = {}
    for name, value in marked.items():
        # 普通函数通过类读取时仍是自身。其他描述符遵循 Python 的绑定语义。
        method = value if isinstance(value, FunctionType) else getattr(cls, name, None)
        for phase in _phases_of(method):
            hooks.setdefault(phase, []).append(name)
    return Declaration(tuple(deps), {name: tuple(v) for name, v in hooks.items()})


def _phases_of(obj: object) -> tuple[Phase, ...]:
    """Return the phases *obj* was marked with, if any.

    返回 *obj* 被标记的阶段。
    """
    return cast("tuple[Phase, ...]", getattr(obj, PHASES, ()))
