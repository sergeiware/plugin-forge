"""Single-source layered skill and role-profile compiler across CLI clients.

Compiles shared base skills (``skills/<name>/SKILL.md``) and shared role profiles
(``agents/*.md``) into client-ready outputs for Claude Code, Codex, Antigravity
(``agy``), Pi, and any future CLI client registered via ``ClientSkillSpec``:

1. Base layer: canonical Markdown source with YAML frontmatter.
2. Client overlay layer (optional): ``<overlays_dir>/<client>/<name>.md`` or inline
   ``overlays/<client>.md`` (skills) / ``overlays/<client>/<name>.md`` (roles), supporting
   ``mode: append`` (default), ``mode: prepend``, or ``mode: replace`` frontmatter.
3. Client adapter projection: maps frontmatter fields and ``tools``/``disallowedTools``
   lists per ``ClientSkillSpec``, quotes YAML scalars safely, strips unsupported
   client-specific keys, and emits explicit portability diagnostics rather than silently
   dropping dependencies.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

_MIN_QUOTED_LEN = 2
DEFAULT_MANIFEST_NAME = ".plugin-forge-layered-manifest.json"
DEFAULT_ROLE_SOURCE_DIR_LABEL = "agents"

CLAUDE_SPECIFIC_SKILL_MARKERS: tuple[tuple[str, str], ...] = (
    ("AskUserQuestion", "claude-tool:AskUserQuestion"),
    ("CLAUDE_SKILL_DIR", "claude-env:CLAUDE_SKILL_DIR"),
    ("CLAUDE_CODE_TASK_LIST_ID", "claude-env:CLAUDE_CODE_TASK_LIST_ID"),
    ("EnterPlanMode", "claude-tool:EnterPlanMode"),
    ("TaskCreate", "claude-tool:TaskPanel"),
    ("TaskUpdate", "claude-tool:TaskPanel"),
    ("mcp__claude_", "claude-mcp"),
    (".claude/settings", "claude-path:.claude/settings"),
)


@dataclass(frozen=True)
class ClientSkillSpec:
    """Declarative compilation target describing one AI CLI client's customization contract."""

    name: str
    tool_map: Mapping[str, str]
    unsupported_tools: frozenset[str] = frozenset()
    strict_tools: bool = False
    allowed_agent_keys: frozenset[str] = frozenset(
        {"name", "description", "model", "effort", "tools", "disallowedTools"}
    )
    force_agent_model: str | None = None
    yaml_list_tools: bool = False
    preserve_mcp_prefix: bool = True
    available_mcp_servers: frozenset[str] | None = None
    portability_markers: tuple[tuple[str, str], ...] = CLAUDE_SPECIFIC_SKILL_MARKERS
    banner_label: str | None = None
    portability_heading: str | None = None


CLAUDE_SPEC = ClientSkillSpec(
    name="claude",
    tool_map={},
    unsupported_tools=frozenset(),
    strict_tools=False,
    allowed_agent_keys=frozenset(
        {
            "name",
            "description",
            "model",
            "effort",
            "tools",
            "disallowedTools",
            "isolation",
            "permissionMode",
            "maxTurns",
        }
    ),
    force_agent_model=None,
    yaml_list_tools=False,
    portability_markers=(),
    banner_label="Claude Code",
)

AGY_SPEC = ClientSkillSpec(
    name="agy",
    tool_map={
        "Read": "read_file",
        "Write": "write_file",
        "Edit": "edit_file",
        "Bash": "run_command",
        "Glob": "find_by_name",
        "Grep": "grep_search",
        "WebSearch": "search_web",
        "Agent": "invoke_subagent",
        "Task": "invoke_subagent",
        "SendMessage": "send_message",
    },
    unsupported_tools=frozenset(
        {"AskUserQuestion", "NotebookEdit", "WebFetch", "ToolSearch", "EnterPlanMode"}
    ),
    strict_tools=True,
    force_agent_model="inherit",
    yaml_list_tools=True,
    available_mcp_servers=frozenset(),
    banner_label="Antigravity CLI (agy)",
    portability_heading="AGY portability note:",
)

