# What’s new in Canary 2.1

Upgrading from 2.0 preserves public imports and lifecycle behaviour.
If you use 1.x, start with the [2.0 migration guide](whats-new.md).

## Python Logging Integration

Configure Python logging at your application entry point and enable INFO for Canary.

```python
import logging

logging.basicConfig()
logging.getLogger("canary_framework").setLevel(logging.INFO)
```

You can now see stage outcomes for each unit, the listening address, and completion records for HTTP
requests and WebSocket connections. Access records use route templates. With
[Monitor](extensions/observability.md), they share the request ID and timing of each completion event.

Keep using `logging.getLogger(__name__)` in business code. Subclass [CanaryLog](logging.md)
to add shared fields or domain methods. The core still depends only on the standard library.

## Application and Framework Modules

The [project layout guide](quickstart.md#layout) follows a library loan through an entry point,
a router, a business unit and a database. The [architecture guide](architecture.md)
maps the reorganized core and ASGI application for extension authors.
