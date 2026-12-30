"""分层：依赖方向必须严格单向。

这条测试把架构从"文档里的说法"变成"可执行的约束"：任何一次让 meta 反过来 import
flow 的改动，都会在这里失败。

扩展包（``test`` / ``config`` / ``web`` / ``cloud``）与 ``core`` 平级；``web.asgi`` 是协议层，它的两个
子包 ``app`` 与 ``server`` 各站协议的一侧。目录就是依赖关系，另有三条约束：只用核心的公开导出；子包可以依赖父包、
且只用父包的公开导出，父包不 import 子包，兄弟包互不依赖；顶层包不 import 它们——所以
``import canary_framework`` 始终不带入任何第三方包。
"""

from __future__ import annotations

import ast
import pathlib
import subprocess
import sys
import tomllib
from collections.abc import Iterator

import pytest

pytestmark = pytest.mark.unit

ROOT = pathlib.Path(__file__).resolve().parent.parent / "src" / "canary_framework"

# 层号越小越底层；一个模块只能 import 同层或更低层。
LAYERS = {
    "common": 0,
    "core.meta": 1,
    "core.graph": 2,
    "core.context": 3,
    "core.flow": 4,
    "core.canary": 5,
    "core": 6,
    "": 7,
    "test": 8,
    "config": 8,
    "web": 8,
    "cloud": 8,
    "cloud.client.http": 9,
    "cloud.client": 10,
    "web.asgi.protocol": 9,
    "web.asgi": 10,
    "web.asgi.server.http": 11,
    "web.asgi.server": 12,
    "web.asgi.app.sync": 11,
    "web.asgi.app.http.connection": 12,
    "web.asgi.app.http.headers": 11,
    "web.asgi.app.http": 13,
    "web.asgi.app.metrics": 14,
    "web.asgi.app.routing.routes": 14,
    "web.asgi.app.injection": 15,
    "web.asgi.app.routing.middleware": 16,
    "web.asgi.app.routing": 17,
    "web.asgi.app.routing.dispatch": 18,
    "web.asgi.app.app": 19,
    "web.asgi.app.openapi": 20,
    "web.asgi.app": 21,
}

#: 扩展包。带点的是子包：它可以依赖自己的各级父包，除此之外扩展包之间互不依赖。
EXTENSIONS = (
    "test",
    "config",
    "cloud",
    "cloud.client",
    "web",
    "web.asgi",
    "web.asgi.app",
    "web.asgi.server",
)


def _layer(module: str) -> int:
    """最长前缀匹配。"""
    best, found = -1, LAYERS[""]
    for prefix, depth in LAYERS.items():
        if (module == prefix or module.startswith(prefix + ".")) and len(prefix) > best:
            best, found = len(prefix), depth
    return found


def _modules() -> list[tuple[str, pathlib.Path]]:
    return [
        (
            str(path.relative_to(ROOT).with_suffix("")).replace("/", ".").removesuffix(".__init__"),
            path,
        )
        for path in sorted(ROOT.rglob("*.py"))
    ]


MODULES = dict(_modules())


