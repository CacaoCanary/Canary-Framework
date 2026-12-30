"""Typed keys for execution-local values."""

from __future__ import annotations


class Key[T]:
    """Identify a typed binding by identity. Declare once and share the key."""

    __slots__ = ()


#: An optional correlation ID. Protocols decide how to populate and propagate it.
REQUEST_ID = Key[str]()
