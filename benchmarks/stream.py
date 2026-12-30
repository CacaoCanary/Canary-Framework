"""Compare stream latency, discarded input and route assembly without a network.

在仓库根目录用同一个脚本和解释器，分别指定两份源码::

    PYTHONPATH=src taskset -c 4 .venv/bin/python benchmarks/stream.py
    PYTHONPATH=../baseline/src taskset -c 4 .venv/bin/python benchmarks/stream.py
"""

import asyncio
import gc
import tracemalloc
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from statistics import median
from time import perf_counter_ns
from typing import Any

from canary_framework.web.asgi.app import App, OpenAPI, Request, Response, get, post


class Stream(App):
    @post("/")
    async def watch(self, request: Request) -> Response:
        @asynccontextmanager
        async def resource() -> AsyncIterator[None]:
            try:
                yield
            finally:
                request.scope["released"] = perf_counter_ns()

        async def body() -> AsyncIterator[bytes]:
            yield b"first"
            await asyncio.Event().wait()

        await request.enter(resource())
        return Response(body())


async def exchange(app: App, chunks: int = 0) -> tuple[float, float, int]:
    """Time first send and cancellation separately. Trace only the memory samples."""
    first = asyncio.Event()
    scope: dict[str, Any] = {"type": "http", "path": "/", "method": "POST"}
    reads = 0

    async def send(message: Any) -> None:
        if message.get("body"):
            scope["first"] = perf_counter_ns()
            first.set()

    async def receive() -> dict[str, Any]:
        nonlocal reads
        if reads < chunks:
            reads += 1
            return {"type": "http.request", "body": bytes(65536), "more_body": True}
        await asyncio.Event().wait()
        raise AssertionError

    start = perf_counter_ns()
    task = asyncio.create_task(app(scope, receive, send))
    await first.wait()
    # 给逐块消费的监听任务足够的调度机会。旧版在第一块后停住，用同样的轮数观察。
    if chunks:
        for _ in range(chunks + 4):
            await asyncio.sleep(0)
    cancel = perf_counter_ns()
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task
    return (scope["first"] - start) / 1000, (scope["released"] - cancel) / 1000, reads


async def streams() -> None:
    async with Stream() as app:
        for _ in range(200):
            await exchange(app)
        samples = [await exchange(app) for _ in range(5000)]
        first, cleanup, _ = zip(*samples, strict=True)
        print(f"first {median(first):.2f} µs, cancel to release {median(cleanup):.2f} µs")
        for chunks in (1, 128):
            peaks = []
            for _ in range(5):
                tracemalloc.start()
                try:
                    _, _, reads = await exchange(app, chunks)
                    peaks.append(tracemalloc.get_traced_memory()[1] / 1024)
                finally:
                    tracemalloc.stop()
            print(f"received {reads}/{chunks} x 64 KiB, peak {median(peaks):.1f} KiB")


async def assembly(base: type[App]) -> None:
    api = type("Api", (base,), {})
    for index in range(500):

        async def read(self: App, item_id: int) -> int:
            return item_id

        read.__qualname__ = f"Api.read{index}"
        setattr(api, f"read{index}", get(f"/r{index}/{{item_id}}")(read))
    times = []
    for _ in range(10):
        gc.collect()
        app = api()
        started = perf_counter_ns()
        await app.init()
        times.append((perf_counter_ns() - started) / 1e6)
        assert len(app.endpoints) >= 500
    print(f"{base.__name__}.init (500 routes) {median(times[1:]):.2f} ms")


async def main() -> None:
    await streams()
    await assembly(App)
    await assembly(OpenAPI)


if __name__ == "__main__":
    asyncio.run(main())
