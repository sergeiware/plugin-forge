"""Context-file compilation, static tree collection, and size-budget checks."""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any

DO_NOT_EDIT = "<!-- DO NOT EDIT — generated from module files. Edit source modules instead. -->\n\n"
SHARED_BASE = "agents-base.md"
AGENT_OUTPUT_PREFIX = {"claude": "CLAUDE", "codex": "AGENTS", "agy": "GEMINI"}
CODEX_CONTEXT = "AGENTS.md"
CLIENT_NAMES = {
    "claude": frozenset({"claude"}),
    "codex": frozenset({"codex"}),
    "agy": frozenset({"agy"}),
    "gemini": frozenset({"agy"}),
    "agents": frozenset({"codex", "agy"}),
}
_SECTION_OPEN = re.compile(r"^[ \t]*<!--[ \t]*client:(?P<body>.*?)-->[ \t]*$")
_SECTION_CLOSE = re.compile(r"^[ \t]*<!--[ \t]*/client[ \t]*-->[ \t]*$")
PARITY_EXCEPTION = re.compile(
    r"^[ \t]*<!--[ \t]*parity-exception:(?P<reason>.*?)-->[ \t]*$"
)
_TIER_MARKER_RE = re.compile(
    r"^[ \t]*<!--[ \t]*(?:\[(?:STABLE|VOLATILE|CONTEXT)\]|Tier legend.*)[ \t]*-->[ \t]*$",
    re.MULTILINE,
)
_EXEC_BITS = stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH


class ContextValidationError(ValueError):
    """Raised when a context module, overlay, or budget fails validation."""


class ContextIdentityError(ValueError):
    """Raised when a static context target escapes or cycles outside its root."""


class ContextSizeError(ContextValidationError):
    """Raised when one or more rendered context files exceed their configured budget."""

    def __init__(self, violations: tuple[ContextSizeViolation, ...]) -> None:
        self.violations = violations
        summary = "; ".join(
            f"{v.output}: {v.metric} {v.actual} exceeds limit {v.limit}"
            for v in violations
        )
        super().__init__(f"rendered context size budget exceeded: {summary}")


@dataclass(frozen=True)
class RenderPart:
    """One source a compiled context file was assembled from, tagged with its layer."""

    layer: str
    source: str
    text: str


@dataclass(frozen=True)
class ClientSegment:
    """A run of module text: shared when ``clients`` is None, else one client section."""

    clients: frozenset[str] | None
    reason: str
    text: str


@dataclass(frozen=True)
class ContextSizeBudget:
    """Size ceilings for compiled context outputs."""

    max_lines: int | None = None
    max_bytes: int | None = None
    per_output_max_lines: Mapping[str, int] = field(
        default_factory=lambda: MappingProxyType({})
    )
    per_output_max_bytes: Mapping[str, int] = field(
        default_factory=lambda: MappingProxyType({})
    )


@dataclass(frozen=True)
class ContextSizeViolation:
    output: str
    metric: str
    actual: int
    limit: int


def _section_header(
    body: str,
    where: str,
    *,
    validation_error: type[Exception] = ContextValidationError,
) -> tuple[frozenset[str], str]:
    names, _, rest = body.partition(";")
    clients: set[str] = set()
    for name in (item.strip() for item in names.split(",")):
        if name not in CLIENT_NAMES:
            raise validation_error(
                f"{where}: client section names unknown client {name!r}; known: "
                f"{', '.join(sorted(CLIENT_NAMES))}"
            )
        clients |= CLIENT_NAMES[name]
    key, _, reason = rest.partition(":")
    if key.strip() != "reason" or not reason.strip():
        raise validation_error(
            f"{where}: a client section must carry its reason, as "
            "<!-- client: <names>; reason: <why> -->"
        )
    return frozenset(clients), reason.strip()


def client_segments(
    text: str,
    source: str,
    *,
    validation_error: type[Exception] = ContextValidationError,
) -> tuple[ClientSegment, ...]:
    """Split a module into shared text and ``<!-- client: ... -->`` sections, fail-closed."""
    segments: list[ClientSegment] = []
    current: list[str] = []
    section: tuple[frozenset[str], str, int] | None = None
    for number, line in enumerate(text.splitlines(), start=1):
        where = f"{source}:{number}"
        exception = PARITY_EXCEPTION.match(line)
        if exception and not exception["reason"].strip():
            raise validation_error(
                f"{where}: a parity-exception must carry its reason, as "
                "<!-- parity-exception: <why> -->"
            )
        opened = _SECTION_OPEN.match(line)
        if opened:
            if section is not None:
                raise validation_error(
                    f"{where}: client sections cannot nest; close the one opened at "
                    f"line {section[2]} first"
                )
            segments.append(ClientSegment(None, "", "\n".join(current)))
            clients, reason = _section_header(
                opened["body"], where, validation_error=validation_error
            )
            section, current = (clients, reason, number), []
        elif _SECTION_CLOSE.match(line):
            if section is None:
                raise validation_error(f"{where}: <!-- /client --> closes nothing")
            segments.append(ClientSegment(section[0], section[1], "\n".join(current)))
            section, current = None, []
        else:
            current.append(line)
    if section is not None:
        raise validation_error(
            f"{source}:{section[2]}: client section is not closed with <!-- /client -->"
        )
    segments.append(ClientSegment(None, "", "\n".join(current)))
    return tuple(segment for segment in segments if segment.text.strip())


