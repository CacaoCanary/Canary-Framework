"""替换依赖：provide 登记的实例在整张图上生效，并按自身类型参与生命周期。"""

from __future__ import annotations

import pytest

from canary_framework import (
    Canary,
    DeclarationError,
    LifecycleError,
    dep,
    init,
    scope_of,
    start,
    stop,
)

pytestmark = pytest.mark.integration


class Config(Canary):
    @init
    def load(self) -> None:
        self.dsn = "real://"


class Database(Canary):
    config = dep(Config)

    @start
    def connect(self) -> None:
        self.backend = "real"

    @stop
    def close(self) -> None:
        self.backend = "closed"


class Repository(Canary):
    database = dep(Database)


class Service(Canary):
    database = dep(Database)
    repository = dep(Repository)


async def test_a_provided_unit_replaces_the_dependency_across_the_whole_graph() -> None:
    class FakeDatabase(Database): ...

    service = Service()
    fake = FakeDatabase()
    scope_of(service).provide(Database, fake)

    async with service:
        assert service.database is fake
        assert service.repository.database is fake


async def test_a_provided_unit_runs_its_own_hooks_and_reads_its_own_dependencies() -> None:
    seen: list[str] = []

    class FakeDatabase(Database):
        @start
        def connect(self) -> None:
            seen.append(f"fake.start({self.config.dsn})")

        @stop
        def close(self) -> None:
            seen.append("fake.stop")

    service = Service()
    scope_of(service).provide(Database, FakeDatabase())
    async with service:
        pass

    assert seen == ["fake.start(real://)", "fake.stop"]


async def test_a_provided_unit_enters_the_dependencies_its_own_type_declares() -> None:
    seen: list[str] = []

    class Clock(Canary):
        @init
        def load(self) -> None:
            seen.append("clock.init")

    class FakeDatabase(Database):
        clock = dep(Clock)

    service = Service()
    scope_of(service).provide(Database, FakeDatabase())
    await service.init()

    assert seen == ["clock.init"]


async def test_providing_after_the_dependency_exists_is_refused() -> None:
    service = Service()
    await service.init()

    with pytest.raises(LifecycleError, match="before the lifecycle"):
        scope_of(service).provide(Database, Database())


async def test_providing_an_instance_of_another_type_is_refused() -> None:
    with pytest.raises(TypeError, match="is not a Database"):
        scope_of(Service()).provide(Database, Config())


async def test_providing_a_unit_that_belongs_to_another_scope_is_refused() -> None:
    other = Service()
    await other.init()

    with pytest.raises(LifecycleError, match="another scope"):
        scope_of(Service()).provide(Database, other.database)


async def test_assigning_to_a_dependency_is_refused_with_a_pointer_to_provide() -> None:
    service = Service()
    await service.init()

    with pytest.raises(AttributeError, match=r"provide\(Database, replacement\)"):
        service.database = Database()


async def test_unreachable_replacement_rejects_the_whole_plan_before_taking_ownership() -> None:
    class Orphan(Canary): ...

    class Guarded(Service):
        @init
        def unexpected(self) -> None:
            pytest.fail("invalid plan ran a hook")

    root, fake, orphan = Guarded(), Database(), Orphan()
    scope = scope_of(root)
    scope.provide(Database, fake)
    scope.provide(Orphan, orphan)
    assert dict(scope.instances) == {Guarded: root}
    with pytest.raises(LifecycleError, match="before the lifecycle"):
        _ = root.database
    with pytest.raises(DeclarationError, match=r"Orphan.*not reachable"):
        await root.init()
    assert not scope.graph and dict(scope.instances) == {Guarded: root}
    with pytest.raises(LifecycleError, match="finished"):
        await root.init()
    assert not hasattr(fake, "backend")
    async with fake, orphan:
        assert fake.backend == "real"


async def test_candidates_are_checked_again_when_the_plan_takes_ownership() -> None:
    first, second, fake = Service(), Service(), Database()
    scope_of(first).provide(Database, fake)
    scope_of(second).provide(Database, fake)
    async with first:
        with pytest.raises(LifecycleError, match="another scope"):
            await second.init()
        assert first.database is fake and fake.backend == "real"
        assert Database not in scope_of(second).instances


async def test_stop_before_init_drops_candidates() -> None:
    class Fake(Database): ...

    service, fake = Service(), Fake()
    scope = scope_of(service)
    scope.provide(Database, fake)
    assert scope.resolve(Database) is Fake
    await service.stop()
    assert scope.resolve(Database) is Database
    async with fake:
        assert fake.backend == "real"


async def test_failed_attachment_does_not_keep_an_earlier_candidate() -> None:
    class RefusesAttachment(Repository):
        def __setattr__(self, name: str, value: object) -> None:
            if name == "_canary_scope":
                raise ValueError("refused scope")
            super().__setattr__(name, value)

    root, fake = Service(), Database()
    scope = scope_of(root)
    scope.provide(Database, fake)
    scope.provide(Repository, RefusesAttachment())
    with pytest.raises(ValueError, match="refused scope"):
        await root.init()
    assert dict(scope.instances) == {Service: root}
    async with fake:
        assert fake.backend == "real"
