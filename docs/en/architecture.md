---
lab: architecture
---

# Architecture

Suppose `Service` needs a database and a cache that share a configuration. One line,
`async with Service()`, starts them all. Why look up dependencies by type? Which tasks
can overlap? When the cache fails, why can the caller still be waiting for database cleanup?

## Layers

Read from the top down. Arrows show the allowed direction of imports in the core.
Expand a layer to see its role in startup.

<div class="cf-layers" markdown="1">

??? abstract "canary · Public entry points"
    `dep(Config)` declares a dependency on the class. `async with Service()` calls `init()`
    and `start()` in order and calls `stop()` when the block exits, even on a business error.
    The host only needs these public actions.

??? abstract "flow · Execution and cleanup"
    `Scope` holds instances and phase state. `graph` checks for cycles before hooks run.
    `enter` waits for prerequisites and `leave` checks for remaining users. This layer
    decides when your methods run.

??? abstract "meta · Declarations and inspection"
    `@start` marks a method. `dep()` returns a descriptor holding a type. A walk through
    the inheritance hierarchy collects declarations. Overriding an attribute replaces a
    declaration without a separate registry.

??? abstract "errors · Error contracts"
    Invalid declarations, dependency cycles and phase ordering errors have distinct types.
    Any layer can report a failure. A caller can decide whether to correct configuration
    or abort startup.

</div>

The order `canary → flow → meta → errors` allows imports pointing down across layers.
`tests/test_layering.py` inspects imports and fails on a reverse dependency.
This keeps HTTP knowledge outside the core while extensions reuse its lifecycle.

## Design and scope {#boundaries}

Follow an order request. `Server` listens, `App` opens a `Context` and `Client` sends a request
through its pool. The request returns its borrowed stream while the pool stays open for the next
caller. If the listener exits, work already in flight must still get a chance to finish.
For each change, identify who owns the resource, who observes the outcome and who can end the work.

