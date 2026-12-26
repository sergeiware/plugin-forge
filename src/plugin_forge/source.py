"""The source reader: one resolved root, refusals before any open, a digest snapshot."""

from __future__ import annotations

import hashlib
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from plugin_forge.errors import Diagnostic, ForgeError, Location, refuse

_READ_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def normalize(raw: object, *, component: str, origin: str) -> PurePosixPath:
    """Return ``raw`` as a normalized relative POSIX path, or refuse it by rule."""
    if not isinstance(raw, str) or not raw.strip():
        raise refuse(
            "path-relative",
            component,
            origin,
            f"path {raw!r} is not a non-empty string",
            "name a relative POSIX path inside the source root",
        )
    if "\\" in raw:
        raise refuse(
            "path-posix",
            component,
            origin,
            f"path {raw!r} uses a backslash",
            "write the path with forward slashes",
        )
    if raw.startswith("/") or (len(raw) > 1 and raw[1] == ":"):
        raise refuse(
            "path-relative",
            component,
            origin,
            f"path {raw!r} is absolute",
            "name the path relative to the source root",
        )
    parts = [part for part in raw.split("/") if part not in ("", ".")]
    if ".." in parts:
        raise refuse(
            "path-no-parent",
            component,
            origin,
            f"path {raw!r} holds '..'",
            "name a path inside the source root without '..'",
        )
    if not parts:
        raise refuse(
            "path-relative",
            component,
            origin,
            f"path {raw!r} names the source root itself",
            "name a file or folder inside the source root",
        )
    return PurePosixPath(*parts)


@dataclass(frozen=True)
class SourceReader:
    """An unopened view of a selection, handed to an adapter that owns admission."""

    root: Path
    paths: tuple[PurePosixPath, ...]
    revision: str


