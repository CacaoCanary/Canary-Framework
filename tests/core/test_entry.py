"""同一轮进入的就绪与结束，退出时释放资源。"""

import asyncio
import gc
import weakref

import pytest

from canary_framework import (
    Canary,
    Context,
    LifecycleError,
    Phase,
    Running,
    dep,
    entry_of,
    init,
    start,
    stop,
)

pytestmark = pytest.mark.integration


class Worker(Canary):
    @start
    def launch(self) -> Running:
        self.finish = asyncio.Event()
        return Running(self.finish.wait())


async def test_ready_does_not_wait_for_a_dependency_to_finish() -> None:
    class Root(Canary):
        worker = dep(Worker)

    root = Root()
    with pytest.raises(LifecycleError):
        entry_of(root)
    async with root:
        assert entry_of(root).done()
        await entry_of(root).wait()
        worker = entry_of(root.worker)
        assert not worker.done()
        async with Context(root.worker):
            root.worker.finish.set()
            await worker.wait()
            with pytest.raises(LifecycleError):
                async with Context(root.worker):
                    pytest.fail("a finished worker admitted new work")
        # 已经就绪的依赖者自行决定如何响应。
        async with Context(root):
            assert worker.done()
    with pytest.raises(LifecycleError):
        entry_of(root.worker)


async def test_waiters_share_the_result_but_not_cancellation_or_fresh_instances() -> None:
    unit = Worker()
    await unit.init()
    await asyncio.gather(unit.start(), unit.start())
    first, other = entry_of(unit), entry_of(unit)
    assert first is other is entry_of(unit)
    watcher = asyncio.create_task(first.wait())
    await asyncio.sleep(0)
    watcher.cancel()
    with pytest.raises(asyncio.CancelledError):
        await watcher
    assert not other.done()
    unit.finish.set()
    await other.wait()
    await unit.stop()

    async with Worker() as fresh:
        again = entry_of(fresh)
        await first.wait()
        assert first.done() and not again.done()
    with pytest.raises(asyncio.CancelledError):
        await again.wait()


async def test_concurrent_leave_does_not_erase_the_enter_result() -> None:
    began, ready = asyncio.Event(), asyncio.Event()

    class Slow(Canary):
        @start
        async def load(self) -> Running:
            began.set()
            await ready.wait()
            self.task = asyncio.create_task(asyncio.Event().wait())
            return Running(self.task)

    unit = Slow()
    await unit.init()
    entering = asyncio.create_task(unit.start())
    await began.wait()
    stopping = asyncio.create_task(unit.stop())
    await asyncio.sleep(0)
    ready.set()
    await stopping
    await entering
    with pytest.raises(LifecycleError):
        entry_of(unit)
    assert unit.task.cancelled()


async def test_first_exit_closes_admission_but_wait_collects_all_failures() -> None:
    first, last = asyncio.Event(), asyncio.Event()

    async def work(gate: asyncio.Event, message: str) -> None:
        await gate.wait()
        raise ValueError(message)

    class Service(Canary):
        @start
        def one(self) -> Running:
            self.first = asyncio.create_task(work(first, "one"))
            return Running(self.first)

        @start
        async def two(self) -> Running:
            return Running(work(last, "two"))

    async with Service() as unit:
        entry = entry_of(unit)
        first.set()
        await asyncio.wait([unit.first])
        assert not entry.done()
        with pytest.raises(LifecycleError):
            async with Context(unit):
                pytest.fail("a required task has stopped")
        last.set()
        for _ in range(2):
            with pytest.raises(ExceptionGroup) as caught:
                await entry.wait()
            assert [str(e) for e in caught.value.exceptions] == ["one", "two"]


async def test_cancelled_start_reaps_its_work_before_releasing_dependencies() -> None:
    began = asyncio.Event()
    events: list[str] = []

    class Resource(Canary):
        @stop
        def close(self) -> None:
            events.append("resource")

    class Consumer(Canary):
        resource = dep(Resource)

        @start
        def launch(self) -> Running:
            return Running(self.read())

        async def read(self) -> None:
            try:
                began.set()
                await asyncio.Event().wait()
            finally:
                events.append("read")

        @start
        async def handshake(self) -> None:
            await asyncio.Event().wait()

    unit = Consumer()
    await unit.init()
    task = asyncio.create_task(unit.start())
    await began.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert events == ["read", "resource"]


async def test_cancelling_shutdown_does_not_abandon_finalizers() -> None:
    finishing, release = asyncio.Event(), asyncio.Event()

    class Slow(Canary):
        @start
        def go(self) -> Running:
            return Running(self.work())

        async def work(self) -> None:
            try:
                await asyncio.Event().wait()
            finally:
                finishing.set()
                await release.wait()

    unit = Slow()
    await unit.init()
    await unit.start()
    entry = entry_of(unit)
    stopping = asyncio.create_task(unit.stop())
    await finishing.wait()
    stopping.cancel()
    await asyncio.sleep(0)
    assert not entry.done() and not stopping.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await stopping
    assert entry.done()
    with pytest.raises(LifecycleError):
        await unit.start()


