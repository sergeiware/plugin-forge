"""Owned installation with SHA-256 receipts, rollback, locking, and crash-safe journaling."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import tempfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from plugin_forge.errors import Diagnostic, ForgeError, Location, refuse
from plugin_forge.output import MANIFEST

STATE_FILE = "state.json"
JOURNAL_FILE = "journal.json"
LOCK_FILE = ".plugin-forge.lock"
OWNER_MARKER = ".plugin-forge-state"
OWNER_MARKER_SCHEMA = "plugin-forge-state/1"
GENERATIONS_DIR = "generations"
GENERATION_META_SCHEMA = "plugin-forge-generation/1"


@dataclass(frozen=True)
class Receipt:
    surface: str
    target: str
    key: str
    digest: str
    generation: str

    def to_dict(self) -> dict[str, str]:
        return {
            "surface": self.surface,
            "target": self.target,
            "key": self.key,
            "digest": self.digest,
            "generation": self.generation,
        }

    @classmethod
    def from_dict(cls, data: dict[str, str]) -> Receipt:
        return cls(
            surface=data["surface"],
            target=data["target"],
            key=data["key"],
            digest=data["digest"],
            generation=data["generation"],
        )


@dataclass(frozen=True)
class InstallResult:
    generation: str
    previous: str | None
    written: tuple[str, ...]
    removed: tuple[str, ...]
    unchanged: int
    recovered_journal: bool = False
    dry_run: bool = False


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fsync_dir(directory: Path) -> None:
    if os.name == "nt":
        return
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        dir_fd = os.open(str(directory), flags)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def _atomic_write_bytes(path: Path, data: bytes, *, executable: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".plugin-forge-", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o755 if executable else 0o644)
        os.replace(tmp_path, path)
        _fsync_dir(path.parent)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _atomic_write_json(path: Path, payload: object) -> None:
    blob = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    _atomic_write_bytes(path, blob)


def _file_matches(dest: Path, data: bytes, executable: bool) -> bool:
    if not dest.is_file():
        return False
    if dest.read_bytes() != data:
        return False
    if os.name == "nt":
        return True
    return bool(dest.stat().st_mode & 0o111) == executable


def _check_no_symlinks(path: Path, stop: Path, *, surface: str = "install") -> None:
    if path.is_symlink():
        raise refuse(
            "install-symlink",
            str(path),
            str(path),
            f"target path {path} is a symlink; refusing to write through it",
            "replace the symlink with a regular file or directory",
            surface=surface,
        )
    for parent in path.parents:
        if parent.is_symlink():
            raise refuse(
                "install-symlink",
                str(path),
                str(parent),
                f"parent {parent} of {path} is a symlink; refusing to traverse it",
                "use a real directory without symlinks",
                surface=surface,
            )
        if parent == stop:
            break


def _is_owner_marker(path: Path) -> bool:
    if not path.is_file() or path.is_symlink():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return isinstance(data, dict) and data.get("schema") == OWNER_MARKER_SCHEMA


def _has_only_owned_generations(state_dir: Path) -> bool:
    gens_dir = state_dir / GENERATIONS_DIR
    if not gens_dir.is_dir() or gens_dir.is_symlink():
        return False
    return all(
        entry.is_dir() and not entry.is_symlink() and _is_owned_generation_dir(entry)
        for entry in gens_dir.iterdir()
    )


def _is_temp_entry(path: Path) -> bool:
    return (
        path.name.startswith(".plugin-forge-")
        and path.is_file()
        and not path.is_symlink()
    )


def _check_state_dir_ownership(state_dir: Path) -> None:
    if not state_dir.exists():
        return
    if not state_dir.is_dir():
        raise refuse(
            "install-foreign-state-dir",
            "state",
            str(state_dir),
            f"state path {state_dir} exists and is not a directory",
            "point --state at an empty directory or an existing plugin-forge state directory",
        )
    entries = {entry.name for entry in state_dir.iterdir()}
    if not entries or entries <= {LOCK_FILE}:
        return
    if all(name == LOCK_FILE or _is_temp_entry(state_dir / name) for name in entries):
        return
    if STATE_FILE in entries or JOURNAL_FILE in entries:
        return
    if _is_owner_marker(state_dir / OWNER_MARKER):
        return
    if entries <= {LOCK_FILE, GENERATIONS_DIR} and _has_only_owned_generations(
        state_dir
    ):
        return
    raise refuse(
        "install-foreign-state-dir",
        "state",
        str(state_dir),
        f"state directory {state_dir} is non-empty and has neither {STATE_FILE} nor {JOURNAL_FILE}",
        "pass an empty directory or a directory previously initialized by plugin-forge",
    )


def _ensure_owner_marker(state_dir: Path) -> None:
    marker_path = state_dir / OWNER_MARKER
    if not _is_owner_marker(marker_path):
        _atomic_write_json(marker_path, {"schema": OWNER_MARKER_SCHEMA})


@contextlib.contextmanager
def _state_lock(state_dir: Path) -> Iterator[None]:
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / LOCK_FILE
    if lock_path.is_symlink():
        raise refuse(
            "install-symlink",
            "state",
            str(lock_path),
            f"lock path {lock_path} is a symlink",
            "remove the symlink before installing",
        )
    handle = open(lock_path, "a+b")
    try:
        if os.name == "nt":
            import msvcrt

            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                raise refuse(
                    "install-locked",
                    "state",
                    str(state_dir),
                    f"state directory {state_dir} is locked by another plugin-forge process",
                    "wait for the other install or rollback to finish, then retry",
                ) from None
        else:
            import fcntl

            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise refuse(
                    "install-locked",
                    "state",
                    str(state_dir),
                    f"state directory {state_dir} is locked by another plugin-forge process",
                    "wait for the other install or rollback to finish, then retry",
                ) from None
        yield
    finally:
        if os.name == "nt":
            import msvcrt

            with contextlib.suppress(OSError):
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            with contextlib.suppress(OSError):
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


def _generation_digest(files: dict[str, tuple[bytes, bool]]) -> str:
    hasher = hashlib.sha256()
    for rel, (data, executable) in sorted(files.items()):
        hasher.update(rel.encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(b"1" if executable else b"0")
        hasher.update(b"\0")
        hasher.update(hashlib.sha256(data).digest())
        hasher.update(b"\n")
    return hasher.hexdigest()[:16]


def _read_generation_source(
    generation_dir: Path, surfaces: tuple[str, ...]
) -> dict[str, tuple[bytes, bool]]:
    manifest_path = generation_dir / MANIFEST
    if not manifest_path.is_file():
        raise refuse(
            "install-generation-manifest",
            "generation",
            str(generation_dir),
            f"{generation_dir} has no {MANIFEST}; run plugin-forge build first",
            "pass --generation pointing to a plugin-forge build output directory",
        )
    selected = set(surfaces)
    files: dict[str, tuple[bytes, bool]] = {}
    for path in sorted(generation_dir.rglob("*")):
        if path.is_symlink():
            raise refuse(
                "install-symlink",
                "generation",
                str(path),
                f"generation contains symlink {path}",
                "rebuild into a clean directory without symlinks",
            )
        if not path.is_file():
            continue
        rel = path.relative_to(generation_dir).as_posix()
        if rel == str(MANIFEST):
            continue
        surface = rel.split("/", 1)[0]
        if selected and surface not in selected:
            continue
        executable = bool(path.stat().st_mode & 0o111)
        files[rel] = (path.read_bytes(), executable)
    return files


def _read_state(state_dir: Path) -> dict:
    path = state_dir / STATE_FILE
    if not path.is_file():
        return {"schema": 1, "current": None, "previous": None, "receipts": {}}
    return json.loads(path.read_text(encoding="utf-8"))


def _save_snapshot(
    state_dir: Path, gen_id: str, files: dict[str, tuple[bytes, bool]]
) -> Path:
    gen_root = state_dir / GENERATIONS_DIR / gen_id / "files"
    meta_path = state_dir / GENERATIONS_DIR / gen_id / "meta.json"
    exec_flags = {rel: executable for rel, (_data, executable) in sorted(files.items())}
    _atomic_write_json(
        meta_path,
        {
            "schema": GENERATION_META_SCHEMA,
            "generation": gen_id,
            "executables": exec_flags,
        },
    )
    for rel, (data, executable) in sorted(files.items()):
        dest = gen_root / rel
        if not _file_matches(dest, data, executable):
            _atomic_write_bytes(dest, data, executable=executable)
    return gen_root


def _load_snapshot(state_dir: Path, gen_id: str) -> dict[str, tuple[bytes, bool]]:
    gen_root = state_dir / GENERATIONS_DIR / gen_id / "files"
    meta_path = state_dir / GENERATIONS_DIR / gen_id / "meta.json"
    exec_flags: dict[str, bool] = {}
    if meta_path.is_file():
        exec_flags = json.loads(meta_path.read_text(encoding="utf-8")).get(
            "executables", {}
        )
    files: dict[str, tuple[bytes, bool]] = {}
    if gen_root.is_dir():
        for path in sorted(gen_root.rglob("*")):
            if path.is_file():
                rel = path.relative_to(gen_root).as_posix()
                files[rel] = (path.read_bytes(), bool(exec_flags.get(rel, False)))
    return files


def _is_owned_generation_dir(entry: Path) -> bool:
    meta_path = entry / "meta.json"
    if not meta_path.is_file() or meta_path.is_symlink():
        return False
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return (
        isinstance(meta, dict)
        and meta.get("schema") == GENERATION_META_SCHEMA
        and meta.get("generation") == entry.name
    )


def _prune_old_generations(state_dir: Path, keep: set[str | None]) -> None:
    gens_root = state_dir / GENERATIONS_DIR
    if not gens_root.is_dir():
        return
    valid = {item for item in keep if item}
    for entry in gens_root.iterdir():
        if (
            entry.is_dir()
            and not entry.is_symlink()
            and entry.name not in valid
            and _is_owned_generation_dir(entry)
        ):
            shutil.rmtree(entry)


def _replay_journal(state_dir: Path) -> bool:
    """Finish an interrupted install or rollback recorded in journal.json safely."""
    journal_path = state_dir / JOURNAL_FILE
    if not journal_path.is_file():
        return False
    journal = json.loads(journal_path.read_text(encoding="utf-8"))
    target_root = Path(journal["target_root"])
    target_gen = journal["target_generation"]
    previous_gen = journal["previous_generation"]
    old_digests: dict[str, str] = journal.get("old_digests", {})
    new_digests: dict[str, str] = journal.get("new_digests", {})
    removed: list[str] = list(journal.get("removed", ()))
    files = _load_snapshot(state_dir, target_gen)

    replay_keys = set(new_digests)
    problems: list[Diagnostic] = []
    for rel in sorted(replay_keys | set(removed)):
        dest = target_root / rel
        surface = rel.split("/", 1)[0]
        try:
            _check_no_symlinks(dest, target_root, surface=surface)
        except ForgeError as error:
            problems.extend(error.diagnostics)
            continue
        if not dest.exists():
            continue
        if not dest.is_file():
            problems.append(
                Diagnostic(
                    component=rel,
                    surface=surface,
                    capability="install",
                    source=Location(str(dest), rel),
                    message=f"journal replay refused: {dest} is not a regular file",
                    next_step="remove or move the conflicting path before retrying",
                    rule="journal-replay-nonfile",
                )
            )
            continue
        actual = _sha256(dest.read_bytes())
        allowed = {d for d in (old_digests.get(rel), new_digests.get(rel)) if d}
        if actual not in allowed:
            problems.append(
                Diagnostic(
                    component=rel,
                    surface=surface,
                    capability="install",
                    source=Location(str(dest), rel),
                    message=(
                        f"journal replay refused: {dest} (key {rel}) was modified "
                        f"after the crash (digest {actual[:12]}); journal kept"
                    ),
                    next_step="reconcile or remove the post-crash edit, then retry",
                    rule="journal-replay-drifted",
                )
            )
    if problems:
        raise ForgeError(problems)

    for rel in sorted(replay_keys):
        if rel not in files:
            raise refuse(
                "journal-replay-missing-snapshot",
                rel,
                str(state_dir / GENERATIONS_DIR / target_gen),
                f"journal replay refused: snapshot for {target_gen} is missing {rel}",
                "rebuild and reinstall the generation",
                surface=rel.split("/", 1)[0],
            )
        data, executable = files[rel]
        dest = target_root / rel
        if not _file_matches(dest, data, executable):
            _atomic_write_bytes(dest, data, executable=executable)
    for rel in removed:
        dest = target_root / rel
        if dest.is_file():
            dest.unlink()
            _fsync_dir(dest.parent)
    _atomic_write_json(
        state_dir / STATE_FILE,
        {
            "schema": 1,
            "current": target_gen,
            "previous": previous_gen,
            "target_root": str(target_root),
            "receipts": journal["receipts"],
        },
    )
    journal_path.unlink(missing_ok=True)
    _fsync_dir(state_dir)
    _prune_old_generations(state_dir, {target_gen, previous_gen})
    return True


def _preflight(
    target_root: Path,
    touched_rels: set[str],
    old_receipts: dict[str, dict[str, str]],
    *,
    rule_prefix: str,
) -> list[Diagnostic]:
    problems: list[Diagnostic] = []
    for rel in sorted(touched_rels):
        dest = target_root / rel
        surface = rel.split("/", 1)[0]
        try:
            _check_no_symlinks(dest, target_root, surface=surface)
        except ForgeError as error:
            problems.extend(error.diagnostics)
            continue
        receipt = old_receipts.get(rel)
        if dest.exists():
            if not dest.is_file():
                problems.append(
                    Diagnostic(
                        component=rel,
                        surface=surface,
                        capability="install",
                        source=Location(str(dest), rel),
                        message=f"target {dest} exists and is not a regular file",
                        next_step="remove or move the conflicting path before installing",
                        rule=f"{rule_prefix}-nonfile-target",
                    )
                )
                continue
            current_digest = _sha256(dest.read_bytes())
            if receipt is None:
                problems.append(
                    Diagnostic(
                        component=rel,
                        surface=surface,
                        capability="install",
                        source=Location(str(dest), rel),
                        message=f"target {dest} (key {rel}) already exists with no receipt",
                        next_step="move or remove the unowned file before installing",
                        rule=f"{rule_prefix}-unowned-target",
                    )
                )
            elif receipt["digest"] != current_digest:
                problems.append(
                    Diagnostic(
                        component=rel,
                        surface=surface,
                        capability="install",
                        source=Location(str(dest), rel),
                        message=(
                            f"target {dest} (key {rel}) drifted from its receipt "
                            f"(expected {receipt['digest'][:12]}, found {current_digest[:12]})"
                        ),
                        next_step="reconcile or remove the local edit before proceeding",
                        rule=f"{rule_prefix}-target-drifted",
                    )
                )
    return problems


def _build_receipts(
    target_root: Path,
    files: dict[str, tuple[bytes, bool]],
    gen_id: str,
) -> dict[str, dict[str, str]]:
    receipts: dict[str, dict[str, str]] = {}
    for rel, (data, _exec) in sorted(files.items()):
        surface = rel.split("/", 1)[0]
        receipt = Receipt(
            surface=surface,
            target=str(target_root / rel),
            key=rel,
            digest=_sha256(data),
            generation=gen_id,
        )
        receipts[rel] = receipt.to_dict()
    return receipts


def _apply_with_recovery(
    *,
    target_root: Path,
    state_dir: Path,
    new_gen: str,
    next_previous: str | None,
    new_files: dict[str, tuple[bytes, bool]],
    old_files: dict[str, tuple[bytes, bool]],
    old_receipts: dict[str, dict[str, str]],
    removed: list[str],
    new_receipts: dict[str, dict[str, str]],
    op: str,
    writer: Callable[[Path, bytes, bool], None] | None = None,
) -> tuple[list[str], list[str], int]:
    write_fn = writer or (lambda p, d, e: _atomic_write_bytes(p, d, executable=e))
    old_digests = {
        rel: receipt["digest"]
        for rel, receipt in old_receipts.items()
        if rel in new_files or rel in removed
    }
    new_digests = {rel: _sha256(data) for rel, (data, _exec) in new_files.items()}
    journal_path = state_dir / JOURNAL_FILE
    _atomic_write_json(
        journal_path,
        {
            "op": op,
            "target_generation": new_gen,
            "previous_generation": next_previous,
            "target_root": str(target_root),
            "removed": removed,
            "old_digests": old_digests,
            "new_digests": new_digests,
            "receipts": new_receipts,
        },
    )
    written: list[str] = []
    removed_done: list[str] = []
    unchanged = 0
    try:
        for rel, (data, executable) in sorted(new_files.items()):
            dest = target_root / rel
            if _file_matches(dest, data, executable):
                unchanged += 1
                continue
            write_fn(dest, data, executable)
            written.append(rel)
        for rel in removed:
            dest = target_root / rel
            if dest.is_file():
                dest.unlink()
                _fsync_dir(dest.parent)
                removed_done.append(rel)
    except OSError as error:
        for rel in written:
            dest = target_root / rel
            if rel in old_files:
                old_data, old_exec = old_files[rel]
                _atomic_write_bytes(dest, old_data, executable=old_exec)
            else:
                dest.unlink(missing_ok=True)
        for rel in removed_done:
            if rel in old_files:
                old_data, old_exec = old_files[rel]
                _atomic_write_bytes(target_root / rel, old_data, executable=old_exec)
        journal_path.unlink(missing_ok=True)
        _fsync_dir(state_dir)
        raise refuse(
            f"{op}-write-failed",
            op,
            str(target_root),
            f"{op} failed while writing targets and restored previous bytes: {error}",
            "fix the filesystem error and retry",
        ) from None

    _atomic_write_json(
        state_dir / STATE_FILE,
        {
            "schema": 1,
            "current": new_gen,
            "previous": next_previous,
            "target_root": str(target_root),
            "receipts": new_receipts,
        },
    )
    journal_path.unlink(missing_ok=True)
    _fsync_dir(state_dir)
    _prune_old_generations(state_dir, {new_gen, next_previous})
    return written, removed_done, unchanged


def install_generation(
    generation_dir: Path,
    target_root: Path,
    state_dir: Path,
    surfaces: tuple[str, ...] = (),
    *,
    dry_run: bool = False,
    writer: Callable[[Path, bytes, bool], None] | None = None,
) -> InstallResult:
    """Install a built generation into target_root with receipts, locking, and journal."""
    generation_dir = generation_dir.resolve()
    target_root = target_root.resolve()
    state_dir = state_dir.resolve()
    _check_no_symlinks(state_dir, state_dir.parent)
    _check_state_dir_ownership(state_dir)

    if dry_run:
        return _plan_or_apply_install(
            generation_dir=generation_dir,
            target_root=target_root,
            state_dir=state_dir,
            surfaces=surfaces,
            dry_run=True,
            writer=writer,
        )

    with _state_lock(state_dir):
        _ensure_owner_marker(state_dir)
        return _plan_or_apply_install(
            generation_dir=generation_dir,
            target_root=target_root,
            state_dir=state_dir,
            surfaces=surfaces,
            dry_run=False,
            writer=writer,
        )


def _plan_or_apply_install(
    *,
    generation_dir: Path,
    target_root: Path,
    state_dir: Path,
    surfaces: tuple[str, ...],
    dry_run: bool,
    writer: Callable[[Path, bytes, bool], None] | None,
) -> InstallResult:
    recovered = False
    if not dry_run:
        recovered = _replay_journal(state_dir)

    selected_files = _read_generation_source(generation_dir, surfaces)
    state = _read_state(state_dir)
    recorded_target = state.get("target_root")
    if recorded_target is not None and Path(recorded_target).resolve() != target_root:
        raise refuse(
            "install-target-mismatch",
            "install",
            str(target_root),
            f"state directory {state_dir} belongs to target {recorded_target}, not {target_root}",
            "use the matching --target or a separate --state directory",
        )

    old_gen = state.get("current")
    old_previous = state.get("previous")
    old_receipts: dict[str, dict[str, str]] = state.get("receipts", {})
    old_files = _load_snapshot(state_dir, old_gen) if old_gen else {}

    selected_surfaces = set(surfaces)
    merged_files = dict(selected_files)
    if selected_surfaces:
        for rel, entry in old_files.items():
            surface = rel.split("/", 1)[0]
            if surface not in selected_surfaces:
                merged_files[rel] = entry

    new_gen = _generation_digest(merged_files)
    scoped_old_rels = {
        rel
        for rel in old_receipts
        if not selected_surfaces or rel.split("/", 1)[0] in selected_surfaces
    }
    removed = sorted(scoped_old_rels - set(selected_files))
    touched_rels = set(selected_files) | set(removed)

    problems = _preflight(
        target_root, touched_rels, old_receipts, rule_prefix="install"
    )
    if problems:
        raise ForgeError(problems)

    to_write = [
        rel
        for rel, (data, executable) in sorted(selected_files.items())
        if not _file_matches(target_root / rel, data, executable)
    ]
    unchanged = len(selected_files) - len(to_write)
    next_previous = old_previous if old_gen == new_gen else old_gen

    if dry_run:
        return InstallResult(
            generation=new_gen,
            previous=next_previous,
            written=tuple(to_write),
            removed=tuple(removed),
            unchanged=unchanged,
            recovered_journal=recovered,
            dry_run=True,
        )

    if old_gen == new_gen and not to_write and not removed:
        return InstallResult(
            generation=new_gen,
            previous=old_previous,
            written=(),
            removed=(),
            unchanged=unchanged,
            recovered_journal=recovered,
        )

    _save_snapshot(state_dir, new_gen, merged_files)
    new_receipts = _build_receipts(target_root, merged_files, new_gen)
    written, removed_done, unchanged_applied = _apply_with_recovery(
        target_root=target_root,
        state_dir=state_dir,
        new_gen=new_gen,
        next_previous=next_previous,
        new_files=selected_files,
        old_files=old_files,
        old_receipts=old_receipts,
        removed=removed,
        new_receipts=new_receipts,
        op="install",
        writer=writer,
    )
    return InstallResult(
        generation=new_gen,
        previous=next_previous,
        written=tuple(written),
        removed=tuple(removed_done),
        unchanged=unchanged_applied,
        recovered_journal=recovered,
    )


def rollback_generation(
    state_dir: Path,
    *,
    writer: Callable[[Path, bytes, bool], None] | None = None,
) -> InstallResult:
    """Roll back target_root to the previous retained generation."""
    state_dir = state_dir.resolve()
    _check_no_symlinks(state_dir, state_dir.parent)
    _check_state_dir_ownership(state_dir)

    with _state_lock(state_dir):
        _ensure_owner_marker(state_dir)
        recovered = _replay_journal(state_dir)
        state = _read_state(state_dir)
        current_gen = state.get("current")
        previous_gen = state.get("previous")
        if not previous_gen or not current_gen:
            raise refuse(
                "rollback-no-previous",
                "rollback",
                str(state_dir),
                "no previous generation is retained to roll back to",
                "install at least two generations before running rollback",
            )
        target_root = Path(state["target_root"])
        old_receipts: dict[str, dict[str, str]] = state.get("receipts", {})
        prev_files = _load_snapshot(state_dir, previous_gen)
        curr_files = _load_snapshot(state_dir, current_gen)

        removed = sorted(set(old_receipts) - set(prev_files))
        touched_rels = set(prev_files) | set(removed)
        problems = _preflight(
            target_root, touched_rels, old_receipts, rule_prefix="rollback"
        )
        if problems:
            raise ForgeError(problems)

        new_receipts = _build_receipts(target_root, prev_files, previous_gen)
        written, removed_done, unchanged = _apply_with_recovery(
            target_root=target_root,
            state_dir=state_dir,
            new_gen=previous_gen,
            next_previous=current_gen,
            new_files=prev_files,
            old_files=curr_files,
            old_receipts=old_receipts,
            removed=removed,
            new_receipts=new_receipts,
            op="rollback",
            writer=writer,
        )
        return InstallResult(
            generation=previous_gen,
            previous=current_gen,
            written=tuple(written),
            removed=tuple(removed_done),
            unchanged=unchanged,
            recovered_journal=recovered,
        )


def list_generations(state_dir: Path) -> list[str]:
    """Return tab-separated generation rows for CLI listing."""
    state = _read_state(state_dir.resolve())
    rows: list[str] = []
    for role in ("current", "previous"):
        gen_id = state.get(role)
        if not gen_id:
            continue
        files = _load_snapshot(state_dir.resolve(), gen_id)
        rows.append(f"{gen_id}\t{role}\t{len(files)}")
    return rows