CODEX_SPEC = ClientSkillSpec(
    name="codex",
    tool_map={
        "Bash": "shell",
        "Agent": "spawn_agent",
        "Task": "spawn_agent",
    },
    unsupported_tools=frozenset(
        {"AskUserQuestion", "NotebookEdit", "ToolSearch", "EnterPlanMode"}
    ),
    strict_tools=False,
    force_agent_model=None,
    yaml_list_tools=True,
    banner_label="Codex CLI",
)

PI_SPEC = ClientSkillSpec(
    name="pi",
    tool_map={
        "Read": "read",
        "Write": "write",
        "Edit": "edit",
        "Bash": "bash",
    },
    unsupported_tools=frozenset(
        {"AskUserQuestion", "NotebookEdit", "ToolSearch", "EnterPlanMode"}
    ),
    strict_tools=False,
    force_agent_model=None,
    yaml_list_tools=True,
    banner_label="Pi CLI",
)

BUILTIN_CLIENT_SPECS: Mapping[str, ClientSkillSpec] = {
    "claude": CLAUDE_SPEC,
    "agy": AGY_SPEC,
    "codex": CODEX_SPEC,
    "pi": PI_SPEC,
}


@dataclass(frozen=True)
class CompiledArtifact:
    """One compiled skill or role profile together with its adaptation diagnostics."""

    name: str
    client: str
    content: str
    overlay_applied: bool
    warnings: tuple[str, ...]
    digest: str


@dataclass(frozen=True)
class ClientPortabilityReport:
    """Portability classification for every skill in a skills root targeting one client."""

    client: str
    portable: tuple[str, ...]
    client_dependent: dict[str, tuple[str, ...]]

    def format_summary(self) -> str:
        lines = [
            f"{self.client} skills portability: {len(self.portable)} portable, "
            f"{len(self.client_dependent)} with Claude-specific dependencies"
        ]
        for skill, deps in sorted(self.client_dependent.items()):
            lines.append(f"  - {skill}: {', '.join(deps)}")
        return "\n".join(lines)


def resolve_client_spec(
    client: str | ClientSkillSpec,
    extra_specs: Mapping[str, ClientSkillSpec] | None = None,
) -> ClientSkillSpec:
    """Resolve a client name or pass through a custom ``ClientSkillSpec``."""
    if isinstance(client, ClientSkillSpec):
        return client
    if extra_specs and client in extra_specs:
        return extra_specs[client]
    if client in BUILTIN_CLIENT_SPECS:
        return BUILTIN_CLIENT_SPECS[client]
    known = ", ".join(sorted({*BUILTIN_CLIENT_SPECS, *(extra_specs or {})}))
    raise ValueError(f"unknown client {client!r}; known clients: {known}")


def _unquote(raw: str) -> str:
    text = raw.strip()
    if len(text) >= _MIN_QUOTED_LEN and text[0] == text[-1] and text[0] in {"'", '"'}:
        return text[1:-1]
    return text


def _yaml_scalar(value: str) -> str:
    cleaned = value.strip()
    if (
        len(cleaned) >= _MIN_QUOTED_LEN
        and cleaned[0] == cleaned[-1]
        and cleaned[0] in {'"', "'"}
    ):
        return cleaned
    if any(ch in cleaned for ch in (":", "#", "{", "}", "[", "]", '"', "'")):
        return json.dumps(cleaned, ensure_ascii=False)
    return cleaned


def _split_frontmatter(text: str) -> tuple[dict[str, str], str]:
    normalized = text.replace("\r\n", "\n")
    lines = normalized.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, normalized
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            meta: dict[str, str] = {}
            for raw in lines[1:idx]:
                stripped = raw.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if ":" in raw and not raw.startswith((" ", "\t")):
                    key, val = raw.split(":", 1)
                    meta[key.strip()] = val.strip()
            body = "\n".join(lines[idx + 1 :]).lstrip("\n")
            return meta, body
    return {}, normalized


def find_skill_overlay(
    skill_md: Path, client_name: str, overlays_dir: Path | None = None
) -> Path | None:
    """Locate an optional client overlay for ``skill_md``."""
    if overlays_dir is not None:
        candidate = overlays_dir / client_name / f"{skill_md.parent.name}.md"
        if candidate.is_file():
            return candidate
    inline = skill_md.parent / "overlays" / f"{client_name}.md"
    return inline if inline.is_file() else None


