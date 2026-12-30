# Unit Definitions

A unit is a Python object whose dependencies and lifecycle are managed by Canary. Its class definition provides the information
that the framework needs to manage the object. The `Canary` base class defines the interface for starting and stopping an application.
`dep()` identifies collaborators, and phase decorators designate lifecycle callbacks.

A unit can contain business methods and lifecycle callbacks, or it can simply declare dependencies.
Only objects that participate in these mechanisms need to extend `Canary`. For example, a repository can be a unit,
while the accounts it returns are typically ordinary Python objects.

## Defining a Unit

The following example defines a data source and its configuration. To illustrate initialization order, the example
sets the capacity of a pool and omits the code that creates the pool.

```python
from canary_framework import Canary, dep, init


class DataSourceConfig(Canary):
    pool_size = 10

    @init
    def validate(self) -> None:
        if self.pool_size < 1:
            raise ValueError("pool_size must be positive")


class DataSource(Canary):
    config = dep(DataSourceConfig)

    @init
    def configure(self) -> None:
        self.capacity = self.config.pool_size
```

`DataSource` obtains a `DataSourceConfig` instance through its `config` attribute.
Since `DataSource` depends on `DataSourceConfig`, Canary invokes `validate()` before `configure()`.
The dependency declaration determines the order. Renaming either method has no effect on that order.

## Unit Instantiation {#construction}

Application code constructs the root unit. When Canary creates a dependency, it calls the constructor without arguments.
A required constructor argument results in a `ConstructionError` during initialization.
Exceptions raised within the constructor retain their original types.

The constructor is an appropriate place to initialize state local to the instance. For example, create mutable collections
in the constructor if each instance needs a separate collection. A list created in the class body belongs to the class
and can be shared by instances in different scopes.

When Python invokes `__init__()`, the instance cannot yet resolve its dependency attributes. Accessing `self.config` in the
constructor raises a `LifecycleError`. Use an `@init` method for initialization that requires other units.
Acquire resources that require cleanup in an `@start` method. See [Lifecycle](lifecycle.md#entering) for the distinction between these phases.

## Root Units and Dependencies {#stop-is-a-unit-action}

The way an application starts determines which unit is the root. The same class can serve as an entry point or as a dependency.
For example, `async with DataSource()` makes the data source the root. Starting a repository that depends on the data source makes the repository the root.

Only the root can drive the lifecycle of its graph. Calling `init()`, `start()`, or `stop()` on a dependency, or entering its asynchronous context,
raises a `LifecycleError`. This restriction allows all repositories sharing a data source to complete their work before it closes.
Components that require independent lifecycles can run as separate roots. This choice also affects [instance sharing](dependency-injection.md#sharing).

## Supplying an Existing Instance {#substitutes}

An application can supply an instance for a particular dependency type before initialization.
The following code specifies a pool capacity for one run and retains the validation defined in `DataSourceConfig`.

```python
from canary_framework import scope_of


async def configure_data_source() -> int:
    source = DataSource()
    config = DataSourceConfig()
    config.pool_size = 2
    scope_of(source).provide(DataSourceConfig, config)
    async with source:
        return source.capacity
```

The first argument to `provide()` is the declared dependency type. The second must be an instance of that type or a subclass.
In this example, every `dep(DataSourceConfig)` receives the same configuration. `configure_data_source()` returns `2`.

Calling `scope_of()` on an unowned object establishes it as a root. Obtain the scope from the root and supply the replacement to that scope.
Registration checks the type and ownership of the instance. During initialization, Canary validates the graph using the replacement definitions
and takes ownership only after confirming that all replacements are reachable. See [Replacing Dependencies](dependency-injection.md#replace).

## Lifecycle Methods and Callbacks {#hooks}

The `init()`, `start()`, and `stop()` methods of `Canary` are entry points for the host.
Phase decorators designate methods that the framework invokes on individual units.
The distinction is particularly important when a unit is used as a dependency.

<!-- verify -->
```python title="traced.py"
import asyncio

from canary_framework import Canary, dep, start as on_start


class DataSource(Canary):
    async def start(self) -> None:
        print("DataSource.start()")
        await super().start()

    @on_start
    def connect(self) -> None:
        print("DataSource.connect()")


class AccountRepository(Canary):
    source = dep(DataSource)


async def main() -> None:
    async with DataSource():
        pass
    async with AccountRepository():
        pass


asyncio.run(main())
```

```text title="python traced.py"
DataSource.start()
DataSource.connect()
DataSource.connect()
```

The first block starts `DataSource` as the root. The asynchronous context manager calls the overridden `start()` method,
which delegates to `super().start()`. The second block starts `AccountRepository` as the root.
In both cases, the framework invokes the `connect()` callback on the data source. Only the first block invokes the data source's `start()` method.

!!! note "Callback inheritance"
    A subclass can override a callback by name. Apply the phase decorator again to retain the callback in that phase.
    An explicit call to `super()` can include the base implementation. Callbacks with distinct names are retained, with base declarations first.
    The example aliases the decorator to `on_start` to avoid shadowing it with the `start` method in the class body.
