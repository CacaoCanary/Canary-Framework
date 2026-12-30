"""Binding a request to a method's parameters, and its return value to a response.

把请求绑定到方法的形参，把返回值变成响应。规则在建表时一次定死，请求到来时只做校验。
"""

from __future__ import annotations

import dataclasses
import inspect
import re
import typing
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, TypeAdapter, ValidationError
from pydantic_core import to_json

from canary_framework.core import Canary, Context, DeclarationError, Key, deps_of, scope_of
from canary_framework.web.asgi.app.forms import UploadFile
from canary_framework.web.asgi.app.http import HTTPError, Request, Response
from canary_framework.web.asgi.app.injection import Inject, Lifetime, Resolver, resolver
from canary_framework.web.asgi.app.params import base_type, non_nullable, split_source
from canary_framework.web.asgi.app.routes import WEBSOCKET, Route
from canary_framework.web.asgi.app.sync import run_sync
from canary_framework.web.asgi.app.websocket import WebSocket

_MISSING: Any = inspect.Parameter.empty
_MANY = (list, set, frozenset, tuple)
_JSON = "application/json"
_JSON_SUFFIX = re.compile(r"application/[!#$%&'*+.^_`|~0-9a-z-]+\+json")


@dataclasses.dataclass(frozen=True, slots=True, eq=False, init=False)
class Param:
    """One parameter of an endpoint: where its value comes from, and what it is validated as.

    接口的一个形参：值从哪里来、按什么类型校验。

    :ivar name: 形参名。
    :ivar alias: 外部参数名，默认与形参名一致。
    :ivar source: 输入来源（path、query、header、cookie、body、form、file），
        或 request（请求对象）、websocket（连接对象）、inject（提供者）。
    :ivar inputs: 注入参数的提供者所需的形参，普通参数为空元组。
    :ivar annotation: 形参的注解；没有写注解时是 ``str``（``body`` 是 ``Any``）。
    :ivar default: 默认值；没有默认值时是 ``inspect.Parameter.empty``。
    """

    name: str
    source: str
    alias: str
    annotation: Any
    default: Any
    _provider: _Provider | None
    _where: str
    _many: bool
    _json: bool
    _validate: Callable[[Any], Any]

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
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "source", source)
        object.__setattr__(self, "alias", alias or name)
        object.__setattr__(self, "annotation", annotation)
        object.__setattr__(self, "default", default)
        object.__setattr__(self, "_provider", provider)
        object.__setattr__(self, "_where", where)
        if source in ("request", "websocket", "context", "inject"):
            return
        if isinstance(default, list | dict | set | bytearray):
            raise DeclarationError(
                f"{where}.{name}: mutable default shared across requests. "
                "Use None and create a value in the function, or use an immutable tuple."
            )
        inner = base_type(non_nullable(annotation))
        object.__setattr__(self, "_many", typing.get_origin(inner) in _MANY or inner in _MANY)
        object.__setattr__(self, "_json", source == "body" and inner is not bytes)
        if source == "file":
            if inner is not UploadFile and inner != list[UploadFile]:
                raise DeclarationError(f"{where}: {name} expects UploadFile or list[UploadFile]")
            return
        try:
            adapter = TypeAdapter(annotation)
        except Exception as exc:
            raise DeclarationError(f"{where}: cannot validate {name}: {annotation!r}") from exc
        object.__setattr__(
            self, "_validate", adapter.validate_json if self._json else adapter.validate_python
        )

    @property
    def inputs(self) -> tuple[Param, ...]:
        """The inputs of this parameter's provider, in declaration order."""
        return self._provider.params if self._provider else ()

    @property
    def required(self) -> bool:
        """Whether a request must carry it — it has no default.

        请求是否必须带上它，即它没有默认值。
        """
        return self.source not in ("inject", "context") and self.default is _MISSING

    def __repr__(self) -> str:
        return f"<Param {self.name} from {self.source}>"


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


@dataclasses.dataclass(eq=False, slots=True)
class _Provider(Key[Any]):
    """One provider in the execution plan, shared by all parameters that request it."""

    resolve: Resolver
    scope: Lifetime
    params: tuple[Param, ...]


class _Plan:
    """Compile one endpoint and its provider graph, dependencies first.

    建表时按提供者身份去重和查环。整个接口（含嵌套提供者）共用路径参数和协议。
    """

    def __init__(self, socket: bool, path_names: tuple[str, ...], owner: object) -> None:
        self.socket = socket
        self.path_names = frozenset(path_names)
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
            base = base_type(annotation)
            if explicit and (markers or base is Request or base is WebSocket or base is Context):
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
                params.append(Param(name, "inject", base, _MISSING, where, provider))
                continue
            alias = name
            if explicit:
                source = explicit.source
                alias = explicit.alias or (name.replace("_", "-") if source == "header" else name)
            elif base is Context:
                source = "context"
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
                if _is_structure(base_type(non_nullable(annotation))):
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
        provider = self.providers[key] = _Provider(resolver(call), marker.scope, params)
        return provider


def _inject(params: tuple[Param, ...], arguments: dict[str, Any], ctx: Context) -> None:
    for param in params:
        if param._provider is not None:
            arguments[param.name] = ctx.get(param._provider)


async def _read(
    params: tuple[Param, ...],
    connection: Request | WebSocket,
    errors: list[dict[str, Any]],
    scope: Lifetime = "call",
) -> dict[str, Any]:
    arguments: dict[str, Any] = {}
    for param in params:
        source = param.source
        if source == "inject":
            continue
        if source == "context":
            arguments[param.name] = connection._context(scope)
            continue
        if source in ("request", "websocket"):
            arguments[param.name] = connection
            continue
        if source == "body":
            assert isinstance(connection, Request)  # WebSocket 接口在建表时就拒绝了 body
            value: Any = await connection.body()
            absent = not value
            if not absent and param._json:
                _check_json_media(connection)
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
            continue
        try:
            arguments[param.name] = param._validate(value)
        except ValidationError as exc:
            for item in exc.errors(include_url=False, include_context=False, include_input=False):
                loc = [*_loc(param), *item["loc"]]
                errors.append({"loc": loc, "msg": item["msg"], "type": item["type"]})
    return arguments


def _check_json_media(request: Request) -> None:
    types = request.headers.getlist("content-type")
    if not types:
        return
    media = types[0].partition(";")[0].strip().lower()
    if len(types) != 1 or (media != _JSON and not _JSON_SUFFIX.fullmatch(media)):
        raise HTTPError(415)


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


def _loc(param: Param) -> list[str]:
    return ["body"] if param.source == "body" else [param.source, param.alias]


def _is_structure(annotation: Any) -> bool:
    if not isinstance(annotation, type):
        return typing.get_origin(annotation) is dict
    return (
        issubclass(annotation, BaseModel | dict)
        or dataclasses.is_dataclass(annotation)
        or typing.is_typeddict(annotation)
    )