def find_role_overlay(
    profile_md: Path, client_name: str, overlays_dir: Path | None = None
) -> Path | None:
    """Locate an optional client overlay for ``profile_md``."""
    if overlays_dir is not None:
        candidate = overlays_dir / client_name / profile_md.name
        if candidate.is_file():
            return candidate
    inline = profile_md.parent / "overlays" / client_name / profile_md.name
    return inline if inline.is_file() else None


def _apply_overlay_text(
    base_meta: dict[str, str],
    base_body: str,
    overlay_text: str | None,
) -> tuple[dict[str, str], str, bool]:
    if overlay_text is None:
        return dict(base_meta), base_body, False
    overlay_meta, overlay_body = _split_frontmatter(overlay_text)
    mode = _unquote(overlay_meta.pop("mode", "append")).lower()
    if mode not in {"append", "prepend", "replace"}:
        raise ValueError(
            f"unsupported overlay mode {mode!r}; expected append, prepend, or replace"
        )
    merged_meta = dict(base_meta)
    merged_meta.update(overlay_meta)
    stripped_overlay = overlay_body.strip()
    if mode == "replace":
        return merged_meta, stripped_overlay + "\n", True
    if not stripped_overlay:
        return merged_meta, base_body, True
    if mode == "prepend":
        combined = f"{stripped_overlay}\n\n{base_body.lstrip()}"
        return merged_meta, combined, True
    combined = f"{base_body.rstrip()}\n\n{stripped_overlay}\n"
    return merged_meta, combined, True


def _detect_skill_warnings(text: str, spec: ClientSkillSpec) -> tuple[str, ...]:
    found: list[str] = []
    for token, label in spec.portability_markers:
        if token in text and label not in found:
            found.append(label)
    return tuple(found)


def _render_frontmatter(meta: Mapping[str, str | list[str]]) -> str:
    lines = ["---"]
    for key, val in meta.items():
        if isinstance(val, list):
            lines.append(f"{key}:")
            lines.extend(f"  - {item}" for item in val)
        else:
            lines.append(f"{key}: {_yaml_scalar(val)}")
    lines.append("---")
    return "\n".join(lines)


def _mcp_server_name(tool: str) -> str | None:
    if not tool.startswith("mcp__"):
        return None
    server, sep, method = tool[5:].partition("__")
    return server if sep and server and method else None


def _keep_mcp_tool(token: str, spec: ClientSkillSpec) -> bool:
    if spec.available_mcp_servers is None:
        return True
    server = _mcp_server_name(token)
    return server is not None and server in spec.available_mcp_servers


def _classify_tool(token: str, spec: ClientSkillSpec) -> tuple[bool, str]:
    if token in spec.tool_map:
        return True, spec.tool_map[token]
    if spec.preserve_mcp_prefix and token.startswith("mcp__"):
        if _keep_mcp_tool(token, spec):
            return True, token
        return False, f"tool:{token}"
    if spec.strict_tools or token in spec.unsupported_tools:
        return False, f"tool:{token}"
    return True, token


def _project_tools(
    raw_tools: str, spec: ClientSkillSpec
) -> tuple[list[str], list[str]]:
    mapped: list[str] = []
    omitted: list[str] = []
    seen_mapped: set[str] = set()
    seen_omitted: set[str] = set()
    for token in (part.strip() for part in raw_tools.split(",")):
        if not token:
            continue
        keep, value = _classify_tool(token, spec)
        target_list, target_seen = (
            (mapped, seen_mapped) if keep else (omitted, seen_omitted)
        )
        if value not in target_seen:
            target_list.append(value)
            target_seen.add(value)
    return mapped, omitted


