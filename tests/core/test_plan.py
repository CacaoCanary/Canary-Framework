"""A fixed plan must account for every stage before any hook can run."""

import asyncio
from collections.abc import Iterator
from dataclasses import FrozenInstanceError
from types import MappingProxyType
from typing import Any

import pytest

import canary_framework
from canary_framework import (
    Canary,
    Context,
    DeclarationError,
    LifecycleError,
    Phase,
    Running,
    dep,
    entry_of,
    init,
    scope_of,
    start,
    stop,
)

pytestmark = pytest.mark.integration


def test_declarations_are_stable_and_observation_does_not_drive() -> None:
    for package in (canary_framework, canary_framework.core):
        for name in ("enter", "leave"):
            assert name not in package.__all__
            assert not hasattr(package, name)
    with pytest.raises(FrozenInstanceError):
        start.after = None  # type: ignore[misc]
    with pytest.raises(DeclarationError):
        Phase("")
    with pytest.raises(DeclarationError):
        Phase("bad", after="start")  # type: ignore[arg-type]
    with pytest.raises(DeclarationError):
        type("Bad", (Canary,), {}, target="start")
    with pytest.raises(DeclarationError):
        start(start(lambda: None))
    unit = Canary()
    assert not list(scope_of(unit).phase_results())
    assert not hasattr(scope_of(unit), "adopt")
    assert not hasattr(scope_of(unit), "instance")


async def test_nested_target_and_wrapper_have_the_same_order_as_a_root() -> None:
    events: list[str] = []
    drain = Phase("drain")
    serve = Phase("serve", after=start, leave=drain)
    idle = Phase("optional", after=start)

    class Worker(Canary):
        @start
        def prepare(self) -> None:
            events.append("open")

        @idle
        def dormant(self) -> None:
            pytest.fail("unused hook activated")

        @drain
        def flush(self) -> None:
            events.append("flushed")

        @stop
        def close(self) -> None:
            events.append("closed")

    class Daemon(Canary, target=serve):
        worker = dep(Worker)

        @serve
        def accept(self) -> None:
            events.append("accept")

        @drain
        def refuse(self) -> None:
            events.append("refuse")
            assert entry_of(self.worker).done()

    class Inherited(Daemon): ...

    class Host(Canary):
        daemon = dep(Inherited)

    for unit in (Daemon(), Host()):
        events.clear()
        async with unit:
            assert scope_of(unit).root is unit
            assert scope_of(unit).ready
            with pytest.raises(LifecycleError):
                await unit.__aenter__()
            assert events == ["open", "accept"]
        assert events == ["open", "accept", "refuse", "flushed", "closed"]


async def test_replacement_selects_the_deepest_target_under_its_original_key() -> None:
    warm = Phase("warm", after=start)
    online = Phase("online", after=warm)
    events: list[str] = []

    class Store(Canary): ...

    class Fake(Store, target=online):
        @online
        def publish(self) -> None:
            events.append("online")

    class Root(Canary, target=warm):
        store = dep(Store)

        @warm
        def prepare(self) -> None:
            events.append("warm")

    root = Root()
    scope = scope_of(root)
    fake = Fake()
    scope.provide(Store, fake)
    with pytest.raises(LifecycleError, match="two keys"):
        scope.provide(Fake, fake)
    with pytest.raises(LifecycleError):
        scope.provide(Store, Fake())
    assert Store not in scope.instances
    async with root:
        with pytest.raises(LifecycleError):
            await fake.stop()
        assert events == ["warm", "online"]
        assert entry_of(fake, online).done()
        assert scope.key_of(fake) is Store
        assert scope.resolve(Store) is Fake
        assert not scope.entered(Phase("online"))
        assert Canary not in scope.instances
        with pytest.raises(LifecycleError):
            scope.provide(Canary, Canary())


async def test_incomparable_targets_are_rejected_before_acquisition() -> None:
    left = Phase("left", after=start)
    right = Phase("right", after=start)

    class Left(Canary, target=left): ...

    class Root(Canary, target=right):
        node = dep(Left)

        @init
        def early(self) -> None:
            pytest.fail("incompatible targets reached a hook")

    root = Root()
    with pytest.raises(DeclarationError, match="incompatible"):
        await root.init()
    assert not scope_of(root).graph


