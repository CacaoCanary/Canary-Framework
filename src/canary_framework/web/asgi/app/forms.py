"""Bounded form parsing and request-owned uploaded files.

仅 multipart 需要 python-multipart。文件边收边写，解析失败（含取消）也要关闭已经创建的文件。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from functools import partial
from tempfile import SpooledTemporaryFile
from urllib.parse import parse_qsl

_SPOOL_SIZE = 1024 * 1024
_MAX_HEADERS = 16 * 1024


class FormError(ValueError):
    """A malformed or oversized form."""

    def __init__(self, status: int, detail: str) -> None:
        self.status = status
        super().__init__(detail)


async def _io[T](operation: Callable[[], T]) -> T:
    """Wait for a worker to stop using a file before another task closes it."""
    task = asyncio.create_task(asyncio.to_thread(operation))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # 取消等待并不会停止线程。文件还在写时先等它退出，才可以关闭。
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
        raise


class UploadFile:
    """One uploaded file, spooled to disk above 1 MiB and closed with its request.

    文件名来自客户端，仅作元数据，不用作本地文件路径。
    """

    def __init__(self, filename: str, content_type: str | None = None) -> None:
        self.filename = filename
        self.content_type = content_type
        self.size = 0
        self._file: SpooledTemporaryFile[bytes] = SpooledTemporaryFile(max_size=_SPOOL_SIZE)  # noqa: SIM115 — 所有权归请求

    def _write(self, chunk: bytes) -> None:
        self.size += self._file.write(chunk)

    @property
    def closed(self) -> bool:
        """Whether the file has been closed."""
        return self._file.closed

    async def read(self, size: int = -1) -> bytes:
        """Read up to *size* bytes, or all remaining bytes when omitted."""
        return await _io(lambda: self._file.read(size))

    async def seek(self, offset: int) -> int:
        """Seek to a byte offset from the beginning."""
        return await _io(lambda: self._file.seek(offset))

    async def close(self) -> None:
        """Release storage early. The request will also close files automatically."""
        if not self.closed:
            await _io(self._file.close)


class FormData(Mapping[str, str | UploadFile]):
    """Form fields with repeated names. Indexing gives the last occurrence."""

    def __init__(self) -> None:
        self._fields: dict[str, list[str | UploadFile]] = {}

    def _append(self, name: str, value: str | UploadFile) -> None:
        self._fields.setdefault(name, []).append(value)

    def __getitem__(self, name: str) -> str | UploadFile:
        return self._fields[name][-1]

    def __iter__(self) -> Iterator[str]:
        return iter(self._fields)

    def __len__(self) -> int:
        return len(self._fields)

    def getlist(self, name: str) -> list[str | UploadFile]:
        """Return all occurrences of a field in wire order."""
        return list(self._fields.get(name, ()))

    def _close(self) -> None:
        for values in self._fields.values():
            for value in values:
                if isinstance(value, UploadFile):
                    value._file.close()


async def parse_form(
    stream: AsyncIterator[bytes], content_type: str, max_fields: int, max_files: int
) -> FormData:
    """Read a single form, keeping file I/O off the event loop."""
    if max_fields < 0 or max_files < 0:
        raise ValueError("form limits must be non-negative")
    media = content_type.partition(";")[0].strip().lower()
    form = FormData()
    if media == "application/x-www-form-urlencoded":
        data = b"".join([chunk async for chunk in stream])
        try:
            pairs = parse_qsl(
                data.decode(), keep_blank_values=True, max_num_fields=max_fields, errors="strict"
            )
        except UnicodeError as exc:
            raise FormError(400, "Invalid UTF-8 form data") from exc
        except ValueError as exc:
            raise FormError(413, "Too many form fields") from exc
        for name, value in pairs:
            form._append(name, value)
        return form
    if media != "multipart/form-data":
        raise FormError(415, "Expected form data")
    try:
        from python_multipart import MultipartParser
        from python_multipart.exceptions import MultipartParseError
        from python_multipart.multipart import parse_options_header
    except ImportError as exc:
        raise RuntimeError("For multipart forms install 'canary-framework[forms]'") from exc

    _, options = parse_options_header(content_type)
    boundary = options.get(b"boundary")
    if not boundary or len(boundary) > 70 or b"\r" in boundary or b"\n" in boundary:
        raise FormError(400, "Invalid multipart boundary")
    parts = _Parts(form, max_fields, max_files)
    parser = MultipartParser(
        boundary,
        {
            "on_part_begin": parts.begin,
            "on_header_field": parts.name_fragment,
            "on_header_value": parts.value_fragment,
            "on_header_end": parts.header,
            "on_headers_finished": parts.open,
            "on_part_data": parts.write,
            "on_part_end": parts.finish,
            "on_end": parts.end,
        },
    )
    try:
        async for chunk in stream:
            await _io(partial(parser.write, chunk))
        parser.finalize()
        # python-multipart 的 finalize 不检查末尾分隔符。
        if not parts.complete:
            raise FormError(400, "Incomplete multipart body")
    except BaseException as exc:
        form._close()
        if isinstance(exc, (MultipartParseError, UnicodeError)):
            raise FormError(400, "Malformed multipart body") from exc
        raise
    return form


class _Parts:
    """Callbacks for python-multipart. Each new file immediately belongs to the form."""

    def __init__(self, form: FormData, fields: int, files: int) -> None:
        self.form = form
        self.fields_left = fields
        self.files_left = files
        self.complete = False

    def begin(self) -> None:
        self.headers: dict[bytes, bytes] = {}
        self.field = bytearray()
        self.value = bytearray()
        self.header_size = 0
        self.file: UploadFile | None = None

    def _check_size(self, length: int) -> None:
        self.header_size += length
        if self.header_size > _MAX_HEADERS:
            raise FormError(413, "Multipart part headers too large")

    def name_fragment(self, data: bytes, start: int, end: int) -> None:
        self._check_size(end - start)
        self.field.extend(data[start:end])

    def value_fragment(self, data: bytes, start: int, end: int) -> None:
        self._check_size(end - start)
        self.value.extend(data[start:end])

    def header(self) -> None:
        self.headers[bytes(self.field).lower()] = bytes(self.value)
        self.field.clear()
        self.value.clear()

    def open(self) -> None:
        from python_multipart.multipart import parse_options_header

        disposition, options = parse_options_header(self.headers.get(b"content-disposition"))
        if disposition.lower() != b"form-data" or b"name" not in options:
            raise FormError(400, "Missing form-data name")
        self.name = options[b"name"].decode()
        if b"filename" in options:
            if self.files_left == 0:
                raise FormError(413, "Too many uploaded files")
            self.files_left -= 1
            media = self.headers.get(b"content-type", b"").decode("latin-1") or None
            self.file = UploadFile(options[b"filename"].decode(), media)
            self.form._append(self.name, self.file)
        else:
            if self.fields_left == 0:
                raise FormError(413, "Too many form fields")
            self.fields_left -= 1

    def write(self, data: bytes, start: int, end: int) -> None:
        if self.file is not None:
            self.file._write(data[start:end])
        else:
            self.value.extend(data[start:end])

    def finish(self) -> None:
        if self.file is None:
            self.form._append(self.name, self.value.decode())
        else:
            self.file._file.seek(0)

    def end(self) -> None:
        self.complete = True
