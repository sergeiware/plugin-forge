"""The output directory: an owned manifest, write-if-changed commits, and comparison."""

from __future__ import annotations

import json
import os
import stat
import tempfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from plugin_forge.errors import ForgeError, refuse
from plugin_forge.model import Artifact
from plugin_forge.source import digest

MANIFEST = PurePosixPath("plugin-forge-build.json")
FILE_MODE = 0o644
EXEC_MODE = 0o755


@dataclass
class Changes:
    written: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    unchanged: int = 0


def read_manifest(out: Path) -> dict[str, dict[str, str]] | None:
    path = out / MANIFEST
    if not path.is_file() or path.is_symlink():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    targets = data.get("targets") if isinstance(data, dict) else None
    if not isinstance(targets, dict):
        return None
    return {
        str(name): {str(k): str(v) for k, v in entry.get("files", {}).items()}
        for name, entry in targets.items()
        if isinstance(entry, dict)
    }


def manifest_artifact(targets: dict[str, dict[str, str]]) -> Artifact:
    body = {
        "generator": "plugin-forge",
        "schema_version": 1,
        "targets": {
            name: {"files": dict(sorted(files.items()))}
            for name, files in sorted(targets.items())
        },
    }
    return Artifact(MANIFEST, (json.dumps(body, indent=2) + "\n").encode("utf-8"))


def _on_disk(out: Path, path: PurePosixPath) -> tuple[bytes, bool] | None:
    current = out
    for part in path.parts:
        current = current / part
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(info.st_mode):
            raise refuse(
                "out-dir-no-symlink",
                "output",
                str(current),
                f"{current} in the output directory is a symlink",
                "remove the link; the build never writes through one",
            )
    if not stat.S_ISREG(info.st_mode):
        return None
    return current.read_bytes(), bool(info.st_mode & stat.S_IXUSR)


def preflight(out: Path, owned: set[str], files: dict[PurePosixPath, Artifact]) -> None:
    """Refuse before any write when a target path is a file the build does not own."""
    if out.is_symlink() or (out.exists() and not out.is_dir()):
        raise refuse(
            "out-dir-owned",
            "output",
            str(out),
            "the output path is not a plain directory",
            "pass --out a directory the build owns",
        )
    for path in files:
        found = _on_disk(out, path)
        if found is not None and str(path) not in owned:
            raise refuse(
                "out-dir-owned",
                "output",
                str(out / path),
                f"{path} exists in the output directory and no earlier build wrote it",
                "move the file away or pick an empty --out directory",
            )


def commit(out: Path, files: dict[PurePosixPath, Artifact], stale: set[str]) -> Changes:
    """Write each changed file through a temporary file and a rename; drop stale ones."""
    changes = Changes()
    for path, artifact in sorted(files.items()):
        if _on_disk(out, path) == (artifact.data, artifact.executable):
            changes.unchanged += 1
            continue
        target = out / path
        target.parent.mkdir(parents=True, exist_ok=True)
        handle, temporary = tempfile.mkstemp(
            dir=target.parent, prefix=f".{target.name}."
        )
        try:
            with os.fdopen(handle, "wb") as stream:
                stream.write(artifact.data)
            os.chmod(temporary, EXEC_MODE if artifact.executable else FILE_MODE)
            os.replace(temporary, target)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise
        changes.written.append(str(path))
    for name in sorted(stale - {str(path) for path in files}):
        target = out / name
        if _on_disk(out, PurePosixPath(name)) is None:
            continue
        target.unlink()
        changes.removed.append(name)
        parent = target.parent
        while parent != out and parent.is_dir() and not any(parent.iterdir()):
            parent.rmdir()
            parent = parent.parent
    return changes


def compare(
    out: Path, files: dict[PurePosixPath, Artifact], ignored: set[str]
) -> list[str]:
    """Each path where ``out`` differs from ``files``, with the reason; ``ignored`` prefixes skip."""
    differences: list[str] = []

    def skipped(name: str) -> bool:
        return any(name.startswith(prefix) for prefix in ignored)

    present: set[str] = set()
    if out.is_dir():
        for directory, _dirs, names in os.walk(out):
            for name in names:
                path = Path(directory, name).relative_to(out).as_posix()
                if not skipped(path):
                    present.add(path)
    for path, artifact in sorted(files.items()):
        name = str(path)
        present.discard(name)
        try:
            found = _on_disk(out, path)
        except ForgeError:
            differences.append(f"{name}: a symlink stands in the path")
            continue
        if found is None:
            differences.append(f"{name}: missing")
        elif found[0] != artifact.data:
            differences.append(f"{name}: content differs")
        elif found[1] != artifact.executable:
            differences.append(f"{name}: executable bit differs")
    differences.extend(f"{name}: not produced by the build" for name in sorted(present))
    return sorted(differences)


def file_digests(
    artifacts: dict[PurePosixPath, Artifact], prefix: str
) -> dict[str, str]:
    return {
        str(path): digest(artifact.data)
        for path, artifact in artifacts.items()
        if str(path).startswith(prefix)
    }
