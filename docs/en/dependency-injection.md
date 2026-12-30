# Dependencies

## `dep()`

Declare a dependency in the class body:

```python
from canary_framework import Canary, dep


class UserService(Canary):
    database = dep(Database)
    cache = dep(Cache)
```

It is a descriptor that resolves to the shared instance from the owner's scope. Four
properties:

**You choose the attribute name.** The injected name does not come from the dependency's class
name, so an implementation class can be bound under an abstract name:

```python
class AlertDispatcher(Canary):
    sink = dep(LoggingAlertSink)     # self.sink, not self.logging_alert_sink
```

**The type is inferred.** `dep()` is typed to return an instance of what it is given, so
`database` has type `Database` with no extra annotation. Type checkers and IDEs see it.

**A subclass can replace a dependency.** Dependencies resolve by attribute name, as hooks do:
write another `dep()` under the same name in a subclass and the base class's is replaced — the
type it named is neither constructed nor started.

```python
class Importer(Canary):
    queue = dep(Queue)


class BulkImporter(Importer):
    queue = dep(BulkQueue)          # depends on BulkQueue only, no longer on Queue
```

Override the name with something that is not a `dep()` — `queue = None` — and the dependency
is dropped.

**The declaration never needs evaluating.** The descriptor holds the class object itself, not
a name, so it is unaffected by `from __future__ import annotations`, `if TYPE_CHECKING`, or
class definitions inside a function.

## Only units may be dependencies

```python
class Plain: ...


class Broken(Canary):
    thing = dep(Plain)
```

```
DeclarationError: dep(<class '__main__.Plain'>): not a Canary subclass
```

The check happens while the class body is evaluated, so the error points at the `dep(...)`
line. Type checkers reject it as well, because `dep()`'s type parameter is bound to `Canary`.

## When dependencies become available

Dependencies exist from `@init` onward, not in `__init__`:

```python
class Broken(Canary):
    config = dep(Config)

    def __init__(self) -> None:
        print(self.config)      # LifecycleError
```

```
LifecycleError: Broken.config is unavailable before the lifecycle begins.
Dependencies exist from @init onward, not in __init__.
```

## Scopes: one scope is one graph

A `Scope` holds the state shared by one run. Calling `scope_of(root)` or driving an unattached
unit establishes it as the root. Reading `dep` never constructs a unit. During initialization
the scheduler claims reachable replacements and constructs the remaining units in dependency
order. Creating the scope alone does not make dependencies available.

### How many copies of the configuration? {#sharing}

Both `Left` and `Right` declare `dep(Config)`. Construct a second `Root` and you have four
paths to a configuration object. Compare identity with `is` so equal values cannot fool us.

<!-- verify -->
```python title="scope.py"
import asyncio

from canary_framework import Canary, dep


class Config(Canary):
    pass


class Left(Canary):
    config = dep(Config)


class Right(Canary):
    config = dep(Config)


class Root(Canary):
    left = dep(Left)
    right = dep(Right)


async def main():
    async with Root() as a, Root() as b:
        print("same root:", a.left.config is a.right.config)
        print("two roots:", a.left.config is b.left.config)


asyncio.run(main())
```

```text title="python scope.py"
same root: True
two roots: False
```

Four paths lead to two instances. Both branches of `a` share one configuration and `b` gets
its own. With a pool, this avoids opening a second pool inside one graph. Tests can each
start a separate root. Even on the same event loop, those roots keep their pools separate.

Using the type as a key has a cost. Naming two `dep(Database)` attributes `primary` and
`replica` gives you the same instance twice. For a fixed pair, declare [two subclasses](patterns.md#several-instances-of-one-kind).
For a dynamic number of tenants, one unit can own and close a collection of pools keyed by tenant.

Try the next fragment inside `async with`, replacing `root` with `a`.

Use `scope_of()` to inspect a scope:

```python
from canary_framework import scope_of, start

scope = scope_of(root)
scope.instances          # type -> instance
scope.entered(start)   # type -> unit that entered start, dependencies first
```

## Cycles

```python
class A(Canary): ...


class B(Canary):
    a = dep(A)


A.b = dep(B)
```

```
CircularDependencyError: circular dependency: A -> B -> A
```

The dependency graph is built before any hook runs, so a cycle is reported before anything
starts — even units on unrelated branches. The exception carries the path that reaches it. Cycles are hard to write in practice: `dep(B)`
is evaluated in the class body, so `B` must already exist and a direct mutual dependency cannot
be expressed.
