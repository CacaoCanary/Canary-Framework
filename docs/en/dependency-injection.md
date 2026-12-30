# Dependency Injection

Dependency injection (DI) lets an object declare the collaborators it requires and obtain them from an external source.
In Canary, a unit declares dependencies as class attributes. During initialization, the framework resolves these declarations
and associates each dependency type with an instance in the current scope.

A dependency declaration participates in both object assembly and lifecycle management. For example, when a service depends on a repository,
Canary initializes the repository before the service and releases the repository's resources after the service has stopped.
The application need not specify the startup and shutdown order separately.

## Declaring Dependencies

`canary_framework.dep` takes a unit class as its argument. The following `AccountService` declares a dependency of type `AccountRepository`.

```python
from canary_framework import Canary, dep


class AccountRepository(Canary):
    def find_name(self, account_id: int) -> str | None:
        return {1: "Ada"}.get(account_id)


class AccountService(Canary):
    repository = dep(AccountRepository)

    def name_for(self, account_id: int) -> str | None:
        return self.repository.find_name(account_id)
```

The service chooses the attribute name `repository`. A static type checker can infer the type of `self.repository`
from `dep(AccountRepository)`. The service uses the public methods of the repository without consulting an instance registry.

`dep()` returns a Python descriptor. Accessing the attribute through a unit instance retrieves the object registered under the declared type
in that unit's scope. Attribute access never creates the object. Dependency attributes are read-only. Assigning to `service.repository` raises an `AttributeError`.

!!! note "Types at runtime"
    Python evaluates `dep(AccountRepository)` when it executes the class body. The class must therefore be available at runtime.
    Importing it only under `if TYPE_CHECKING:` is insufficient. Passing a class that does not extend `Canary` immediately raises a `DeclarationError`.

## Dependency Resolution {#resolution}

When an application starts with `AccountService` as its root, Canary resolves dependencies as follows.

1. The root's `init()` method initiates graph construction. Canary reads the declarations of each unit and follows its dependencies
   to discover all reachable types. For a supplied instance, Canary reads the declarations of its actual class.
2. Canary checks for circular dependencies, unreachable replacements, and incompatible lifecycle phases before invoking the first lifecycle callback.
3. Canary constructs the remaining units and invokes their initialization callbacks in dependency order.
   An `@init` method on `AccountService` can access the initialized repository through `self.repository`.

Accessing a dependency in the constructor raises a `LifecycleError`. Establishing a scope with `scope_of(service)` alone does not trigger resolution.
All reachable dependencies participate in the lifecycle, even if no business method reads a particular attribute.
A single unit can [manage a collection of resources](patterns.md#dynamic) whose size is known only at runtime.

## Unit Scope {#sharing}

A `Scope` defines the extent to which instances are shared. Within a scope, all dependencies declared with the same type refer to one instance.
Each root has a separate scope, even if several roots run in the same process or on the same event loop.

The repositories in the following example use different attribute names for the same `DataSource` type.

<!-- verify -->
```python title="scope.py"
import asyncio

from canary_framework import Canary, dep, deps_of, scope_of


class DataSource(Canary):
    pass


class AccountRepository(Canary):
    source = dep(DataSource)


class AuditRepository(Canary):
    database = dep(DataSource)


class Application(Canary):
    accounts = dep(AccountRepository)
    audit = dep(AuditRepository)


async def main() -> None:
    print(deps_of(AccountRepository) == (DataSource,))
    async with Application() as first, Application() as second:
        source = first.accounts.source
        print(source is first.audit.database)
        print(source is scope_of(first).instances[DataSource])
        print(source is second.accounts.source)


if __name__ == "__main__":
    asyncio.run(main())
```

```text title="python scope.py"
True
True
True
False
```

`deps_of()` returns direct dependencies from the class definition. `scope_of(first).instances` contains the actual objects for this run.
The first expression checks the declaration. The next two confirm that both repositories refer to the registered data source.
The last expression shows that the second root uses a separate instance.

Scope also determines what state belongs on a unit. A connection pool is typically shared across an application.
Request identifiers, transactions, and borrowed connections have shorter lifetimes and belong in an [execution context](context.md).
Sharing a unit does not serialize calls to its methods.

## Replacing Dependencies {#replace}

A subclass can change an individual dependency declaration. A scope can also supply an instance for a declared dependency type.
The two mechanisms differ in which consumers they affect.

### Overriding an Inherited Declaration

The following definitions extend the preceding example and change the data source used by `ReportingRepository` alone.

```python
class ReadOnlyDataSource(DataSource):
    pass


class ReportingRepository(AccountRepository):
    source = dep(ReadOnlyDataSource)
```

A unit inherits dependency declarations by attribute name. `ReportingRepository` depends only on `ReadOnlyDataSource`,
while `AuditRepository` still depends on `DataSource`. The subclass and its base class are distinct dependency keys.
Overriding `source` with a regular attribute removes the dependency declaration.

### Supplying an Instance Within a Scope

`Scope.provide()` can replace every dependency with the same declared type. The following example retains the original `Application` definition.

```python
async def run_with_replica() -> None:
    app = Application()
    replica = ReadOnlyDataSource()
    scope = scope_of(app)
    scope.provide(DataSource, replica)
    async with app:
        assert app.accounts.source is replica
        assert app.audit.database is replica
        assert scope.key_of(replica) is DataSource
        assert scope.resolve(DataSource) is ReadOnlyDataSource
```

`DataSource` remains the key used for lookup. `ReadOnlyDataSource` determines the actual dependencies and callbacks of the instance.
An explicit `dep(ReadOnlyDataSource)` still resolves under its own type.

Register each key once and each instance under a single key. Supply instances before initialization.
If replacing a higher-level unit makes a registered dependency unreachable, initialization fails with a `DeclarationError`.
See [Testing](extensions/test.md#running) for examples in tests.

## Circular Dependencies {#cycles}

If a unit depends on itself directly or indirectly, no initialization order can satisfy all dependencies.
Dependencies introduced by replacements participate in cycle detection. The following example adds a data source requiring the audit repository to the definitions in `scope.py`.

```python
class AuditedDataSource(DataSource):
    audit = dep(AuditRepository)


async def initialize() -> None:
    app = Application()
    scope_of(app).provide(DataSource, AuditedDataSource())
    await app.init()
```

```text
CircularDependencyError: circular dependency: Application -> AccountRepository -> DataSource -> AuditRepository -> DataSource
```

`AuditRepository` requires a `DataSource`, and the replacement data source in turn requires `AuditRepository`.
The exception's `cycle` attribute contains the path of types from the root to the repeated node.
The declaration prevents initialization even if the application never calls an audit method.

One way to resolve the cycle is to move the auditing operation into a service that uses both the data source and the audit repository.
The data source can then initialize independently, and tests can exercise the auditing policy separately from data access.
