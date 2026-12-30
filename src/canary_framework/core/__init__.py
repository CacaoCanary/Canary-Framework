"""The core: one base class, three phase decorators, and the engine that runs them.

核心。声明与解释分开，依赖方向严格单向：``canary -> flow -> context -> graph -> meta -> common``。

- :class:`Canary` 是单元，:func:`dep` 声明它依赖谁。
- ``@init`` / ``@start`` / ``@stop`` 标记单元在各阶段的行为。
- :class:`Context` 管理一次执行的资源，:class:`Key` 标识执行内的值。

::

    class Database(Canary):
        config = dep(Config)

        @start
        async def connect(self) -> None: ...

        @stop
        async def close(self) -> None: ...

    async with UserService() as service:
        ...
"""

from canary_framework.common import (
    CanaryError,
    CanaryLog,
    CircularDependencyError,
    ConstructionError,
    DeclarationError,
    LifecycleError,
)
from canary_framework.core.canary import Canary, dep
from canary_framework.core.context.execution import Context
from canary_framework.core.context.keys import REQUEST_ID, Key
from canary_framework.core.graph.entry import Entry, Running
from canary_framework.core.graph.scope import Scope, entry_of, scope_of
from canary_framework.core.meta.introspect import deps_of
from canary_framework.core.meta.phase import Phase, init, start, stop

__all__ = [
    "REQUEST_ID",
    "Canary",
    "CanaryError",
    "CanaryLog",
    "CircularDependencyError",
    "ConstructionError",
    "Context",
    "DeclarationError",
    "Entry",
    "Key",
    "LifecycleError",
    "Phase",
    "Running",
    "Scope",
    "dep",
    "deps_of",
    "entry_of",
    "init",
    "scope_of",
    "start",
    "stop",
]
