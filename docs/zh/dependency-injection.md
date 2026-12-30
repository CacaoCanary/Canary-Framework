# 依赖注入

依赖注入（Dependency Injection，DI）是一种由对象声明其所需的协作对象，再由外部提供这些对象的机制。
在 Canary 中，单元通过类属性声明依赖。框架在初始化期间解析这些声明，将每个依赖类型与当前作用域内的一个实例关联。

依赖声明同时参与对象的装配和生命周期管理。例如，服务声明对存储库的依赖后，框架会在服务初始化之前
完成存储库的初始化，并在服务退出之后才释放存储库的资源。应用无需另外指定两者的启动和关闭顺序。

## 声明依赖

`canary_framework.dep` 接受单元的类作为参数。下例中的 `AccountService` 声明了一个
`AccountRepository` 类型的依赖。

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

`repository` 是由服务定义的属性名。静态类型检查器可以从 `dep(AccountRepository)` 推断
`self.repository` 的类型。调用方使用存储库的公开方法，无需访问框架的实例表。

`dep()` 返回一个 Python 描述符。通过单元实例读取属性时，描述符按声明的类型从该单元所属的作用域中取得实例。
读取属性不会创建对象。依赖属性是只读的，直接对 `service.repository` 赋值会引发 `AttributeError`。

!!! note "运行时类型"
    Python 在执行类体时计算 `dep(AccountRepository)`。因此，`AccountRepository` 必须在运行时可见。
    仅在 `if TYPE_CHECKING:` 中导入该类不能满足这一要求。传入未继承 `Canary` 的类会立即引发 `DeclarationError`。

## 依赖解析过程 {#resolution}

以 `AccountService` 为根启动应用时，依赖解析按以下顺序进行。

1. 根单元的 `init()` 方法触发依赖图的构建。框架读取每个单元的声明，并沿依赖关系递归解析可达的类型。
   如果为某个类型提供了替换实例，框架使用该实例所属类的声明。
2. 框架检查循环依赖、替换实例的可达性和生命周期阶段的兼容性。这些检查在调用第一个生命周期回调之前完成。
3. 框架按依赖顺序构造尚未提供的单元并执行初始化回调。执行 `AccountService` 的 `@init` 方法时，
   可以通过 `self.repository` 访问已初始化的存储库。

在构造器中访问依赖属性会引发 `LifecycleError`。仅调用 `scope_of(service)` 建立作用域也不会触发依赖解析。
一旦启动应用，所有可达的依赖都参与生命周期，即使业务方法从未读取某个属性。
只有运行时才能确定的资源集合可以由[一个单元统一管理](patterns.md#dynamic)。

## 单元作用域 {#sharing}

`Scope` 规定了单元实例的共享范围。同一作用域内，所有声明为同一类型的依赖都引用同一个实例。
这种共享以根单元为界。在同一进程或事件循环内启动多个根单元，每个根都具有独立的作用域。

以下示例中的两个存储库使用不同的属性名引用 `DataSource`。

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

`deps_of()` 根据类定义返回直接依赖。`scope_of(first).instances` 则包含本次运行的实际对象。
前三个表达式说明两个存储库引用的是作用域中登记的数据源。最后一个表达式说明第二个根使用独立的数据源。

共享范围也决定了适合保存在单元上的状态。连接池通常可以在同一个应用中共享。
请求标识、事务和从连接池借出的连接具有更短的生命周期，适合保存在[执行上下文](context.md)中。
单元的共享并不为其方法提供互斥访问。

## 替换依赖 {#replace}

应用可以通过继承更改单个单元的依赖声明，也可以为某个作用域中的依赖类型指定实例。
两种方式的区别在于哪些使用者会受到影响。

### 覆盖继承的声明

在前例的基础上，以下定义只更改 `ReportingRepository` 使用的数据源。

```python
class ReadOnlyDataSource(DataSource):
    pass


class ReportingRepository(AccountRepository):
    source = dep(ReadOnlyDataSource)
```

单元的依赖声明按属性名继承。`ReportingRepository` 只声明了对 `ReadOnlyDataSource` 的依赖。
`AuditRepository` 仍然依赖 `DataSource`。即使前者是后者的子类，它们也是两个独立的依赖键。
如果子类用普通属性覆盖 `source`，该属性就不再表示依赖。

### 在作用域内提供实例

`Scope.provide()` 可以替换所有使用同一个声明类型的依赖。下面的代码沿用 `Application` 的原始定义。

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

`DataSource` 仍是查找实例所用的键。`ReadOnlyDataSource` 决定实例实际具有的依赖和回调。
显式声明的 `dep(ReadOnlyDataSource)` 仍会按自己的类型解析。

每个键只能登记一次，同一实例也只能登记在一个键下。必须在初始化之前提供实例。
如果替换上层单元后某个已登记的依赖不再可达，初始化会以 `DeclarationError` 结束。
有关测试中的使用方式，请参阅[测试支持](extensions/test.md#running)。

## 循环依赖 {#cycles}

如果一个单元直接或间接依赖自身，框架就无法确定满足所有依赖的初始化顺序。
替换实例引入的新依赖也参与循环检测。以下示例在 `scope.py` 的定义上增加一个需要审计存储库的数据源。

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

`AuditRepository` 本身需要 `DataSource`，而替换后的数据源又需要 `AuditRepository`。
异常的 `cycle` 属性包含从根到重复节点的类型路径。即使应用尚未调用审计方法，这一声明也会使初始化失败。

一种常用的处理方式是将审计操作移到同时使用数据源和审计存储库的服务中。
这样，数据源可以独立完成初始化，审计策略也可以独立于数据访问实现进行测试。
