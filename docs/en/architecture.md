---
lab: architecture
---

# Framework Architecture

Canary separates the declaration of a unit from the state of a particular run.
Class-level dependencies and lifecycle callbacks describe the reusable structure.
For each run, the framework builds an execution plan from the root, its declarations,
and the instances supplied in its scope. The scheduler advances the lifecycle according
to the plan and records progress and results in the scope.

Consider a `Service` that depends on `Database` and `Cache`, both of which depend on
`Config`. The configuration needs to be initialized only once. The database and cache
can start concurrently, and both must wait for the service to exit on shutdown.

## Layers

The following layers show how the core organizes its responsibilities. Arrows indicate the permitted direction of imports.

<div class="cf-layers" markdown="1">

??? abstract "canary · Public entry points"
    `dep(Config)` declares a dependency on the class. `async with Service()` calls `init()`
    and `start()` in order and calls `stop()` when the block exits, even on a business error.
    The host only needs these public actions.

??? abstract "flow · Scheduling and shutdown"
    The scheduler follows the compiled stages. Each unit waits for its dependencies during startup and for its consumers during shutdown.

??? abstract "context · One execution"
    `Context` borrows an entry unit, tracks bindings and deadlines and releases resources in reverse order.

??? abstract "graph · Dependencies and instances"
    `Plan` records edges and stage order. One root owns a `Scope` containing instances, progress and each stage's `Entry`.

??? abstract "meta · Declarations and inspection"
    `@start` marks a method. `dep()` returns a descriptor holding a type. A walk through
    the inheritance hierarchy collects declarations. Overriding an attribute replaces a
    declaration without a separate registry.

??? abstract "common · Errors and logging"
    `CanaryError` lets callers handle failures by type. `CanaryLog` uses loggers configured by the host.
    Both depend only on the standard library.

</div>

The order `canary → flow → context → graph → meta → common` allows imports pointing down across layers.
`tests/test_layering.py` inspects imports and fails on a reverse dependency.
This keeps HTTP knowledge outside the core while extensions reuse its lifecycle.

## Declaration Metadata

Phase decorators attach metadata to methods. The framework reads that metadata from class
attributes, preserving Python's rules for inheritance, mixins, and nesting.
The following table lists the principal internal markers.

| Marker | Written by | Read by |
|---|---|---|
| `__canary_phases__` | Phase decorators | `introspect` (which methods belong to which phase) |
| `__canary_target__` | Unit class keyword `target=` | Plan compiler (minimum stage for readiness) |
| `_canary_scope` | Scope at registration | `Dep.__get__` (where to resolve a dependency) |

Dependencies are not expressed with a marker at all: a `Dep` is a class attribute, so it holds
the class object itself rather than a name.

## Resolving Dependencies and Hooks

One MRO walk collects dependencies and marked attribute names together, and the result is
cached per class — declarations do not change after class creation.

Dependencies and hooks both resolve by **attribute name**, so the semantics match ordinary
attributes and methods:

- A subclass overriding a hook of the same name replaces it; use `super()` to compose.
- A subclass overriding it without re-marking it removes the hook.
- Mixin hooks under different names all apply, base class first.
- A subclass writing another `dep()` under the same name replaces that dependency; overriding
  the name with something that is not a `dep()` drops it.

## From Declarations to an Execution Plan

Consider `Host → Daemon → Worker`. Daemon must enter `serving` after startup, and Worker must stay online through `drain`.
Only the root calls host methods, so overriding `Daemon.start()` loses the extra step when embedded.
Declaring `target=serving` makes the requirement travel with Daemon.

| Stage | Order |
|---|---|
| `init` | Worker → Daemon → Host |
| `start` | Worker → Daemon → Host |
| `serving` | Worker → Daemon → Host |
| `drain` | Host → Daemon → Worker |
| `stop` | Host → Daemon → Worker |

`dep` orders units within each stage. To use resources Daemon acquires in `serving`, Host must wait until its own
`serving` hook or later. Independent branches may overlap within any stage.

## Lifecycle Control by the Root

Suppose A and B share a pool. If A can stop and restart, the pool can regain a consumer while B shuts down.
With one root, the set of consumers can only shrink once shutdown begins. The pool waits for A and B once each.
Separate roots give independent shutdown at the cost of sharing the same pool instance.

## Progress, Results, and Ownership

Scope records the completed prefix and whether shutdown has begun. Only the changing stage needs to distinguish
partial acquisition from local readiness. Cleanup responsibility starts before the first hook. Failure and cancellation
unwind in the same order. Units blocked before acquisition have no exit hook to run.

