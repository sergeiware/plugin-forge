"""Shared helpers for the plugin-forge suite.

Kept out of ``conftest.py`` so a ``from ... import`` resolves to this file when a host
repository's own ``tests/conftest.py`` is collected in the same run.
"""

from __future__ import annotations

import ast
import io
import os
import shutil
import subprocess
import sys
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import dataclass
from pathlib import Path

from plugin_forge.cli import main

try:
    from fleet_testkit.client import current as _lease
    from fleet_testkit.spawn import run as _spawn_run
except ModuleNotFoundError:
    _lease = _spawn_run = None

PACKAGE = Path(__file__).resolve().parents[1]
FIXTURES = PACKAGE / "tests" / "fixtures"
SOURCE = FIXTURES / "source"
GOLDEN = FIXTURES / "golden"
ADAPTERS = FIXTURES / "adapters"
SURFACES_GROUP = "plugin_forge.surfaces.v1"
ADMISSION_GROUP = "plugin_forge.admission.v1"
TEST_MODULES = (
    "forge_test_surfaces",
    "forge_test_disabled",
    "forge_test_duplicate",
    "forge_test_policies",
)


@dataclass
class Result:
    code: int
    out: str
    err: str


def forge(*argv: object) -> Result:
    """Run the command-line entry point in process, as the console script does."""
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = main([str(arg) for arg in argv])
        except SystemExit as exit_:
            code = exit_.code if isinstance(exit_.code, int) else 1
    return Result(code, out.getvalue(), err.getvalue())


def run(
    argv: list[object], *, env: dict[str, str] | None = None, cwd: Path | None = None
):
    argv = [str(arg) for arg in argv]
    if _spawn_run is not None and _lease() is not None:
        return _spawn_run(argv, env=env, cwd=cwd, check=False, timeout=300)
    return subprocess.run(  # fleet-testkit: allow standalone package suite: no supervisor to own the process
        argv, env=env, cwd=cwd, capture_output=True, text=True, check=False, timeout=300
    )


def copy_source(tmp_path: Path) -> Path:
    """A private copy of the example source; returns the folder holding forge.toml."""
    target = tmp_path / "source"
    shutil.copytree(SOURCE, target, symlinks=True)
    return target.resolve()


def append_config(source: Path, text: str) -> None:
    config = source / "forge.toml"
    config.write_text(
        config.read_text(encoding="utf-8") + "\n" + text, encoding="utf-8"
    )


def tree(root: Path) -> dict[str, tuple[bytes, int, int]]:
    """Every file under ``root`` with its bytes, modification time and mode."""
    found = {}
    for path in sorted(root.rglob("*")):
        info = path.lstat()
        key = path.relative_to(root).as_posix()
        if path.is_file():
            found[key] = (path.read_bytes(), info.st_mtime_ns, info.st_mode)
        else:
            found[key] = (b"", info.st_mtime_ns, info.st_mode)
    return found


def tree_bytes(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def install_distribution(
    site: Path,
    name: str,
    entries: list[tuple[str, str, str]],
    modules: tuple[str, ...] = (),
) -> None:
    """Write an installed-distribution record into ``site``, as an installer would."""
    info = site / f"{name.replace('-', '_')}-0.1.0.dist-info"
    info.mkdir(parents=True)
    (info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {name}\nVersion: 0.1.0\n", encoding="utf-8"
    )
    groups: dict[str, list[str]] = {}
    for group, entry, value in entries:
        groups.setdefault(group, []).append(f"{entry} = {value}")
    (info / "entry_points.txt").write_text(
        "".join(
            f"[{group}]\n" + "\n".join(lines) + "\n\n"
            for group, lines in groups.items()
        ),
        encoding="utf-8",
    )
    for module in modules:
        shutil.copyfile(ADAPTERS / f"{module}.py", site / f"{module}.py")


def foreign_imports(directory: Path) -> list[str]:
    """Each import under ``directory`` outside the standard library and this package."""
    allowed = set(sys.stdlib_module_names) | {"plugin_forge", "__future__"}
    found = []
    for module in sorted(directory.rglob("*.py")):
        for node in ast.walk(ast.parse(module.read_text(encoding="utf-8"))):
            names = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module]
            found.extend(
                f"{module.name}: {name}"
                for name in names
                if name.split(".")[0] not in allowed
            )
    return found


_RECORDERS: list[list[str]] = []
_HOOKED: list[bool] = []


def _audit(event: str, args: tuple) -> None:
    if event == "open" and _RECORDERS and args:
        target = args[0]
        if isinstance(target, (str, bytes, os.PathLike)):
            _RECORDERS[-1].append(os.fsdecode(target))


@contextmanager
def opened_files():
    """Record the path of every file the process opens inside the block."""
    if not _HOOKED:
        sys.addaudithook(_audit)
        _HOOKED.append(True)
    seen: list[str] = []
    _RECORDERS.append(seen)
    try:
        yield seen
    finally:
        _RECORDERS.remove(seen)


def under(paths: list[str], folder: Path) -> list[str]:
    prefix = str(folder.resolve())
    return [
        path for path in paths if path == prefix or path.startswith(prefix + os.sep)
    ]
