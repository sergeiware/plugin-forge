"""Hook manifest validation, Claude Code / Codex / agy rendering, and portability reporting."""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

PROJECT_HOOKS_EXPR = "$CLAUDE_PROJECT_DIR/.claude/hooks"
COMMAND_ONLY_EVENTS = frozenset({"SessionStart", "Setup"})
CLIENT_SCRIPT = "hook-daemon-client.py"
TRADITIONAL_MODE = "traditional"
LEAN_MODE = "lean"
HOOK_MODES = (TRADITIONAL_MODE, LEAN_MODE)
LEAN_FOLDED_FIELD = "lean_folded"
DISPATCH_EVENTS = frozenset({"Stop"})
DISPATCH_ROW_FLAG = "--row"
CLAUDE_CODE_DEFAULT_HOOK_TIMEOUT_S = 600
DEFAULT_TIMEOUT_KEY = "_default_timeout"
DISPATCH_TIMEOUT_MARGIN_S = 10
HOOK_CLASSES = ("guard", "advisory")
SHED_ON_HOLD_FLAG = "--shed-on-hold"
FAILURE_POLICIES = ("open", "scoped", "closed")
KEEP_ON_HOLD_FIELD = "keep_on_hold"
PRIVATE_MODE = 0o600
LEAN_EVENTS = frozenset({"UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop"})
SESSION_END_TIMEOUT_ENV = "CLAUDE_CODE_SESSIONEND_HOOKS_TIMEOUT_MS"
DEFAULT_HTTP_ROUTE_PREFIX = "/hook/"

FAILURE_POLICY_FAIL_OPEN = "fail_open"
FAILURE_POLICY_FAIL_CLOSED = "fail_closed"
FAILURE_POLICY_FAIL_CLOSED_ON_DELETE = "fail_closed_on_delete"

CLAUDE_HOOKS_REL_DIR = Path(".claude") / "hooks"
_SCRIPT_PATH_RE = re.compile(r"scripts/([A-Za-z0-9_.-]+\.py)")

SURFACE_SUPPORTED_EVENTS: Mapping[str, frozenset[str]] = {
    "claude-code": frozenset(
        {
            "ConfigChange",
            "CwdChanged",
            "FileChanged",
            "InstructionsLoaded",
            "Notification",
            "PermissionRequest",
            "PostCompact",
            "PostModelSwitch",
            "PostToolUse",
            "PostToolUseFailure",
            "PreCompact",
            "PreToolUse",
            "SessionEnd",
            "SessionStart",
            "Setup",
            "Stop",
            "StopFailure",
            "SubagentStart",
            "SubagentStop",
            "TaskCompleted",
            "TeammateIdle",
            "UserPromptSubmit",
            "WorktreeCreate",
            "WorktreeRemove",
        }
    ),
    "agy": frozenset(
        {
            "SessionStart",
            "PreInvocation",
            "PreToolUse",
            "PostToolUse",
            "Stop",
        }
    ),
    "codex": frozenset(
        {
            "SessionStart",
            "UserPromptSubmit",
            "PreToolUse",
            "PostToolUse",
            "Stop",
        }
    ),
    "pi": frozenset(
        {
            "SessionStart",
            "SessionEnd",
            "UserPromptSubmit",
            "PreToolUse",
            "PostToolUse",
            "Stop",
        }
    ),
    "gemini-cli": frozenset(),
    "chatgpt": frozenset(),
    "claude-app": frozenset(),
}


class InvalidJsonError(ValueError):
    """A manifest or settings file that is not valid JSON; nothing is overwritten."""

    def __init__(self, path: Path | str) -> None:
        super().__init__(f"{path} is not valid JSON; refusing to overwrite.")


class HooksManifestError(ValueError):
    """Refusal raised when a hooks manifest or target settings file is invalid."""


def default_argv_builder(*args: str) -> list[str]:
    return ["bash", *args]


def default_command_builder(*args: str) -> str:
    return " ".join(["bash", *args])


