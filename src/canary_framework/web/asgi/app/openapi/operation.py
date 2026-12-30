"""Explicit documentation attached to a route handler."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

type _JSON = dict[str, Any]
type _Security = Sequence[Mapping[str, Sequence[str]]]
type _Responses = Mapping[int | str, str | type | _JSON]
_MARK = "__canary_openapi__"
_JSON_MEDIA = "application/json"


@dataclass(frozen=True, slots=True)
class _Operation:
    tags: Sequence[str] = ()
    summary: str | None = None
    description: str | None = None
    operation_id: str | None = None
    responses: _Responses | None = None
    security: _Security | None = None
    deprecated: bool = False
    include_in_schema: bool = True


def operation[F: Callable[..., Any]](
    *,
    tags: Sequence[str] = (),
    summary: str | None = None,
    description: str | None = None,
    operation_id: str | None = None,
    responses: _Responses | None = None,
    security: _Security | None = None,
    deprecated: bool = False,
    include_in_schema: bool = True,
) -> Callable[[F], F]:
    """Describe an endpoint without wrapping it or changing its behaviour.

    `responses` 的值可为说明文字、JSON 模型类型或完整的 OpenAPI Response 对象。
    `security` 只描述鉴权要求，执行鉴权仍由应用负责。
    """
    mark = _Operation(
        tags, summary, description, operation_id, responses, security, deprecated, include_in_schema
    )

    def decorate(fn: F) -> F:
        setattr(fn, _MARK, mark)
        return fn

    return decorate
