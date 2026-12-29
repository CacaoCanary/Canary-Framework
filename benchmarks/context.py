"""Measure execution admission and in-memory ASGI calls without network I/O.

用同一套解释器、依赖和脚本分别测量两版源码。例子::

    PYTHONPATH=src python benchmarks/context.py
    PYTHONPATH=src python benchmarks/context.py --client
    PYTHONPATH=../baseline/src python benchmarks/context.py --web

每项预热一轮，取五轮中位数。建图、启动和关闭都在计时之外。
"""

import argparse
import asyncio
import statistics
from collections.abc import Awaitable, Callable
from time import perf_counter
from typing import Annotated, Any

from canary_framework import Canary, dep

type Work = Callable[[], Awaitable[None]]


async def measure(label: str, run: Work, count: int = 15_000) -> None:
    samples = []
    for _ in range(6):
        started = perf_counter()
        for _ in range(count):
            await run()
        samples.append((perf_counter() - started) * 1_000_000 / count)
    print(f"{label:28s} {statistics.median(samples[1:]):6.2f} µs", flush=True)


async def admission(size: int) -> None:
    from canary_framework import Context

    root: type = Canary
    for i in range(1, size):
        root = type(f"Node{i}", (Canary,), {"dependency": dep(root)})

    async with root() as unit:

        async def execute() -> None:
            async with Context(unit):
                pass

        await measure(f"Context / {size} units", execute)


async def web() -> None:
    from canary_framework.web.asgi import Application
    from canary_framework.web.asgi.app import App, Inject, Monitor, Response, get

    async def number() -> int:
        return 7

    class Service(App):
        @get("/")
        async def plain(self) -> Response:
            return Response(b"hello")

        @get("/dep")
        async def shared(
            self, a: Annotated[int, Inject(number)], b: Annotated[int, Inject(number)]
        ) -> Response:
            return Response(b"hello")

    async def receive() -> dict[str, Any]:
        return {"type": "http.disconnect"}

    async def send(message: Any) -> None:
        if message["type"] == "http.response.start":
            assert message["status"] == 200

    def request(app: Application, path: str = "/") -> Work:
        base = {
            "type": "http",
            "method": "GET",
            "path": path,
            "headers": [(b"x-request-id", b"id")],
        }

        async def execute() -> None:
            await app(base.copy(), receive, send)

        return execute

    async with Service() as app, Monitor() as monitor:
        await measure("plain", request(app))
        await measure("two inputs, one provider", request(app, "/dep"))
        await measure("external Monitor", request(monitor.wrap(app)))


async def outbound() -> None:
    """Compare native requests with managed requests using the same in-memory peer."""
    import httpx

    from canary_framework import Context
    from canary_framework.web import REQUEST_ID
    from canary_framework.web.client import Client

    async def peer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"hello")

    def pool() -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url="https://api.test", transport=httpx.MockTransport(peer))

    class Service(Client):
        def build(self) -> httpx.AsyncClient:
            return pool()

    class Forwarding(Service):
        forward_request_id = True
        forward_budget = True

    async with pool() as native, Service() as api, Forwarding() as downstream:

        async def raw() -> None:
            await native.get("/")

        async def managed() -> None:
            await api.http.get("/")

        async def forward() -> None:
            await downstream.http.get("/")

        async with Context(api):
            await measure("HTTPX", raw, count=3000)
            await measure("Client", managed, count=3000)
        async with Context(downstream, budget=300) as job:
            job.bind(REQUEST_ID, "id")
            await measure("Client / ID + budget", forward, count=3000)


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--web", action="store_true", help="only measure ASGI calls")
    group.add_argument("--client", action="store_true", help="only measure outbound calls")
    args = parser.parse_args()
    if args.client:
        await outbound()
        return
    if not args.web:
        for size in (1, 100, 1000):
            await admission(size)
    await web()


if __name__ == "__main__":
    asyncio.run(main())
