"""只有根能停止，所有使用者先于其依赖退出。"""

from __future__ import annotations

import asyncio

import pytest

from canary_framework import (
    Canary,
    CircularDependencyError,
    Context,
    LifecycleError,
    dep,
    init,
    scope_of,
    start,
    stop,
)

pytestmark = pytest.mark.functional


def tracked(name: str, log: list[str], *deps: type[Canary]) -> type[Canary]:
    """A unit that records its start and stop, depending on *deps*."""

    def on_start(self: Canary) -> None:
        log.append(f"{name}.start")

    def on_stop(self: Canary) -> None:
        log.append(f"{name}.stop")

    namespace: dict[str, object] = {f"d{i}": dep(d) for i, d in enumerate(deps)}
    namespace["on_start"] = start(on_start)
    namespace["on_stop"] = stop(on_stop)
    return type(name, (Canary,), namespace)


async def test_stopping_the_root_reclaims_the_whole_graph_in_reverse() -> None:
    log: list[str] = []
    config = tracked("config", log)
    database = tracked("database", log, config)
    service = tracked("service", log, database)

    root = service()
    async with root:
        log.clear()

    assert log == ["service.stop", "database.stop", "config.stop"]


async def test_only_the_root_can_drive_a_shared_graph() -> None:
    log: list[str] = []
    shared = tracked("shared", log)
    left = tracked("left", log, shared)
    right = tracked("right", log, shared)
    root = tracked("root", log, left, right)()
    await root.init()
    child: Canary = root.d0  # type: ignore[attr-defined]
    for action in (child.init, child.start, child.stop, child.__aenter__):
        with pytest.raises(LifecycleError, match="root"):
            await action()
    assert not log
    await root.start()
    assert log.count("shared.start") == 1
    log.clear()
    results = await asyncio.gather(child.stop(), root.stop(), root.stop(), return_exceptions=True)
    assert isinstance(results[0], LifecycleError)
    assert list(results[1:]) == [None, None]
    assert log[0] == "root.stop" and log[-1] == "shared.stop"
    assert sorted(log[1:-1]) == ["left.stop", "right.stop"]


async def test_a_dependency_type_can_be_the_root_of_a_fresh_graph() -> None:
    log: list[str] = []
    config = tracked("config", log)
    database = tracked("database", log, config)
    service = tracked("service", log, database)
    async with service() as root, database() as independent:
        assert independent is not root.d0  # type: ignore[attr-defined]
        log.clear()
        await independent.stop()
        assert log == ["database.stop", "config.stop"]
    assert log[2:] == ["service.stop", "database.stop", "config.stop"]


async def test_independent_units_stop_concurrently() -> None:
    entered: dict[str, asyncio.Event] = {"left": asyncio.Event(), "right": asyncio.Event()}

    def stops_with(me: str, other: str) -> type[Canary]:
        async def on_stop(self: Canary) -> None:
            entered[me].set()
            await entered[other].wait()  # 串行回收时这里会永远等下去

        return type(me, (Canary,), {"on_stop": stop(on_stop)})

    left, right = stops_with("left", "right"), stops_with("right", "left")

    class Root(Canary):
        left_unit = dep(left)
        right_unit = dep(right)

    async with asyncio.timeout(1):
        async with Root():
            pass


async def test_a_provided_substitute_is_started_and_stopped_under_the_type_it_replaces() -> None:
    log: list[str] = []
    config = tracked("config", log)
    database = tracked("database", log, config)
    service = tracked("service", log, database)
    fake_database = type("FakeDatabase", (database,), {})

    root = service()
    substitute = fake_database()
    scope_of(root).provide(database, substitute)
    await root.init()
    with pytest.raises(LifecycleError):
        await substitute.start()
    await root.start()
    assert database in scope_of(root).entered(start)
    await root.stop()
    assert not scope_of(root).entered(start)


async def test_a_cycle_is_reported_before_any_hook_runs() -> None:
    log: list[str] = []

    class Innocent(Canary):
        @init
        def load(self) -> None:
            log.append("innocent.init")

    class A(Canary): ...

    class B(Canary):
        a = dep(A)

    A.b = dep(B)  # type: ignore[attr-defined]

    class Root(Canary):
        innocent = dep(Innocent)
        a = dep(A)

    with pytest.raises(CircularDependencyError, match="Root -> A -> B -> A"):
        await Root().init()
    assert log == []


async def test_a_missing_predecessor_is_reported_before_any_hook_runs() -> None:
    log: list[str] = []
    config = tracked("config", log)
    service = tracked("service", log, config)

    root = service()
    scope = scope_of(root)
    with pytest.raises(LifecycleError):
        _ = root.d0  # type: ignore[attr-defined]
    assert config not in scope.instances
    with pytest.raises(LifecycleError, match="@init has not run"):
        await root.start()
    assert log == [], "config did not start while service could not"


def failing(name: str, log: list[str], *deps: type[Canary]) -> type[Canary]:
    """A unit whose @start fails after recording itself."""

    def on_start(self: Canary) -> None:
        log.append(f"{name}.start")
        raise RuntimeError(f"{name} failed")

    def on_stop(self: Canary) -> None:
        log.append(f"{name}.stop")

    namespace: dict[str, object] = {f"d{i}": dep(d) for i, d in enumerate(deps)}
    namespace["on_start"] = start(on_start)
    namespace["on_stop"] = stop(on_stop)
    return type(name, (Canary,), namespace)


