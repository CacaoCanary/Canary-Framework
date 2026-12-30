"""Bounded writes and idle timeouts for Uvicorn's HTTP/1.1 connections."""

from __future__ import annotations

import asyncio
from contextvars import Context as TaskContext
from typing import Any, cast

import h11
from uvicorn.protocols.http.h11_impl import H11Protocol

_LIMIT = 16 * 1024


class _Writes:
    """Hold only the first short write until the next write or event loop turn."""

    def __init__(self, transport: asyncio.Transport, loop: asyncio.AbstractEventLoop) -> None:
        self.transport = transport
        self.loop = loop
        self.is_closing = transport.is_closing
        self.first = True
        self.pending: bytes | None = None
        self.timer: asyncio.Handle | None = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self.transport, name)

    def write(self, data: bytes) -> None:
        if self.first:
            self.first = False
            if 0 < len(data) <= _LIMIT:
                self.pending = data
                self.timer = self.loop.call_soon(self.flush)
                return
        elif self.pending is not None:
            head, self.pending = self.pending, None
            assert self.timer is not None
            self.timer.cancel()
            self.timer = None
            if len(head) + len(data) <= _LIMIT:
                self.transport.write(head + data)
                return
            self.transport.write(head)
        if data:
            self.transport.write(data)

    def discard(self) -> None:
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None
            self.pending = None

    def flush(self) -> None:
        if self.pending is not None:
            data = self.pending
            self.discard()
            self.transport.write(data)

    def close(self) -> None:
        self.flush()
        self.transport.close()


class BufferedH11(H11Protocol):
    """Leave framing and backpressure with Uvicorn, combine short writes per response."""

    _alarm: asyncio.TimerHandle | None = None
    _deadline: float | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        raw = cast(asyncio.Transport, transport)
        super().connection_made(raw)
        self._writes = _Writes(raw, self.loop)
        self.transport = cast(asyncio.Transport, self._writes)

    def on_response_complete(self) -> None:
        self._writes.flush()
        self._writes.first = True
        # 只处理两端都结束、没有下一条消息的空闲长连接。流水线、半双工和关闭
        # 仍交给 Uvicorn 推进状态机，不能漏掉已经到达的下一条请求。
        if (
            self.conn.our_state is not h11.DONE
            or self.conn.their_state is not h11.DONE
            or self.flow.read_paused
            or self.transport.is_closing()
            or self.conn.trailing_data != (b"", False)
        ):
            super().on_response_complete()
            return
        self.server_state.total_requests += 1
        self.conn.start_next_cycle()
        self._deadline = self.loop.time() + self.timeout_keep_alive
        if self._alarm is None:
            # 连接级定时器不能持有上一个请求的执行上下文。
            self._alarm = self.loop.call_at(self._deadline, self._expire, context=TaskContext())

    def data_received(self, data: bytes) -> None:
        self._deadline = None
        super().data_received(data)

    def _expire(self) -> None:
        # 繁忙连接只更新截止时间。旧闹钟醒来后才需要决定是否重新入堆。
        self._alarm = None
        deadline = self._deadline
        if deadline is not None:
            if deadline > self.loop.time():
                self._alarm = self.loop.call_at(deadline, self._expire)
            else:
                self.timeout_keep_alive_handler()

    def _detach(self) -> None:
        if self._alarm is not None:
            self._alarm.cancel()
            self._alarm = None
        self._writes.discard()
        self.transport = self._writes.transport

    def connection_lost(self, exc: Exception | None) -> None:
        self._detach()
        super().connection_lost(exc)

    def handle_websocket_upgrade(self, event: h11.Request) -> None:
        self._detach()
        super().handle_websocket_upgrade(event)
