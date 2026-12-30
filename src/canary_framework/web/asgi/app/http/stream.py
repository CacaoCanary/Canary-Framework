"""File and server-sent event responses."""

from __future__ import annotations

import mimetypes
from collections.abc import (
    AsyncIterable,
    AsyncIterator,
)
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from canary_framework.web.asgi.app.http.connection import HTTPError
from canary_framework.web.asgi.app.http.headers import _Fields
from canary_framework.web.asgi.app.http.response import _BYTES, Response, _close_stream
from canary_framework.web.asgi.app.sync import run_sync


class FileResponse(Response):
    """Stream a local file as an attachment. The application chooses the trusted path."""

    def __init__(
        self,
        path: str | Path,
        *,
        filename: str | None = None,
        media_type: str | None = None,
        headers: _Fields | None = None,
        chunk_size: int = 64 * 1024,
    ) -> None:
        source = Path(path)
        if chunk_size < 1:
            raise ValueError("chunk_size must be positive")
        if not source.is_file():
            raise HTTPError(404)
        name = filename or source.name
        guessed = mimetypes.guess_type(name)[0]
        super().__init__(
            self._chunks(source, chunk_size),
            headers=headers,
            media_type=media_type or guessed or _BYTES,
        )
        self.headers["content-length"] = str(source.stat().st_size)
        self.headers.setdefault(
            "content-disposition", f"attachment; filename*=UTF-8''{quote(name, safe='')}"
        )

    @staticmethod
    async def _chunks(path: Path, size: int) -> AsyncIterator[bytes]:
        with path.open("rb") as file:
            while chunk := await run_sync(file.read, size):
                yield chunk


@dataclass(frozen=True, slots=True)
class ServerSentEvent:
    """An SSE record. Multiline data is sent as a sequence of data fields."""

    data: str
    event: str | None = None
    id: str | None = None
    retry: int | None = None

    def encode(self) -> bytes:
        """Encode a complete UTF-8 event including its blank terminator."""
        lines = []
        for name, value in (("event", self.event), ("id", self.id)):
            if value is not None:
                if any(c in value for c in "\r\n\x00"):
                    raise ValueError(f"Invalid SSE {name}")
                lines.append(f"{name}: {value}")
        if self.retry is not None:
            if type(self.retry) is not int or self.retry < 0:
                raise ValueError("retry must be a non-negative integer")
            lines.append(f"retry: {self.retry}")
        text = self.data.replace("\r\n", "\n").replace("\r", "\n")
        lines.extend(f"data: {part}" for part in text.split("\n"))
        return ("\n".join(lines) + "\n\n").encode()


class EventStream(Response):
    """An SSE response from an async iterable of text or structured events."""

    def __init__(
        self, events: AsyncIterable[str | ServerSentEvent], *, headers: _Fields | None = None
    ) -> None:
        super().__init__(
            _EventIterator(events), headers=headers, media_type="text/event-stream; charset=utf-8"
        )
        self.headers.setdefault("cache-control", "no-cache")


class _EventIterator:
    """Close the source even if sending headers fails before the first event."""

    def __init__(self, events: AsyncIterable[str | ServerSentEvent]) -> None:
        self._events = aiter(events)

    def __aiter__(self) -> _EventIterator:
        return self

    async def __anext__(self) -> bytes:
        event = await anext(self._events)
        return (ServerSentEvent(event) if isinstance(event, str) else event).encode()

    async def aclose(self) -> None:
        await _close_stream(self._events)