async def test_conflicting_identity_cycle_and_exit_collisions() -> None:
    cycle = Phase("cycle", after=start)
    object.__setattr__(cycle, "after", cycle)
    for phase in (
        cycle,
        Phase("start"),
        Phase("publish", after=start, leave=stop),
        Phase("late", after=stop),
        Phase("invalid", after=start, leave=Phase("nested", after=start)),
        stop,
    ):

        class Bad(Canary, target=phase):
            @init
            def touched(self) -> None:
                pytest.fail("declaration validation ran too late")

        with pytest.raises(DeclarationError):
            await Bad().init()

    class Impostor(Canary):
        @Phase("start")
        def open(self) -> None:
            pytest.fail("forged phase entered")

    with pytest.raises(DeclarationError, match="conflicting"):
        await Impostor().init()


async def test_close_during_publish_waits_for_acquisition_and_joins_work() -> None:
    pause, release, running = asyncio.Event(), asyncio.Event(), asyncio.Event()
    drain = Phase("drain")
    serve = Phase("serve", after=start, leave=drain)
    log: list[str] = []

    class Service(Canary, target=serve):
        @serve
        async def publish(self) -> Running:
            pause.set()
            await release.wait()
            assert not log
            task = asyncio.create_task(self.work())
            await running.wait()
            return Running(task)

        async def work(self) -> None:
            try:
                running.set()
                await asyncio.Event().wait()
            finally:
                log.append("joined")

        @drain
        def withdraw(self) -> None:
            log.append("drain")

        @stop
        def close(self) -> None:
            log.append("stop")

    async with asyncio.timeout(2):
        service = Service()
        await service.init()
        opening = asyncio.create_task(service.start())
        await pause.wait()
        assert not scope_of(service).ready
        other = asyncio.create_task(service.start())
        await asyncio.sleep(0)
        other.cancel()
        with pytest.raises(asyncio.CancelledError):
            await other
        closing = asyncio.create_task(service.stop())
        await asyncio.sleep(0)
        assert not closing.done()
        with pytest.raises(LifecycleError):
            async with Context(service):
                pytest.fail("premature admission")
        release.set()
        await asyncio.gather(opening, closing)
    assert log == ["drain", "joined", "stop"]
    with pytest.raises(LifecycleError):
        await service.start()


async def test_indirect_prerequisite_ending_aborts_startup() -> None:
    warm = Phase("warm", after=start)
    live = Phase("live", after=warm)
    ended = asyncio.Event()

    class Worker(Canary):
        @start
        def launch(self) -> Running:
            return Running(ended.wait())

    class Service(Canary, target=live):
        worker = dep(Worker)

        @warm
        async def prepare(self) -> None:
            ended.set()
            await entry_of(self.worker).wait()

        @live
        def publish(self) -> None:
            pytest.fail("the worker stopped during warmup")

    with pytest.raises(LifecycleError, match="ended"):
        async with Service():
            pytest.fail("the worker is gone")


async def test_hook_cannot_wait_for_its_own_lifecycle() -> None:
    class Service(Canary):
        @start
        async def begin(self) -> None:
            with pytest.raises(LifecycleError):
                await self.start()
            with pytest.raises(LifecycleError):
                await asyncio.create_task(self.stop())

        @stop
        async def finish(self) -> None:
            with pytest.raises(LifecycleError):
                await self.stop()

    async with asyncio.timeout(2), Service():
        pass


async def test_wide_graph_visits_each_reverse_edge_once() -> None:
    """Instrument only the compiled reverse edges, independent of machine speed."""
    visits = 0

    class Edges(tuple[type, ...]):
        def __iter__(self) -> Iterator[type]:
            nonlocal visits
            for key in super().__iter__():
                visits += 1
                yield key

    class Pool(Canary): ...

    clients: dict[str, Any] = {}
    for i in range(256):
        client = type(f"Client{i}", (Canary,), {"pool": dep(Pool)})
        clients[f"c{i}"] = dep(client)
    root = type("Root", (Canary,), clients)()
    async with root:
        scope = scope_of(root)
        plan = scope._plan
        assert plan is not None
        scope._plan = plan._replace(
            dependents=MappingProxyType(
                {key: Edges(users) for key, users in plan.dependents.items()}
            )
        )
    assert visits == 512


