"""Measure lifecycle, execution admission, ASGI and HTTPX without network I/O.

用同一套解释器、依赖和脚本分别测量两版源码。例子::

    PYTHONPATH=src python benchmarks/context.py
    PYTHONPATH=src python benchmarks/context.py --lifecycle
    PYTHONPATH=src python benchmarks/context.py --runtime
    PYTHONPATH=src python benchmarks/context.py --client
    PYTHONPATH=src python benchmarks/context.py --web --profile
    PYTHONPATH=../baseline/src python benchmarks/context.py --web

每项预热一轮，取五轮中位数。生命周期每次构造新实例，其余项目复用同一张运行中的图。
"""

import argparse
import asyncio
import cProfile
import gc
import pstats
import statistics
import tracemalloc
from collections.abc import Awaitable, Callable
from time import perf_counter
from typing import Annotated, Any

from canary_framework import Canary, dep

type Work = Callable[[], Awaitable[None]]


async def compare(cases: dict[str, Work], count: int, profile: bool = False) -> None:
    """Alternate order between rounds. Never use instrumented times as benchmarks."""
    for run in cases.values():
        for _ in range(count):
            await run()
    if profile:
        for label, run in cases.items():
            print(f"\n{label} ({count} iterations)")
            with cProfile.Profile() as profiler:
                for _ in range(count):
                    await run()
            stats = pstats.Stats(profiler).strip_dirs()
            stats.sort_stats("cumulative").print_stats(20)
            stats.sort_stats("time").print_stats(12)
        return

    samples: dict[str, list[float]] = {label: [] for label in cases}
    for index in range(5):
        for label in reversed(cases) if index % 2 else cases:
            run = cases[label]
            started = perf_counter()
            for _ in range(count):
                await run()
            samples[label].append((perf_counter() - started) * 1_000_000 / count)
    for label, values in samples.items():
        print(f"{label:28s} {statistics.median(values):6.2f} µs", flush=True)


async def measure(label: str, run: Work, count: int = 15_000) -> None:
    await compare({label: run}, count)


def chain(size: int) -> Canary:
    root: type[Canary] = Canary
    for i in range(1, size):
        root = type(f"Node{i}", (Canary,), {"dependency": dep(root)})

    return root()


async def admission(size: int) -> None:
    from canary_framework import Context

    async with chain(size) as unit:

        async def execute() -> None:
            async with Context(unit):
                pass

        await measure(f"Context / {size} units", execute)


async def cycles(unit: Canary, label: str, count: int) -> None:
    """Time fresh roots. Initialization includes planning and the init barrier."""
    cls = type(unit)
    samples: list[tuple[float, ...]] = []
    for _ in range(6):
        totals = [0.0] * 4
        for _ in range(count):
            begin = perf_counter()
            root = cls()
            await root.init()
            initialized = perf_counter()
            await root.start()
            ready = perf_counter()
            await root.stop()
            end = perf_counter()
            totals[0] += initialized - begin
            totals[1] += ready - initialized
            totals[2] += end - ready
            totals[3] += end - begin
        samples.append(tuple(total * 1e6 / count for total in totals))
    times = [statistics.median(column) for column in zip(*samples[1:], strict=True)]
    print(label, "init/start/stop/total (µs)", *(round(t, 2) for t in times))


async def planning(size: int) -> None:
    """Measure the compiler alone. Count tasks and trace allocations in a separate pass."""
    from canary_framework import scope_of, start
    from canary_framework.core.flow.graph import compile_plan

    root = chain(size)
    scope = scope_of(root)
    samples = []
    for _ in range(6):
        count = max(10, 5000 // size)
        begin = perf_counter()
        for _ in range(count):
            compile_plan(type(root), scope.resolve, start)
        samples.append((perf_counter() - begin) * 1e6 / count)

    loop = asyncio.get_running_loop()
    tasks = 0

    def factory(loop: asyncio.AbstractEventLoop, coro: Any, **kwargs: Any) -> asyncio.Task[Any]:
        nonlocal tasks
        tasks += 1
        return asyncio.Task(coro, loop=loop, **kwargs)

    gc.collect()
    previous = loop.get_task_factory()
    loop.set_task_factory(factory)
    tracemalloc.start()
    try:
        async with root:
            pass
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
        loop.set_task_factory(previous)
    print(
        f"{size} units: plan {statistics.median(samples[1:]):.2f} µs, "
        f"lifetime {tasks} tasks, {peak / 1024:.1f} KiB peak"
    )


async def runtime() -> None:
    """Separate the cost of keeping a task alive from the cost of admitting work."""
    from canary_framework import Context, Running, entry_of, start

    class Worker(Canary):
        @start
        def launch(self) -> Running:
            return Running(asyncio.Event().wait())

    unit = Worker()
    await cycles(unit, "cycle / 1 running task", 3000)
    async with unit:
        entry = entry_of(unit)

        async def execute() -> None:
            async with Context(unit):
                pass

        async def budgeted() -> None:
            async with Context(unit, budget=10) as ctx, ctx.child(budget=1) as child:
                child.remaining()

        await measure("Context / running task", execute)
        await measure("budget / parent + child", budgeted)
        assert not entry.done()
    assert entry.done()


async def web(profile: bool = False) -> None:
    from canary_framework.web.asgi import Application
    from canary_framework.web.asgi.app import App, Inject, Monitor, Response, get

    async def number() -> int:
        return 7

    async def native(scope: Any, receive: Any, send: Any) -> None:
        assert scope["method"] == "GET" and scope["path"] == "/"
        body = b"hello"
        headers = [
            (b"content-type", b"application/octet-stream"),
            (b"content-length", str(len(body)).encode("ascii")),
        ]
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        await send({"type": "http.response.body", "body": body})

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
        else:
            assert message["body"] == b"hello"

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
        await compare(
            {
                "native ASGI": request(native),
                "plain": request(app),
                "two inputs, one provider": request(app, "/dep"),
                "external Monitor": request(monitor.wrap(app)),
            },
            15_000,
            profile,
        )


async def outbound(profile: bool = False) -> None:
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
            await compare({"HTTPX": raw, "Client": managed}, 3000, profile)
        async with Context(downstream, budget=300) as job:
            job.bind(REQUEST_ID, "id")
            check = await downstream.http.get("/")
            assert check.request.headers["X-Request-ID"] == "id"
            assert 0 < int(check.request.headers["X-Canary-Budget-Ms"]) <= 300_000
            await compare({"Client / ID + budget": forward}, 3000, profile)


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--web", action="store_true", help="only measure ASGI calls")
    group.add_argument("--client", action="store_true", help="only measure outbound calls")
    group.add_argument(
        "--lifecycle", action="store_true", help="measure compilation and fresh lifetimes"
    )
    group.add_argument(
        "--runtime", action="store_true", help="measure managed work and child budgets"
    )
    parser.add_argument(
        "--profile", action="store_true", help="profile --web or --client with cProfile"
    )
    args = parser.parse_args()
    if args.profile and not (args.web or args.client):
        parser.error("--profile requires --web or --client")
    if args.lifecycle:
        for size, count in ((1, 3000), (100, 50), (1000, 5)):
            await planning(size)
            await cycles(chain(size), f"cycle / {size} units", count)
        return
    if args.runtime:
        await runtime()
        return
    if args.client:
        await outbound(args.profile)
        return
    if not args.web:
        for size in (1, 100, 1000):
            await admission(size)
    await web(args.profile)


if __name__ == "__main__":
    asyncio.run(main())
