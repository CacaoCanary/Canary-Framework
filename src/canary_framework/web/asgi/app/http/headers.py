"""Case-insensitive HTTP fields and wire validation."""

from __future__ import annotations

import re
from collections.abc import (
    Iterable,
    Iterator,
    Mapping,
    MutableMapping,
)

type _Fields = Mapping[str, str] | Iterable[tuple[str, str]]

_FIELD_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9a-z-]+")
_INVALID_VALUE = re.compile(r"[\x00-\x08\x0a-\x1f\x7f]")


class Headers(MutableMapping[str, str]):
    """Case-insensitive headers preserving every occurrence on the wire.

    按名字赋值覆盖同名头，add 追加一条，getlist 读取每一条。单值读取时合并同名头，Set-Cookie 取最后一条。
    """

    def __init__(self, fields: _Fields | None = None) -> None:
        self._values: dict[str, list[str]] = {}
        if fields is None:
            return
        if isinstance(fields, Headers):
            fields = fields.multi_items()
        elif isinstance(fields, Mapping):
            fields = fields.items()
        for name, value in fields:
            self.add(name, value)

    def __getitem__(self, key: str) -> str:
        key = key.lower()
        values = self._values[key]
        if key == "set-cookie":
            return values[-1]
        return ("; " if key == "cookie" else ", ").join(values)

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __setitem__(self, key: str, value: str) -> None:
        self._values[key.lower()] = [value]

    def __delitem__(self, key: str) -> None:
        del self._values[key.lower()]

    def add(self, name: str, value: str) -> None:
        """Append a header without replacing earlier values."""
        self._values.setdefault(name.lower(), []).append(value)

    def getlist(self, name: str) -> list[str]:
        """Return all values of a header without joining them."""
        return list(self._values.get(name.lower(), ()))

    def multi_items(self) -> Iterator[tuple[str, str]]:
        """Yield every name/value pair, including repeated ones."""
        for name, values in self._values.items():
            for value in values:
                yield name, value

    def copy(self) -> Headers:
        return Headers(self)

    def _raw(self, length: int | None = None) -> list[tuple[bytes, bytes]]:
        """Encode once, replacing Content-Length on the wire only."""
        fields = []
        for name, values in self._values.items():
            if length is not None and name == "content-length":
                fields.append((b"content-length", str(length).encode("ascii")))
                length = None
                continue
            if not _FIELD_NAME.fullmatch(name):
                raise ValueError(f"Invalid response header {name!r}")
            key = name.encode("ascii")
            for value in values:
                if _INVALID_VALUE.search(value):
                    raise ValueError(f"Invalid response header {name!r}")
                fields.append((key, value.encode("latin-1")))
        if length is not None:
            fields.append((b"content-length", str(length).encode("ascii")))
        return fields
