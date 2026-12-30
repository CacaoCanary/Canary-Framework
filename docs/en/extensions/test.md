# Testing

`canary_framework.test` is two test helpers. It depends on the core only — nothing extra to
install — and is not tied to any test framework. The `canary-framework[test]` extra installs
pytest, pytest-asyncio, pytest-cov and Hypothesis.

```python
from canary_framework.test import running, unit
```

!!! note "Provisional API"
    Extensions may change in a minor release until they are declared stable — see
    [Versioning & Compatibility](../versioning.md#extensions).

## Replace the clock {#clock}

A job tied to the system clock is hard to reproduce. Supply a fixed clock and check that the test and the job see the same instance.

<!-- verify -->
```python title="fake_clock.py"
import asyncio

from canary_framework import Canary, dep
from canary_framework.test import running, unit


class Clock(Canary):
    def now(self):
        raise NotImplementedError


class ManualClock(Clock):
    def now(self):
        return 30


class Job(Canary):
    clock = dep(Clock)


async def main():
    clock = ManualClock()
    async with running(Job, {Clock: clock}) as job:
        print("time =", job.clock.now())
        print("same instance:", unit(job, Clock) is clock)


if __name__ == "__main__":
    asyncio.run(main())
```

```text title="python fake_clock.py"
time = 30
same instance: True
```

## `running`: start a graph on test doubles

```python
async def test_alerts_fire_after_the_window() -> None:
    clock = ManualClock()
    async with running(TelemetryDaemon, {Clock: clock}) as daemon:
        clock.advance(30)
        ...
```

It constructs a fresh root, registers the doubles in its scope, starts the whole graph and
reclaims it on exit. Every call is a new graph; tests share no instances.

Doubles are registered with [`Scope.provide`](../patterns.md#test-doubles), so:

- the replaced unit is **never constructed**, and nothing starts on its behalf;
- the double takes part in the lifecycle as its own type: it runs its own hooks and enters the
  dependencies it declares;
- a double must be an instance of the type it replaces, or `TypeError` is raised before any
  unit starts.

Inside `running(Worker)`, use `async with Context(worker) as job` to start [one execution](../context.md).
Several jobs can use the same test graph concurrently with separate bindings and resources.

## `unit`: reach a unit by its type

```python
async with running(TelemetryDaemon) as daemon:
    store = unit(daemon, MetricStore)
```

Everyday code reads a dependency from the unit that declares it (`daemon.collector.store`).
Tests often need a unit they never declared a dependency on — that is what `unit` is for. The
first argument can be any unit of the graph.

All it does is return a unit of a graph by its type, so it is not limited to tests: it is also
how another web framework's endpoints reach a unit; see [Web server](server.md).

Before initialization, `unit(root, T)` can find only the root. Looking up a candidate double
raises `LookupError`. A replacement key missing from the final plan causes `running` to
raise `DeclarationError` before any hook runs.