def load_json_or_empty(path: Path | str) -> dict[str, Any]:
    """Read JSON at ``path``; return ``{}`` when missing, raise InvalidJsonError on bad JSON."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except json.JSONDecodeError:
        raise InvalidJsonError(path) from None


def in_profile(
    hook: Mapping[str, Any],
    machine: str,
    disabled_hooks: frozenset[str] = frozenset(),
) -> bool:
    if hook.get("name") in disabled_hooks:
        return False
    machines = hook.get("machines", "all")
    return machines == "all" or (isinstance(machines, list) and machine in machines)


def lean_dropped(
    hook: Mapping[str, Any], manifest: Mapping[str, Any], machine: str
) -> bool:
    return (
        hook.get("class") == "advisory"
        and hook.get("event") in LEAN_EVENTS
        and machine in manifest.get("_lean_machines", [])
    )


def capability_enabled(
    hook: Mapping[str, Any], capability_states: Mapping[str, Any]
) -> bool:
    capability = hook.get("capability")
    if capability is None:
        return True
    record = capability_states.get(capability)
    return isinstance(record, dict) and record.get("state") == "enabled"


def is_rendered(
    hook: Mapping[str, Any],
    manifest: Mapping[str, Any],
    machine: str,
    capability_states: Mapping[str, Any],
    disabled_hooks: frozenset[str] = frozenset(),
) -> bool:
    return (
        in_profile(hook, machine, disabled_hooks)
        and capability_enabled(hook, capability_states)
        and not lean_dropped(hook, manifest, machine)
    )


def sheds_on_hold(hook: Mapping[str, Any]) -> bool:
    return hook.get("class") == "advisory" and not hook.get(KEEP_ON_HOLD_FIELD, False)


def _is_synchronous(hook: Mapping[str, Any]) -> bool:
    return not hook.get("async") and not hook.get("asyncRewake")


def _is_user_script(hook: Mapping[str, Any]) -> bool:
    return (
        hook.get("type", "command") == "command"
        and "script" in hook
        and hook.get("target") == "user"
    )


def _validate_machines(
    hook: Mapping[str, Any], known_machines: list[str] | None = None
) -> None:
    machines = hook.get("machines", "all")
    if machines == "all":
        return
    if not isinstance(machines, list) or not all(
        isinstance(entry, str) and entry for entry in machines
    ):
        raise ValueError(
            f'hook machines must be "all" or a list of non-empty machine names (got {machines!r})'
        )
    if "all" in machines:
        raise ValueError(
            f'hook machines must use bare "all", never list form {machines!r}'
        )
    if isinstance(known_machines, list):
        unknown = [entry for entry in machines if entry not in known_machines]
        if unknown:
            raise ValueError(
                f"hook machines names unknown machine(s) not in _machines: {unknown!r}"
            )


def _validate_dispatch_row(hook: Mapping[str, Any]) -> None:
    if hook["dispatch"] is not True:
        raise ValueError("dispatch must be true when present")
    if hook.get("event") not in DISPATCH_EVENTS:
        raise ValueError(f"dispatch is supported only on {sorted(DISPATCH_EVENTS)}")
    if (
        not _is_user_script(hook)
        or hook.get("machines", "all") != "all"
        or not _is_synchronous(hook)
    ):
        raise ValueError(
            "a dispatch row must be a synchronous user-target script on every machine"
        )
    for field in ("arguments", "env", "timeout", "capability"):
        if field in hook:
            raise ValueError(f"a dispatch row takes no {field}")


def _validate_dispatchers(hooks: list[dict[str, Any]]) -> None:
    dispatchers = [hook for hook in hooks if hook.get("dispatch") is not None]
    for hook in dispatchers:
        _validate_dispatch_row(hook)
    events = [hook["event"] for hook in dispatchers]
    if len(events) != len(set(events)):
        raise ValueError("at most one dispatch row per event")
    for hook in hooks:
        if (
            hook.get("event") not in events
            or hook.get("dispatch")
            or not _is_synchronous(hook)
        ):
            continue
        if not _is_user_script(hook):
            raise ValueError(
                f"synchronous {hook['event']} row {hook.get('name')} cannot run through its"
                " dispatcher: it must be a user-target script"
            )
        if DISPATCH_ROW_FLAG in hook.get("arguments", []):
            raise ValueError(f"{hook.get('name')}: {DISPATCH_ROW_FLAG} is reserved")


def _validate_lean_machines(manifest: Mapping[str, Any]) -> None:
    lean = manifest.get("_lean_machines", [])
    machines = manifest.get("_machines")
    if not isinstance(lean, list) or not all(
        isinstance(name, str) and (machines is None or name in machines)
        for name in lean
    ):
        raise ValueError("_lean_machines must be a list of names from _machines")


def _validate_default_timeout(manifest: Mapping[str, Any]) -> None:
    default = manifest.get(DEFAULT_TIMEOUT_KEY, CLAUDE_CODE_DEFAULT_HOOK_TIMEOUT_S)
    if (
        isinstance(default, bool)
        or not isinstance(default, (int, float))
        or default <= 0
    ):
        raise ValueError(f"{DEFAULT_TIMEOUT_KEY} must be a positive number")
    leaning = [
        hook.get("name")
        for hook in manifest["hooks"]
        if hook.get("event") == "SessionEnd"
        and hook.get("type", "command") == "command"
        and "timeout" not in hook
    ]
    if leaning:
        raise ValueError(
            f"SessionEnd command hooks must state their own timeout: {', '.join(map(str, leaning))}"
        )


def validate_manifest(manifest: Mapping[str, Any]) -> None:
    """Validate a hooks-manifest.json dictionary."""
    hooks = manifest.get("hooks")
    if not isinstance(hooks, list):
        raise TypeError("hooks manifest must contain a hooks list")
    known_machines = manifest.get("_machines")
    for hook in hooks:
        if not isinstance(hook, dict):
            raise TypeError("every hooks manifest entry must be an object")
        if hook.get("class") not in HOOK_CLASSES:
            raise ValueError(f'{hook.get("name")}: class must be "guard" or "advisory"')
        hook_type = hook.get("type", "command")
        if hook_type == "command":
            if "inline" not in hook and "script" not in hook:
                raise ValueError("command hooks require script or inline")
        elif hook_type == "mcp_tool":
            for field in ("server", "tool"):
                if not isinstance(hook.get(field), str) or not hook[field]:
                    raise ValueError(f"mcp_tool hooks require non-empty {field}")
            if not isinstance(hook.get("input"), dict):
                raise ValueError("mcp_tool hooks require an input mapping")
        else:
            raise ValueError(f"unsupported hook type: {hook_type}")
        if "capability" in hook and (
            not isinstance(hook["capability"], str) or not hook["capability"]
        ):
            raise ValueError("hook capability must be a non-empty string")
        if "timeout" in hook and (
            not isinstance(hook["timeout"], (int, float)) or hook["timeout"] <= 0
        ):
            raise ValueError("hook timeout must be a positive number")
        if "asyncRewake" in hook and not isinstance(hook["asyncRewake"], bool):
            raise ValueError("asyncRewake must be a boolean")
        if "async" in hook and not isinstance(hook["async"], bool):
            raise ValueError("async must be a boolean")
        for field in ("rewakeMessage", "rewakeSummary"):
            if field in hook and (not isinstance(hook[field], str) or not hook[field]):
                raise ValueError(f"{field} must be a non-empty string")
        if "arguments" in hook and (
            not isinstance(hook["arguments"], list)
            or not all(isinstance(value, str) and value for value in hook["arguments"])
        ):
            raise ValueError("arguments must be a list of non-empty strings")
        if "exec_guard" in hook and not isinstance(hook["exec_guard"], bool):
            raise ValueError("exec_guard must be a boolean")
        if KEEP_ON_HOLD_FIELD in hook and (
            hook[KEEP_ON_HOLD_FIELD] is not True or hook["class"] != "advisory"
        ):
            raise ValueError(
                f"{hook.get('name')}: {KEEP_ON_HOLD_FIELD} is true on an advisory row only;"
                " a guard always runs"
            )
        if "onFailure" in hook and (
            hook["onFailure"] != "block" or not _is_user_script(hook)
        ):
            raise ValueError('onFailure is "block" on a user-target script only')
        if "failure_policy" in hook and (
            hook["failure_policy"] not in FAILURE_POLICIES
            or (hook["failure_policy"] == "closed") != ("onFailure" in hook)
        ):
            raise ValueError(
                f"{hook.get('name')}: failure_policy is one of {FAILURE_POLICIES},"
                ' and "closed" goes with onFailure'
            )
        if LEAN_FOLDED_FIELD in hook and hook[LEAN_FOLDED_FIELD] is not True:
            raise ValueError(
                f"{hook.get('name')}: {LEAN_FOLDED_FIELD} is true when present"
            )
        if "mode" in hook and hook["mode"] != LEAN_MODE:
            raise ValueError(
                f'{hook.get("name")}: a row mode is "{LEAN_MODE}" when present'
            )
        _validate_machines(hook, known_machines)
    _validate_dispatchers(hooks)
    _validate_lean_machines(manifest)
    _validate_default_timeout(manifest)


def _with_timeout(hook: dict[str, Any], default: int | float) -> dict[str, Any]:
    if hook.get("type", "command") != "command" or "timeout" in hook:
        return hook
    return {**hook, "timeout": default}


def command_for(
    hook: Mapping[str, Any],
    user_hooks_dir: str,
    *,
    command_builder: Callable[..., str] = default_command_builder,
) -> str:
    if "inline" in hook:
        return str(hook["inline"])
    script = hook["script"]
    base = user_hooks_dir if hook["target"] == "user" else PROJECT_HOOKS_EXPR
    path = f"{base}/{script}"
    event = hook.get("env")
    command = command_builder(
        f'"{path}"', *(f'"{value}"' for value in hook.get("arguments", []))
    )
    if isinstance(event, str) and event:
        command = f'BACKGROUND_WAIT_EVENT="{event}" {command}'
    return f'if [ -f "{path}" ]; then {command}; fi'


def _client_group(
    hook: Mapping[str, Any],
    client: Mapping[str, Any],
    user_hooks_dir: str,
    *,
    argv_builder: Callable[..., list[str]],
    command_builder: Callable[..., str],
) -> dict[str, Any]:
    group = build_group(
        hook,
        user_hooks_dir=user_hooks_dir,
        argv_builder=argv_builder,
        command_builder=command_builder,
    )
    own = group["hooks"][0]
    if "args" not in own:
        raise HooksManifestError(
            f"{hook.get('name')}: a served row on {hook.get('event')} must be an exec-form user hook"
        )
    entry = dict(own)
    entry["command"], *entry["args"] = argv_builder(
        f"{user_hooks_dir}/_exec-guard.sh",
        *([SHED_ON_HOLD_FLAG] if sheds_on_hold(hook) else []),
        f"{user_hooks_dir}/{CLIENT_SCRIPT}",
        "--row",
        hook["name"],
        "--state-dir",
        client["state_dir"],
        "--timeout",
        f"{client['timeout']:g}",
        "--budget",
        f"{own.get('timeout', CLAUDE_CODE_DEFAULT_HOOK_TIMEOUT_S):g}",
        "--",
        own["command"],
        *own["args"],
    )
    return {"matcher": group["matcher"], "hooks": [entry]}


def build_group(
    hook: Mapping[str, Any],
    command: str | None = None,
    *,
    user_hooks_dir: str,
    http: Mapping[str, Any] | None = None,
    argv_builder: Callable[..., list[str]] = default_argv_builder,
    command_builder: Callable[..., str] = default_command_builder,
) -> dict[str, Any]:
    if http is not None and "client" in http:
        return _client_group(
            hook,
            http["client"],
            user_hooks_dir,
            argv_builder=argv_builder,
            command_builder=command_builder,
        )
    hook_type = "http" if http is not None else hook.get("type", "command")
    entry: dict[str, Any] = {"type": hook_type}
    if hook_type == "http":
        assert http is not None
        entry.update(
            url=http["url"],
            headers=http["headers"],
            allowedEnvVars=http["allowedEnvVars"],
        )
        entry["timeout"] = min(hook.get("timeout", http["timeout"]), http["timeout"])
    elif hook_type == "command":
        if hook.get("target") == "user" and "script" in hook:
            base = user_hooks_dir
            event = hook.get("env")
            entry["command"], *entry["args"] = argv_builder(
                f"{base}/_exec-guard.sh",
                *([SHED_ON_HOLD_FLAG] if sheds_on_hold(hook) else []),
                *(["--strict"] if hook.get("onFailure") == "block" else []),
                *(["--setenv", f"BACKGROUND_WAIT_EVENT={event}"] if event else []),
                f"{base}/{hook['script']}",
                *hook.get("arguments", []),
            )
        else:
            entry["command"] = command
    elif hook_type == "mcp_tool":
        for field in ("server", "tool", "input"):
            entry[field] = hook[field]
    if "timeout" in hook and hook_type != "http":
        entry["timeout"] = hook["timeout"]
    for field in (
        "async",
        "asyncRewake",
        "rewakeMessage",
        "rewakeSummary",
        "onFailure",
    ):
        if field in hook:
            entry[field] = hook[field]
    return {"matcher": hook.get("matcher", ""), "hooks": [entry]}


def _dispatch_group(
    dispatcher: Mapping[str, Any],
    carried: list[dict[str, Any]],
    user_hooks_dir: str,
    *,
    argv_builder: Callable[..., list[str]],
    command_builder: Callable[..., str],
) -> dict[str, Any]:
    group = build_group(
        dispatcher,
        user_hooks_dir=user_hooks_dir,
        argv_builder=argv_builder,
        command_builder=command_builder,
    )
    entry = group["hooks"][0]
    timeouts = []
    for hook in carried:
        timeout = hook.get("timeout", CLAUDE_CODE_DEFAULT_HOOK_TIMEOUT_S)
        timeouts.append(timeout)
        row_args = build_group(
            hook,
            user_hooks_dir=user_hooks_dir,
            argv_builder=argv_builder,
            command_builder=command_builder,
        )["hooks"][0]["args"]
        entry["args"].extend(
            [DISPATCH_ROW_FLAG, hook["name"], f"{timeout:g}", *row_args]
        )
    entry["timeout"] = max(timeouts) + DISPATCH_TIMEOUT_MARGIN_S
    return group


def hook_entry_script_basenames(hook_entry: Mapping[str, Any]) -> set[str]:
    tokens = [
        *str(hook_entry.get("command", "")).replace("\\", "/").split(),
        *hook_entry.get("args", []),
    ]
    return {str(raw).strip("\"';,()[]{}").rsplit("/", 1)[-1] for raw in tokens}


def http_entry_row(
    hook_entry: Mapping[str, Any], route_prefix: str = DEFAULT_HTTP_ROUTE_PREFIX
) -> str | None:
    if hook_entry.get("type") != "http":
        return None
    path = urlsplit(str(hook_entry.get("url", ""))).path
    if not path.startswith(route_prefix):
        return None
    return path[len(route_prefix) :] or None


def carries_http(
    hooks: Mapping[str, list[dict[str, Any]]],
    route_prefix: str = DEFAULT_HTTP_ROUTE_PREFIX,
) -> bool:
    return any(
        http_entry_row(entry, route_prefix) is not None
        for groups in hooks.values()
        for group in groups
        for entry in group.get("hooks", [])
    )


def _group_is_managed(
    group: Mapping[str, Any],
    managed: frozenset[str] | set[str],
    managed_mcp_tools: frozenset[tuple[str, str]] | set[tuple[str, str]],
    managed_rows: frozenset[str],
    route_prefix: str,
) -> bool:
    for entry in group.get("hooks", []):
        if http_entry_row(entry, route_prefix) in managed_rows:
            return True
        if (
            entry.get("type") == "mcp_tool"
            and (entry.get("server"), entry.get("tool")) in managed_mcp_tools
        ):
            return True
        if hook_entry_script_basenames(entry) & set(managed):
            return True
    return False


def _without_managed(group, managed, mcp_tools, row_names, http_route_prefix):
    """``group`` less its managed entries, or None when none is left; a user's own entry stays."""
    if not isinstance(group, dict):
        return group
    entries = group.get("hooks", [])
    kept = [
        entry
        for entry in entries
        if not _group_is_managed(
            {"hooks": [entry]}, managed, mcp_tools, row_names, http_route_prefix
        )
    ]
    if len(kept) == len(entries):
        return group
    return {**group, "hooks": kept} if kept else None


