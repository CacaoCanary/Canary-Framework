"""Invoke a bound endpoint and serialize its result."""

from __future__ import annotations

import dataclasses
import inspect
from collections.abc import Callable
from typing import Any

from pydantic import TypeAdapter
from pydantic_core import to_json

from canary_framework.core import DeclarationError
from canary_framework.web.asgi.app.http.connection import HTTPError
from canary_framework.web.asgi.app.http.request import Request
from canary_framework.web.asgi.app.http.response import Response
from canary_framework.web.asgi.app.http.websocket import WebSocket
from canary_framework.web.asgi.app.injection.inputs import _JSON, _inject, _read
from canary_framework.web.asgi.app.injection.parameter import Param, _Provider
from canary_framework.web.asgi.app.injection.plan import _Plan
from canary_framework.web.asgi.app.routing.routes import WEBSOCKET, Route
from canary_framework.web.asgi.app.sync import run_sync


@dataclasses.dataclass(frozen=True, slots=True, eq=False, init=False)
class Endpoint:
    """A bound method, with the plan for calling it from a request.

    一个绑定方法，连同"怎样从请求调用它"的计划。形参按以下顺序归类：

    标有 ``Inject`` 的参数由提供者给出。接口和提供者都可通过 ``Annotated`` 指定来源。
    未标记时按下列规则推断。

    1. 注解是 :class:`Request` —— 请求对象；
    2. 名字出现在路径模板里 —— 路径参数；
    3. 名字是 ``body`` —— JSON 请求体（注解为 ``bytes`` 时是原始字节）；
    4. 其余 —— 查询参数，有默认值即可选，注解是 ``list[...]`` 之类时取全部同名值。

    WebSocket 接口（:func:`~canary_framework.web.asgi.app.websocket` 标记的）同样绑定路径参数与
    查询参数；注解是 :class:`WebSocket` 的形参是连接本身。它必须是 ``async def``，不能有
    ``body`` 或 ``Request`` 形参，返回值被忽略。

    没有注解的形参按 ``str``。校验交给 pydantic（请求体按它的 JSON 模式，直接校验原始字节）；
    非空 JSON 请求体显式指定不兼容的媒体类型时应答 415。校验失败时应答 422，
    ``detail`` 是错误列表。外部参数不能直接使用常见可变容器作默认值。

    ``async def`` 的方法在事件循环里运行；普通 ``def`` 的方法放进线程池，里面的阻塞调用因此
    不会卡住别的请求。

    建好之后它也是这个接口的一份只读描述，供生成文档、导出客户端之类的用途读取。

    :ivar method: HTTP 方法，大写；WebSocket 接口是 ``"WEBSOCKET"``。
    :ivar path: 完整的路径模板，已带上逐层叠加的前缀，如 ``/api/readers/{reader_id}``。
    :ivar status: 成功时的状态码。返回 ``None`` 而这里是 200 时，实际应答 204。
    :ivar call: 绑定方法本身。
    :ivar name: 绑定方法的限定名，如 ``ReaderApi.show``。
    :ivar params: 形参，按签名的顺序，见 :class:`Param`。
    :ivar returns: 返回注解；没有写时是 ``Any``，``-> None`` 是 ``type(None)``。
    :raises DeclarationError: 签名无法绑定——``*args`` / ``**kwargs``、路径参数没有对应形参、
        看起来是请求体的形参不叫 ``body``、注解无法解析或无法校验；WebSocket 接口不是
        ``async def``、有 ``body`` 或 ``Request`` 形参，HTTP 接口有 ``WebSocket`` 形参。
    """

    call: Callable[..., Any]
    method: str
    path: str
    status: int
    name: str
    params: tuple[Param, ...]
    returns: Any
    _awaits: bool
    _providers: tuple[_Provider, ...]
    _validate_response: Callable[[Any], Any] | None
    _dump: Callable[[Any], bytes]

    def __init__(
        self, call: Callable[..., Any], route: Route, path: str, path_names: tuple[str, ...]
    ) -> None:
        where = getattr(call, "__qualname__", repr(call))
        awaits = inspect.iscoroutinefunction(call)
        socket = route.method == WEBSOCKET
        if socket and not awaits:
            raise DeclarationError(f"{where}: a WebSocket endpoint must be 'async def'")
        plan = _Plan(socket, path_names, getattr(call, "__self__", None))
        params, hints = plan.parameters(call, where)
        for name in path_names:
            if name not in plan.bound:
                raise DeclarationError(f"{where}: no parameter for the path parameter {name!r}")
        returns = hints.get("return", Any)
        validate = None
        dump: Callable[[Any], bytes]
        if route.validate_response:
            if returns is Any or returns is Response:
                raise DeclarationError(f"{where}: validate_response needs a response annotation")
            try:
                adapter = TypeAdapter(returns)
            except Exception as exc:
                raise DeclarationError(f"{where}: cannot validate return annotation") from exc
            validate = adapter.validate_python
            dump = adapter.dump_json
        else:
            dump = _dumper(returns)

        object.__setattr__(self, "call", call)
        object.__setattr__(self, "method", route.method)
        object.__setattr__(self, "path", path)
        object.__setattr__(self, "status", route.status)
        object.__setattr__(self, "name", where)
        object.__setattr__(self, "params", params)
        object.__setattr__(self, "returns", returns)
        object.__setattr__(self, "_awaits", awaits)
        object.__setattr__(self, "_providers", tuple(plan.providers.values()))
        object.__setattr__(self, "_validate_response", validate)
        object.__setattr__(self, "_dump", dump)

    def __repr__(self) -> str:
        return f"<Endpoint {self.method} {self.path} -> {self.name}>"

    async def __call__(self, request: Request) -> Response:
        """Bind, call, and turn the result into a response.

        绑定形参，调用方法，把返回值变成响应。

        :raises HTTPError: 422，校验失败。
        """
        if not self._awaits:
            result = await run_sync(self.call, **await self._bind(request))
        elif self.params:
            result = await self.call(**await self._bind(request))
        else:
            result = await self.call()
        return self.response(result)

    def response(self, result: Any) -> Response:
        """Apply the endpoint's validation and serialization plan."""
        if self._validate_response is not None and not isinstance(result, Response):
            result = self._validate_response(result)
        return respond(result, self.status, self._dump)

    async def serve(self, socket: WebSocket) -> None:
        """Bind and call a WebSocket endpoint.

        绑定形参，调用 WebSocket 接口，直到它返回。

        :raises HTTPError: 422，校验失败。
        """
        await self.call(**await self._bind(socket))

    async def _bind(self, connection: Request | WebSocket) -> dict[str, Any]:
        errors: list[dict[str, Any]] = []
        arguments = await _read(self.params, connection, errors)
        # 校验全部输入后再求值。计划中的提供者本身就是其所属 Context 中的键。
        inputs = [await _read(p.params, connection, errors, p.scope) for p in self._providers]
        if errors:
            raise HTTPError(422, errors)
        if self._providers:
            for provider, values in zip(self._providers, inputs, strict=True):
                ctx = connection._context(provider.scope)
                _inject(provider.params, values, ctx)
                ctx.bind(provider, await provider.resolve(values, ctx))
            _inject(self.params, arguments, connection._context("call"))
        return arguments