def compile_skill_text(
    source_text: str,
    skill_dir_name: str,
    client: str | ClientSkillSpec,
    *,
    overlay_text: str | None = None,
    extra_specs: Mapping[str, ClientSkillSpec] | None = None,
) -> CompiledArtifact:
    """Compile one base ``SKILL.md`` text plus optional client overlay text."""
    spec = resolve_client_spec(client, extra_specs)
    base_meta, base_body = _split_frontmatter(source_text)
    merged_meta, body, overlay_applied = _apply_overlay_text(
        base_meta, base_body, overlay_text
    )
    warnings = _detect_skill_warnings(body, spec)
    header = _render_frontmatter(merged_meta) if merged_meta else ""
    parts = [part for part in (header, body.strip()) if part]
    if warnings and spec.name != "claude":
        heading = spec.portability_heading or f"Portability note ({spec.name}):"
        parts.append(
            f"> **{heading}** base skill references client-specific dependencies "
            f"({', '.join(warnings)})."
        )
    content = "\n\n".join(parts) + "\n"
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    skill_name = _unquote(merged_meta.get("name", skill_dir_name)) or skill_dir_name
    return CompiledArtifact(
        name=skill_name,
        client=spec.name,
        content=content,
        overlay_applied=overlay_applied,
        warnings=warnings,
        digest=digest,
    )


def compile_skill(
    skill_md: Path,
    client: str | ClientSkillSpec,
    *,
    overlays_dir: Path | None = None,
    extra_specs: Mapping[str, ClientSkillSpec] | None = None,
) -> CompiledArtifact:
    """Compile one base ``SKILL.md`` plus optional client overlay for ``client``."""
    spec = resolve_client_spec(client, extra_specs)
    overlay = find_skill_overlay(skill_md, spec.name, overlays_dir)
    overlay_text = overlay.read_text(encoding="utf-8") if overlay is not None else None
    return compile_skill_text(
        skill_md.read_text(encoding="utf-8"),
        skill_md.parent.name,
        spec,
        overlay_text=overlay_text,
    )


def _project_role_tool_keys(
    merged_meta: Mapping[str, str],
    spec: ClientSkillSpec,
    out_meta: dict[str, str | list[str]],
    warnings: list[str],
) -> None:
    for tool_key in ("tools", "disallowedTools"):
        raw_val = merged_meta.get(tool_key, "").strip()
        if not raw_val or tool_key not in spec.allowed_agent_keys:
            continue
        if not spec.yaml_list_tools:
            out_meta[tool_key] = raw_val
            continue
        mapped, omitted = _project_tools(raw_val, spec)
        warnings.extend(item for item in omitted if item not in warnings)
        if mapped:
            out_meta[tool_key] = mapped


def _project_role_frontmatter(
    merged_meta: Mapping[str, str],
    role_name: str,
    spec: ClientSkillSpec,
) -> tuple[dict[str, str | list[str]], list[str]]:
    description = (
        merged_meta.get("description", "").strip()
        or f"Shared {role_name} role profile."
    )
    out_meta: dict[str, str | list[str]] = {
        "name": role_name,
        "description": description,
    }
    if spec.force_agent_model is not None:
        out_meta["model"] = spec.force_agent_model
    elif "model" in merged_meta and "model" in spec.allowed_agent_keys:
        out_meta["model"] = merged_meta["model"]

    effort = merged_meta.get("effort", "").strip()
    if effort and "effort" in spec.allowed_agent_keys:
        out_meta["effort"] = effort

    warnings: list[str] = []
    _project_role_tool_keys(merged_meta, spec, out_meta, warnings)

    handled = {"name", "description", "model", "effort", "tools", "disallowedTools"}
    for key in sorted(merged_meta):
        if key in handled:
            continue
        if key in spec.allowed_agent_keys:
            out_meta[key] = merged_meta[key]
        else:
            warnings.append(f"frontmatter:{key}={merged_meta[key]}")
    return out_meta, warnings


def _build_role_banner(
    source_name: str,
    spec: ClientSkillSpec,
    warnings: list[str],
    *,
    source_dir_label: str = DEFAULT_ROLE_SOURCE_DIR_LABEL,
) -> list[str]:
    if spec.name == "claude":
        return []
    label = spec.banner_label or spec.name
    banner = [f"<!-- Generated for {label} from {source_dir_label}/{source_name}. -->"]
    if warnings:
        heading = spec.portability_heading or f"Portability note ({spec.name}):"
        banner.append(
            f"> **{heading}** unsupported Claude-specific dependencies omitted: "
            f"{', '.join(warnings)}."
        )
    return banner