def output_clients(name: str) -> frozenset[str]:
    """The clients that read compiled output ``name``."""
    clients: set[str] = set()
    if name == CODEX_CONTEXT:
        clients.add("codex")
    for agent, prefix in AGENT_OUTPUT_PREFIX.items():
        if name.startswith(f"{prefix}."):
            clients.add(agent)
    return frozenset(clients)


def select_for_output(
    text: str,
    source: str,
    output: str,
    *,
    validation_error: type[Exception] = ContextValidationError,
) -> str:
    """``text`` as ``output`` carries it: other clients' sections and parity markers removed."""
    if "<!--" not in text:
        return text
    readers = output_clients(output)
    kept: list[str] = []
    for segment in client_segments(text, source, validation_error=validation_error):
        if segment.clients is None:
            kept.append(segment.text)
            continue
        if not segment.clients & readers:
            continue
        if not readers <= segment.clients:
            raise validation_error(
                f"{source}: a section for {', '.join(sorted(segment.clients))} would reach "
                f"{output}, which {', '.join(sorted(readers - segment.clients))} also "
                "reads; scope it to every reader of that file"
            )
        kept.append(segment.text)
    joined = "\n".join(kept)
    return "\n".join(
        line for line in joined.splitlines() if not PARITY_EXCEPTION.match(line)
    )


def strip_tier_markers(text: str) -> str:
    return re.sub(r"\n{3,}", "\n\n", _TIER_MARKER_RE.sub("", text))


def assemble(parts: list[str], *, header: str = DO_NOT_EDIT) -> str:
    return (
        header
        + strip_tier_markers("\n\n".join(part.strip("\n") for part in parts))
        + "\n"
    )


def write_if_changed(
    path: Path,
    content: bytes | str,
    *,
    expected: bytes | None = None,
    validation_error: type[Exception] = ContextValidationError,
) -> bool:
    canonical = content.encode("utf-8") if isinstance(content, str) else content
    try:
        current = path.read_bytes()
    except OSError:
        current = None
    if current == canonical:
        return False
    if expected is not None:
        if current != expected:
            raise validation_error(
                f"{path}: profile changed during compilation; rerun compilation"
            )
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
                temporary = Path(handle.name)
                handle.write(canonical)
            temporary.chmod(stat.S_IMODE(path.stat().st_mode))
            if path.read_bytes() != expected:
                raise validation_error(
                    f"{path}: profile changed during compilation; rerun compilation"
                )
            temporary.replace(path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    else:
        path.write_bytes(canonical)
    return True


def write_tree_if_changed(
    root: Path,
    directories: tuple[str, ...],
    files: Mapping[str, bytes],
    *,
    validation_error: type[Exception] = ContextValidationError,
) -> bool:
    changed = not root.is_dir()
    root.mkdir(parents=True, exist_ok=True)
    for rel_dir in directories:
        dir_path = root / rel_dir
        if not dir_path.is_dir():
            dir_path.mkdir(parents=True, exist_ok=True)
            changed = True
    for rel_file, data in files.items():
        file_path = root / rel_file
        file_path.parent.mkdir(parents=True, exist_ok=True)
        if write_if_changed(file_path, data, validation_error=validation_error):
            changed = True
    return changed


def module_list(value: object, label: str) -> list[Path]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"{label} must be an array of module paths")
    return [Path(item) for item in value]