def render_claude_hook_block(
    existing_hooks: Mapping[str, Any],
    manifest: Mapping[str, Any],
    machine: str,
    target: str,
    user_hooks_dir: str,
    *,
    managed_scripts: frozenset[str] | set[str] | None = None,
    managed_mcp_tools: frozenset[tuple[str, str]] | set[tuple[str, str]] | None = None,
    capability_states: Mapping[str, Any] | None = None,
    disabled_hooks: frozenset[str] = frozenset(),
    http_rows: Mapping[str, Mapping[str, Any]] | None = None,
    argv_builder: Callable[..., list[str]] = default_argv_builder,
    command_builder: Callable[..., str] = default_command_builder,
    http_route_prefix: str = DEFAULT_HTTP_ROUTE_PREFIX,
) -> dict[str, list[dict[str, Any]]]:
    """Return a reconciled Claude Code hooks block for ``target`` ('user' or 'project')."""
    hooks: dict[str, Any] = dict(existing_hooks)
    row_names = frozenset(hook["name"] for hook in manifest["hooks"] if "name" in hook)
    managed = (
        {h["script"] for h in manifest["hooks"] if "script" in h}
        if managed_scripts is None
        else set(managed_scripts)
    )
    mcp_tools = (
        {
            (h["server"], h["tool"])
            for h in manifest["hooks"]
            if h.get("type") == "mcp_tool"
        }
        if managed_mcp_tools is None
        else set(managed_mcp_tools)
    )

    for event in list(hooks.keys()):
        arr = hooks[event]
        if not isinstance(arr, list):
            continue
        pruned = (
            _without_managed(group, managed, mcp_tools, row_names, http_route_prefix)
            for group in arr
        )
        kept = [group for group in pruned if group is not None]
        if kept:
            hooks[event] = kept
        else:
            del hooks[event]

    states = {} if capability_states is None else capability_states
    default_timeout = manifest.get(
        DEFAULT_TIMEOUT_KEY, CLAUDE_CODE_DEFAULT_HOOK_TIMEOUT_S
    )
    selected = [
        _with_timeout(hook, default_timeout)
        for hook in manifest["hooks"]
        if hook["target"] == target
        and is_rendered(hook, manifest, machine, states, disabled_hooks)
    ]
    carried = {
        hook["event"]: [
            row
            for row in selected
            if row["event"] == hook["event"]
            and not row.get("dispatch")
            and _is_synchronous(row)
        ]
        for hook in selected
        if hook.get("dispatch")
    }
    folded = {id(row) for rows in carried.values() for row in rows}
    for hook in selected:
        if id(hook) in folded:
            continue
        if hook.get("dispatch"):
            if carried[hook["event"]]:
                hooks.setdefault(hook["event"], []).append(
                    _dispatch_group(
                        hook,
                        carried[hook["event"]],
                        user_hooks_dir,
                        argv_builder=argv_builder,
                        command_builder=command_builder,
                    )
                )
            continue
        command = (
            command_for(hook, user_hooks_dir, command_builder=command_builder)
            if hook.get("type", "command") == "command"
            else None
        )
        group = build_group(
            hook,
            command,
            user_hooks_dir=user_hooks_dir,
            http=(http_rows or {}).get(hook.get("name")),
            argv_builder=argv_builder,
            command_builder=command_builder,
        )
        hooks.setdefault(hook["event"], []).append(group)
    return hooks