def compile_role_profile_text(
    source_text: str,
    source_name: str,
    client: str | ClientSkillSpec,
    *,
    overlay_text: str | None = None,
    extra_specs: Mapping[str, ClientSkillSpec] | None = None,
    source_dir_label: str = DEFAULT_ROLE_SOURCE_DIR_LABEL,
) -> CompiledArtifact:
    """Compile one role profile text plus optional overlay for ``client``."""
    spec = resolve_client_spec(client, extra_specs)
    base_meta, base_body = _split_frontmatter(source_text)
    merged_meta, body, overlay_applied = _apply_overlay_text(
        base_meta, base_body, overlay_text
    )
    fallback_name = Path(source_name).stem
    role_name = _unquote(merged_meta.get("name", fallback_name)) or fallback_name
    out_meta, warnings = _project_role_frontmatter(merged_meta, role_name, spec)
    banner = _build_role_banner(
        source_name, spec, warnings, source_dir_label=source_dir_label
    )

    parts = [_render_frontmatter(out_meta)]
    if banner:
        parts.append("\n".join(banner))
    stripped_body = body.rstrip("\n")
    if stripped_body:
        parts.append(stripped_body)
    content = "\n\n".join(parts) + "\n"
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    return CompiledArtifact(
        name=role_name,
        client=spec.name,
        content=content,
        overlay_applied=overlay_applied,
        warnings=tuple(warnings),
        digest=digest,
    )


def compile_role_profile(
    profile_md: Path,
    client: str | ClientSkillSpec,
    *,
    overlays_dir: Path | None = None,
    extra_specs: Mapping[str, ClientSkillSpec] | None = None,
    source_dir_label: str = DEFAULT_ROLE_SOURCE_DIR_LABEL,
) -> CompiledArtifact:
    """Compile one role profile ``*.md`` plus optional overlay for ``client``."""
    spec = resolve_client_spec(client, extra_specs)
    overlay = find_role_overlay(profile_md, spec.name, overlays_dir)
    overlay_text = overlay.read_text(encoding="utf-8") if overlay is not None else None
    return compile_role_profile_text(
        profile_md.read_text(encoding="utf-8"),
        profile_md.name,
        spec,
        overlay_text=overlay_text,
        source_dir_label=source_dir_label,
    )


def compile_skills_directory(
    skills_root: Path,
    client: str | ClientSkillSpec,
    *,
    overlays_dir: Path | None = None,
    disabled: frozenset[str] = frozenset(),
    extra_specs: Mapping[str, ClientSkillSpec] | None = None,
) -> dict[str, CompiledArtifact]:
    """Compile all enabled skill directories under ``skills_root`` for ``client``."""
    spec = resolve_client_spec(client, extra_specs)
    compiled: dict[str, CompiledArtifact] = {}
    if not skills_root.is_dir():
        return compiled
    for entry in sorted(skills_root.iterdir()):
        skill_md = entry / "SKILL.md"
        if (
            not entry.is_dir()
            or entry.name.startswith((".", "_"))
            or entry.name in disabled
            or not skill_md.is_file()
        ):
            continue
        compiled[entry.name] = compile_skill(skill_md, spec, overlays_dir=overlays_dir)
    return compiled


def compile_roles_directory(
    agents_dir: Path,
    client: str | ClientSkillSpec,
    *,
    overlays_dir: Path | None = None,
    extra_specs: Mapping[str, ClientSkillSpec] | None = None,
    source_dir_label: str = DEFAULT_ROLE_SOURCE_DIR_LABEL,
) -> dict[str, CompiledArtifact]:
    """Compile every non-hidden role Markdown file under ``agents_dir`` for ``client``."""
    spec = resolve_client_spec(client, extra_specs)
    compiled: dict[str, CompiledArtifact] = {}
    if not agents_dir.is_dir():
        return compiled
    for entry in sorted(agents_dir.glob("[!.]*.md")):
        if entry.is_file():
            compiled[entry.name] = compile_role_profile(
                entry,
                spec,
                overlays_dir=overlays_dir,
                source_dir_label=source_dir_label,
            )
    return compiled


