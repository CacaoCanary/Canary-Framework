"""Compile paths and look up endpoints."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from canary_framework.core import DeclarationError
from canary_framework.web.asgi.app.injection.endpoint import Endpoint
from canary_framework.web.asgi.app.routing.middleware import Chain
from canary_framework.web.asgi.app.routing.routes import WEBSOCKET, Route

type _Methods = dict[str, tuple[Endpoint, tuple[str, ...], Chain]]


def parse(path: str) -> tuple[tuple[str | None, ...], tuple[str, ...]]:
    """Split a path template into segments (``None`` for a parameter) and parameter names.

    把路径模板拆成段（参数段记作 ``None``）与参数名。``{name}`` 必须占一整段。

    :raises DeclarationError: 花括号没有占满一段、参数名不是标识符或重复。
    """
    segments: list[str | None] = []
    names: dict[str, None] = {}
    for segment in path.split("/")[1:]:
        if segment.startswith("{") and segment.endswith("}"):
            name = segment[1:-1]
            if not name.isidentifier() or name in names:
                raise DeclarationError(f"{path}: {segment} is not a usable path parameter")
            names[name] = None
            segments.append(None)
        elif "{" in segment or "}" in segment:
            raise DeclarationError(f"{path}: a path parameter takes a whole segment: {segment!r}")
        else:
            segments.append(segment)
    return tuple(segments), tuple(names)


class _Node:
    """含参数的模板组成的前缀树上的一个结点：按段往下走，静态段与参数段各有去处。"""

    __slots__ = ("literals", "methods", "param")

    def __init__(self) -> None:
        self.literals: dict[str, _Node] = {}
        self.param: _Node | None = None
        self.methods: _Methods | None = None


class Table:
    """Every endpoint of an application, looked up by path.

    一个应用的全部接口，按路径查找。不含参数的路径是一次字典查找；含参数的模板放在一棵按段
    组织的前缀树上，查找成本取决于访问的候选节点数。先试静态段、再试参数段，
    所以静态段靠左的模板优先——``/books/new`` 先于 ``/books/{book_id}``，``/a/b/{y}`` 先于
    ``/a/{x}/c``。尾斜杠严格区分。
    """

    __slots__ = ("_dynamic", "_static", "direct")

    def __init__(self) -> None:
        self.direct: dict[tuple[str, str], Endpoint] = {}
        self._static: dict[str, _Methods] = {}
        self._dynamic = _Node()

    def add(self, path: str, route: Route, call: Callable[..., Any], chain: Chain = ()) -> Endpoint:
        """Add one endpoint, and return it.

        :raises DeclarationError: 同一个方法与路径已经有接口，或方法的签名无法绑定。
        """
        segments, names = parse(path)
        endpoint = Endpoint(call, route, path, names)
        if names:
            node = self._dynamic
            for segment in segments:
                if segment is None:
                    node.param = node = node.param or _Node()
                else:
                    child = node.literals.get(segment)
                    if child is None:
                        child = node.literals[segment] = _Node()
                    node = child
            if node.methods is None:
                node.methods = {}
            methods = node.methods
        else:
            methods = self._static.setdefault(path, {})
        if route.method in methods:
            taken = methods[route.method][0].name
            raise DeclarationError(
                f"{route.method} {path} is answered twice: by {taken} and by {endpoint.name}"
            )
        methods[route.method] = (endpoint, names, chain)
        # 接口与拦截器均不需要请求对象时，可以等到流式发送或错误处理时再创建。
        if not chain and not endpoint.params and endpoint._awaits and route.method != WEBSOCKET:
            self.direct[path, route.method] = endpoint
        return endpoint

    def find(self, path: str) -> tuple[_Methods, tuple[str, ...]] | None:
        """Return the endpoints at *path* and the values of its path parameters.

        返回 *path* 下的接口与路径参数的值；没有任何模板匹配时返回 ``None``。
        """
        methods = self._static.get(path)
        if methods is not None:
            return methods, ()
        return _walk(self._dynamic, path.split("/")[1:])


def _walk(node: _Node, parts: list[str]) -> tuple[_Methods, tuple[str, ...]] | None:
    """先走静态段。只有两条边都能匹配时才记录回退点，命中后一次构造参数元组。"""
    pending: list[tuple[_Node, int, int]] = []
    values: list[str] = []
    index = 0
    while True:
        if index == len(parts):
            if node.methods is not None:
                return node.methods, tuple(values)
        else:
            part = parts[index]
            child = node.literals.get(part)
            if child is not None:
                if part and node.param is not None:
                    pending.append((node.param, index, len(values)))
                node = child
                index += 1
                continue
            if part and node.param is not None:
                values.append(part)
                node = node.param
                index += 1
                continue
        if not pending:
            return None
        node, index, count = pending.pop()
        del values[count:]
        values.append(parts[index])
        index += 1
