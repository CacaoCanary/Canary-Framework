"""Router units and mounting along dependency edges."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any, ClassVar

from canary_framework.core import Canary, DeclarationError, Phase, deps_of, scope_of
from canary_framework.web.asgi.app.routing.middleware import USES, Chain, layers_of
from canary_framework.web.asgi.app.routing.routes import ROUTES, Route, marked


class Router(Canary):
    """A unit whose marked methods are endpoints, under one prefix.

    路由单元：带标记的方法是接口，类参数是它们共同的前缀::

        class ReaderApi(Router, prefix="/readers"):
            readers = dep(ReaderService)

            @get("/{reader_id}")
            async def show(self, reader_id: int) -> Reader:
                return await self.readers.get(reader_id)

    聚合就是依赖：``dep()`` 一个路由单元，它就挂在自己之下，前缀逐层叠加::

        class Api(Router, prefix="/api"):
            readers = dep(ReaderApi)        # /api/readers/...
            loans = dep(LoanApi)            # /api/loans/...

    它仍是普通单元：有自己的依赖与钩子，接口方法是普通方法，测试里可以不经 HTTP 直接调用。
    只有被 :class:`~canary_framework.web.asgi.app.App` 或另一个路由单元**直接**依赖时才会被
    挂载；被两处依赖则出现在两处前缀之下。

    :param prefix: 路径前缀，以 ``/`` 开头、不以 ``/`` 结尾。子类不写时继承父类的。
    :raises DeclarationError: 前缀的形状不对。
    """

    #: 本类的前缀。
    __canary_web_prefix__: ClassVar[str] = ""

    def __init_subclass__(cls, *, prefix: str | None = None, target: Phase | None = None) -> None:
        super().__init_subclass__(target=target)
        if prefix is None:
            return
        if not prefix.startswith("/") or prefix.endswith("/"):
            raise DeclarationError(
                f"{cls.__name__}: prefix {prefix!r} must start with '/' and not end with one"
            )
        cls.__canary_web_prefix__ = prefix


def mounts(
    unit: Canary, prefix: str, inherited: Chain
) -> Iterator[tuple[str, Route, Callable[..., Any], Chain]]:
    """Bind a separate interception chain for each path through the router graph."""
    instances = scope_of(unit).instances
    empty: set[int] = set()

    def children(parent: Canary) -> Iterator[Router]:
        for key in deps_of(type(parent)):
            child = instances[key]
            if isinstance(child, Router) and id(child) not in empty:
                yield child

    # 只在输出接口时拼接路径和拦截链。共享的非空路由需保留每一条挂载路径。
    parts = [prefix]
    layers = list(inherited)
    emitted = 0
    stack: list[tuple[Canary, Iterator[Router], int, int]] = []
    current = unit
    while True:
        stack.append((current, children(current), len(layers), emitted))
        if current is not unit:
            layers.extend(layers_of(current))
        for bound, _ in marked(current, USES):
            if not isinstance(bound, type) and not getattr(bound, ROUTES, ()):
                raise DeclarationError(f"{bound.__qualname__}: @use() requires a route")
        for bound, routes in marked(current, ROUTES):
            base = "".join(parts)
            chain = (*layers, *layers_of(current, bound))
            for route in routes:
                emitted += 1
                yield base + route.path or "/", route, bound, chain

        # 退回最近一个仍有子路由的祖先。整棵子图无输出才可以跳过后续挂载。
        while stack:
            parent, pending, offset, before = stack[-1]
            if (child := next(pending, None)) is not None:
                parts.append(type(child).__canary_web_prefix__)
                current = child
                break
            if before == emitted:
                empty.add(id(parent))
            stack.pop()
            parts.pop()
            del layers[offset:]
        else:
            return
