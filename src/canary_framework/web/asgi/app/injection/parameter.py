"""Parameter metadata and provider cache keys."""

from __future__ import annotations

import dataclasses
import inspect
import typing
from collections.abc import Callable
from typing import Any

from pydantic import TypeAdapter

from canary_framework.core import DeclarationError, Key
from canary_framework.web.asgi.app.http.connection import Lifetime
from canary_framework.web.asgi.app.http.forms import UploadFile
from canary_framework.web.asgi.app.injection.provider import Resolver
from canary_framework.web.asgi.app.injection.sources import base_type, non_nullable

_MISSING: Any = inspect.Parameter.empty
_MANY = (list, set, frozenset, tuple)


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


@dataclasses.dataclass(eq=False, slots=True)
class _Provider(Key[Any]):
    """One provider in the execution plan, shared by all parameters that request it."""

    resolve: Resolver
    scope: Lifetime
    params: tuple[Param, ...]
