"""What both sides of the protocol share: the type of an application, and dispatching by path.

协议两侧共用的东西：ASGI 应用的类型，以及按路径在若干应用之间分发。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, MutableMapping
from typing import Any

from canary_framework.core import Context

type _Message = MutableMapping[str, Any]

#: 一个 ASGI 应用：``async def app(scope, receive, send)``。
type Application = Callable[
    [
        MutableMapping[str, Any],
        Callable[[], Awaitable[_Message]],
        Callable[[_Message], Awaitable[None]],
    ],
    Awaitable[None],
]


def connection_context(
    scope: _Message, owner: object | None = None, *, budget: float | None = None
) -> Context:
    """Continue this connection across ASGI layers, isolating unrelated calls.

    进程内客户端可能直接在另一个请求的任务中调用应用。只有同一条连接显式传下来的
    上下文才能作为父执行，不能仅凭当前任务推断。
    """
    parent = Context.current()
    ctx = (
        parent.child(owner, budget=budget)
        if scope.get("canary.context") is parent and parent is not None
        else Context(owner, budget=budget)
    )
    scope["canary.context"] = ctx
    return ctx


class _Prefix:
    """One literal segment of a mount path. The last matched application wins."""

    __slots__ = ("app", "children")

    def __init__(self) -> None:
        self.app: Application | None = None
        self.children: dict[str, _Prefix] = {}

    def match(self, path: str) -> Application | None:
        node = self
        selected = node.app
        start = 1
        while node.children:
            end = path.find("/", start)
            part = path[start:] if end < 0 else path[start:end]
            child = node.children.get(part)
            if child is None:
                break
            node = child
            if node.app is not None:
                selected = node.app
            if end < 0:
                break
            start = end + 1
        return selected


def dispatch(routes: Mapping[str, Application]) -> Application:
    """Return one ASGI application that hands each request to the longest matching prefix.

    把若干 ASGI 应用按路径前缀合成一个::

        self.app = dispatch({"/metrics": self.metrics, "/": self.api})

    前缀按整段匹配：``/api`` 应答 ``/api`` 与 ``/api/...``，不应答 ``/apix``；``/`` 应答其余
    一切。最长的前缀优先。

    只做转发，**不改写** ``path`` 与 ``root_path``：每个应用看到的都是完整路径，因此它自己的
    路由要包含这个前缀。这不是"挂载"——挂载语义下子应用的根路径会被重定向到带斜杠的形式，
    而有些协议的端点恰好就在这个根上。

    没有前缀匹配时，HTTP 请求得到 404，WebSocket 连接被拒绝。lifespan 消息只作应答、不转发：
    应用单元的启动与回收归 Canary 的生命周期管。

    :raises ValueError: 某个前缀不以 ``/`` 开头，或两个前缀规范化之后相同。
    """
    mounts: dict[str, Application] = {}
    for prefix, app in routes.items():
        if not prefix.startswith("/"):
            raise ValueError(f"dispatch: {prefix!r} must start with '/'")
        key = prefix.rstrip("/") or "/"
        if key in mounts:
            raise ValueError(f"dispatch: {key!r} is given twice")
        mounts[key] = app

    root = _Prefix()
    root.app = mounts.pop("/", None)
    # 一个非根挂载只需比较一次路径。多处挂载按段查找，保留最近匹配的父应用。
    only: Application | None = None
    if len(mounts) == 1:
        exact, only = mounts.popitem()
        below = exact + "/"
    for key, app in mounts.items():
        node = root
        for part in key.split("/")[1:]:
            child = node.children.get(part)
            if child is None:
                child = node.children[part] = _Prefix()
            node = child
        node.app = app

    async def dispatcher(
        scope: MutableMapping[str, Any],
        receive: Callable[[], Awaitable[_Message]],
        send: Callable[[_Message], Awaitable[None]],
    ) -> None:
        kind = scope["type"]
        if kind == "lifespan":
            await _acknowledge(receive, send)
            return
        if kind not in ("http", "websocket"):
            return
        path = scope["path"]
        target = root.app
        if only is not None:
            if path == exact or path.startswith(below):
                target = only
        elif root.children and path.startswith("/"):
            target = root.match(path)
        if target is not None:
            await target(scope, receive, send)
            return
        if kind == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        body = b"Not Found"
        headers = [(b"content-type", b"text/plain; charset=utf-8")]
        await send({"type": "http.response.start", "status": 404, "headers": headers})
        await send({"type": "http.response.body", "body": body})

    return dispatcher


async def _acknowledge(
    receive: Callable[[], Awaitable[_Message]], send: Callable[[_Message], Awaitable[None]]
) -> None:
    """应答 lifespan 协议而不做任何事——驱动 lifespan 的服务器与测试客户端因此不会一直等。"""
    # 协议里启动与停止各一条；不写成循环，对方行为异常时也不会空转。
    message = await receive()
    if message["type"] == "lifespan.startup":
        await send({"type": "lifespan.startup.complete"})
        message = await receive()
    if message["type"] == "lifespan.shutdown":
        await send({"type": "lifespan.shutdown.complete"})
