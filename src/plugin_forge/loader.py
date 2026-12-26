"""Load and validate source components into the normalized model."""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import PurePosixPath

from plugin_forge.config import BundleConfig, ForgeConfig
from plugin_forge.errors import ForgeError, refuse
from plugin_forge.hooks import validate_manifest as validate_hook_manifest
from plugin_forge.markdown import (
    OVERLAY_MODES,
    overlay_mode,
    split_frontmatter,
    unquote,
)
from plugin_forge.model import (
    Agent,
    Bundle,
    HookManifest,
    LocalServer,
    McpServer,
    Model,
    RemoteServer,
    Skill,
    SourceFile,
)
from plugin_forge.source import SourceTree

NAME = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
NAME_LIMIT = 64
LOCAL_TRANSPORTS = ("stdio",)
REMOTE_TRANSPORTS = ("streamable-http", "sse")
REMOTE_AUTH = ("none", "oauth2.1")
_SERVER_KEYS = {"id", "description", "local", "remote"}
_LOCAL_KEYS = {"command", "args", "env", "transport"}
_REMOTE_KEYS = {"url", "transport", "auth", "headers"}


def _text(tree: SourceTree, path: PurePosixPath, component: str) -> str:
    data, _executable = tree.read(path, component)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise refuse(
            "source-utf8",
            component,
            str(path),
            f"{path} is not UTF-8 text",
            "save the file as UTF-8",
        ) from None


def _check_name(name: str, folder: str, component: str, path: str, kind: str) -> None:
    if name != folder:
        raise refuse(
            f"{kind}-name-matches-folder",
            component,
            path,
            f"frontmatter name {name!r} differs from its {kind} name {folder!r}",
            f"set name: {folder} or rename the {kind}",
            detail="frontmatter name",
        )
    if not NAME.match(name) or len(name) > NAME_LIMIT:
        raise refuse(
            f"{kind}-name-format",
            component,
            path,
            f"name {name!r} is not lowercase letters, digits and single hyphens "
            f"of at most {NAME_LIMIT} characters",
            "rename it, for example research-notes",
            detail="frontmatter name",
        )


def _overlay(tree: SourceTree, path: PurePosixPath, component: str) -> str | None:
    if not tree.is_file(path, component):
        return None
    text = _text(tree, path, component)
    mode = overlay_mode(text)
    if mode not in OVERLAY_MODES:
        raise refuse(
            "overlay-mode",
            component,
            str(path),
            f"overlay mode {mode!r} is not one of {', '.join(OVERLAY_MODES)}",
            "set mode: append, prepend or replace",
            detail="frontmatter mode",
        )
    return text


def _inline_overlays(
    tree: SourceTree,
    folder: PurePosixPath,
    component: str,
    surfaces: set[str],
    *,
    per_surface_dir: bool,
    name: str,
) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    if not tree.is_dir(folder, component):
        return found
    for path in tree.walk(folder, component):
        relative = path.relative_to(folder)
        if per_surface_dir:
            if len(relative.parts) != 2 or relative.suffix != ".md":
                continue
            surface, filename = relative.parts
            if PurePosixPath(filename).stem != name:
                continue
        else:
            if len(relative.parts) != 1 or relative.suffix != ".md":
                continue
            surface = relative.stem
        if surface not in surfaces:
            raise refuse(
                "overlay-surface-known",
                component,
                str(path),
                f"overlay names surface {surface!r}, which forge.toml does not declare",
                "rename the overlay to a declared surface or declare it",
            )
        text = _overlay(tree, path, component)
        if text is not None:
            found.setdefault(surface, []).append(text)
    return found


def _private_overlays(
    overlays: SourceTree | None,
    kind_dir: str,
    name: str,
    component: str,
    surfaces: set[str],
) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    if overlays is None:
        return found
    for surface in sorted(surfaces):
        path = PurePosixPath(surface, kind_dir, f"{name}.md")
        text = _overlay(overlays, path, component)
        if text is not None:
            found.setdefault(surface, []).append(text)
    return found


def _merge(*layers: dict[str, list[str]]) -> dict[str, tuple[str, ...]]:
    merged: dict[str, list[str]] = {}
    for layer in layers:
        for surface, texts in layer.items():
            merged.setdefault(surface, []).extend(texts)
    return {surface: tuple(texts) for surface, texts in sorted(merged.items())}