def overlay_sources(
    modules: Mapping[str, Any],
    *,
    validation_error: type[Exception] = ContextValidationError,
) -> dict[str, str]:
    table = modules.get("overlay_from", {})
    if not isinstance(table, dict):
        raise validation_error("modules.overlay_from must be a table of client names")
    for client, source in table.items():
        if client not in AGENT_OUTPUT_PREFIX or source not in AGENT_OUTPUT_PREFIX:
            raise validation_error(
                f"modules.overlay_from.{client} = {source!r}: both must be known agents "
                f"({', '.join(sorted(AGENT_OUTPUT_PREFIX))})"
            )
        if source in table:
            raise validation_error(
                f"modules.overlay_from.{client} names {source!r}, which itself reuses "
                "another client's overlays; name the client that declares them"
            )
        if client in modules.get("overlay", {}):
            raise validation_error(
                f"modules.overlay.{client} and modules.overlay_from.{client} are both set; "
                "keep one"
            )
    return dict(table)


def select_feature_modules(
    features: object,
    machine: str,
    agent: str,
    *,
    is_enabled: Callable[[str, str], bool],
) -> list[Path]:
    if not isinstance(features, dict):
        raise TypeError("modules.feature must be a table of skill names")
    paths: list[Path] = []
    for skill in sorted(features):
        table = features[skill]
        if not isinstance(table, dict):
            raise TypeError(f"modules.feature.{skill} must be a table of agent names")
        if is_enabled(machine, skill):
            paths.extend(
                module_list(table.get(agent, []), f"modules.feature.{skill}.{agent}")
            )
    return paths


def resolve_static_source(
    root_resolved: Path,
    config_root: Path,
    output_name: str,
    source_path: Path,
    *,
    identity_error: type[Exception] = ContextIdentityError,
) -> tuple[Path, Path]:
    if source_path.is_absolute():
        raise identity_error(f"consumed entry escapes config root: {source_path}")
    raw_path = config_root / source_path
    lexical_path = Path(os.path.abspath(root_resolved / source_path))
    try:
        lexical_path.relative_to(root_resolved)
    except ValueError as exc:
        raise identity_error(f"consumed entry escapes config root: {raw_path}") from exc
    if not raw_path.exists():
        raise FileNotFoundError(
            f"declared source for {output_name!r} is missing or unreadable: {raw_path}"
        )
    try:
        resolved_path = lexical_path.resolve(strict=True)
    except OSError as exc:
        raise FileNotFoundError(
            f"declared source for {output_name!r} is missing or unreadable: {raw_path}"
        ) from exc
    try:
        resolved_path.relative_to(root_resolved)
    except ValueError as exc:
        raise identity_error(f"consumed entry escapes config root: {raw_path}") from exc
    return lexical_path, resolved_path


def collect_static_tree(
    root_resolved: Path,
    lexical_root: Path,
    resolved_root: Path,
    output_name: str,
    *,
    identity_error: type[Exception] = ContextIdentityError,
) -> tuple[tuple[str, ...], tuple[tuple[str, Path], ...]]:
    rel_dirs: list[str] = []
    rel_files: list[tuple[str, Path]] = []
    visited: set[Path] = {resolved_root}

    def walk(current: Path) -> None:
        for entry in sorted(
            current.iterdir(), key=lambda item: item.name.encode("utf-8")
        ):
            try:
                resolved_entry = entry.resolve(strict=True)
            except OSError as exc:
                raise FileNotFoundError(
                    f"declared source for {output_name!r} is missing or unreadable: {entry}"
                ) from exc
            try:
                resolved_entry.relative_to(root_resolved)
            except ValueError as exc:
                raise identity_error(
                    f"consumed entry escapes config root: {entry}"
                ) from exc
            rel_in_tree = entry.relative_to(lexical_root).as_posix()
            if resolved_entry.is_dir():
                if resolved_entry in visited:
                    raise identity_error(
                        f"cyclic directory symlink in consumed entry: {entry}"
                    )
                visited.add(resolved_entry)
                rel_dirs.append(rel_in_tree)
                walk(entry)
            elif resolved_entry.is_file():
                rel_files.append((rel_in_tree, entry.relative_to(root_resolved)))
            else:
                raise FileNotFoundError(
                    f"declared source for {output_name!r} is missing or unreadable: {entry}"
                )

    walk(lexical_root)
    return tuple(rel_dirs), tuple(rel_files)


@dataclass(frozen=True)
class ResolvedStaticTargets:
    declared: dict[str, Path]
    files: dict[str, Path]
    directories: dict[str, tuple[tuple[str, ...], tuple[tuple[str, Path], ...]]]

    def consumed_paths(self) -> set[Path]:
        paths = set(self.files.values())
        for _rel_dirs, rel_files in self.directories.values():
            paths.update(rel_to_root for _rel_in_tree, rel_to_root in rel_files)
        return paths


