# Externalized Configuration

`canary_framework.config.Settings` integrates a [Pydantic Settings](https://docs.pydantic.dev/latest/concepts/pydantic_settings/)
model into the dependency graph. `BaseSettings` reads configuration sources, converts values,
and validates fields. Canary manages the creation and sharing of the instance. Services that
declare the same settings type with `dep()` can access a common configuration object.

```bash
python -m pip install "canary-framework[config]"
```

## Configuration Sources and Precedence

The following example declares the size of a database connection pool as a positive integer.
With `env_prefix="APP_"`, the `pool_size` field corresponds to the `APP_POOL_SIZE` environment
variable. The `env_file=".env"` option specifies a file in the working directory. Of the
sources used here, constructor arguments take precedence over environment variables, followed
by values from the `.env` file and then field defaults.

To illustrate precedence, the example changes the environment within one process and creates
a new root for each configuration. It can run in a directory without a `.env` file.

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

The first run fails during construction of `PoolConfig`. The string `"0"` converts to an
integer but fails the `ge=1` constraint. The `ValidationError` identifies the field.
The graph has yet to enter the start phase, so `Database.announce()` never runs.

The second run uses `21` from the environment. The third supplies `PoolConfig(pool_size=7)`
through [`running()`](test.md#running). The constructor argument takes precedence over the
environment variable. A test can use this technique to configure a single scope while
leaving the process environment intact.

## When Settings Are Read

During initialization, Canary constructs a settings dependency without arguments. All
required fields must have an available source. Field values are read at construction time.
Changing the environment has no effect on an existing settings instance. In the preceding
example, if the environment omits `APP_POOL_SIZE`, an entry of `APP_POOL_SIZE=12` in `.env`
overrides the default value of `10`.

## Dependencies and Lifecycle Callbacks

A `Settings` unit can declare dependencies of its own. Neither `dep()` nor a `Key` used
with an [execution context](../context.md) participates in field loading or serialization.
The following example assumes that `SecretStore` can read credentials after initialization.

```python
class AppConfig(Settings):
    secrets = dep(SecretStore)

    dsn: str = "sqlite://"
    password: str = ""

    @init
    def load_password(self) -> None:
        self.password = self.secrets.read("db-password")
```

Declare fields on the model before assigning them in a callback. The lifecycle method names
`init`, `start`, and `stop` are reserved. The configuration module follows the
[extension compatibility policy](../versioning.md#extensions).