def _skill(
    tree: SourceTree,
    overlays: SourceTree | None,
    path: PurePosixPath,
    surfaces: set[str],
) -> Skill:
    component = f"skill {path}"
    skill_md = path / "SKILL.md"
    if not tree.is_file(skill_md, component):
        raise refuse(
            "skill-has-skill-md",
            component,
            str(skill_md),
            f"skill folder {path} has no SKILL.md",
            f"add {skill_md} with name and description frontmatter",
        )
    meta, body, found = split_frontmatter(_text(tree, skill_md, component))
    if not found or "name" not in meta:
        raise refuse(
            "skill-has-frontmatter",
            component,
            str(skill_md),
            "SKILL.md has no frontmatter name",
            f"start SKILL.md with ---, name: {path.name}, description: ..., ---",
        )
    _check_name(unquote(meta["name"]), path.name, component, str(skill_md), "skill")
    if not unquote(meta.get("description", "")):
        raise refuse(
            "skill-has-description",
            component,
            str(skill_md),
            "SKILL.md frontmatter has no description",
            "add a description: line saying when to use the skill",
            detail="frontmatter description",
        )
    files = []
    overlay_dir = path / "overlays"
    for file in tree.walk(path, component):
        if (
            file == skill_md
            or overlay_dir in file.parents
            or "__pycache__" in file.parts
            or file.suffix == ".pyc"
        ):
            continue
        data, executable = tree.read(file, component)
        files.append(SourceFile(file.relative_to(path), data, executable))
    inline = _inline_overlays(
        tree, overlay_dir, component, surfaces, per_surface_dir=False, name=path.name
    )
    private = _private_overlays(overlays, "skills", path.name, component, surfaces)
    return Skill(
        id=str(path),
        name=path.name,
        path=path,
        meta=meta,
        body=body,
        files=tuple(files),
        overlays=_merge(inline, private),
    )


def _agent(
    tree: SourceTree,
    overlays: SourceTree | None,
    path: PurePosixPath,
    surfaces: set[str],
) -> Agent:
    component = f"agent {path}"
    if path.suffix != ".md" or not tree.is_file(path, component):
        raise refuse(
            "agent-is-markdown",
            component,
            str(path),
            f"agent {path} is not a Markdown file in the source",
            "name an existing <name>.md role profile",
        )
    meta, body, found = split_frontmatter(_text(tree, path, component))
    name = unquote(meta.get("name", path.stem)) or path.stem
    _check_name(name, path.stem, component, str(path), "agent")
    if not found or not unquote(meta.get("description", "")):
        raise refuse(
            "agent-has-description",
            component,
            str(path),
            "the agent profile has no frontmatter description",
            "add a description: line saying when to select the agent",
            detail="frontmatter description",
        )
    inline = _inline_overlays(
        tree,
        path.parent / "overlays",
        component,
        surfaces,
        per_surface_dir=True,
        name=path.stem,
    )
    private = _private_overlays(overlays, "agents", path.stem, component, surfaces)
    return Agent(
        id=str(path),
        name=name,
        path=path,
        meta=meta,
        body=body,
        overlays=_merge(inline, private),
    )


def _server_error(rule: str, component: str, path: str, message: str, fix: str):
    return refuse(rule, component, path, message, fix, detail="server.toml")


