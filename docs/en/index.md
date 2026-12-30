---
landing: true
hide: [navigation, toc, footer]
---

<section class="cf-example" markdown="1">

## Who closes the connection?

`Service` declares one dependency, `Database`. Install the core package and save the example as
`hello.py`. Once it runs, try adding `raise ValueError("bad query")` after `service.db.query()`.
Will you still see `close`?

<!-- verify -->
```python title="hello.py"
import asyncio

from canary_framework import Canary, dep, start, stop


class Database(Canary):
    @start
    def connect(self):
        print("open")

    def query(self):
        print("query")

    @stop
    def close(self):
        print("close")


class Service(Canary):
    db = dep(Database)


async def main():
    async with Service() as service:
        service.db.query()


asyncio.run(main())
```

```text title="python hello.py"
open
query
close
```

??? question "Who calls close if the query raises?"
    Canary starts `Database` before the body of `async with` runs. Exiting the block still
    calls `Database.close` when a query fails. You will see `close` before the traceback.
    If connecting itself fails, Canary also attempts to release partially acquired resources.
    [Try a failed startup](lifecycle.md#rollback).

</section>

## Apply the rules to your project

| Question | Where to start |
| --- | --- |
| Where does a database connection belong? | Run a SQLite query in [Quick Start](quickstart.md). |
| What determines startup and shutdown order? | [Architecture](architecture.md) explains which units can run in parallel and which must wait. |
| Does a gateway forward credentials? | Run the [Web and Cloud gateway](extensions/client.md#gateway) and inspect the headers the peer receives. |
| How can I replace an external service in tests? | [Patterns](patterns.md) covers test doubles and multiple instances. |
| Can workers finish their jobs before shutdown? | [Two-step shutdown](patterns.md#two-step-shutdown) uses a custom phase to drain work. |
| Will this work with my current framework? | [Why Canary](why-canary.md) discusses fit and integration costs. |
| Which interfaces are stable across 2.x? | Check the [API reference](api-reference.md) and [compatibility policy](versioning.md). |
