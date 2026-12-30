"""A terminal instance cannot be reused. Check every short sequence against an independent model."""

from __future__ import annotations

import itertools

import pytest

from canary_framework import Canary, LifecycleError, init, scope_of, start, stop

pytestmark = pytest.mark.functional


async def test_single_lifetime_automaton() -> None:
    log: list[str] = []

    class Unit(Canary):
        @init
        def prepare(self) -> None:
            log.append("init")

        @start
        def open(self) -> None:
            log.append("start")

        @stop
        def close(self) -> None:
            log.append("stop")

    # 0 未进入，1 已初始化，2 已就绪，3 终态。缺失的迁移须被拒绝。
    transitions = {
        "init": {0: 1, 1: 1},
        "start": {1: 2, 2: 2},
        "stop": {0: 3, 1: 3, 2: 3, 3: 3},
    }
    for sequence in itertools.product(transitions, repeat=6):
        unit = Unit()
        state = 0
        log.clear()
        expected = []
        for operation in sequence:
            act = getattr(unit, operation)
            if state not in transitions[operation]:
                with pytest.raises(LifecycleError):
                    await act()
            else:
                next_state = transitions[operation][state]
                if next_state == state + 1:
                    expected.append(operation)
                state = next_state
                await act()
            assert log == expected, sequence
            assert scope_of(unit).ready == (state == 2)
            assert scope_of(unit).closing == (state == 3)
        await unit.stop()


@pytest.mark.parametrize("fail_init", [True, False])
async def test_a_failed_lifetime_can_only_be_retried_on_a_fresh_instance(fail_init: bool) -> None:
    calls: list[str] = []

    class Service(Canary):
        fail = True

        @init
        def prepare(self) -> None:
            calls.append("init")
            if self.fail and fail_init:
                raise RuntimeError("failed")

        @start
        def open(self) -> None:
            calls.append("start")
            if self.fail:
                raise RuntimeError("failed")

        @stop
        def close(self) -> None:
            calls.append("stop")

    unit = Service()
    with pytest.raises(RuntimeError, match="failed"):
        async with unit:
            pytest.fail("startup should have failed")
    expected = ["init"] if fail_init else ["init", "start", "stop"]
    assert calls == expected
    for action in (unit.init, unit.start, unit.__aenter__):
        with pytest.raises(LifecycleError):
            await action()
    await unit.stop()
    Service.fail = False
    async with Service():
        pass
    assert calls == [*expected, "init", "start", "stop"]
