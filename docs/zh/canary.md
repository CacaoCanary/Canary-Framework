# 单元定义

单元是由 Canary 管理其依赖关系和生命周期的 Python 对象。单元的类定义提供了框架管理该对象所需的信息。
其中，基类 `Canary` 定义启动和关闭应用的接口，`dep()` 声明协作对象，阶段装饰器指定生命周期回调。

一个单元可以同时包含业务方法和生命周期回调，也可以只声明依赖。只有需要参与这些机制的对象才需要继承 `Canary`。
例如，存储库可以是一个单元，它返回的账户对象通常是普通的 Python 对象。

## 定义单元

以下示例定义一个数据源及其配置。为说明初始化的顺序，示例仅设置连接池容量，省略创建连接池的代码。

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

`DataSource` 通过 `config` 属性取得 `DataSourceConfig` 的实例。由于 `DataSource` 依赖于
`DataSourceConfig`，Canary 在调用 `configure()` 之前先调用 `validate()`。
这一顺序由类上的依赖声明决定。更改两个方法的名称不会影响它们的调用顺序。

## 单元的实例化 {#construction}

应用代码负责构造根单元。对于框架需要创建的依赖，Canary 调用不带实参的构造器。
如果依赖的构造器要求提供实参，初始化会抛出 `ConstructionError`。构造器内部引发的其他异常则按原类型传播。

构造器适合初始化实例自身的状态。例如，每个实例使用的可变集合应当在构造器中创建。
在类体中创建的列表属于类，因而可能在不同作用域的实例之间共享。

Python 调用 `__init__()` 时，框架还没有为该实例解析依赖属性。在构造器中访问 `self.config`
会引发 `LifecycleError`。需要访问其他单元的初始化逻辑应放在 `@init` 方法中。
需要在关闭时释放的资源通常应在 `@start` 方法中获取。有关这两个阶段的区别，请参阅[生命周期](lifecycle.md#entering)。

## 根单元与依赖单元 {#stop-is-a-unit-action}

根单元由应用的启动方式决定。同一个类既可以作为独立程序的入口，也可以作为另一个单元的依赖。
例如，`async with DataSource()` 以数据源作为根，启动一个依赖数据源的存储库时则由存储库充当根。

只有根单元可以驱动所属依赖图的生命周期。对图中的依赖单元调用 `init()`、`start()`、`stop()`
或进入其异步上下文会引发 `LifecycleError`。这一限制使共享同一数据源的多个存储库都能在关闭之前完成工作。
需要独立启停的组件可以分别作为根运行，实例的共享范围也随之改变。参见[单元作用域](dependency-injection.md#sharing)。

## 提供已有实例 {#substitutes}

应用可以在初始化之前为特定的依赖类型提供一个实例。下面的代码为本次运行指定连接池容量，
保留了 `DataSourceConfig` 中的校验逻辑。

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

`provide()` 的第一个参数是依赖声明中的类型，第二个参数必须是该类型或其子类的实例。
在本例中，所有 `dep(DataSourceConfig)` 都获得同一份配置。`configure_data_source()` 返回 `2`。

对尚未归属任何作用域的对象调用 `scope_of()` 会将其确定为根。因此，应当在根上取得作用域，
再向该作用域提供替换实例。注册时，框架检查实例的类型和归属。初始化时，框架依据替换后的定义检查
完整的依赖图，确认替换项可达后才取得实例的所有权。详见[替换依赖](dependency-injection.md#replace)。

## 生命周期方法与回调 {#hooks}

`Canary` 定义的 `init()`、`start()` 和 `stop()` 是供宿主调用的方法。阶段装饰器则指定
框架在处理单个单元时调用的方法。这个区别在单元作为依赖使用时尤其重要。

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

第一次运行以 `DataSource` 为根。异步上下文管理器调用覆盖后的 `start()`，后者通过
`super().start()` 进入启动阶段。第二次运行以 `AccountRepository` 为根。
在这两种情况下，框架都调用数据源的 `connect()` 回调。只有第一次运行会调用数据源的 `start()` 方法。

!!! note "回调的继承"
    子类可以按名称覆盖回调。要使覆盖的方法仍然参与原阶段，应重新标记该方法。
    要保留基类的实现，可以显式调用 `super()`。不同名称的回调分别保留，基类的声明在前。
    示例使用别名 `on_start`，以免类体中的 `start` 方法遮蔽同名的装饰器。