async def invoke(call: Callable[..., Any], /, *args: Any) -> Any:
    """Call *call*: awaited on the event loop if it is ``async def``, in a thread otherwise.

    调用 *call*：``async def`` 的在事件循环里等待，普通函数放进线程池。
    """
    if inspect.iscoroutinefunction(call):
        return await call(*args)
    return await run_sync(call, *args)


def _none_status(status: int) -> int:
    return 204 if status == 200 else status


def respond(result: Any, status: int = 200, dump: Callable[[Any], bytes] = to_json) -> Response:
    """Turn what a method returned into a response.

    把方法的返回值变成响应：:class:`Response` 原样；``None`` 是空响应（状态码没有另行指定时
    为 204）；其余序列化成 JSON。
    """
    if isinstance(result, Response):
        return result
    if result is None:
        return Response(status=_none_status(status))
    return Response(dump(result), status=status, media_type=_JSON)


def _dumper(annotation: Any) -> Callable[[Any], bytes]:
    """按返回注解序列化：只序列化，不校验。注解用不上时退回通用的序列化。"""
    if annotation is Any or annotation is type(None) or annotation is Response:
        return to_json
    try:
        adapter = TypeAdapter(annotation)
    except Exception:
        return to_json
    serialize = adapter.serializer.to_json
    return lambda value: serialize(value, warnings=False)
