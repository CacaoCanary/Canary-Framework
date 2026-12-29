# Versioning & Compatibility

Since 1.0.0, Canary Framework has applied [Semantic Versioning](https://semver.org/) to the
[stable public API of the core](#public-api). [Extensions](#extensions) share the core's
version number. Their APIs are provisional and may change in a minor release.
Versions before 1.0 made no compatibility guarantees.

## What each number means

| Release | May contain |
|---|---|
| Patch — `1.0.x` | Bug fixes and documentation. No new public names. |
| Minor — `1.x.0` | New features and deprecations that preserve the stable public API of the core. |
| Major — `x.0.0` | Breaking changes, each listed in the changelog with a migration path. |

### Exception when upgrading from 1.0

Version 1.1 introduced two breaking changes for code that drives the engine directly.
`enter()` and `leave()` replaced `advance()` and `unwind()`, respectively. Calling `stop()`
on a unit still in use now skips that unit instead of reclaiming the whole graph.
See [What's New in 1.1](whats-new-1.1.md) for the new signatures and migration examples.

### Check the return value of `enter()` when upgrading from 1.4.0 {#entry-result}

`await enter(unit, phase)` now returns an [`Entry`](api-reference.md#entry). Calls that only
wait for readiness can stay as they are. Remove any assertion that the result is `None`.
Wrappers that forward the result should update their return annotation to `Entry`. To keep
returning `None`, simply await the call without returning its result. `unit.init()`,
`unit.start()` and `async with unit` retain their return values.

## The public API {#public-api}

The stability promise covers:

- every name exported from `canary_framework` (listed in `__all__`), with the signatures and
  behaviour described in these docs;
- the exception types raised in the situations the docs describe;
- the lifecycle rules: dependency order, one run per unit and phase, the barrier between `init`
  and `start`, reverse-order reclamation, restart after `stop()`.

It does **not** cover:

- anything under `canary_framework.core.*` that is not re-exported from `canary_framework`;
- names that start with an underscore;
- the text of exception messages and notes;
- the shape of `Scope`'s record attributes — `graph`, `dependents`, `tracks`, `known` and
  `keys`. They are there for inspection and debugging, and may change in a minor release.
  `Scope.instances`, `Scope.instance()`, `Scope.provide()`, `Scope.resolve()` and
  `Scope.key_of()` are covered.

## Extensions {#extensions}

`canary_framework.test`, `canary_framework.config` and `canary_framework.web` (with
`web.client`, `web.asgi`, `web.asgi.app` and `web.asgi.server` under it) ship with the core
and share its version number, but are **provisional** for now: until each is declared stable,
its API may change in a minor release, with every change recorded in the changelog. The
stability promise above covers the core only.

The core depends on no extension, and `import canary_framework` loads neither them nor their
third-party dependencies.

## Deprecation

The core removes names or behaviours from its stable public API only in a major release.
For at least one minor release before removal, using the deprecated API emits a
`DeprecationWarning` naming its replacement. The changelog lists every deprecation.

## Supported versions

Only the latest minor release receives fixes, including security fixes. If you use provisional
extensions, check the [changelog](https://github.com/CacaoCanary/Canary-Framework/blob/main/CHANGELOG.md)
for API changes before upgrading.

## Python versions

Each release supports the Python versions listed on PyPI (currently 3.12 to 3.15). Support for a
Python version that has reached its end of life may be dropped in a minor release; the changelog
says so.

## Releases

Releases are cut from `main` by pushing a `vX.Y.Z` tag. The notes for each release are the
matching section of the [changelog](https://github.com/CacaoCanary/Canary-Framework/blob/main/CHANGELOG.md),
followed by the list of merged pull requests.
