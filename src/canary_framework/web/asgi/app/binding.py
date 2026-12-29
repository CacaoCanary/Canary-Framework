"""Binding a request to a method's parameters, and its return value to a response.

把请求绑定到方法的形参，把返回值变成响应。规则在建表时一次定死，请求到来时只做校验。
"""

from __future__ import annotations

import dataclasses
import inspect
import types
import typing
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, TypeAdapter, ValidationError
from pydantic_core import to_json

from canary_framework.core import Canary, DeclarationError, deps_of, scope_of
from canary_framework.web.asgi.app.http import HTTPError, Request, Response, UploadFile
from canary_framework.web.asgi.app.injection import Inject, Lifetime, provide, run_sync
from canary_framework.web.asgi.app.params import split_source
from canary_framework.web.asgi.app.routes import WEBSOCKET, Route
from canary_framework.web.asgi.app.websocket import WebSocket

_MISSING: Any = inspect.Parameter.empty
_MANY = (list, set, frozenset, tuple)
_JSON = "application/json"


class Param:
    """One parameter of an endpoint: where its value comes from, and what it is validated as.

    接口的一个形参：值从哪里来、按什么类型校验。

    :ivar name: 形参名。
    :ivar alias: 外部参数名，默认与形参名一致。
    :ivar source: ``"path"``、``"query"``、``"body"``、``"request"``（请求对象本身）或
        ``"websocket"``（连接本身）、``"inject"``（提供者）。
    :ivar inputs: 注入参数的提供者所需的形参，普通参数为空元组。
    :ivar annotation: 形参的注解；没有写注解时是 ``str``（``body`` 是 ``Any``）。
    :ivar default: 默认值；没有默认值时是 ``inspect.Parameter.empty``。
    """

    __slots__ = (
        "_many",
        "_provider",
        "_raw",
        "_validate",
        "alias",
        "annotation",
        "default",
        "name",
        "source",
    )

    def __init__(
        self,
        name: str,
        source: str,
        annotation: Any,
        default: Any,
        where: str,
        provider: _Provider | None = None,
        *,
        alias: str | None = None,
    ) -> None:
        self.name = name
        self.source = source
        self.alias = alias or name
        self.annotation = annotation
        self.default = default
        self._provider = provider
        if source in ("request", "websocket", "inject"):
            return
        inner = _unwrap(_base(annotation))
        self._many = typing.get_origin(inner) in _MANY or inner in _MANY
        self._raw = source == "body" and inner is bytes
        if source == "file":
            if inner is not UploadFile and inner != list[UploadFile]:
                raise DeclarationError(f"{where}: {name} expects UploadFile or list[UploadFile]")
            return
        try:
            adapter = TypeAdapter(annotation)
        except Exception as exc:
            raise DeclarationError(f"{where}: cannot validate {name}: {annotation!r}") from exc
        self._validate = adapter.validate_json if source == "body" else adapter.validate_python

    @property
    def inputs(self) -> tuple[Param, ...]:
        """The inputs of this parameter's provider, in declaration order."""
        return self._provider.params if self._provider else ()

    @property
    def required(self) -> bool:
        """Whether a request must carry it — it has no default.

        请求是否必须带上它，即它没有默认值。
        """
        return self.source != "inject" and self.default is _MISSING

    def __repr__(self) -> str:
        return f"<Param {self.name} from {self.source}>"