async def test_custom_phase_has_its_own_entry() -> None:
    resign = Phase("resign")
    leader = Phase("leader", after=start, leave=resign)

    class Node(Canary, target=leader):
        @leader
        def elect(self) -> Running:
            return Running(asyncio.Event().wait())

    async with Node() as unit:
        current = entry_of(unit, leader)
        assert current is entry_of(unit, leader)
        assert not current.done() and entry_of(unit).done()
    assert current.done()
    with pytest.raises(LifecycleError):
        entry_of(unit, leader)


async def test_running_requires_an_owner_with_a_leave_phase() -> None:
    class Broken(Canary):
        @init
        def prepare(self) -> Running:
            return Running(asyncio.sleep(0))

    with pytest.raises(LifecycleError, match="leave phase"):
        await Broken().init()

    class Late(Canary):
        @stop
        def late(self) -> Running:
            self.task = asyncio.create_task(asyncio.sleep(10))
            return Running(self.task)

    async with asyncio.timeout(2):
        with pytest.raises(ExceptionGroup):
            async with Late() as late:
                pass
    assert late.task.cancelled()


async def test_task_cannot_wait_for_itself_or_stop_its_owner() -> None:
    go = asyncio.Event()

    class Unit(Canary):
        @start
        def launch(self) -> Running:
            return Running(self.work())

        async def work(self) -> None:
            await go.wait()
            with pytest.raises(LifecycleError):
                await entry_of(self).wait()
            with pytest.raises(LifecycleError):
                await self.stop()

    async with Unit() as unit:
        go.set()
        await asyncio.wait_for(entry_of(unit).wait(), 2)


async def test_startup_surfaces_a_dependency_failure_only_once() -> None:
    trigger = asyncio.Event()
    failure = ValueError("gone")

    class Listener(Canary):
        @start
        def serve(self) -> Running:
            self.task = asyncio.create_task(self.work())
            return Running(self.task)

        async def work(self) -> None:
            await trigger.wait()
            raise failure

    class Registration(Canary):
        listener = dep(Listener)

        @start
        async def register(self) -> None:
            trigger.set()
            await asyncio.wait([self.listener.task])

    with pytest.raises(ValueError, match="gone") as raised:
        async with Registration():
            pytest.fail("lost the listener while starting")
    assert raised.value is failure
    assert not getattr(failure, "__notes__", [])


async def test_hook_cannot_hand_its_own_task_to_the_phase() -> None:
    class Invalid(Canary):
        @start
        def go(self) -> Running:
            own = asyncio.current_task()
            assert own is not None
            return Running(own)

    with pytest.raises(LifecycleError, match="separate task"):
        async with Invalid():
            pytest.fail("cannot transfer the enter task")


async def test_a_retained_successful_result_does_not_pin_the_graph_via_hook_context() -> None:
    finish = asyncio.Event()

    class Unit(Canary):
        @start
        def run(self) -> Running:
            # The work itself does not capture this unit.
            return Running(finish.wait())

    async with Unit() as root:
        reference = weakref.ref(root)
        result = entry_of(root)
        finish.set()
        await result.wait()
    del root
    await asyncio.sleep(0)
    gc.collect()
    assert reference() is None
    assert result.done()
    await result.wait()


@pytest.mark.parametrize("use_task", [True, False])
async def test_running_is_an_exclusive_transfer_even_across_roots(use_task: bool) -> None:
    work = asyncio.Event().wait()
    shared = asyncio.create_task(work) if use_task else work

    class Service(Canary):
        @start
        def launch(self) -> Running:
            return Running(shared)

    class WrongPhase(Canary):
        @init
        def launch(self) -> Running:
            return Running(shared)

    class Alias(Canary):
        @start
        def launch(self) -> Running:
            return Running(work)

    async with Service() as first:
        entry = entry_of(first)
        for other in (Service(), WrongPhase(), Alias()):
            with pytest.raises(LifecycleError, match="already belongs"):
                async with other:
                    pytest.fail("a second phase took ownership")
            async with Context(first):
                assert not entry.done()
    assert entry.done()


async def test_repeated_transfer_during_one_phase_rolls_back_the_first_hook() -> None:
    task = asyncio.create_task(asyncio.Event().wait())

    class Twice(Canary):
        @start
        def first(self) -> Running:
            return Running(task)

        @start
        def again(self) -> Running:
            return Running(task)

    with pytest.raises(LifecycleError, match="already belongs"):
        async with Twice():
            pytest.fail("a second hook took ownership")
    assert task.cancelled()


async def test_started_external_coroutine_is_not_stolen_by_running() -> None:
    work = asyncio.Event().wait()
    external = asyncio.create_task(work)
    await asyncio.sleep(0)

    class Service(Canary):
        @start
        def run(self) -> Running:
            return Running(work)

    try:
        with pytest.raises(LifecycleError, match="fresh"):
            async with Service():
                pytest.fail("the external task is still using this coroutine")
        assert not external.done()
    finally:
        external.cancel()
        await asyncio.gather(external, return_exceptions=True)