def session_end_budget_ms(*hook_blocks: Mapping[str, Any]) -> int | None:
    budget = 0
    for block in hook_blocks:
        for group in block.get("SessionEnd", []) if isinstance(block, dict) else []:
            for entry in group.get("hooks", []) if isinstance(group, dict) else []:
                timeout = entry.get("timeout") if isinstance(entry, dict) else None
                if isinstance(timeout, (int, float)) and timeout > 0:
                    budget = max(budget, int(timeout * 1000))
    return budget or None


def apply_session_end_budget(settings: dict[str, Any], budget_ms: int | None) -> None:
    env = settings.get("env")
    if budget_ms is None:
        if isinstance(env, dict):
            env.pop(SESSION_END_TIMEOUT_ENV, None)
        return
    if not isinstance(env, dict):
        env = settings["env"] = {}
    env[SESSION_END_TIMEOUT_ENV] = str(budget_ms)


def write_json_if_changed(
    path: Path | str, data: object, *, private: bool = False
) -> None:
    rendered = json.dumps(data, indent=2) + "\n"
    dest = Path(path)
    private = private and os.name != "nt"
    try:
        if dest.read_text(encoding="utf-8") == rendered:
            if private:
                os.chmod(dest, PRIVATE_MODE)
            return
    except OSError:
        pass
    try:
        mode = stat.S_IMODE(dest.stat().st_mode)
    except FileNotFoundError:
        umask = os.umask(0)
        os.umask(umask)
        mode = 0o666 & ~umask
    if private:
        mode = PRIVATE_MODE
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f"{dest.name}.", dir=dest.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(rendered)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, dest)
    finally:
        temporary.unlink(missing_ok=True)


