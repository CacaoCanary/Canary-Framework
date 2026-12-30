"""Explicit input sources for Annotated endpoint and provider parameters.

标记只描述从哪里取值。剥离标记之后，约束和其他注解元数据仍留给 pydantic。
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import reduce
from operator import or_
from types import UnionType
from typing import Annotated, Any, ClassVar, Union, get_args, get_origin

from canary_framework.core import DeclarationError


@dataclass(frozen=True, slots=True)
class Source:
    """An input source, with an optional external name."""

    alias: str | None = None
    source: ClassVar[str]

    def __post_init__(self) -> None:
        if self.alias is not None and (not isinstance(self.alias, str) or not self.alias.strip()):
            raise DeclarationError(f"{type(self).__name__}: expected a non-empty name")


class Path(Source):
    """Bind a path component, optionally using its name in the route template."""

    source = "path"


class Query(Source):
    """Bind a query string parameter."""

    source = "query"


class Header(Source):
    """Bind a header. By default underscores in the parameter name become hyphens."""

    source = "header"


class Cookie(Source):
    """Bind a cookie by name."""

    source = "cookie"


class Form(Source):
    """Bind a text field of a URL-encoded or multipart form."""

    source = "form"


class File(Source):
    """Bind one uploaded file or a list of files from a multipart form."""

    source = "file"


class Body(Source):
    """Bind the complete request body as JSON, or raw bytes for bytes annotations."""

    source = "body"

    def __init__(self) -> None:
        super().__init__()


def split_source(annotation: Any, where: str) -> tuple[Any, Source | None]:
    """Extract one HTTP source without losing validation metadata."""
    if get_origin(annotation) is not Annotated:
        return annotation, None
    base, *metadata = get_args(annotation)
    sources = [value for value in metadata if isinstance(value, Source)]
    if not sources:
        return annotation, None
    if len(sources) > 1:
        raise DeclarationError(f"{where}: multiple parameter sources")
    rest = [item for item in metadata if not isinstance(item, Source)]
    return (Annotated[base, *rest] if rest else base), sources[0]


def base_type(annotation: Any) -> Any:
    """Read the type beneath Annotated without changing the validation schema."""
    return get_args(annotation)[0] if get_origin(annotation) is Annotated else annotation


def non_nullable(annotation: Any) -> Any:
    """Remove None from an optional type while retaining its validation metadata."""
    if get_origin(annotation) is Annotated:
        base, *metadata = get_args(annotation)
        return Annotated[non_nullable(base), *metadata]
    if get_origin(annotation) in (Union, UnionType):
        args = get_args(annotation)
        if type(None) in args:
            rest = tuple(item for item in args if item is not type(None))
            return reduce(or_, rest)
    return annotation