def _imports(source: str) -> Iterator[str]:
    """Resolve both import forms, including imports inside functions and TYPE_CHECKING."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert not node.level, "use absolute imports so layer checks see the target"
            assert node.module is not None
            for alias in node.names:
                # from 包 import 子模块 也要检查到子模块这一层。普通名字只计其来源包。
                target = f"{node.module}.{alias.name}"
                if (
                    target.startswith("canary_framework.")
                    and target.removeprefix("canary_framework.") in MODULES
                ):
                    yield target
                else:
                    yield node.module


IMPORTS = {module: set(_imports(path.read_text())) for module, path in MODULES.items()}
INTERNAL = {
    module: {
        target.removeprefix("canary_framework").lstrip(".")
        for target in names
        if target.split(".")[0] == "canary_framework"
    }
    for module, names in IMPORTS.items()
}


def test_both_import_forms_resolve_to_the_same_layer() -> None:
    assert (
        set(_imports("import canary_framework.cloud.client as client"))
        == set(_imports("from canary_framework.cloud import client"))
        == {"canary_framework.cloud.client"}
    )
    assert set(_imports("from canary_framework.core import Running")) == {"canary_framework.core"}


def test_protocol_dependencies_stay_in_their_extensions() -> None:
    """Check static imports too, including paths the import smoke test never executes."""
    for module, names in IMPORTS.items():
        external = (
            {name.split(".")[0] for name in names} - sys.stdlib_module_names - {"canary_framework"}
        )
        if module.split(".")[0] in {"", "common", "core", "test"} or module in {
            "cloud",
            "cloud.client",
            "web",
            "web.asgi",
            "web.asgi.protocol",
        }:
            assert not external, (module, external)
        if module != "cloud.client.http":
            assert "httpx" not in external, module
        if module.startswith("cloud."):
            assert external <= {"httpx"}, (module, external)


def _extension(module: str) -> str | None:
    """模块所属的扩展包：最长前缀匹配，所以 ``web.asgi.app.routing.router`` 属于 ``web.asgi.app``。"""
    owners = [e for e in EXTENSIONS if module == e or module.startswith(e + ".")]
    return max(owners, key=len, default=None)


def _parents(extension: str) -> set[str]:
    """各级父包：``web.asgi.app`` 的父包是 ``web`` 与 ``web.asgi``。"""
    parts = extension.split(".")
    return {".".join(parts[:i]) for i in range(1, len(parts))}


def test_no_module_imports_a_layer_above_itself() -> None:
    offenders = [
        f"{module} -> {target}"
        for module, imports in INTERNAL.items()
        for target in imports
        if _layer(target) > _layer(module)
    ]
    assert offenders == []


def test_every_extension_is_on_disk() -> None:
    assert sorted(p.name for p in ROOT.iterdir() if p.is_dir() and p.name != "__pycache__") == [
        "cloud",
        "common",
        "config",
        "core",
        "test",
        "web",
    ]
    for extension in EXTENSIONS:
        path = ROOT / extension.replace(".", "/")
        assert path.is_dir() or path.with_suffix(".py").is_file()


def test_extensions_use_only_public_exports_and_build_only_on_their_parents() -> None:
    """扩展包可以 import：自己包内的模块、``canary_framework.core``、自己的父包本身。

    后两者都只到包为止——``canary_framework.core.flow`` 或 ``canary_framework.web.asgi.protocol``
    是别人的内部。``from canary_framework import asgi`` 解析成 import 顶层包里的名字。
    """
    offenders: list[str] = []
    for module, imports in INTERNAL.items():
        mine = _extension(module)
        if mine is None:
            continue
        allowed = {"core", *_parents(mine)}
        offenders.extend(
            f"{module} -> {target}"
            for target in imports
            if target not in allowed and _extension(target) != mine
        )
    assert offenders == []


def test_default_install_and_core_extra_have_no_runtime_dependencies() -> None:
    """默认安装与显式 core 都保持零依赖，应用内的功能不单列安装项。"""
    with (ROOT.parents[1] / "pyproject.toml").open("rb") as file:
        project = tomllib.load(file)["project"]
    extras = project["optional-dependencies"]
    assert set(extras) == {
        "core",
        "config",
        "app",
        "server",
        "web",
        "cloud",
        "all",
        "docs",
        "test",
        "dev",
    }
    assert project["dependencies"] == extras["core"] == []
    assert extras["web"] == ["canary-framework[app,server]"]
    assert extras["cloud"] == ["httpx>=0.28"]
    assert extras["all"] == ["canary-framework[config,web,cloud]"]
    for name in ("app", "server", "config"):
        assert not any(dep.startswith("httpx") for dep in extras[name])


def test_importing_the_package_loads_nothing_but_the_core() -> None:
    """``import canary_framework`` 不带入第三方包，也不带入任何扩展包。

    放在子进程里：本进程早已 import 过 FastAPI 与 pydantic。``canary_framework.test`` 只
    依赖核心，一并验证。标准库按安装位置判断：``sys.stdlib_module_names`` 不含
    ``_missing_stdlib_info`` 这类私有模块。
    """
    probe = (
        "import sys\n"
        "import sysconfig\n"
        "import logging\n"
        "def logging_state():\n"
        "    root = logging.getLogger()\n"
        "    return (root.level, tuple(root.handlers), logging.getLoggerClass(), logging.getLogRecordFactory())\n"
        "log_before = logging_state()\n"
        "before = set(sys.modules)\n"
        "import canary_framework\n"
        "import canary_framework.test\n"
        "assert logging_state() == log_before\n"
        "added = {name.split('.')[0] for name in set(sys.modules) - before}\n"
        "stdlib = sysconfig.get_path('stdlib')\n"
        "site = tuple(sysconfig.get_path(k) for k in ('purelib', 'platlib'))\n"
        "def bundled(name):\n"
        "    origin = getattr(sys.modules[name], '__file__', None) or ''\n"
        "    shipped = origin.startswith(stdlib) and not origin.startswith(site)\n"
        "    return name in sys.stdlib_module_names or shipped\n"
        "print(sorted(n for n in added - {'canary_framework'} if not bundled(n)))\n"
        "print(sorted(n for n in sys.modules if n.startswith('canary_framework.')"
        " and n.split('.')[1] in ('config', 'web', 'cloud')))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, check=True
    )
    assert result.stdout.splitlines() == ["[]", "[]"]
