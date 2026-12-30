# Units

A unit is a plain class that subclasses `Canary`. `Canary` does two things: it puts the class
into the dependency graph (so others may `dep()` it), and it gives the class four lifecycle
actions.

Run the same class twice. Why does each count start at one? Look at where the root is constructed.

<!-- verify -->
```python title="counter.py"
import asyncio

from canary_framework import Canary, init, start, stop


class Counter(Canary):
    @init
    def prepare(self):
        self.runs = 0
        print("init")

    @start
    def begin(self):
        self.runs += 1
        print("start", self.runs)

    @stop
    def finish(self):
        print("stop", self.runs)


async def main():
    for _ in range(2):
        async with Counter():
            pass


asyncio.run(main())
```

```text title="python counter.py"
init
start 1
stop 1
init
start 1
stop 1
```

Each new root owns its own [scope](dependency-injection.md#sharing). Move `Counter()` outside the loop and the second entry raises `LifecycleError`.

## The four actions

| Action | What it does |
|---|---|
| `Unit()` | Construct with no arguments. No hooks run; dependencies are not available yet. |
| `await unit.init()` | Enter the `init` phase, dependencies first. |
| `await unit.start()` | Advance the initialized graph to its target. |
| `await unit.stop()` | Close admission permanently, wait for work in flight and release the graph. |

`async with unit` is the convenience form: entering calls `init()` then `start()`, leaving
calls `stop()`. All three go through this class's own methods, so a subclass's overrides apply
on that path too.

## Construction takes no arguments

Units are always constructed by the framework with no arguments, so `__init__` may not have
required parameters:

```python
class Database(Canary):
    def __init__(self, dsn: str) -> None:   # not allowed
        self.dsn = dsn
```

```
ConstructionError: cannot construct Database: missing a required argument: 'dsn'.
Units are always constructed with no arguments. Declare what it needs with dep(...)
and read the values from those dependencies in @init or @start.
```

Turn the constructor argument into a dependency and read the value in a hook:

```python
import sqlite3

from canary_framework import Canary, dep, start, stop


class Config(Canary):
    dsn = ":memory:"


class Database(Canary):
    config = dep(Config)
    conn = None

    @start
    def connect(self) -> None:
        self.conn = sqlite3.connect(self.config.dsn)

    @stop
    def close(self) -> None:
        if self.conn is not None:
            self.conn.close()
            self.conn = None
```

The constraint is deliberate: `@start` has a matching `@stop`, while construction has no
matching destructor. Deferring anything that needs the outside world to a lifecycle hook puts
every such action into a phase that is reclaimed when the unit stops.

## Any unit can be the entry point

Create a fresh instance to drive its own graph.

```python
async with BookRepository() as books:      # brings up its Database and Config too
    ...
```

## Overriding and composition

Lifecycle methods are ordinary methods; override them and compose with `super()`:

```python
class Traced(Canary):
    async def start(self) -> None:
        log.info("starting %s", type(self).__name__)
        await super().start()
        log.info("started %s", type(self).__name__)


class Service(Traced):
    @start
    async def go(self) -> None: ...
```

Phase hooks may be named anything, as long as the name does not collide with `init`, `start`,
`stop`, `__aenter__` or `__aexit__`.

## Substitutes

A test double just subclasses what it replaces. When it overrides a hook it marks the method
again — a method of the same name without the mark is no longer a hook:

```python
class FakeDatabase(Database):
    @start
    async def connect(self) -> None:
        self.pool = InMemoryPool()
```

To swap it into the graph, provide it to the scope before the lifecycle begins:

```python
from canary_framework import scope_of

service = UserService()
scope_of(service).provide(Database, FakeDatabase())

async with service:
    ...
```

Every `dep(Database)` in the graph now returns that instance, and it takes part in the
lifecycle as its own type: its own hooks run, and the dependencies it declares enter first.

`provide` accepts only unowned instances of the requested type. Each key and object can be
registered once. Replacements appear in `scope.instances` after the whole plan validates.
An unreachable key raises `DeclarationError` and ends that root. Calling `scope_of(fake)`
before initialization would establish the candidate as a separate root.

Assigning to a dependency attribute (`service.database = ...`) raises
`AttributeError`: it would change only that one attribute, leaving the rest of the graph on
the original.

## Who stops a unit? {#stop-is-a-unit-action}

A fresh `Database()` can run as a root. A database obtained as `service.database` belongs to the service graph.
Other dependencies may share its pool. Calling `init()`, `start()`, `stop()` or `async with` on that database raises `LifecycleError`.

For independent shutdown, create separate roots. To share a pool, declare both services on one root.
Use hooks and [`target`](lifecycle.md#custom-phases) for behavior that must also apply when embedded.