async def test_deep_phase_chain_is_iterative() -> None:
    target = start
    for i in range(1500):
        target = Phase(f"level{i}", after=target)

    class Root(Canary, target=target): ...

    async with Root() as unit:
        assert entry_of(unit, target).done()


@pytest.mark.parametrize("eager", [False, True])
async def test_start_observers_see_failure_after_partial_target_unwinds(eager: bool) -> None:
    withdraw = Phase("withdraw")
    publish = Phase("publish", after=start, leave=withdraw)
    entering, fail, cleaning, finish = (asyncio.Event() for _ in range(4))
    events: list[str] = []

    class Registry(Canary, target=publish):
        @publish
        async def register(self) -> None:
            entering.set()
            await fail.wait()
            raise ConnectionError("registry unavailable")

        @withdraw
        async def unregister(self) -> None:
            cleaning.set()
            await finish.wait()
            events.append("withdraw")

        @stop
        def release(self) -> None:
            events.append("registry")

    class Root(Canary):
        registry = dep(Registry)

        @withdraw
        def unexpected(self) -> None:
            pytest.fail("root never began publishing")

        @stop
        def release(self) -> None:
            events.append("root")

    loop = asyncio.get_running_loop()
    previous = loop.get_task_factory()
    if eager:
        loop.set_task_factory(asyncio.eager_task_factory)
    try:
        async with asyncio.timeout(2):
            root = Root()
            await root.init()
            first = asyncio.create_task(root.start())
            await entering.wait()
            second = asyncio.create_task(root.start())
            await asyncio.sleep(0)
            fail.set()
            await cleaning.wait()
            await asyncio.sleep(0)
            assert not first.done() and not second.done()
            finish.set()
            for task in (first, second):
                with pytest.raises(ConnectionError, match="registry unavailable"):
                    await task
    finally:
        loop.set_task_factory(previous)
    assert events == ["withdraw", "root", "registry"]


async def test_root_override_cleanup_on_failed_start_preserves_original_exception() -> None:
    events: list[str] = []

    class Host(Canary):
        @start
        def acquire(self) -> None:
            raise ValueError("open")

        @stop
        def release(self) -> None:
            events.append("release")

        async def stop(self) -> None:
            await super().stop()
            events.append("host")
            raise OSError("host cleanup")

    with pytest.raises(ValueError, match="open") as error:
        async with Host():
            pytest.fail("startup failed")
    assert events == ["release", "host"]
    assert "host cleanup" in error.value.__notes__[0]


async def test_a_failed_leaf_does_not_rethrow_through_each_blocked_user() -> None:
    class Broken(Canary):
        @init
        def fail(self) -> None:
            raise ValueError("leaf")

    root: type[Canary] = Broken
    for i in range(100):
        root = type(f"Wrapper{i}", (Canary,), {"child": dep(root)})
    instance = root()
    with pytest.raises(ValueError, match="leaf") as caught:
        await instance.init()
    results = [data["enter_result"] for _, _, data in scope_of(instance).phase_results()]
    assert results.count("failed") == 1
    assert results.count("blocked") == 100
    assert sum(frame.name == "_step" for frame in caught.traceback) == 1


@pytest.mark.parametrize("ongoing", [False, True])
async def test_self_cancelled_exit_cannot_skip_join_or_release_a_dependency_early(
    ongoing: bool,
) -> None:
    events: list[str] = []
    withdraw = Phase("withdraw")
    publish = Phase("publish", after=start, leave=withdraw)

    class Pool(Canary):
        @withdraw
        async def unregister(self) -> None:
            await asyncio.sleep(0)
            events.append("unregister")

        @stop
        def close(self) -> None:
            events.append("close")

    class Host(Canary, target=publish):
        pool = dep(Pool)

        @publish
        def register(self) -> Running | None:
            return Running(self.work()) if ongoing else None

        async def work(self) -> None:
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)
                events.append("joined")

        @withdraw
        def cancel(self) -> None:
            task = asyncio.current_task()
            assert task is not None
            task.cancel()

    async with asyncio.timeout(2), Host() as root:
        pass
    assert events == (["joined"] if ongoing else []) + ["unregister", "close"]
    phases = {phase: data for key, phase, data in scope_of(root).phase_results() if key is Host}
    assert phases["publish"]["leave_result"] == "cancelled"