def resolve_static_targets(
    config_root: Path,
    install_targets: object,
    *,
    identity_error: type[Exception] = ContextIdentityError,
) -> ResolvedStaticTargets:
    if not isinstance(install_targets, list):
        raise TypeError("install.target must be an array of tables")
    declared: dict[str, Path] = {
        str(item["output"]): Path(str(item["source"]))
        for item in install_targets
        if isinstance(item, dict) and "source" in item
    }
    root_resolved = config_root.resolve(strict=True)
    files: dict[str, Path] = {}
    directories: dict[str, tuple[tuple[str, ...], tuple[tuple[str, Path], ...]]] = {}
    for output_name, source_path in declared.items():
        lexical_path, resolved_path = resolve_static_source(
            root_resolved,
            config_root,
            output_name,
            source_path,
            identity_error=identity_error,
        )
        if resolved_path.is_file():
            files[output_name] = lexical_path.relative_to(root_resolved)
        elif resolved_path.is_dir():
            directories[output_name] = collect_static_tree(
                root_resolved,
                lexical_path,
                resolved_path,
                output_name,
                identity_error=identity_error,
            )
        else:
            raise FileNotFoundError(
                f"declared source for {output_name!r} is missing or unreadable: {config_root / source_path}"
            )
    return ResolvedStaticTargets(declared, files, directories)


def static_fingerprint_inputs(
    static: ResolvedStaticTargets, render_modes: dict[str, int] | object
) -> dict[str, str]:
    modes_map = (
        render_modes if isinstance(render_modes, (dict, MappingProxyType)) else {}
    )
    static_modes: dict[str, int] = {}
    for output_name, rel_path in sorted(static.files.items()):
        exec_bits = modes_map.get(rel_path.as_posix(), 0) & _EXEC_BITS
        if exec_bits:
            static_modes[output_name] = exec_bits
    for output_name, (_rel_dirs, rel_files) in sorted(static.directories.items()):
        for rel_in_tree, rel_to_root in rel_files:
            exec_bits = modes_map.get(rel_to_root.as_posix(), 0) & _EXEC_BITS
            if exec_bits:
                static_modes[f"{output_name}/{rel_in_tree}"] = exec_bits
    result = {
        "static_targets": json.dumps(
            {name: path.as_posix() for name, path in sorted(static.declared.items())},
            ensure_ascii=False,
            separators=(",", ":"),
        )
    }
    if static_modes:
        result["static_modes"] = json.dumps(
            static_modes, ensure_ascii=False, separators=(",", ":")
        )
    if static.directories:
        result["static_tree_dirs"] = json.dumps(
            {
                output_name: list(rel_dirs)
                for output_name, (rel_dirs, _rel_files) in sorted(
                    static.directories.items()
                )
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
    return result


def compile_context_outputs(
    output_parts_map: Mapping[str, list[RenderPart] | tuple[RenderPart, ...]],
    *,
    validation_error: type[Exception] = ContextValidationError,
    budget: ContextSizeBudget | None = None,
    header: str = DO_NOT_EDIT,
) -> tuple[dict[str, bytes], dict[str, tuple[RenderPart, ...]]]:
    """Assemble compiled context bytes from resolved RenderPart sequences per output."""
    outputs: dict[str, bytes] = {}
    output_parts: dict[str, tuple[RenderPart, ...]] = {}
    for name, parts in output_parts_map.items():
        part_tuple = tuple(parts)
        selected = [
            select_for_output(
                part.text, part.source, name, validation_error=validation_error
            )
            for part in part_tuple
        ]
        outputs[name] = assemble(selected, header=header).encode("utf-8")
        output_parts[name] = part_tuple
    if budget is not None:
        check_context_size_budgets(outputs, budget)
    return outputs, output_parts


def check_context_size_budgets(
    outputs: Mapping[str, bytes], budget: ContextSizeBudget
) -> None:
    """Refuse if any rendered context output exceeds its line or byte budget."""
    violations: list[ContextSizeViolation] = []
    for name, raw in sorted(outputs.items()):
        if not isinstance(raw, (bytes, bytearray)):
            continue
        text = raw.decode("utf-8", errors="replace")
        line_count = len(text.splitlines())
        byte_count = len(raw)
        max_lines = budget.per_output_max_lines.get(name, budget.max_lines)
        max_bytes = budget.per_output_max_bytes.get(name, budget.max_bytes)
        if max_lines is not None and line_count > max_lines:
            violations.append(
                ContextSizeViolation(
                    output=name, metric="lines", actual=line_count, limit=max_lines
                )
            )
        if max_bytes is not None and byte_count > max_bytes:
            violations.append(
                ContextSizeViolation(
                    output=name, metric="bytes", actual=byte_count, limit=max_bytes
                )
            )
    if violations:
        raise ContextSizeError(tuple(violations))