def reconcile_claude_settings(
    machine: str,
    user_settings: Path | str,
    local_settings: Path | str,
    user_hooks_dir: str,
    manifest: Mapping[str, Any],
    capability_states: Mapping[str, Any],
    disabled_hooks: frozenset[str] = frozenset(),
    http_rows: Mapping[str, Mapping[str, Any]] | None = None,
    *,
    retired_scripts: frozenset[str] = frozenset(),
    retired_mcp_tools: frozenset[tuple[str, str]] = frozenset(),
    argv_builder: Callable[..., list[str]] = default_argv_builder,
    command_builder: Callable[..., str] = default_command_builder,
    http_route_prefix: str = DEFAULT_HTTP_ROUTE_PREFIX,
) -> str:
    """Reconcile user settings.json and project settings.local.json from a validated manifest."""
    managed = retired_scripts | {
        h["script"] for h in manifest["hooks"] if "script" in h
    }
    managed_mcp_tools = retired_mcp_tools | {
        (h["server"], h["tool"])
        for h in manifest["hooks"]
        if h.get("type") == "mcp_tool"
    }

    settings = load_json_or_empty(user_settings)
    reconciled = render_claude_hook_block(
        settings.get("hooks", {}),
        manifest,
        machine,
        "user",
        user_hooks_dir,
        managed_scripts=managed,
        managed_mcp_tools=managed_mcp_tools,
        capability_states=capability_states,
        disabled_hooks=disabled_hooks,
        http_rows=http_rows,
        argv_builder=argv_builder,
        command_builder=command_builder,
        http_route_prefix=http_route_prefix,
    )
    if reconciled:
        settings["hooks"] = reconciled
    elif "hooks" in settings:
        del settings["hooks"]

    local = load_json_or_empty(local_settings)
    project_hooks = render_claude_hook_block(
        {},
        manifest,
        machine,
        "project",
        user_hooks_dir,
        managed_scripts=managed,
        managed_mcp_tools=managed_mcp_tools,
        capability_states=capability_states,
        disabled_hooks=disabled_hooks,
        http_rows=http_rows,
        argv_builder=argv_builder,
        command_builder=command_builder,
        http_route_prefix=http_route_prefix,
    )
    apply_session_end_budget(settings, session_end_budget_ms(reconciled, project_hooks))
    write_json_if_changed(
        user_settings, settings, private=carries_http(reconciled, http_route_prefix)
    )
    if project_hooks:
        local["hooks"] = project_hooks
    elif "hooks" in local:
        del local["hooks"]
    write_json_if_changed(
        local_settings, local, private=carries_http(project_hooks, http_route_prefix)
    )

    n_user = sum(
        1
        for h in manifest["hooks"]
        if h["target"] == "user"
        and is_rendered(h, manifest, machine, capability_states, disabled_hooks)
    )
    n_proj = sum(
        1
        for h in manifest["hooks"]
        if h["target"] == "project"
        and is_rendered(h, manifest, machine, capability_states, disabled_hooks)
    )
    return f"  [ok]  hooks applied (machine={machine}): {n_user} user, {n_proj} project"