async def test_a_failed_start_releases_itself_then_what_its_users_acquired() -> None:
    log: list[str] = []
    c = tracked("c", log)
    a = tracked("a", log, c)
    b = failing("b", log, c)
    x = tracked("x", log, a, b)

    root = x()
    await root.init()
    with pytest.raises(RuntimeError, match="b failed"):
        await root.start()

    assert log[:3] == ["c.start", "a.start", "b.start"]
    assert sorted(log[3:-1]) == ["a.stop", "b.stop"]
    assert log[-1] == "c.stop"
    assert not scope_of(root).entered(start), "nothing is left running"


async def test_a_sibling_still_starting_finishes_before_it_is_released() -> None:
    log: list[str] = []

    class Slow(Canary):
        @start
        async def connect(self) -> None:
            log.append("slow.start")
            await asyncio.sleep(0.01)
            log.append("slow.started")

        @stop
        def close(self) -> None:
            log.append("slow.stop")

    broken = failing("broken", log)

    class Root(Canary):
        slow = dep(Slow)
        other = dep(broken)

    root = Root()
    await root.init()
    with pytest.raises(RuntimeError, match="broken failed"):
        await root.start()

    assert "slow.started" in log, "the sibling was not cancelled halfway"
    assert log.index("slow.started") < log.index("slow.stop")


async def test_a_cancelled_start_releases_what_it_acquired() -> None:
    log: list[str] = []
    gate = asyncio.Event()

    class Fast(Canary):
        @start
        def connect(self) -> None:
            log.append("fast.start")

        @stop
        def close(self) -> None:
            log.append("fast.stop")

    class Hanging(Canary):
        fast = dep(Fast)

        @start
        async def connect(self) -> None:
            log.append("hanging.start")
            gate.set()
            await asyncio.Event().wait()

        @stop
        def close(self) -> None:
            log.append("hanging.stop")

    root = Hanging()
    await root.init()
    starting = asyncio.create_task(root.start())
    await gate.wait()
    starting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await starting

    assert log == ["fast.start", "hanging.start", "hanging.stop", "fast.stop"]


async def test_a_partial_phase_is_released_on_failure() -> None:
    from canary_framework import Phase

    rollback = Phase("rollback")
    migrate = Phase("migrate", after=start, leave=rollback)
    log: list[str] = []

    class Schema(Canary):
        @migrate
        def apply(self) -> None:
            log.append("schema.migrate")

        @rollback
        def revert(self) -> None:
            log.append("schema.rollback")

    class Data(Canary, target=migrate):
        schema = dep(Schema)

        @migrate
        def apply(self) -> None:
            raise RuntimeError("data failed")

        @rollback
        def revert(self) -> None:
            log.append("data.rollback")

    root = Data()
    await root.init()
    with pytest.raises(RuntimeError, match="data failed"):
        await root.start()
    assert log == ["schema.migrate", "data.rollback", "schema.rollback"]


async def test_a_rollback_failure_during_cancellation_goes_to_the_loop_handler() -> None:
    reported: list[BaseException] = []
    loop = asyncio.get_running_loop()
    loop.set_exception_handler(lambda _loop, context: reported.append(context["exception"]))
    gate = asyncio.Event()

    class Leaky(Canary):
        @start
        def connect(self) -> None: ...

        @stop
        def close(self) -> None:
            raise RuntimeError("close failed")

    class Hanging(Canary):
        leaky = dep(Leaky)

        @start
        async def connect(self) -> None:
            gate.set()
            await asyncio.Event().wait()

    root = Hanging()
    await root.init()
    starting = asyncio.create_task(root.start())
    await gate.wait()
    starting.cancel()
    try:
        with pytest.raises(asyncio.CancelledError):
            await starting
    finally:
        loop.set_exception_handler(None)

    assert [str(exc) for exc in reported] == ["close failed"]


async def test_a_timeout_interrupts_a_hook_but_remaining_cleanup_continues() -> None:
    log: list[str] = []
    stuck = True

    class Config(Canary):
        @stop
        def close(self) -> None:
            log.append("config.stop")

    class Database(Canary):
        config = dep(Config)

        @stop
        async def close(self) -> None:
            log.append("database.stop")
            if stuck:
                await asyncio.Event().wait()

    class Service(Canary):
        database = dep(Database)

        @stop
        def close(self) -> None:
            log.append("service.stop")

    service = Service()
    await service.init()
    await service.start()
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.05):
            await service.stop()
    await service.stop()
    assert log == ["service.stop", "database.stop", "config.stop"]


@pytest.mark.parametrize("other_waiter", [True, False])
async def test_shutdown_errors_have_one_receiver_even_when_the_initiator_leaves(
    other_waiter: bool,
) -> None:
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()
    reports: list[BaseException] = []
    reported = asyncio.Event()
    failure = RuntimeError("close failed")

    def handle(_: object, record: dict[str, object]) -> None:
        error = record["exception"]
        assert isinstance(error, BaseException)
        reports.append(error)
        reported.set()

    class Pool(Canary):
        @stop
        def close(self) -> None:
            raise failure

    loop.set_exception_handler(handle)
    try:
        async with asyncio.timeout(2), Pool() as pool:
            async with Context(pool):
                first = asyncio.create_task(pool.stop())
                second = asyncio.create_task(pool.stop()) if other_waiter else None
                await asyncio.sleep(0)
                first.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await first
            if second is not None:
                with pytest.raises(ExceptionGroup) as caught:
                    await second
                assert caught.value.exceptions == (failure,)
                assert not reports
            else:
                await reported.wait()
                assert len(reports) == 1
                assert isinstance(reports[0], ExceptionGroup)
                assert reports[0].exceptions == (failure,)
            await pool.stop()
        assert len(reports) == int(not other_waiter)
    finally:
        loop.set_exception_handler(previous)
