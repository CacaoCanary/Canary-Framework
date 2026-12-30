# 外部化配置

`canary_framework.config.Settings` 将 [Pydantic Settings](https://docs.pydantic.dev/latest/concepts/pydantic_settings/)
的配置模型作为单元纳入依赖图。`BaseSettings` 负责读取配置源、转换类型和校验字段，
Canary 负责实例的创建和共享。使用同一配置类型的服务可以通过 `dep()` 访问同一个配置对象。

```bash
python -m pip install "canary-framework[config]"
```

## 配置来源与优先级

以下示例将数据库连接池的大小声明为一个正整数。`env_prefix="APP_"` 使字段 `pool_size`
对应环境变量 `APP_POOL_SIZE`，`env_file=".env"` 指定从工作目录中的 `.env` 文件加载配置。
在此例使用的配置来源中，优先级从高到低依次为构造参数、环境变量、`.env` 文件和字段默认值。

为便于比较，示例在同一进程中修改环境变量，并为每种配置创建新的根。运行示例的目录中无需提供 `.env` 文件。

<!-- verify -->
```python title="settings_demo.py"
import asyncio
import os

from pydantic import Field, ValidationError
from pydantic_settings import SettingsConfigDict

from canary_framework import Canary, dep, start
from canary_framework.config import Settings
from canary_framework.test import running


class PoolConfig(Settings):
    model_config = SettingsConfigDict(env_prefix="APP_", env_file=".env")

    pool_size: int = Field(default=10, ge=1)


class Database(Canary):
    config = dep(PoolConfig)

    @start
    def announce(self):
        pool_size = self.config.pool_size
        print("size", pool_size, type(pool_size).__name__)


async def main():
    os.environ["APP_POOL_SIZE"] = "0"
    try:
        async with Database():
            pass
    except ValidationError as exc:
        print("invalid", exc.errors()[0]["loc"])

    os.environ["APP_POOL_SIZE"] = "21"
    async with Database():
        pass
    async with running(Database, {PoolConfig: PoolConfig(pool_size=7)}) as database:
        assert database.config.pool_size == 7


if __name__ == "__main__":
    asyncio.run(main())
```

```text title="python settings_demo.py"
invalid ('pool_size',)
size 21 int
size 7 int
```

第一次运行在构造 `PoolConfig` 时失败。字符串 `"0"` 可以转换为整数，但不满足 `ge=1` 的约束。
`ValidationError` 给出了字段名。此时整个依赖图尚未进入启动阶段，因此 `Database.announce()` 没有执行。

第二次运行使用环境中的 `21`。第三次运行通过 [`running()`](test.md#running) 提供
`PoolConfig(pool_size=7)`，构造参数优先于环境变量。测试可以通过这种方式为单个作用域指定配置，
同时保留进程原有的环境。

## 配置的读取时机

Canary 在初始化依赖图时无参构造自动创建的配置单元。必填字段必须有可用的配置来源。
字段值在对象构造时读取。修改环境变量不会更新已运行的应用中的配置对象。
使用上述配置时，如果环境中没有 `APP_POOL_SIZE`，则 `.env` 中的 `APP_POOL_SIZE=12`
会覆盖默认值 `10`。

## 配置单元的依赖与生命周期回调

`Settings` 可以声明自己的依赖。`dep()` 和用作[执行上下文](../context.md)键的 `Key`
不参与字段读取或模型序列化。以下示例假定 `SecretStore` 在初始化后即可读取凭据。

```python
class AppConfig(Settings):
    secrets = dep(SecretStore)

    dsn: str = "sqlite://"
    password: str = ""

    @init
    def load_password(self) -> None:
        self.password = self.secrets.read("db-password")
```

回调赋值的字段应预先在模型上声明。`init`、`start` 和 `stop` 是单元的生命周期方法，
不能用作配置字段名。配置模块遵循[扩展兼容性约定](../versioning.md#extensions)。