def audit_skill_portability(
    skills_root: Path,
    client: str | ClientSkillSpec = "agy",
    *,
    overlays_dir: Path | None = None,
    extra_specs: Mapping[str, ClientSkillSpec] | None = None,
) -> ClientPortabilityReport:
    """Classify each skill directory as portable or carrying client-specific dependencies."""
    spec = resolve_client_spec(client, extra_specs)
    if not skills_root.is_dir():
        return ClientPortabilityReport(spec.name, (), {})
    portable: list[str] = []
    dependent: dict[str, tuple[str, ...]] = {}
    for entry in sorted(skills_root.iterdir()):
        skill_md = entry / "SKILL.md"
        if not entry.is_dir() or not skill_md.is_file():
            continue
        try:
            artifact = compile_skill(skill_md, spec, overlays_dir=overlays_dir)
        except (OSError, UnicodeDecodeError):
            dependent[entry.name] = ("unreadable:SKILL.md",)
            continue
        if artifact.warnings:
            dependent[entry.name] = artifact.warnings
        else:
            portable.append(entry.name)
    return ClientPortabilityReport(spec.name, tuple(portable), dependent)


def _atomic_write_text(path: Path, text: str) -> None:
    if path.is_file() and not path.is_symlink():
        try:
            if path.read_text(encoding="utf-8") == text:
                return
        except OSError:
            pass
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def _read_manifest_entries(manifest_path: Path, key: str) -> set[str]:
    if not manifest_path.is_file():
        return set()
    try:
        prior = json.loads(manifest_path.read_text(encoding="utf-8"))
        if isinstance(prior, dict) and isinstance(prior.get(key), list):
            return {str(x) for x in prior[key]}
    except (OSError, json.JSONDecodeError):
        return set()
    return set()


def write_compiled_roles(
    artifacts: Mapping[str, CompiledArtifact],
    destination_dir: Path,
    *,
    manifest_name: str = DEFAULT_MANIFEST_NAME,
) -> list[str]:
    """Atomically write compiled role files with manifest tracking and stale pruning."""
    destination_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = destination_dir / manifest_name
    prior_managed = _read_manifest_entries(manifest_path, "files")

    written: list[str] = []
    for filename, artifact in sorted(artifacts.items()):
        target = destination_dir / filename
        if (target.exists() or target.is_symlink()) and filename not in prior_managed:
            continue
        _atomic_write_text(target, artifact.content)
        written.append(filename)

    for stale in sorted(prior_managed - set(written)):
        stale_path = destination_dir / stale
        if stale_path.is_file() or stale_path.is_symlink():
            stale_path.unlink()

    _atomic_write_text(
        manifest_path,
        json.dumps({"files": written}, indent=2, sort_keys=True) + "\n",
    )
    return written


def write_compiled_skills(
    artifacts: Mapping[str, CompiledArtifact],
    destination_dir: Path,
    *,
    manifest_name: str = DEFAULT_MANIFEST_NAME,
) -> list[str]:
    """Atomically write compiled ``<skill>/SKILL.md`` trees without clobbering user skills."""
    destination_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = destination_dir / manifest_name
    prior_managed = _read_manifest_entries(manifest_path, "skills")

    written: list[str] = []
    for skill_name, artifact in sorted(artifacts.items()):
        skill_dir = destination_dir / skill_name
        if (skill_dir.exists() or skill_dir.is_symlink()) and (
            skill_name not in prior_managed
        ):
            continue
        _atomic_write_text(skill_dir / "SKILL.md", artifact.content)
        written.append(skill_name)

    for stale in sorted(prior_managed - set(written)):
        stale_skill_md = destination_dir / stale / "SKILL.md"
        if stale_skill_md.is_file() or stale_skill_md.is_symlink():
            stale_skill_md.unlink()
        stale_dir = destination_dir / stale
        if stale_dir.is_dir() and not any(stale_dir.iterdir()):
            stale_dir.rmdir()

    _atomic_write_text(
        manifest_path,
        json.dumps({"skills": written}, indent=2, sort_keys=True) + "\n",
    )
    return written