`ready` means the whole graph reached its target. `entry_of(unit, phase)` can observe a local result earlier.
`Entry.wait()` follows just the ongoing work of that unit and stage. Task completion never restarts the graph.
Diagnostics retain timings and outcomes without tasks, exceptions or tracebacks. Scheduling never consults them.

## Concurrent Startup and the Critical Path {#timing}

Once `Config` is ready, the extent to which startup of `Database` and `Cache` can overlap
depends on whether their callbacks yield control to the event loop. The following model
includes only the asynchronous waits for the database (yellow) and cache (blue).

<!-- canary-timing -->

Serial waiting takes `D + C`. Parallel waiting takes `max(D, C)`. With an 80 ms database
and a 40 ms cache, reducing cache latency to 10 ms still leaves the service waiting
80 ms for the database. Look for the longest dependency chain first.

This model ignores scheduling and other units. It is an estimate. Two synchronous hooks
that block the same event loop cannot overlap their waits. Read about
[blocking work](patterns.md#blocking-work-in-hooks) and [interpreting unit durations](extensions/observability.md).

## Execution Registration on the Entry Unit

`Context(unit)` increments one counter. Each dependency waits for its consumers on exit, so the existing edges protect the whole path.
Admission and release take a constant number of lookups plus checks on local ongoing work. Requests never traverse the graph or stage chain.
Explicit child executions extend the parent lifetime. Copied context variables only allow reading bindings. Cancelling a shutdown wait cannot reopen admission.

## Web Request Processing

During `@init`, `App` builds the endpoint table for each mount path and resolves parameter
sources, provider dependencies and middleware order. [OpenAPI](extensions/openapi.md)
reads this same table without invoking providers.

1. When enabled, [`Monitor.wrap`](extensions/observability.md) assigns a request ID before routing.
2. After routing, [`@use`](extensions/middleware.md) runs from application to router to endpoint.
   A guard can reject a request before any endpoint provider runs.
3. The binder validates all inputs and resolves [`Inject`](extensions/injection.md) in dependency
   order. The endpoint runs, optional response validation follows and middleware unwinds.
4. The `call` scope closes before HTTP transmission. After the last chunk or a disconnect,
   the `request` scope closes, uploaded files are released and the monitor records the
   outcome and elapsed time.

ASGI delivers uploads and disconnects through the same `receive`. Two readers could steal
each other's messages. Prefetching one chunk would stall on a longer upload. By default,
the disconnect watcher takes over when `call` ends. An [explicit upload borrow](extensions/http.md)
defers that transfer until the input ends, is closed or expires. HTTP enforces the deadline
supplied by `Context`. The task that entered `request` releases its resources only after the
writer and watcher have both exited.

WebSocket endpoints bind inputs at handshake time. Both scopes span the message loop
and each connection has its own provider cache.

## Algorithmic Costs

For V units, E dependency edges and P distinct phases, iterative DFS builds the topological order and reverse edges.
Memoizing depths along predecessor chains and checking the deepest target takes total planning time to O(V + E + P)
apart from reading declarations. Cycles and conflicts fail before hooks run.

Each scheduled layer costs O(V + E) plus user hooks, task health checks and actual waits.
The plan and current scheduling layer take O(V + E + P) space. Per-unit stage diagnostics separately take up to O(VP).

## Design Trade-offs {#tradeoffs}

| Decision | Benefit | Cost |
| --- | --- | --- |
| Key dependencies by class | Classes sharing a name stay distinct. Type checkers can follow attributes. | One instance of each type per scope. Model [a fixed pair of databases](patterns.md#several-instances-of-one-kind) separately. |
| Check the graph before startup | A configuration error can surface before another branch opens a socket. | A slow `@init` delays `@start` even on independent branches. |
| Let independent work finish before releasing it | If one branch fails, another can finish acquisition and use its usual cleanup path. | A slow branch can delay error propagation. Set timeouts at the point of I/O. |
| Give each root its own scope | Two apps or tests run independently in one process. | Services sharing a pool need a common graph. Use [Inject](extensions/injection.md) for request data. |

## Modules

| Module | Contents |
|---|---|
| `common/error.py` | Five exceptions, all inheriting `CanaryError` |
| `common/log.py` | [CanaryLog](logging.md), an extensible standard logging adapter |
| `core/meta/phase.py` | `Phase` plus `init` / `start` / `stop` |
| `core/meta/dep.py` | The `Dep` descriptor |
| `core/meta/introspect.py` | One MRO walk reading dependencies and hooks, cached per class |
| `core/context/execution.py` | Execution admission, bindings, children and cleanup |
| `core/graph/entry.py` | Ongoing work, per-entry results and task cleanup |
| `core/graph/scope.py` | Identity, progress, borrowers and diagnostics |
| `core/graph/plan.py` | Compile the dependency graph and stage chain, validate declarations |
| `core/flow/invoke.py` | Call hooks and accept ongoing work |
| `core/flow/enter.py` | Advance to the initialization barrier or readiness target |
| `core/flow/leave.py` | Seal admission and unwind the graph |
| `core/canary.py` | The `Canary` base class and `dep()` |

## Extensions

`test`, `config`, `web` and `cloud` sit beside `core`.

| Package | Contents | Builds on | Third-party dependencies |
|---|---|---|---|
| `test/` | `running` and `unit` | `core` | none |
| `config/` | `Settings` | `core` | pydantic-settings |
| `cloud/client/` | [HTTP client](extensions/client.md) and outbound propagation | `core` | httpx |
| `web/` | Request ID lookup and inbound budget header conventions | `core` | none |
| `web/asgi/` | `Application`, `connection_context` and `dispatch` | `core` | none |
| `web/asgi/app/` | Application units, endpoint table and request handling | `core`, `web`, `web.asgi` | pydantic, python-multipart for multipart uploads |
| `web/asgi/server/` | The server unit: `Server` | `core`, `web.asgi` | uvicorn, h11, wsproto |

Within `web/asgi/app/`, `http/` handles connections, forms, requests and responses.
`injection/` compiles signatures into binding plans. `routing/` handles matching, middleware
and dispatch. Access logs and `Monitor` share completion tracking in `metrics/`.
`openapi/` builds contracts from the endpoint table. Import the public API from `canary_framework.web.asgi.app`.

Web and Cloud share the core `Context`, its `REQUEST_ID` binding and the remaining budget.
`Monitor` binds the ID on ingress. `Client` reads it when forwarding is enabled. A worker can
bind the same key itself. Each side handles its own HTTP encoding or decoding, with integration
tests checking agreement. A `dep(Client)` manages the local connection pool. The remote service
has its own root.

### Dependencies Between Extensions

`web.asgi.app` and `web.asgi.server` implement the application and server sides of ASGI.
Both depend on the protocol definitions in `web.asgi` and can be installed independently.
Other ASGI servers can host a Canary application unit, and `Server` can host a third-party
ASGI application directly.

The tests in `tests/test_layering.py` enforce the following module dependency rules.

- Extensions use the public interface of `canary_framework.core`. Modules such as `core.flow` and `core.meta` are internal to the core.
- A subpackage can use the public interface of its parent. Parents do not import their children, and sibling extensions have no direct dependencies on one another.
- The top-level package does not import extensions, so `import canary_framework` requires only the standard library.

Functionality shared by multiple extensions can reside in their common parent package.
For example, `dispatch` is defined in `web.asgi` and is available for composing ASGI
applications on either side of the protocol.

## Design and Scope {#boundaries}

Follow an order request. `Server` listens, `App` opens a `Context` and `Client` sends a request
through its pool. The request returns its borrowed stream while the pool stays open for the next
caller. If the listener exits, work already in flight must still get a chance to finish.
For each change, identify who owns the resource, who observes the outcome and who can end the work.

| Owner | Required behaviour | Caller or host policy |
| --- | --- | --- |
| [Context](context.md) | One writer per execution. Children inherit bindings and the earlier deadline. Wait for children, then release borrowed resources in reverse order in the owning task. | When to start a child and whether to cancel at expiry. Bindings stay local. |
| [Client](extensions/client.md) | Each started client unit owns one native HTTPX pool. Callers borrow `http` and response streams. Response cookies never accumulate across requests. | Target, authentication, retries and idempotency. Opt in per upstream to same-origin ID and budget forwarding. |
| [Runtime](lifecycle.md#entry) | Each phase entry reports readiness and local completion separately. Cancelling an observer leaves the work running. Join local tasks before releasing dependencies. | Signals, restart, failure isolation and application exit policy. A root's `Entry` observes only its own work. |

### Instance and Resource Ownership

| Design | Decision | Reason |
| --- | --- | --- |
| Adopt a root later or construct on lookup | Remove `Scope.adopt` and `Scope.instance`. Reading `dep` only looks up registered instances. | Only a reachable plan justifies construction. |
| Take ownership at registration | `provide` proposes a replacement. Claim candidates together after validation and discard them on failure or early stop. | Replacements can change the reachable graph. |
| Infer ownership from a returned manager | `return` passes a value. Use `yield` or explicit `Context.enter` to register cleanup. | A borrowed pool and a newly acquired handle may implement the same protocol. |
| Create roots on inspection or duplicate endpoint lists | Idle monitors return an empty snapshot. Only `App.endpoints` stores the ordered list. | Inspection needs no driver rights. Dispatch and documentation share frozen `Endpoint` and `Param` fields. |
| Save a middleware continuation for other tasks | `call_next` is local to the layer and task. Consumption or exit drops its references. | Replay after the request bypasses admission and resource tracking. |
| Give probes a separate lifecycle | Checks use `Context(scope.root)` and the existing synchronous worker wait. | Root admission covers siblings. A slow check may delay shutdown of the entire graph. |

`Guard` shares rejection rules across two protocols. `OpenAPI` combines routes and documentation.
`request_id()` reads the same key. `running` and `unit` support tests. These helpers stay in
extensions. HTTP methods and parameter sources share their respective compilation paths.
None has a separate resource registry or scheduler.

### Shutdown Order for Ongoing Work

A `Worker` hands work to `Running` at `@start` and flushes a file in the task's `finally`.
Shutdown calls `Worker.@stop` to signal the task, joins it, then closes `dep(Storage)`.
Closing a field inside `Worker.@stop` could leave the task flushing a closed file.
Even a declared dependency is insufficient if its storage opens at a later stage and
closes earlier. Let the task own its file or choose stages that cover its entire use.

### Behavioral Contracts and Regression Tests

| Situation | Observable result | Regression tests |
| --- | --- | --- |
| Parent budget of 5 seconds, child budget of 30 | Equal deadlines. Unbounded contexts skip clock reads. Admission checks only the entry unit. | `tests/core/test_budget.py` and `test_context.py` |
| Two requests share a pool and a redirect targets another origin | Bindings stay isolated. Forwarding rejects the cross-origin send. Network timeouts can only shrink. | `tests/cloud/test_client.py` and `tests/test_downstream.py` |
| Client disconnects halfway through an upload after the first response chunk | Both unread and partially read uploads close the response and release resources with `ClientDisconnect`. An expired explicit borrow raises `TimeoutError`. | `tests/web/asgi/server/test_protocol.py` and `app/test_http.py` |
| An endpoint and a nested provider validate one field | Both bounds appear in the document. Incompatible interpretations identify both declarations at export. | `tests/web/asgi/app/test_openapi.py` |
| A dependency requires a custom stage | The deepest compatible target wins. Conflicts fail before any hook runs. | `tests/core/test_plan.py` |
| Two units share a resource | Only the root can shut down. Both units exit before the shared resource closes. Re-entry fails. | `tests/core/test_stop.py`, `test_restart.py` |
| A WebSocket is still receiving during shutdown | The server signals disconnect and waits for the request to finish before releasing the application's custom stage. | `tests/web/asgi/app/test_integration.py` |
| Listener exits during registration | Direct dependents and stage barriers check ongoing work. A startup failure unwinds the entire graph. | `tests/web/asgi/server/test_server.py` |
| Two ongoing tasks on one unit finish at different times | First exit closes local admission. `wait()` waits for both. Old handles keep their original result after shutdown. | `tests/core/test_entry.py` |
| Unreachable replacement or a task offered to two roots | Reject invalid candidates before hooks. Reject the second owner without cancelling the task. | `tests/core/test_provide.py` and `test_entry.py` |
| Last shutdown waiter cancelled | Report late failures once to the loop unless a waiter receives them. | `tests/core/test_stop.py` |
| Cancellation interrupts release | Exit once in the original task. Outer managers see cancellation. See the [independent return example](context.md). | `tests/core/test_context.py` and `tests/test_docs.py` |
| Returning an entered manager or timing out a probe thread | Exit the manager once. Keep the borrow until the thread finishes. | `tests/web/asgi/app/test_injection.py` and `test_observability.py` |
| Short-circuiting middleware or reading the endpoint plan | Expired continuations cannot run. Public fields cannot rewrite dispatch. | `tests/web/asgi/app/test_middleware.py` and `test_endpoints.py` |
| A protocol or dependency is added | The core still imports only the standard library. Only `cloud.client.http` imports HTTPX. Web and Cloud install independently. | `tests/test_layering.py` |

Start with a reproducible scenario and its failure outcome. Prefer composition when existing
declarations, phases and contexts express the requirement. When changing identity, propagation,
ownership or exit order, update this table, regression tests and compatibility notes together.
Compare hot paths with a baseline using the same interpreter, dependencies and workload.
