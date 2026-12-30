# Testing

The `canary_framework.test` module provides two functions for testing units. `running()`
starts a root in an isolated scope and lets a test supply dependencies before initialization.
`unit()` looks up an instance by its declared type. Both functions ship with the core and
work with any asynchronous test environment.

## Substituting Dependencies {#clock}

Consider a subscription that remains valid through its last day. A test of this boundary
needs to invoke the service at two known points in time. If the date is a function argument,
the test can pass each date directly. If several units obtain the date from a clock, the
test can supply one controllable clock for the entire graph.

<!-- verify -->
```python title="fake_clock.py"
import asyncio
from datetime import date, timedelta

from canary_framework import Canary, dep
from canary_framework.test import running, unit


class Clock(Canary):
    def today(self) -> date:
        return date.today()


class ManualClock(Clock):
    def __init__(self, day: date):
        self.day = day

    def today(self) -> date:
        return self.day

    def advance(self, days: int):
        self.day += timedelta(days=days)


class SubscriptionService(Canary):
    clock = dep(Clock)

    def expired(self, valid_until: date) -> bool:
        return self.clock.today() > valid_until


async def main():
    valid_until = date(2026, 2, 3)
    clock = ManualClock(valid_until)
    async with running(SubscriptionService, {Clock: clock}) as subscriptions:
        assert unit(subscriptions, Clock) is clock
        print("last valid day:", subscriptions.expired(valid_until))
        clock.advance(1)
        print("next day:", subscriptions.expired(valid_until))


if __name__ == "__main__":
    asyncio.run(main())
```

```text title="python fake_clock.py"
last valid day: False
next day: True
```

`SubscriptionService` declares a dependency on `Clock`. The test passes a constructed
`ManualClock` to `running()`, which registers the instance with
[`scope_of(root).provide()`](../canary.md#substitutes) before startup. After the test
advances the clock, the service reads the new date through the same attribute. The system
clock and clocks in other scopes are unaffected.

## Managing the Lifecycle in pytest {#running}

`running()` accepts a root **type** and an optional mapping of substitutions. The root
is ready on entry to the asynchronous context. Normal shutdown runs on exit, including
when an assertion fails. The following test uses the types defined in the preceding example.

```python title="test_expiration.py"
from datetime import date

import pytest

from canary_framework.test import running
from fake_clock import Clock, ManualClock, SubscriptionService


@pytest.mark.asyncio
async def test_expiration_boundary():
    valid_until = date(2026, 2, 3)
    clock = ManualClock(valid_until)
    async with running(SubscriptionService, {Clock: clock}) as subscriptions:
        assert not subscriptions.expired(valid_until)
        clock.advance(1)
        assert subscriptions.expired(valid_until)
```

Save both files in the same directory, install `canary-framework[test]`, and run
`python -m pytest -q test_expiration.py`.

Each test creates a new root and clock. A supplied instance can have required constructor
arguments. Canary still resolves its dependencies and lifecycle callbacks. When substituting
a subclass for a client, check whether inherited callbacks still open external connections.

## Looking Up a Unit by Type {#lookup}

The first argument to `unit(root, Clock)` can be any unit in the current graph. The second
argument is the declared type. For example, `unit(root, Clock)` returns the registered
`ManualClock` instance. A lookup by `ManualClock` uses a different key and raises `LookupError`
in this example.

| Exception | Common cause |
| --- | --- |
| `TypeError` | The instance is incompatible with the declared type. |
| `DeclarationError` | The graph has no matching declaration. Replacing a parent may remove a transitive dependency. |
| `LifecycleError` | The instance already belongs to another run or the root is initialized. |
| `LookupError` | The key is incorrect or the instance has yet to be created. Before initialization, only the root is present. |

Concurrent tests can create a separate [`Context`](../context.md) for each operation
within a single `running()` block. [Integrating FastAPI](../fastapi.md#server) illustrates
the use of `unit()` in an adapter. The helpers follow the
[extension compatibility policy](../versioning.md#extensions).
