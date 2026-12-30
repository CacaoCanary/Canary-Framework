"""随机 DAG 和异步交错。验证一次性、依赖顺序、配对回收、失败汇总及取消。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from canary_framework import Canary, dep, init, start, stop

pytestmark = pytest.mark.integration


class HookError(Exception):
    """钩子按剧本抛出的异常；调用方只应收到这一种（或由它组成的异常组）。"""


@dataclass(frozen=True)
class Hook:
    ticks: int
    fails: bool


@dataclass(frozen=True)
class UnitSpec:
    deps: tuple[int, ...]
    init: Hook
    start: Hook
    stop: Hook


@dataclass(frozen=True)
class Scenario:
    units: tuple[UnitSpec, ...]
    kind: str
    trigger: int


rare_failure = st.builds(
    Hook, ticks=st.integers(0, 3), fails=st.integers(0, 4).map(lambda n: n == 0)
)


@st.composite
def scenarios(draw: st.DrawFn) -> Scenario:
    size = draw(st.integers(1, 7))
    units = []
    for index in range(size):
        # 只依赖编号更小的单元，保证无环
        deps = draw(st.sets(st.integers(0, index - 1), max_size=3)) if index else set()
        units.append(
            UnitSpec(
                deps=tuple(sorted(deps)),
                init=draw(rare_failure),
                start=draw(rare_failure),
                stop=draw(rare_failure),
            )
        )
    kind = draw(st.sampled_from(["context", "stop_during_start", "cancel_start", "bare_start"]))
    return Scenario(tuple(units), kind, draw(st.integers(1, 12)))


Event = tuple[int, str]


def build(units: tuple[UnitSpec, ...], log: list[Event]) -> type[Canary]:
    """Build one Canary class per spec, plus a root that depends on all of them."""

    def hook(index: int, phase: str, spec: Hook) -> Callable[[Canary], Awaitable[None]]:
        async def run(self: Canary) -> None:
            log.append((index, f"{phase}_begin" if phase != "stop" else "stop"))
            try:
                for _ in range(spec.ticks):
                    await asyncio.sleep(0)
            except asyncio.CancelledError:
                log.append((index, f"{phase}_cancel"))
                raise
            if spec.fails:
                log.append((index, f"{phase}_raise"))
                raise HookError(f"U{index}.{phase}")
            if phase != "stop":
                log.append((index, f"{phase}_end"))

        return run

    classes: list[type[Canary]] = []
    for index, spec in enumerate(units):
        namespace: dict[str, object] = {f"d{d}": dep(classes[d]) for d in spec.deps}
        namespace["on_init"] = init(hook(index, "init", spec.init))
        namespace["on_start"] = start(hook(index, "start", spec.start))
        namespace["on_stop"] = stop(hook(index, "stop", spec.stop))
        classes.append(type(f"U{index}", (Canary,), namespace))
    root = type("Root", (Canary,), {f"d{i}": dep(c) for i, c in enumerate(classes)})
    root.units = classes  # type: ignore[attr-defined]
    return root


async def settle(awaitable: object, caught: list[BaseException]) -> None:
    try:
        await awaitable  # type: ignore[misc]
    except BaseException as exc:  # 收集一切，由不变量判断是否合理
        caught.append(exc)


async def drive(
    scenario: Scenario, root: Canary, caught: list[BaseException], log: list[Event]
) -> None:
    async def ticks(n: int) -> None:
        for _ in range(n):
            await asyncio.sleep(0)

    # 无法抛给调用方的错误（被取消的进入回滚时离开钩子的失败）交给事件循环的异常处理器
    asyncio.get_running_loop().set_exception_handler(
        lambda _loop, context: (
            caught.append(context["exception"]) if "exception" in context else None
        )
    )

    match scenario.kind:
        case "context":
            await settle(_enter_and_leave(root), caught)
        case "stop_during_start":
            await settle(root.init(), caught)
            if not caught:
                starting = asyncio.create_task(root.start())
                await ticks(scenario.trigger)
                await settle(root.stop(), caught)
                await settle(starting, caught)
        case "bare_start":
            await settle(root.init(), caught)
            if not caught:
                before = len(caught)
                await settle(root.start(), caught)
                if len(caught) > before:
                    log.append((-1, "start_failed"))
        case "cancel_start":
            await settle(root.init(), caught)
            if not caught:
                starting = asyncio.create_task(root.start())
                await ticks(scenario.trigger)
                starting.cancel()
                await settle(starting, caught)
    await settle(root.stop(), caught)  # 应用最终关闭


async def _enter_and_leave(root: Canary) -> None:
    async with root:
        pass


def leaves(exc: BaseException) -> list[BaseException]:
    if isinstance(exc, BaseExceptionGroup):
        return [leaf for inner in exc.exceptions for leaf in leaves(inner)]
    return [exc]


def check(scenario: Scenario, log: list[Event], caught: list[BaseException]) -> None:
    units = scenario.units
    dependents = {i: [j for j, u in enumerate(units) if i in u.deps] for i in range(len(units))}

    # 每个单元至多进入一次，包括失败和取消。
    watched = {"start_begin", "start_end", "start_raise", "start_cancel", "stop"}
    for index in range(len(units)):
        sequence = [e for i, e in log if i == index and e in watched]
        assert sequence.count("start_begin") <= 1
        state = "idle"
        for event in sequence:
            match state, event:
                case "idle", "start_begin":
                    state = "starting"
                case "starting", "start_end":
                    state = "started"
                case "starting", ("start_raise" | "start_cancel"):
                    state = "failed"
                case (("starting" | "started" | "failed"), "stop"):
                    state = "idle"
                case _:
                    raise AssertionError(f"U{index}: {event!r} while {state}: {sequence}")
        assert state == "idle", f"U{index} still holds its resource: {sequence}"

    # 2/3/4. 按时刻检查回收安全、进入顺序与 @init 次数
    holding: set[int] = set()
    done: dict[str, set[int]] = {"init": set(), "start": set()}
    for index, event in log:
        match event:
            case "start_begin":
                missing = [d for d in units[index].deps if d not in done["start"]]
                assert not missing, f"U{index} started before its dependencies {missing}"
                holding.add(index)
            case "init_begin":
                assert index not in done["init"], f"U{index}.init ran twice"
                missing = [d for d in units[index].deps if d not in done["init"]]
                assert not missing, f"U{index} initialised before its dependencies {missing}"
            case "init_end":
                done["init"].add(index)
            case "start_end":
                done["start"].add(index)
            case "stop":
                still = [j for j in dependents[index] if j in holding]
                assert not still, f"U{index} reclaimed while {still} still depend on it"
                holding.discard(index)
                done["start"].discard(index)
            case "start_failed":
                assert not holding, f"a failed start() left {sorted(holding)} running"

    # 5. 异常如实：只有钩子的失败（或取消），同一个失败不重复报告
    allowed = (HookError, asyncio.CancelledError)
    for exc in caught:
        found = leaves(exc)
        for leaf in found:
            assert isinstance(leaf, allowed), f"framework error leaked: {leaf!r}"
        reported = [leaf for leaf in found if isinstance(leaf, HookError)]
        assert len({id(leaf) for leaf in reported}) == len(reported), f"reported twice: {exc!r}"
    if any(event.endswith("_raise") for _, event in log):
        # 回滚中离开钩子的失败以 note 附在引发回滚的异常上（被取消时即 CancelledError）
        notes = [
            note
            for exc in caught
            for leaf in leaves(exc)
            for note in getattr(leaf, "__notes__", ())
        ]
        assert any(isinstance(leaf, HookError) for exc in caught for leaf in leaves(exc)) or any(
            "HookError" in note for note in notes
        ), "a hook failed but no caller saw the failure"


OK, FAIL = Hook(ticks=0, fails=False), Hook(ticks=0, fails=True)

#: hypothesis 找到过的最小失败用例，固定为回归例子。
#: 失败的依赖经两条路径到达时被运行了两次（失败记录被过早清除）。
REACHED_TWICE = Scenario(
    units=(UnitSpec((), OK, FAIL, FAIL), UnitSpec((0,), OK, FAIL, FAIL)),
    kind="context",
    trigger=0,
)
#: 等待共享进入的任务被取消时连带取消了该进入，进入结束时抛出 InvalidStateError。
WAITER_CANCELLED = Scenario(
    units=(
        UnitSpec((), FAIL, FAIL, FAIL),
        UnitSpec((), FAIL, FAIL, FAIL),
        UnitSpec((), FAIL, FAIL, FAIL),
        UnitSpec((0, 1), FAIL, FAIL, FAIL),
        UnitSpec((0, 1, 3), FAIL, FAIL, FAIL),
    ),
    kind="context",
    trigger=0,
)


@example(REACHED_TWICE)
@example(WAITER_CANCELLED)
@settings(
    max_examples=400,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
@given(scenarios())
def test_lifecycle_invariants_hold_for_any_graph_and_timing(scenario: Scenario) -> None:
    log: list[Event] = []
    caught: list[BaseException] = []
    root = build(scenario.units, log)()
    asyncio.run(drive(scenario, root, caught, log))
    check(scenario, log, caught)