@dataclass
class SourceTree:
    """Every read of a source root goes through here."""

    root: Path
    label: str = "source"
    snapshot: dict[PurePosixPath, str] = field(default_factory=dict)
    seen: dict[str, PurePosixPath] = field(default_factory=dict)

    @classmethod
    def open_root(cls, root: Path, label: str = "source") -> SourceTree:
        resolved = root.resolve()
        if not resolved.is_dir():
            raise refuse(
                "source-root-exists",
                label,
                str(root),
                "the source root is not a directory",
                "point source_root in forge.toml at an existing directory",
            )
        return cls(resolved, label)

    def _register(self, path: PurePosixPath, component: str) -> None:
        for part in (path, *path.parents):
            if str(part) == ".":
                continue
            key = str(part).casefold()
            previous = self.seen.setdefault(key, part)
            if previous != part:
                raise refuse(
                    "path-case-collision",
                    component,
                    f"{previous} and {part}",
                    f"source paths {previous} and {part} differ only by case",
                    "rename one of them; macOS and Windows would merge them",
                )

    def _stat_chain(
        self, path: PurePosixPath, component: str, *, want: str
    ) -> os.stat_result | None:
        current = self.root
        result: os.stat_result | None = None
        for index, part in enumerate(path.parts):
            current = current / part
            shown = PurePosixPath(*path.parts[: index + 1])
            try:
                result = os.lstat(current)
            except FileNotFoundError:
                return None
            if stat.S_ISLNK(result.st_mode):
                raise refuse(
                    "path-no-symlink",
                    component,
                    str(shown),
                    f"{shown} is a symlink",
                    "replace the link with the file or folder it points at",
                )
            last = index == len(path.parts) - 1
            if not last and not stat.S_ISDIR(result.st_mode):
                return None
        if result is None:
            return None
        if want == "file" and not stat.S_ISREG(result.st_mode):
            if stat.S_ISDIR(result.st_mode):
                return None
            raise refuse(
                "path-regular-file",
                component,
                str(path),
                f"{path} is not a regular file",
                "keep only regular files and folders in the source tree",
            )
        if want == "dir" and not stat.S_ISDIR(result.st_mode):
            if stat.S_ISREG(result.st_mode):
                return None
            raise refuse(
                "path-regular-file",
                component,
                str(path),
                f"{path} is not a regular file or folder",
                "keep only regular files and folders in the source tree",
            )
        return result

    def is_file(self, path: PurePosixPath, component: str) -> bool:
        return self._stat_chain(path, component, want="file") is not None

    def is_dir(self, path: PurePosixPath, component: str) -> bool:
        return self._stat_chain(path, component, want="dir") is not None

    def walk(self, folder: PurePosixPath, component: str) -> list[PurePosixPath]:
        """Every regular file under ``folder``, sorted; a link or special file refuses."""
        if not self.is_dir(folder, component):
            return []
        self._register(folder, component)
        return self._scan(folder, component)

    def walk_root(self, component: str) -> list[PurePosixPath]:
        return self._scan(PurePosixPath(), component)

    def _scan(self, folder: PurePosixPath, component: str) -> list[PurePosixPath]:
        found: list[PurePosixPath] = []
        pending = [folder]
        while pending:
            current = pending.pop()
            with os.scandir(self.root / current) as entries:
                listed = sorted(entries, key=lambda entry: entry.name)
            for entry in listed:
                child = current / entry.name
                mode = entry.stat(follow_symlinks=False).st_mode
                if stat.S_ISLNK(mode):
                    raise refuse(
                        "path-no-symlink",
                        component,
                        str(child),
                        f"{child} is a symlink",
                        "replace the link with the file or folder it points at",
                    )
                self._register(child, component)
                if stat.S_ISDIR(mode):
                    pending.append(child)
                elif stat.S_ISREG(mode):
                    found.append(child)
                else:
                    raise refuse(
                        "path-regular-file",
                        component,
                        str(child),
                        f"{child} is not a regular file",
                        "keep only regular files and folders in the source tree",
                    )
        return sorted(found)

    def read(self, path: PurePosixPath, component: str) -> tuple[bytes, bool]:
        """Read one file once, recording its digest; return its bytes and executable bit."""
        self._register(path, component)
        if self._stat_chain(path, component, want="file") is None:
            raise refuse(
                "path-exists",
                component,
                str(path),
                f"{path} does not exist",
                "create the file or fix the path that names it",
            )
        data, executable = self._read_bytes(path)
        self.snapshot[path] = digest(data)
        return data, executable

    def _read_bytes(self, path: PurePosixPath) -> tuple[bytes, bool]:
        descriptor = os.open(self.root / path, _READ_FLAGS)
        try:
            info = os.fstat(descriptor)
            chunks = []
            while chunk := os.read(descriptor, 1 << 16):
                chunks.append(chunk)
        finally:
            os.close(descriptor)
        return b"".join(chunks), bool(info.st_mode & stat.S_IXUSR)

    def drifted(self) -> list[Diagnostic]:
        """Re-read every snapshot file; name each one whose bytes changed or vanished."""
        changed: list[Diagnostic] = []
        for path, expected in sorted(self.snapshot.items()):
            try:
                if self._stat_chain(path, self.label, want="file") is None:
                    raise FileNotFoundError(path)
                actual = digest(self._read_bytes(path)[0])
            except (OSError, ForgeError):
                actual = None
            if actual != expected:
                changed.append(
                    Diagnostic(
                        component=self.label,
                        surface="",
                        capability=None,
                        source=Location(str(path)),
                        message=f"{path} changed while the build ran",
                        next_step="re-run the build once the source is settled",
                        rule="source-unchanged-during-build",
                    )
                )
        return changed

    def reader(self, paths: list[PurePosixPath], component: str) -> SourceReader:
        """Fingerprint a selection from metadata alone and return it unopened."""
        rows: list[str] = []
        for path in sorted(paths):
            self._register(path, component)
            if self.is_dir(path, component):
                for child in self.walk(path, component):
                    info = os.lstat(self.root / child)
                    rows.append(f"{child}\0{info.st_size}\0{info.st_mtime_ns}")
            elif self.is_file(path, component):
                info = os.lstat(self.root / path)
                rows.append(f"{path}\0{info.st_size}\0{info.st_mtime_ns}")
        revision = digest("\n".join(rows).encode("utf-8"))
        return SourceReader(self.root, tuple(sorted(paths)), revision)
