"""执行预算只描述剩余时间。取消策略和资源回收仍由各自的所有者决定。"""

import asyncio
import math
from collections.abc import Iterator
from contextlib import contextmanager

import pytest

from canary_framework import Canary, Context, LifecycleError

pytestmark = pytest.mark.integration


async def test_inheritance_uses_entry_time_and_never_extends_a_parent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()
    now = 100.0
    monkeypatch.setattr(loop, "time", lambda: now)
    root = Context(budget=10)
    now += 5
    async with root:
        assert root.deadline == 115 and root.remaining() == 10
        early = root.child(budget=2)
        now += 3
        async with early as child:
            assert child.deadline == 110 and child.remaining() == 2
            async with child.child(budget=9) as longer, longer.child() as nested:
                assert nested.deadline == longer.deadline == child.deadline
                now = 110
                assert nested.expired()
                now += 1
                assert nested.remaining() == 0
                assert root.remaining() == 4 and not root.expired()
        async with root.child(budget=None) as inherited, Context() as separate:
            assert inherited.deadline == root.deadline
            assert separate.deadline is None
        now = 120
        async with root.child(budget=10) as late:
            assert late.deadline == 115 and late.expired()


async def test_unbounded_execution_does_not_read_the_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail() -> float:
        pytest.fail("unbounded Context consulted the clock")

    with monkeypatch.context() as patch:
        patch.setattr(asyncio.get_running_loop(), "time", fail)
        async with Context() as root, root.child() as child:
            assert child.deadline is child.remaining() is None
            assert not child.expired()


async def test_budget_is_visible_from_concurrent_children_and_workers() -> None:
    async def borrow(root: Context) -> None:
        async with root.child(budget=60) as child:
            assert child.deadline == root.deadline
            left = await asyncio.to_thread(child.remaining)
            assert left is not None and 0 < left <= 30

    async with Context(budget=30) as parent:
        await asyncio.gather(*(borrow(parent) for _ in range(8)))


async def test_expiry_does_not_cancel_work_or_release_resources_early() -> None:
    closed = False

    @contextmanager
    def resource() -> Iterator[None]:
        nonlocal closed
        try:
            yield
        finally:
            closed = True

    async with Context(budget=0) as ctx:
        await ctx.enter(resource())
        await asyncio.sleep(0)
        assert ctx.expired() and not closed
        with pytest.raises(TimeoutError):
            async with asyncio.timeout_at(ctx.deadline):
                await asyncio.sleep(0)
        assert not closed
    assert closed


async def test_budget_is_valid_only_during_an_execution() -> None:
    ctx = Context(budget=1)
    with pytest.raises(LifecycleError):
        ctx.remaining()
    async with ctx:
        with pytest.raises(AttributeError):
            setattr(ctx, "deadline", math.inf)  # noqa: B010
    with pytest.raises(LifecycleError):
        _ = ctx.deadline
    with pytest.raises(LifecycleError):
        ctx.expired()


async def test_failed_admission_does_not_spend_the_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    owner = Canary()
    ctx = Context(owner, budget=5)
    with pytest.raises(LifecycleError):
        async with ctx:
            pytest.fail("unit is stopped")
    async with owner:
        now = asyncio.get_running_loop().time() + 10
        monkeypatch.setattr(asyncio.get_running_loop(), "time", lambda: now)
        async with ctx:
            assert ctx.remaining() == 5


@pytest.mark.parametrize("budget", [-0.1, math.inf, -math.inf, math.nan])
def test_invalid_budget(budget: float) -> None:
    with pytest.raises(ValueError, match="budget"):
        Context(budget=budget)


def test_boolean_is_not_a_duration() -> None:
    with pytest.raises(TypeError, match="budget"):
        Context(budget=True)