def _strings(value: object, where: str, component: str, path: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise _server_error(
            "server-toml-shape",
            component,
            path,
            f"{where} is not a list of strings",
            f"write {where} as a list of quoted strings",
        )
    return tuple(value)


def _unknown(table: dict, allowed: set[str], where: str, component: str, path: str):
    for key in sorted(table):
        if key not in allowed:
            raise _server_error(
                "server-toml-known-keys",
                component,
                path,
                f"unknown key {key!r} in {where}",
                f"remove it; {where} takes {', '.join(sorted(allowed))}",
            )


def _local(table: object, component: str, path: str) -> LocalServer:
    if not isinstance(table, dict):
        raise _server_error(
            "server-toml-shape",
            component,
            path,
            "[server.local] is not a table",
            "write [server.local] as a table",
        )
    _unknown(table, _LOCAL_KEYS, "[server.local]", component, path)
    command = table.get("command")
    if not isinstance(command, str) or not command:
        raise _server_error(
            "server-local-command",
            component,
            path,
            "[server.local] has no command",
            "set command to the program that starts the server",
        )
    transport = table.get("transport", "stdio")
    if transport not in LOCAL_TRANSPORTS:
        raise _server_error(
            "server-local-transport",
            component,
            path,
            f"local transport {transport!r} is not one of {', '.join(LOCAL_TRANSPORTS)}",
            'set transport = "stdio"',
        )
    env = _strings(table.get("env", []), "[server.local].env", component, path)
    for name in env:
        if not ENV_NAME.match(name):
            raise _server_error(
                "server-env-name",
                component,
                path,
                f"{name!r} is not an environment variable name",
                "list variable names only, never values",
            )
    args = _strings(table.get("args", []), "[server.local].args", component, path)
    return LocalServer(command, args, env, transport)


def _remote(table: object, component: str, path: str) -> RemoteServer:
    if not isinstance(table, dict):
        raise _server_error(
            "server-toml-shape",
            component,
            path,
            "[server.remote] is not a table",
            "write [server.remote] as a table",
        )
    _unknown(table, _REMOTE_KEYS, "[server.remote]", component, path)
    url = table.get("url")
    if not isinstance(url, str) or not url.startswith("https://"):
        raise _server_error(
            "server-remote-https",
            component,
            path,
            f"remote url {url!r} is not an HTTPS URL",
            "set url to the server's https:// endpoint",
        )
    transport = table.get("transport", "streamable-http")
    if transport not in REMOTE_TRANSPORTS:
        raise _server_error(
            "server-remote-transport",
            component,
            path,
            f"remote transport {transport!r} is not one of {', '.join(REMOTE_TRANSPORTS)}",
            'set transport = "streamable-http"',
        )
    auth = table.get("auth", "none")
    if auth not in REMOTE_AUTH:
        raise _server_error(
            "server-remote-auth",
            component,
            path,
            f"remote auth {auth!r} is not one of {', '.join(REMOTE_AUTH)}",
            'set auth = "oauth2.1" or "none"',
        )
    headers = table.get("headers", {})
    if not isinstance(headers, dict) or not all(
        isinstance(v, str) and ENV_NAME.match(v) for v in headers.values()
    ):
        raise _server_error(
            "server-env-name",
            component,
            path,
            "[server.remote].headers does not map each header to a variable name",
            "map each header to the name of the variable that holds its value",
        )
    return RemoteServer(url, transport, auth, dict(sorted(headers.items())))


def _server(tree: SourceTree, path: PurePosixPath) -> McpServer:
    component = f"mcp-server {path}"
    toml_path = path / "server.toml"
    if not tree.is_file(toml_path, component):
        raise refuse(
            "server-has-server-toml",
            component,
            str(toml_path),
            f"server folder {path} has no server.toml",
            f"add {toml_path} with a [server] table",
        )
    shown = str(toml_path)
    try:
        raw = tomllib.loads(_text(tree, toml_path, component))
    except tomllib.TOMLDecodeError as error:
        raise _server_error(
            "server-toml-parses",
            component,
            shown,
            f"not valid TOML: {error}",
            "fix the syntax error named",
        ) from None
    _unknown(raw, {"server"}, "the top level", component, shown)
    table = raw.get("server")
    if not isinstance(table, dict):
        raise _server_error(
            "server-toml-shape",
            component,
            shown,
            "server.toml has no [server] table",
            "add a [server] table with id",
        )
    _unknown(table, _SERVER_KEYS, "[server]", component, shown)
    server_id = table.get("id")
    if server_id != path.name:
        raise _server_error(
            "server-id-matches-folder",
            component,
            shown,
            f"[server].id {server_id!r} differs from its folder name {path.name!r}",
            f'set id = "{path.name}" or rename the folder',
        )
    if not NAME.match(server_id):
        raise _server_error(
            "server-name-format",
            component,
            shown,
            f"server id {server_id!r} is not lowercase letters, digits and hyphens",
            "rename it, for example search-tools",
        )
    local = _local(table["local"], component, shown) if "local" in table else None
    remote = _remote(table["remote"], component, shown) if "remote" in table else None
    if local is None and remote is None:
        raise _server_error(
            "server-has-route",
            component,
            shown,
            "the server declares neither [server.local] nor [server.remote]",
            "add a [server.local] command or a [server.remote] url",
        )
    description = table.get("description", "")
    if not isinstance(description, str):
        raise _server_error(
            "server-toml-shape",
            component,
            shown,
            "[server].description is not a string",
            "write description as a quoted string",
        )
    files = []
    for file in tree.walk(path, component):
        if file == toml_path or "__pycache__" in file.parts or file.suffix == ".pyc":
            continue
        data, executable = tree.read(file, component)
        files.append(SourceFile(file.relative_to(path), data, executable))
    return McpServer(
        id=str(path),
        name=server_id,
        path=path,
        description=description,
        local=local,
        remote=remote,
        files=tuple(files),
    )


def _hook_manifest(tree: SourceTree, path: PurePosixPath) -> HookManifest:
    component = f"hook {path}"
    if not tree.is_file(path, component):
        raise refuse(
            "hook-manifest-exists",
            component,
            str(path),
            f"hook manifest {path} does not exist",
            f"create {path} or remove it from hooks in forge.toml",
        )
    raw_text = _text(tree, path, component)
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as error:
        raise refuse(
            "hook-manifest-json",
            component,
            str(path),
            f"hook manifest {path} is not valid JSON: {error}",
            "fix the JSON syntax error in the hook manifest",
        ) from None
    if not isinstance(data, dict):
        raise refuse(
            "hook-manifest-shape",
            component,
            str(path),
            f"hook manifest {path} must be a JSON object",
            "write the hook manifest as a JSON object with a hooks list",
        )
    try:
        validate_hook_manifest(data)
    except (TypeError, ValueError) as error:
        raise refuse(
            "hook-manifest-valid",
            component,
            str(path),
            f"hook manifest {path} failed validation: {error}",
            "fix the invalid hook manifest entry",
        ) from None
    return HookManifest(id=str(path), path=path, data=data)


def bundle_paths(bundle: BundleConfig) -> list[PurePosixPath]:
    return sorted(
        {
            *(path for _kind, path in bundle.component_paths()),
            *bundle.files.values(),
        }
    )


def load_model(
    config: ForgeConfig,
    tree: SourceTree,
    overlays: SourceTree | None,
    names: set[str],
) -> Model:
    """Read and validate every component of the named bundles, collecting each refusal."""
    surfaces = set(config.surfaces)
    errors = []
    bundles: dict[str, Bundle] = {}
    for name in sorted(names):
        config_bundle = config.bundles[name]
        skills, agents, servers, extra_files, hooks = [], [], [], [], []
        for kind, path in config_bundle.component_paths():
            try:
                if kind == "skill":
                    skills.append(_skill(tree, overlays, path, surfaces))
                elif kind == "agent":
                    agents.append(_agent(tree, overlays, path, surfaces))
                elif kind == "mcp-server":
                    servers.append(_server(tree, path))
                elif kind == "hook":
                    hooks.append(_hook_manifest(tree, path))
            except ForgeError as error:
                errors.extend(error.diagnostics)
        for dst, src in sorted(config_bundle.files.items()):
            try:
                data, executable = tree.read(src, f"bundle {name} file {dst}")
                extra_files.append(SourceFile(dst, data, executable))
            except ForgeError as error:
                errors.extend(error.diagnostics)
        bundles[name] = Bundle(
            config_bundle,
            tuple(skills),
            tuple(agents),
            tuple(servers),
            tuple(extra_files),
            tuple(hooks),
        )
    if errors:
        raise ForgeError(errors)
    return Model(tree.root, bundles)


def check_private_overlays(config: ForgeConfig, overlays: SourceTree) -> None:
    """Refuse a private overlay file that names an undeclared surface or component."""
    names: dict[str, set[str]] = {"skills": set(), "agents": set()}
    for bundle in config.bundles.values():
        names["skills"].update(path.name for path in bundle.skills)
        names["agents"].update(path.stem for path in bundle.agents)
    for path in overlays.walk_root("overlay"):
        parts = path.parts
        if len(parts) != 3 or path.suffix != ".md" or parts[1] not in names:
            raise refuse(
                "overlay-path-shape",
                "overlay",
                str(path),
                f"overlay {path} is not <surface>/skills/<name>.md "
                "or <surface>/agents/<name>.md",
                "move or remove the file",
            )
        if parts[0] not in config.surfaces:
            raise refuse(
                "overlay-surface-known",
                "overlay",
                str(path),
                f"overlay names surface {parts[0]!r}, which forge.toml does not declare",
                "rename the folder to a declared surface or declare it",
            )
        if path.stem not in names[parts[1]]:
            raise refuse(
                "overlay-component-known",
                "overlay",
                str(path),
                f"overlay names {parts[1][:-1]} {path.stem!r}, which no bundle lists",
                "rename the overlay to a listed component or remove it",
            )
