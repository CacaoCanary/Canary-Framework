"""执行上下文的隔离、资源归属、并发排空与依赖图。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager, nullcontext
from contextvars import ContextVar

import pytest

from canary_framework import (
    Canary,
    Context,
    Key,
    LifecycleError,
    dep,
    scope_of,
    start,
    stop,
)
from canary_framework.core.graph.progress import Users
from canary_framework.test import running, unit

pytestmark = pytest.mark.integration


class Database(Canary):
    @start
    def connect(self) -> None:
        self.online = True

    @stop
    def close(self) -> None:
        self.online = False


class Worker(Canary):
    db = dep(Database)


class Api(Canary):
    worker = dep(Worker)


async def test_binding_identity_shadowing_isolation_and_restore() -> None:
    key, other = Key[str | None](), Key[str]()
    assert Context.current() is None
    async with Context() as root:
        root.bind(key, "outer")
        assert root.get(other) is None
        async with root.child() as child:
            assert child.get(key) == "outer"
            child.bind(key, None)
            assert child.get(key) is None
            async with Context() as independent:
                assert independent.get(key) is None
                independent.bind(other, "isolated")
            assert Context.current() is child
        assert Context.current() is root
        assert root.get(key) == "outer"
    assert Context.current() is None
    with pytest.raises(LifecycleError):
        root.get(key)
    with pytest.raises(LifecycleError):
        root.child()
    with pytest.raises(LifecycleError):
        async with root:
            pytest.fail("reused")


async def test_sibling_tasks_and_sync_readers_are_isolated() -> None:
    key = Key[int]()
    ready = asyncio.Barrier(12)

    async def one(parent: Context, i: int) -> None:
        assert Context.current() is parent
        with pytest.raises(LifecycleError):
            parent.bind(key, i)
        async with parent.child() as child:
            assert child.get(key) == -1
            child.bind(key, i)
            await ready.wait()
            assert child.get(key) == i
            assert await asyncio.to_thread(Context.current) is child
        assert Context.current() is parent

    async with Context() as root:
        root.bind(key, -1)
        await asyncio.gather(*(one(root, i) for i in range(12)))
        assert root.get(key) == -1


async def test_copying_a_contextvar_does_not_keep_an_execution_alive() -> None:
    finish = asyncio.Event()

    async def later(child: Context) -> None:
        await finish.wait()
        assert Context.current() is None
        with pytest.raises(LifecycleError):
            async with child:
                pytest.fail("child started after its parent closed")

    async with Context() as ctx:
        task = asyncio.create_task(later(ctx.child()))
    finish.set()
    await task


async def test_original_error_survives_cleanup_and_suppression() -> None:
    seen: list[str] = []

    @contextmanager
    def outer() -> Iterator[None]:
        try:
            yield
        except ValueError as exc:
            seen.append(str(exc))  # 故意吞掉异常

    @asynccontextmanager
    async def inner() -> AsyncIterator[int]:
        try:
            yield 3
        finally:
            seen.append("inner")
            raise RuntimeError("release")

    async def fail_body() -> None:
        async with Context() as ctx:
            await ctx.enter(outer())
            assert await ctx.enter(inner()) == 3
            raise ValueError("body")

    with pytest.raises(ValueError, match="body") as caught:
        await fail_body()
    assert "release" in caught.value.__notes__[0]
    assert seen == ["inner", "body"]


async def test_commit_failure_reaches_outer_manager_in_the_same_task() -> None:
    seen: list[str] = []
    local = ContextVar[str]("local")

    @asynccontextmanager
    async def borrow() -> AsyncIterator[None]:
        token = local.set("inside")
        try:
            yield
        except RuntimeError as exc:
            seen.append(str(exc))
            raise
        finally:
            local.reset(token)

    @contextmanager
    def commit() -> Iterator[None]:
        yield
        raise RuntimeError("commit failed")

    async def fail_commit() -> None:
        async with Context() as ctx:
            await ctx.enter(borrow())
            assert local.get() == "inside"
            await ctx.enter(commit())

    with pytest.raises(RuntimeError, match="commit failed"):
        await fail_commit()
    assert local.get(None) is None
    assert seen == ["commit failed"]


async def test_only_running_units_accept_work_and_shared_units_are_not_resources() -> None:
    db = Database()
    with pytest.raises(LifecycleError):
        async with Context(db):
            pytest.fail("not initialized")
    await db.init()
    with pytest.raises(LifecycleError):
        async with Context(db):
            pytest.fail("not started")
    async with db, Context(db) as ctx:
        with pytest.raises(LifecycleError):
            await ctx.enter(Database())
        with pytest.raises(LifecycleError):
            await ctx.enter(db)
        with pytest.raises(LifecycleError):
            await ctx.enter(ctx.child())
        assert db.online
    with pytest.raises(LifecycleError):
        async with Context(db):
            pytest.fail("stopped")


async def test_child_drain_keeps_parent_resources_even_if_parent_cancelled() -> None:
    entered, done = asyncio.Event(), asyncio.Event()
    log: list[str] = []

    @contextmanager
    def handle() -> Iterator[None]:
        try:
            yield
        except asyncio.CancelledError:
            log.append("rollback")
            raise

    async def consumer(parent: Context) -> None:
        async with parent.child():
            entered.set()
            await done.wait()
            log.append("child")

    async def run() -> None:
        async with Context() as ctx:
            await ctx.enter(handle())
            child = asyncio.create_task(consumer(ctx))
            await entered.wait()
        await child

    task = asyncio.create_task(run())
    await entered.wait()
    await asyncio.sleep(0)
    task.cancel("cancel during drain")
    await asyncio.sleep(0)
    assert not task.done() and not log
    done.set()
    with pytest.raises(asyncio.CancelledError, match="cancel during drain"):
        await task
    assert log == ["child", "rollback"]


async def test_stop_waits_for_every_execution_and_cleanup() -> None:
    class Fake(Worker):
        pass

    draining = asyncio.Event()

    class ObservedUsers(Users):
        async def wait(self) -> None:
            draining.set()
            await super().wait()

    async with running(Api, {Worker: Fake()}) as app:
        owner = unit(app, Worker)
        db = owner.db
        scope = scope_of(app)
        scope._users[Worker] = ObservedUsers()
        async with Context(owner) as ctx:
            await ctx.enter(nullcontext())
            async with Context(owner):
                shutdown = asyncio.create_task(app.stop())
                await asyncio.wait_for(draining.wait(), 2)
                assert scope.closing and not scope.accepting(owner)
                with pytest.raises(LifecycleError, match="stopping"):
                    async with Context(owner):
                        pytest.fail("new work during shutdown")
                async with ctx.child():
                    assert db.online
            await asyncio.sleep(0)
            assert not shutdown.done() and db.online
        await shutdown
        assert not db.online
        with pytest.raises(LifecycleError):
            await app.start()


async def test_cancelling_one_stop_does_not_lose_a_concurrent_stop() -> None:
    async with Worker() as worker:
        async with Context(worker):
            first = asyncio.create_task(worker.stop())
            await asyncio.sleep(0)
            second = asyncio.create_task(worker.stop())
            await asyncio.sleep(0)
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            assert not second.done() and worker.db.online
        await second
        assert not worker.db.online


async def test_cancellation_keeps_graph_alive_through_async_finally() -> None:
    started, cleanup, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    @asynccontextmanager
    async def connection() -> AsyncIterator[None]:
        try:
            yield
        finally:
            cleanup.set()
            await release.wait()

    async def job(worker: Worker) -> None:
        async with Context(worker) as ctx:
            await ctx.enter(connection())
            started.set()
            await asyncio.Event().wait()

    async with Worker() as worker:
        task = asyncio.create_task(job(worker))
        await started.wait()
        stopping = asyncio.create_task(worker.stop())
        task.cancel("job")
        await cleanup.wait()
        assert worker.db.online and not stopping.done()
        release.set()
        with pytest.raises(asyncio.CancelledError, match="job"):
            await task
        await stopping
        assert not worker.db.online


async def test_stop_cannot_wait_for_itself_even_through_a_dependency_or_nested_root() -> None:
    async with (
        asyncio.timeout(2),
        Api() as app,
        Context() as root,
        Context(app.worker),
        root.child(),
    ):
        with pytest.raises(LifecycleError, match="own Context"):
            await app.stop()
        for owner in (app.worker, app.worker.db):
            with pytest.raises(LifecycleError, match="root"):
                await owner.stop()
        async with Worker() as other:
            await other.stop()
        assert app.worker.db.online


async def test_a_use_does_not_pin_unrelated_roots() -> None:
    class Other(Canary):
        db = dep(Database)

    worker, other = Worker(), Other()
    async with worker, other, Context(worker):
        assert worker.db is not other.db
        await other.stop()
        assert worker.db.online
    assert not worker.db.online


async def test_drain_is_irreversible_for_both_borrower_and_host() -> None:
    async with asyncio.timeout(2), Worker() as worker:
        async with Context(worker):
            stop_task = asyncio.create_task(worker.stop())
            await asyncio.sleep(0)
            with pytest.raises(LifecycleError):
                await worker.start()
            with pytest.raises(LifecycleError):
                await asyncio.create_task(worker.start())
            with pytest.raises(LifecycleError, match="own Context"):
                await worker.stop()
        await stop_task
        assert not worker.db.online


async def test_child_can_hold_another_unit_and_neither_unit_can_stop_itself() -> None:
    async def use_both(root: Context) -> None:
        async with root.child(other) as child:
            with pytest.raises(LifecycleError):
                await asyncio.to_thread(child.bind, Key[int](), 1)
            for owner in (worker, other):
                with pytest.raises(LifecycleError, match="own Context"):
                    await owner.stop()

    async with asyncio.timeout(2), Worker() as worker, Worker() as other, Context(worker) as root:
        await asyncio.create_task(use_both(root))


async def test_closing_out_of_order_does_not_corrupt_the_current_context() -> None:
    async with Context() as parent:
        async with parent.child() as child:
            with pytest.raises(LifecycleError, match="reverse order"):
                await parent.__aexit__(None, None, None)
            assert Context.current() is child
        assert Context.current() is parent


async def test_interrupted_exit_stays_on_owner_is_not_replayed_and_reaches_outer_resource() -> None:
    events: list[str] = []
    entered = asyncio.Event()

    @contextmanager
    def transaction() -> Iterator[None]:
        try:
            yield
        except asyncio.CancelledError:
            events.append("rollback")
            raise

    @asynccontextmanager
    async def lease() -> AsyncIterator[None]:
        owner = asyncio.current_task()
        yield
        assert asyncio.current_task() is owner
        events.append("exit")
        entered.set()
        await asyncio.Event().wait()

    async def request() -> None:
        async with Context() as ctx:
            await ctx.enter(transaction())
            await ctx.enter(lease())

    async with asyncio.timeout(2):
        task = asyncio.create_task(request())
        await entered.wait()
        task.cancel("interrupt")
        with pytest.raises(asyncio.CancelledError, match="interrupt") as caught:
            await task
        assert "exit not retried" in caught.value.__notes__[0]
        assert events == ["exit", "rollback"]