def user_scripts(
    machine: str,
    manifest: Mapping[str, Any],
    capability_states: Mapping[str, Any],
    disabled_hooks: frozenset[str] = frozenset(),
) -> list[str]:
    return [
        hook["script"]
        for hook in manifest["hooks"]
        if hook.get("target") == "user"
        and "script" in hook
        and in_profile(hook, machine, disabled_hooks)
        and capability_enabled(hook, capability_states)
    ]


def _codex_hook_group(row: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    if (
        row["target"] not in {"user", "codex"}
        or row["machines"] != "all"
        or row.get("type", "command") != "command"
        or row.get("async")
        or row.get("asyncRewake")
        or row.get("capability")
    ):
        raise HooksManifestError(
            f"{row['name']}: Codex requires a synchronous command on every machine"
        )
    options = row["codex"]
    command = options.get("command", row.get("inline"))
    if not isinstance(command, str) or not command.strip():
        raise HooksManifestError(f"{row['name']}: Codex command is required")
    handler: dict[str, Any] = {"type": "command", "command": command}
    if (timeout := options.get("timeout", row.get("timeout"))) is not None:
        handler["timeout"] = timeout
    group: dict[str, Any] = {"hooks": [handler]}
    if matcher := options.get("matcher", row.get("matcher")):
        group["matcher"] = matcher
    return row["event"], group


def render_codex_hooks(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """Render a validated hooks manifest into the Codex hooks.json payload."""
    validate_manifest(manifest)
    rows = [*manifest.get("_codex_only", ()), *manifest["hooks"]]
    enabled = []
    for row in rows:
        compatibility = row.get("codex")
        if isinstance(compatibility, dict):
            if compatibility.get("status") == "yes":
                enabled.append(row)
                continue
            reason = compatibility.get("reason")
            if (
                compatibility.get("status") == "no"
                and isinstance(reason, str)
                and reason.strip()
            ):
                continue
        raise HooksManifestError(
            f"{row['name']}: expected codex yes or no with a reason"
        )
    hooks: dict[str, list[dict[str, Any]]] = {}
    for row in sorted(enabled, key=lambda item: item["codex"].get("order", 0)):
        event, group = _codex_hook_group(row)
        hooks.setdefault(event, []).append(group)
    return {"hooks": hooks}


@dataclass(frozen=True)
class AgyGuardSpec:
    """One manifest-derived PreToolUse guard delegated to by the agy adapter."""

    name: str
    runner: str
    script_name: str
    args: tuple[str, ...] = ()
    failure_policy: str = FAILURE_POLICY_FAIL_OPEN
    machines: str | tuple[str, ...] = "all"

    def applies_to_machine(self, machine: str | None) -> bool:
        if self.machines == "all":
            return True
        return bool(machine) and machine in self.machines

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "runner": self.runner,
            "script_name": self.script_name,
            "args": list(self.args),
            "failure_policy": self.failure_policy,
            "machines": self.machines
            if self.machines == "all"
            else list(self.machines),
        }


@dataclass(frozen=True)
class ExcludedHook:
    name: str
    event: str
    reason: str

    def to_dict(self) -> dict[str, str]:
        return {"name": self.name, "event": self.event, "reason": self.reason}


@dataclass(frozen=True)
class AgyGuardSet:
    bash_guards: tuple[AgyGuardSpec, ...]
    write_guards: tuple[AgyGuardSpec, ...]
    excluded_bash: tuple[ExcludedHook, ...]
    excluded_write: tuple[ExcludedHook, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "bash_guards": [spec.to_dict() for spec in self.bash_guards],
            "write_guards": [spec.to_dict() for spec in self.write_guards],
            "excluded_bash": [item.to_dict() for item in self.excluded_bash],
            "excluded_write": [item.to_dict() for item in self.excluded_write],
        }


def _matcher_tokens(matcher: Any) -> set[str]:
    if not isinstance(matcher, str) or not matcher:
        return set()
    return {token.strip() for token in matcher.split("|") if token.strip()}


def _manifest_machines(raw_machines: Any) -> str | tuple[str, ...]:
    if raw_machines == "all" or raw_machines is None:
        return "all"
    if isinstance(raw_machines, list):
        return tuple(str(item) for item in raw_machines if isinstance(item, str))
    return "all"


def _resolve_wrapper_target(
    repo_root: Path | None,
    name: str,
    wrapper_script: str,
    *,
    wrapper_subcommands: Mapping[str, tuple[str, ...]],
    wrapper_preferred_script: Mapping[str, str],
) -> tuple[str, str, tuple[str, ...]]:
    args = wrapper_subcommands.get(name, ())
    if name in wrapper_preferred_script:
        return ("python", wrapper_preferred_script[name], args)
    if repo_root is not None:
        wrapper_path = repo_root / CLAUDE_HOOKS_REL_DIR / wrapper_script
        if wrapper_path.is_file() and wrapper_script.endswith(".py"):
            return ("python-hook", wrapper_script, args)
        if wrapper_path.is_file():
            code_lines = "\n".join(
                line
                for line in wrapper_path.read_text(
                    encoding="utf-8", errors="replace"
                ).splitlines()
                if not line.lstrip().startswith("#")
            )
            py_matches = _SCRIPT_PATH_RE.findall(code_lines)
            if py_matches:
                return ("python", py_matches[-1], args)
            return ("bash", wrapper_script, args)
    if wrapper_script.endswith(".py"):
        return ("python-hook", wrapper_script, args)
    return ("python", wrapper_script, args)


def _infer_failure_policy(
    repo_root: Path | None,
    name: str,
    wrapper_script: str,
    failure_policies: Mapping[str, str],
) -> str:
    if name in failure_policies:
        return failure_policies[name]
    if repo_root is not None:
        wrapper_path = repo_root / CLAUDE_HOOKS_REL_DIR / wrapper_script
        if wrapper_path.is_file():
            text = wrapper_path.read_text(encoding="utf-8", errors="replace").lower()
            if "fail-closed for deletes only" in text:
                return FAILURE_POLICY_FAIL_CLOSED_ON_DELETE
            if "fail closed" in text or "fail-closed" in text:
                return FAILURE_POLICY_FAIL_CLOSED
    return FAILURE_POLICY_FAIL_OPEN


def _derive_target_guards(
    manifest: Mapping[str, Any],
    *,
    target_tools: frozenset[str],
    excluded: Mapping[str, str],
    repo_root: Path | None,
    failure_policies: Mapping[str, str],
    wrapper_subcommands: Mapping[str, tuple[str, ...]],
    wrapper_preferred_script: Mapping[str, str],
    machine: str | None,
) -> tuple[tuple[AgyGuardSpec, ...], tuple[ExcludedHook, ...]]:
    hooks = manifest.get("hooks")
    if not isinstance(hooks, list):
        raise ValueError("hooks manifest missing 'hooks' list")
    specs: list[AgyGuardSpec] = []
    excluded_items: list[ExcludedHook] = []
    for entry in hooks:
        if not isinstance(entry, Mapping) or entry.get("event") != "PreToolUse":
            continue
        if not (_matcher_tokens(entry.get("matcher")) & target_tools):
            continue
        name = entry.get("name")
        wrapper_script = entry.get("script")
        if not isinstance(name, str) or not isinstance(wrapper_script, str):
            continue
        if name in excluded:
            excluded_items.append(
                ExcludedHook(name=name, event="PreToolUse", reason=excluded[name])
            )
            continue
        machines = _manifest_machines(entry.get("machines"))
        runner, script_name, args = _resolve_wrapper_target(
            repo_root,
            name,
            wrapper_script,
            wrapper_subcommands=wrapper_subcommands,
            wrapper_preferred_script=wrapper_preferred_script,
        )
        spec = AgyGuardSpec(
            name=name,
            runner=runner,
            script_name=script_name,
            args=args,
            failure_policy=_infer_failure_policy(
                repo_root, name, wrapper_script, failure_policies
            ),
            machines=machines,
        )
        if machine is not None and not spec.applies_to_machine(machine):
            continue
        specs.append(spec)
    return tuple(specs), tuple(excluded_items)


def derive_agy_guard_set(
    manifest: Mapping[str, Any],
    *,
    repo_root: Path | None = None,
    excluded_bash: Mapping[str, str] | None = None,
    excluded_write: Mapping[str, str] | None = None,
    failure_policies: Mapping[str, str] | None = None,
    wrapper_subcommands: Mapping[str, tuple[str, ...]] | None = None,
    wrapper_preferred_script: Mapping[str, str] | None = None,
    machine: str | None = None,
) -> AgyGuardSet:
    """Derive delegated PreToolUse Bash and Write/Edit guard sets for agy from a manifest."""
    excl_bash = excluded_bash or {}
    excl_write = excluded_write or {}
    policies = failure_policies or {}
    subcommands = wrapper_subcommands or {}
    preferred = wrapper_preferred_script or {}

    bash_guards, bash_excluded = _derive_target_guards(
        manifest,
        target_tools=frozenset({"Bash"}),
        excluded=excl_bash,
        repo_root=repo_root,
        failure_policies=policies,
        wrapper_subcommands=subcommands,
        wrapper_preferred_script=preferred,
        machine=machine,
    )
    write_guards, write_excluded = _derive_target_guards(
        manifest,
        target_tools=frozenset({"Write", "Edit"}),
        excluded=excl_write,
        repo_root=repo_root,
        failure_policies=policies,
        wrapper_subcommands=subcommands,
        wrapper_preferred_script=preferred,
        machine=machine,
    )
    return AgyGuardSet(
        bash_guards=bash_guards,
        write_guards=write_guards,
        excluded_bash=bash_excluded,
        excluded_write=write_excluded,
    )


@dataclass(frozen=True)
class PortabilityEntry:
    name: str
    event: str
    status: str
    reason: str = ""

    def to_dict(self) -> dict[str, str]:
        payload = {"name": self.name, "event": self.event, "status": self.status}
        if self.reason:
            payload["reason"] = self.reason
        return payload


@dataclass(frozen=True)
class PortabilityReport:
    surface: str
    mapped: tuple[PortabilityEntry, ...]
    excluded: tuple[PortabilityEntry, ...]
    unmapped: tuple[PortabilityEntry, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "surface": self.surface,
            "supported_events": sorted(
                SURFACE_SUPPORTED_EVENTS.get(self.surface, frozenset())
            ),
            "mapped": [entry.to_dict() for entry in self.mapped],
            "excluded": [entry.to_dict() for entry in self.excluded],
            "unmapped": [entry.to_dict() for entry in self.unmapped],
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n"


def build_portability_report(
    manifest: Mapping[str, Any],
    surface: str,
    *,
    excluded: Mapping[str, str] | None = None,
    machine: str | None = None,
    target: str | None = None,
    capability_states: Mapping[str, Any] | None = None,
    disabled_hooks: frozenset[str] = frozenset(),
    supported_events: frozenset[str] | None = None,
) -> PortabilityReport:
    """Classify every hook in ``manifest`` for ``surface``, naming every unmapped or excluded hook."""
    hooks = manifest.get("hooks")
    if not isinstance(hooks, list):
        raise ValueError("hooks manifest missing 'hooks' list")
    events = (
        SURFACE_SUPPORTED_EVENTS.get(surface, frozenset())
        if supported_events is None
        else supported_events
    )
    excl = excluded or {}
    mapped: list[PortabilityEntry] = []
    excluded_entries: list[PortabilityEntry] = []
    unmapped: list[PortabilityEntry] = []
    for entry in hooks:
        if not isinstance(entry, Mapping):
            continue
        name = str(entry.get("name", ""))
        event = str(entry.get("event", ""))
        if event not in events:
            unmapped.append(
                PortabilityEntry(
                    name=name,
                    event=event,
                    status="unmapped",
                    reason=f"event {event!r} has no equivalent on surface {surface!r}",
                )
            )
            continue
        if name in excl:
            excluded_entries.append(
                PortabilityEntry(
                    name=name,
                    event=event,
                    status="excluded",
                    reason=excl[name],
                )
            )
            continue
        if name in disabled_hooks:
            excluded_entries.append(
                PortabilityEntry(
                    name=name,
                    event=event,
                    status="excluded",
                    reason="disabled by machine hook policy",
                )
            )
            continue
        if target is not None and entry.get("target") != target:
            excluded_entries.append(
                PortabilityEntry(
                    name=name,
                    event=event,
                    status="excluded",
                    reason=(
                        f"target {entry.get('target')!r} is outside "
                        f"requested target {target!r}"
                    ),
                )
            )
            continue
        if machine is not None and not in_profile(entry, machine):
            excluded_entries.append(
                PortabilityEntry(
                    name=name,
                    event=event,
                    status="excluded",
                    reason=(
                        f"scoped to machines {entry.get('machines')!r}; "
                        f"not active for {machine!r}"
                    ),
                )
            )
            continue
        if capability_states is not None and not capability_enabled(
            entry, capability_states
        ):
            excluded_entries.append(
                PortabilityEntry(
                    name=name,
                    event=event,
                    status="excluded",
                    reason=f"capability {entry.get('capability')!r} is not enabled",
                )
            )
            continue
        if machine is not None and lean_dropped(entry, manifest, machine):
            excluded_entries.append(
                PortabilityEntry(
                    name=name,
                    event=event,
                    status="excluded",
                    reason=f"advisory hook dropped for lean machine {machine!r}",
                )
            )
            continue
        mapped.append(PortabilityEntry(name=name, event=event, status="mapped"))
    return PortabilityReport(
        surface=surface,
        mapped=tuple(mapped),
        excluded=tuple(excluded_entries),
        unmapped=tuple(unmapped),
    )