| Owner | Required behaviour | Caller or host policy |
| --- | --- | --- |
| [Context](context.md) | One writer per execution. Children inherit bindings and the earlier deadline. Wait for children, then release borrowed resources in reverse order in the owning task. | When to start a child and whether to cancel at expiry. Bindings stay local. |
| [Client](extensions/client.md) | Each started client unit owns one native HTTPX pool. Callers borrow `http` and response streams. Response cookies never accumulate across requests. | Target, authentication, retries and idempotency. Opt in per upstream to same-origin ID and budget forwarding. |
| [Runtime](lifecycle.md#entry) | Each phase entry reports readiness and local completion separately. Cancelling an observer leaves the work running. Join local tasks before releasing dependencies. | Signals, restart, failure isolation and application exit policy. A root's `Entry` observes only its own work. |

### Acceptance cases

| Situation | Observable result | Regression tests |
| --- | --- | --- |
| Parent budget of 5 seconds, child budget of 30 | Equal deadlines. Unbounded contexts skip clock reads. Admission checks only the entry unit. | `tests/core/test_budget.py` and `test_context.py` |
| Two requests share a pool and a redirect targets another origin | Bindings stay isolated. Forwarding rejects the cross-origin send. Network timeouts can only shrink. | `tests/web/test_client.py` and `test_downstream.py` |
| Client disconnects halfway through an upload after the first response chunk | Both unread and partially read uploads close the response and release resources with `ClientDisconnect`. An expired explicit borrow raises `TimeoutError`. | `tests/web/asgi/server/test_protocol.py` and `app/test_http.py` |
| An endpoint and a nested provider validate one field | Both bounds appear in the document. Incompatible interpretations identify both declarations at export. | `tests/web/asgi/app/test_openapi.py` |
| Listener exits during registration | A direct dependent checks again after its startup hooks and rolls back. The host retains control of already started units. | `tests/web/asgi/server/test_server.py` |
| Two ongoing tasks on one unit finish at different times | First exit closes local admission. `wait()` waits for both. Old handles keep their original result after restart. | `tests/core/test_entry.py` |
| A protocol or dependency is added | The core still imports only the standard library. HTTPX stays in `web.client` and the other web extras install independently. | `tests/test_layering.py` |

Start with a reproducible scenario and its failure outcome. Prefer composition when existing
declarations, phases and contexts express the requirement. When changing identity, propagation,
ownership or exit order, update this table, regression tests and compatibility notes together.
Compare hot paths with a baseline using the same interpreter, dependencies and workload.

## Design trade-offs {#tradeoffs}

| Decision | Benefit | Cost |
| --- | --- | --- |
| Key dependencies by class | Classes sharing a name stay distinct. Type checkers can follow attributes. | One instance of each type per scope. Model [a fixed pair of databases](patterns.md#several-instances-of-one-kind) separately. |
| Check the graph before startup | A configuration error can surface before another branch opens a socket. | A slow `@init` delays `@start` even on independent branches. |
| Let independent work finish before releasing it | If one branch fails, another can finish acquisition and use its usual cleanup path. | A slow branch can delay error propagation. Set timeouts at the point of I/O. |
| Give each root its own scope | Two apps or tests run independently in one process. | Services sharing a pool need a common graph. Use [Inject](extensions/injection.md) for request data. |

## How much can parallel startup save? {#timing}

Assume configuration is ready. Only the asynchronous waits in `Database` (yellow) and
`Cache` (blue) count here. Make the cache slower than the database, then shorten the
database wait and watch the total.

<!-- canary-timing -->

Serial waiting takes `D + C`. Parallel waiting takes `max(D, C)`. With an 80 ms database
and a 40 ms cache, reducing cache latency to 10 ms still leaves the service waiting
80 ms for the database. Look for the longest dependency chain first.

This model ignores scheduling and other units. It is an estimate. Two synchronous hooks
that block the same event loop cannot overlap their waits. Read about
[blocking work](patterns.md#blocking-work-in-hooks) and [interpreting unit durations](extensions/observability.md).

## Modules

| Module | Contents |
|---|---|
| `core/errors.py` | Five exceptions, all inheriting `CanaryError` |
| `core/meta/phase.py` | `Phase` plus `init` / `start` / `stop` |
| `core/meta/dep.py` | The `Dep` descriptor |
| `core/meta/introspect.py` | One MRO walk reading dependencies and hooks, cached per class |
| `core/flow/context.py` | Execution admission, bindings, children and cleanup |
| `core/flow/entry.py` | Ongoing work, per-entry results and task cleanup |
| `core/flow/scope.py` | `Scope`, each unit's state in each phase, no-argument construction |
| `core/flow/graph.py` | Building the dependency graph and detecting cycles |
| `core/flow/invoke.py` | Calling one hook |
| `core/flow/enter.py` | `enter()`: entering a phase over the graph, dependencies first |
| `core/flow/leave.py` | `leave()`: leaving a phase over the graph, the unit first |
| `core/canary.py` | The `Canary` base class and `dep()` |

## Extensions

`test`, `config` and `web` sit beside `core`:

| Package | Contents | Builds on | Third-party dependencies |
|---|---|---|---|
| `test/` | `running` and `unit` | `core` | none |
| `config/` | `Settings` | `core` | pydantic-settings |
| `web/` | Shared request ID and budget header conventions | `core` | none |
| `web/client.py` | [HTTP client](extensions/client.md) and outbound propagation | `core`, `web` | httpx |
| `web/asgi/` | `Application`, `connection_context` and `dispatch` | `core` | none |
| `web/asgi/app/` | Application units, endpoint table and request handling | `core`, `web`, `web.asgi` | pydantic, python-multipart for multipart uploads |
| `web/asgi/server/` | The server unit: `Server` | `core`, `web.asgi` | uvicorn, h11, wsproto |

`web/asgi` is split along the two sides of the protocol. `app` is the application side: an
application unit is itself an ASGI application and can be handed to any ASGI server. `server`
is the server side: it serves any ASGI application. Neither depends on the other; they share
only the protocol layer in their parent, so this framework's application under someone else's
server, and someone else's application under this framework's server, both work with no
adapter in between.

Three more constraints are asserted by `tests/test_layering.py`:

- an extension imports only what others export publicly: `canary_framework.core`, never
  `core.flow` or `core.meta`;
- the directory tree is the dependency graph: a subpackage may build on its parent
  (`web.asgi.app → web.asgi`, `web.asgi.server → web.asgi`), a parent never imports a child,
  and siblings do not depend on each other — again only as far as the package;
- the top-level package imports no extension, so `import canary_framework` never loads a
  third-party package.

When two extensions need the same thing, it is extracted into their common parent, rather
than one depending on the other — that is why `dispatch` lives in `web/asgi`.

## Why count only the entry unit?

An [execution context](context.md) increments one counter on the entry unit's `start` record.
Shutdown closes admission and waits for zero. During the wait the unit stays `entered`, so
existing graph edges protect the pool it uses. Cancelling the wait leaves the unit usable.
It moves to `leaving` when shutdown hooks begin.

Registration and release each cost O(1) on average regardless of graph size. Writes stay
local and reads walk at most the nesting depth. Binding maps, resource lists and waiters are
allocated on demand. Inheriting a reference lets a child task read bindings. Explicitly
entering a child execution makes the parent wait for it.

## How a request runs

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

## Markers, not rewriting

Decorators write one marker on a method and never rewrite the class. Units keep every property
of a plain class: subclassing, mixins, nesting.

| Marker | Written by | Read by |
|---|---|---|
| `__canary_phases__` | Phase decorators | `introspect` (which methods belong to which phase) |
| `_canary_scope` | `Scope.adopt` | `Dep.__get__` (where to resolve a dependency) |

Dependencies are not expressed with a marker at all: a `Dep` is a class attribute, so it holds
the class object itself rather than a name.

## Resolving dependencies and hooks

One MRO walk collects dependencies and marked attribute names together, and the result is
cached per class — declarations do not change after class creation.

Dependencies and hooks both resolve by **attribute name**, so the semantics match ordinary
attributes and methods:

- A subclass overriding a hook of the same name replaces it; use `super()` to compose.
- A subclass overriding it without re-marking it removes the hook.
- Mixin hooks under different names all apply, base class first.
- A subclass writing another `dep()` under the same name replaces that dependency; overriding
  the name with something that is not a `dep()` drops it.

## The dependency graph

The first time a unit is entered, it joins the scope's dependency graph together with
everything it depends on. Nodes are the types units are registered under; edges come from
`dep()` declarations, resolved through `Scope.provide()` substitutions. The graph is static —
`dep()` is a class-level declaration and substitutions are refused once the lifecycle has begun
— so it is built once and never changes.

Building it is an iterative depth-first walk. A **cycle** is found there, before any hook runs,
and reported with the path that reaches it. A node joins only after its dependencies have, so
the graph's insertion order is itself a topological order.

## Unit state

Each unit has one state per phase:

| State | Meaning |
|---|---|
| idle | Not entered, or left |
| entering | Claimed by an `enter()`: waiting for its dependencies, or running its hooks |
| entered | Every hook succeeded |
| failed | Failed or cancelled while entering, and not left yet |
| leaving | Running its leave hooks — it still uses its dependencies meanwhile |

A unit is **in use** while a dependent is entering, entered, failed or leaving. That one
definition decides both when a unit may be left and whether a dependency may start. Waiting
still uses futures — a dependent waits on the outcome of its dependency's entering, and a
second `leave()` of the same unit waits on the first — but what a unit *is* is always read from
its state, never pieced together.

### Why the result belongs to one entry

A unit can stop and restart. A concurrent stop can reset its `Track` before the waiter
resumes. `enter()` reads the `Entry` from the future captured for that round, so all waiters
see the same result. Ordinary hooks share an empty, completed result. Only hooks returning
`Running` hand over ongoing work. [Readiness and completion](lifecycle.md#entry) determine
when dependents can start and when observers receive the outcome, respectively.

## The two rules

**Entering** runs dependencies first. `enter()` claims the idle units the call reaches and gives
each a task that waits for its dependencies and then runs its hooks, so independent units enter
concurrently and nothing recurses. A unit another call is already entering is waited on, not
run again.

**Leaving** runs the unit first. `leave()` skips a unit that is in use and otherwise runs its
leave hooks; either way it then tries each dependency the same way, concurrently, each in a
task of its own. A unit that was skipped or idle is passed through once per call; a unit that
actually left always carries on to its dependencies, since one of them may have just lost its
last user. The work of one call is therefore proportional to the size of the graph.

The two rules mirror each other on the same graph, and that symmetry is what makes `stop()` a
unit action like `init()` and `start()`. A phase names the phase that runs when it is left with
`leave`; `start`'s is `stop`.

## Concurrency and failure

A failure does not cancel other units: every unit finishes on its own. A unit whose dependencies
did not all enter runs no hooks and fails with the same exception. When the phase has a `leave`,
a unit that fails or is cancelled leaves at once — without the in-use check, since the
dependents waiting on it never used it — and then tries its dependencies. So a failed `enter()`
returns only after everything it brought up has been released, except what other running units
still use. Without a `leave`, failed units return to idle when the call returns, so it can be
retried.

The failures are then reduced to the real ones — a failure reached through several paths is
reported once. Waiting on another unit never cancels it. When the caller cancels `enter()`, the
same rollback completes before the cancellation propagates; leave errors that a cancellation
cannot carry go to the event loop's exception handler.

## Invariants

1. Units are always constructed by the framework with no arguments.
2. One instance per type per scope; two separately constructed roots are two unrelated graphs.
3. Decorators only declare and never rewrite, so units stay plain classes.
4. Dependencies exist from `@init` onward.
5. Every `@init` completes before any `@start` runs.
6. `stop()` is the single reclamation path, shared by success and failure, and is idempotent.
   It undoes the `start` records it reclaims, so the graph can start again.
7. A unit is never stopped while a unit that depends on it is starting, running or stopping.
   Once eligible to stop, it waits for registered executions to leave.
8. A failed `start()` returns only after releasing what it brought up.
9. Cycles are reported before any hook runs.
10. The framework knows no shells; hosting is either a context manager or the three explicit
   methods.