class Endpoint:
    """A bound method, with the plan for calling it from a request.

    一个绑定方法，连同"怎样从请求调用它"的计划。形参按以下顺序归类：

    标有 ``Inject`` 的参数由提供者给出，提供者自身的参数沿用下面的规则。

    1. 注解是 :class:`Request` —— 请求对象；
    2. 名字出现在路径模板里 —— 路径参数；
    3. 名字是 ``body`` —— JSON 请求体（注解为 ``bytes`` 时是原始字节）；
    4. 其余 —— 查询参数，有默认值即可选，注解是 ``list[...]`` 之类时取全部同名值。

    WebSocket 接口（:func:`~canary_framework.web.asgi.app.websocket` 标记的）同样绑定路径参数与
    查询参数；注解是 :class:`WebSocket` 的形参是连接本身。它必须是 ``async def``，不能有
    ``body`` 或 ``Request`` 形参，返回值被忽略。

    没有注解的形参按 ``str``。校验交给 pydantic（请求体按它的 JSON 模式，直接校验原始字节）；
    失败时应答 422，``detail`` 是错误列表。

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

    __slots__ = (
        "_awaits",
        "_dump",
        "_providers",
        "_validate_response",
        "call",
        "method",
        "name",
        "params",
        "path",
        "returns",
        "status",
    )

    def __init__(
        self, call: Callable[..., Any], route: Route, path: str, path_names: tuple[str, ...]
    ) -> None:
        self.call = call
        self.method = route.method
        self.path = path
        self.status = route.status
        self.name = where = getattr(call, "__qualname__", repr(call))
        self._awaits = inspect.iscoroutinefunction(call)
        socket = route.method == WEBSOCKET
        if socket and not self._awaits:
            raise DeclarationError(f"{where}: a WebSocket endpoint must be 'async def'")
        plan = _Plan(socket, path_names, getattr(call, "__self__", None))
        self.params, hints = plan.parameters(call, where)
        unbound = [name for name in path_names if name not in plan.bound]
        if unbound:
            raise DeclarationError(f"{where}: no parameter for the path parameter {unbound[0]!r}")
        self._providers = tuple(plan.providers.values())
        self.returns = hints.get("return", Any)
        self._validate_response: Callable[[Any], Any] | None = None
        if route.validate_response:
            if self.returns is Any or self.returns is Response:
                raise DeclarationError(f"{where}: validate_response needs a response annotation")
            try:
                adapter = TypeAdapter(self.returns)
            except Exception as exc:
                raise DeclarationError(f"{where}: cannot validate return annotation") from exc
            self._validate_response = adapter.validate_python
            self._dump: Callable[[Any], bytes] = adapter.dump_json
        else:
            self._dump = _dumper(self.returns)

    def __repr__(self) -> str:
        return f"<Endpoint {self.method} {self.path} -> {self.name}>"

    async def __call__(self, request: Request) -> Response:
        """Bind, call, and turn the result into a response.

        绑定形参，调用方法，把返回值变成响应。

        :raises HTTPError: 422，校验失败。
        """
        arguments = await self._bind(request)
        if self._awaits:
            result = await self.call(**arguments)
        else:
            result = await run_sync(self.call, **arguments)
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
        # 先整棵树校验，再按依赖顺序求值。缓存只活在这次调用中，多个形参共用同一个值。
        inputs = [await _read(p.params, connection, errors) for p in self._providers]
        if errors:
            raise HTTPError(422, errors)
        if self._providers:
            resolved: dict[_Provider, Any] = {}
            for provider, values in zip(self._providers, inputs, strict=True):
                _inject(provider.params, values, resolved)
                resolved[provider] = await provide(
                    provider.call, values, connection, provider.scope
                )
            _inject(self.params, arguments, resolved)
        return arguments


@dataclasses.dataclass(eq=False, slots=True)
class _Provider:
    """One provider in the execution plan, shared by all parameters that request it."""

    call: Callable[..., Any]
    scope: Lifetime
    params: tuple[Param, ...]


class _Plan:
    """Compile one endpoint and its provider graph, dependencies first.

    建表时按提供者身份去重和查环。整个接口（含嵌套提供者）共用路径参数和协议。
    """

    def __init__(self, socket: bool, path_names: tuple[str, ...], owner: object) -> None:
        self.socket = socket
        self.path_names = path_names
        self.owner = owner
        self.bound: set[str] = set()
        self._body: str | None = None
        self.providers: dict[int, _Provider] = {}
        self._active: set[int] = set()

    def parameters(
        self, call: Callable[..., Any], where: str, scope: Lifetime = "call"
    ) -> tuple[tuple[Param, ...], dict[str, Any]]:
        try:
            hints = typing.get_type_hints(call, include_extras=True)
            signature = inspect.signature(call)
        except Exception as exc:
            raise DeclarationError(f"{where}: cannot resolve its annotations: {exc}") from exc
        params: list[Param] = []
        for parameter in signature.parameters.values():
            name = parameter.name
            if parameter.kind in (
                parameter.VAR_POSITIONAL,
                parameter.VAR_KEYWORD,
                parameter.POSITIONAL_ONLY,
            ):
                raise DeclarationError(f"{where}: {name} cannot be bound from a request")
            annotation = hints.get(name, Any if name == "body" else str)
            markers = [m for m in getattr(annotation, "__metadata__", ()) if isinstance(m, Inject)]
            annotation, explicit = split_source(annotation, f"{where}.{name}")
            base = _base(annotation)
            if explicit and (markers or base is Request or base is WebSocket):
                raise DeclarationError(f"{where}: conflicting sources for {name}")
            if markers:
                if len(markers) > 1 or parameter.default is not _MISSING:
                    raise DeclarationError(f"{where}: {name} requires one Inject and no default")
                marker = markers[0]
                if scope == "request" and marker.scope == "call":
                    raise DeclarationError(
                        f"{where}: a request provider cannot depend on a call provider"
                    )
                provider = self._provider(marker, where)
                params.append(Param(name, "inject", _base(annotation), _MISSING, where, provider))
                continue
            alias = name
            if explicit:
                source = explicit.source
                alias = explicit.alias or (name.replace("_", "-") if source == "header" else name)
            elif base is Request:
                source = "request"
            elif base is WebSocket:
                source = "websocket"
            elif name in self.path_names:
                source = "path"
            elif name == "body":
                source = "body"
            else:
                source = "query"
                if _is_structure(_unwrap(_base(annotation))):
                    raise DeclarationError(
                        f"{where}: {name} looks like a request body. "
                        f"Name the parameter 'body', or give it a scalar type to read it "
                        f"from the query string."
                    )
            if source == "path":
                if alias not in self.path_names or parameter.default is not _MISSING:
                    raise DeclarationError(f"{where}: invalid path parameter {alias!r}")
                self.bound.add(alias)
            if source in ("body", "form", "file"):
                # 表单可包含多个字段；JSON 或字节流只能有一个消费者，包括嵌套提供者。
                if self._body is not None and (source == "body" or self._body == "body"):
                    raise DeclarationError(f"{where}: conflicting request body declarations")
                self._body = source
            if self.socket and source in ("request", "body", "form", "file"):
                raise DeclarationError(
                    f"{where}: a WebSocket endpoint has no {source}; "
                    f"read headers and messages from its WebSocket parameter"
                )
            if not self.socket and source == "websocket":
                raise DeclarationError(
                    f"{where}: only a @websocket endpoint can take a WebSocket parameter"
                )
            params.append(Param(name, source, annotation, parameter.default, where, alias=alias))
        return tuple(params), hints

    def _provider(self, marker: Inject, where: str) -> _Provider:
        call = marker.provider
        key = id(call)
        if key in self._active:
            raise DeclarationError(f"{where}: circular Inject dependency")
        if cached := self.providers.get(key):
            if cached.scope != marker.scope:
                raise DeclarationError(f"{where}: conflicting scopes for the same provider")
            return cached
        if isinstance(call, type):
            if not (isinstance(self.owner, Canary) and call in deps_of(type(self.owner))):
                raise DeclarationError(
                    f"{where}: declare dep({call.__name__}) on the endpoint owner"
                )
            unit = scope_of(self.owner).instances[call]
            if not callable(unit):
                raise DeclarationError(f"{where}: {call.__name__} is not callable")
            call = unit
        if not inspect.isroutine(call):
            call = typing.cast(Any, call).__call__
        self._active.add(key)
        params, _ = self.parameters(call, getattr(call, "__qualname__", repr(call)), marker.scope)
        self._active.remove(key)
        provider = self.providers[key] = _Provider(call, marker.scope, params)
        return provider


def _inject(
    params: tuple[Param, ...], arguments: dict[str, Any], resolved: dict[_Provider, Any]
) -> None:
    for param in params:
        if param._provider is not None:
            arguments[param.name] = resolved[param._provider]


def _base(annotation: Any) -> Any:
    """Keep metadata for validation while looking through Annotated to infer the source."""
    if typing.get_origin(annotation) is typing.Annotated:
        return typing.get_args(annotation)[0]
    return annotation


async def _read(
    params: tuple[Param, ...], connection: Request | WebSocket, errors: list[dict[str, Any]]
) -> dict[str, Any]:
    arguments: dict[str, Any] = {}
    for param in params:
        source = param.source
        if source == "inject":
            continue
        if source in ("request", "websocket"):
            arguments[param.name] = connection
            continue
        if source == "body":
            assert isinstance(connection, Request)  # WebSocket 接口在建表时就拒绝了 body
            value: Any = await connection.body()
            absent = not value
            if param._raw and not absent:
                arguments[param.name] = value
                continue
        elif source == "path":
            value, absent = connection.path_params[param.alias], False
        elif source == "cookie":
            value = connection.cookies.get(param.alias)
            absent = value is None
        else:
            values: list[Any]
            if source == "header":
                values = connection.headers.getlist(param.alias)
            elif source in ("form", "file"):
                assert isinstance(connection, Request)
                values = (await connection.form()).getlist(param.alias)
                if any(isinstance(v, UploadFile) != (source == "file") for v in values):
                    errors.append(
                        {"loc": _loc(param), "msg": "Invalid form field", "type": "form_type"}
                    )
                    continue
            else:
                values = connection.query.get(param.alias, [])
            absent = not values
            value = values if param._many else values[-1] if values else None
            if source == "file" and not absent:
                arguments[param.name] = value
                continue
        if absent:
            if param.required:
                errors.append({"loc": _loc(param), "msg": "Field required", "type": "missing"})
            else:
                arguments[param.name] = param.default
            continue
        try:
            arguments[param.name] = param._validate(value)
        except ValidationError as exc:
            for item in exc.errors(include_url=False, include_context=False, include_input=False):
                loc = [*_loc(param), *item["loc"]]
                errors.append({"loc": loc, "msg": item["msg"], "type": item["type"]})
    return arguments


async def invoke(call: Callable[..., Any], /, *args: Any) -> Any:
    """Call *call*: awaited on the event loop if it is ``async def``, in a thread otherwise.

    调用 *call*：``async def`` 的在事件循环里等待，普通函数放进线程池。
    """
    if inspect.iscoroutinefunction(call):
        return await call(*args)
    return await run_sync(call, *args)


def respond(result: Any, status: int = 200, dump: Callable[[Any], bytes] = to_json) -> Response:
    """Turn what a method returned into a response.

    把方法的返回值变成响应：:class:`Response` 原样；``None`` 是空响应（状态码没有另行指定时
    为 204）；其余序列化成 JSON。
    """
    if isinstance(result, Response):
        return result
    if result is None:
        return Response(status=204 if status == 200 else status)
    return Response(dump(result), status=status, media_type=_JSON)


def _dumper(annotation: Any) -> Callable[[Any], bytes]:
    """按返回注解序列化：只序列化，不校验。注解用不上时退回通用的序列化。"""
    if annotation is Any or annotation is type(None) or annotation is Response:
        return to_json
    try:
        adapter = TypeAdapter(annotation)
    except Exception:
        return to_json
    return lambda value: adapter.dump_json(value, warnings=False)


def _loc(param: Param) -> list[str]:
    return ["body"] if param.source == "body" else [param.source, param.alias]


def _unwrap(annotation: Any) -> Any:
    """``X | None`` 里的 ``X``；其余原样。"""
    if typing.get_origin(annotation) in (typing.Union, types.UnionType):
        rest = [arg for arg in typing.get_args(annotation) if arg is not type(None)]
        if len(rest) == 1:
            return rest[0]
    return annotation


def _is_structure(annotation: Any) -> bool:
    if not isinstance(annotation, type):
        return typing.get_origin(annotation) is dict
    return (
        issubclass(annotation, BaseModel | dict)
        or dataclasses.is_dataclass(annotation)
        or typing.is_typeddict(annotation)
    )
