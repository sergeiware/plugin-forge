"""Shared Agent Plugins 1.0.0 emitter for Codex, Antigravity (agy) and ChatGPT."""

from __future__ import annotations

import json
import re

from pathlib import PurePosixPath

from plugin_forge.errors import Diagnostic, Location, refuse
from plugin_forge.loader import NAME
from plugin_forge.markdown import apply_overlay, render_skill
from plugin_forge.model import Artifact, Bundle, McpServer, Model, StagingDir

AGENT_PLUGINS_SCHEMA = "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
AGENT_PLUGINS_MCP_SCHEMA = "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json"
SERVER_DIR = "{server_dir}"
SEMVER = re.compile(
    r"^(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
    r"(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$"
)


def _json(value: object) -> str:
    return json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def _merge(base: dict, overlay: dict) -> dict:
    merged = dict(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _layered(meta: dict[str, str], body: str, overlays: tuple[str, ...]):
    for text in overlays:
        meta, body = apply_overlay(meta, body, text)
    return meta, body


def _display_name(slug: str) -> str:
    return " ".join(part.capitalize() for part in slug.split("-") if part)


def _server_entry(server: McpServer) -> dict:
    root = f"${{PLUGIN_ROOT}}/servers/{server.name}"
    if server.local is not None:
        entry: dict = {
            "type": server.local.transport,
            "command": server.local.command.replace(SERVER_DIR, root),
        }
        if server.local.args:
            entry["args"] = [arg.replace(SERVER_DIR, root) for arg in server.local.args]
        if server.local.env:
            entry["env"] = {name: f"${{{name}}}" for name in server.local.env}
        return entry
    remote = server.remote
    entry = {
        "type": remote.transport,
        "url": remote.url,
    }
    if remote.headers:
        entry["headers"] = {key: f"${{{name}}}" for key, name in remote.headers.items()}
    return entry


class AgentPluginsAdapter:
    """Base adapter emitting an Agent Plugins 1.0.0 tree with a per-vendor extension block."""

    id: str = ""
    contract: int = 1
    hosted: bool = False
    owns_input_admission: bool = False
    extension_key: str = ""
    fallback_manifest: str | None = None
    mcp_filenames: tuple[str, ...] = ("mcp.json",)
    client_label: str = ""
    usage_line: str = ""

    def capabilities(self) -> frozenset[str]:
        return frozenset({"skill", "mcp-server"})

    def _default_extension(self, bundle: Bundle) -> dict:
        description = bundle.config.description or f"{bundle.name} plugin."
        return {
            "interface": {
                "displayName": _display_name(bundle.name),
                "shortDescription": description,
                "longDescription": description,
            }
        }

    def _portable_manifest(self, bundle: Bundle) -> tuple[dict, dict]:
        config = bundle.config
        overlay = dict(config.overlay.get(self.id, {}))
        ext_overlay = overlay.pop("extensions", {})
        extension = _merge(self._default_extension(bundle), overlay)
        if isinstance(ext_overlay, dict) and isinstance(
            ext_overlay.get(self.extension_key), dict
        ):
            extension = _merge(extension, ext_overlay[self.extension_key])
        manifest: dict = {
            "$schema": AGENT_PLUGINS_SCHEMA,
            "name": bundle.name,
            "version": config.version,
        }
        if config.description:
            manifest["description"] = config.description
        if config.author:
            manifest["author"] = {"name": config.author}
        if config.license:
            manifest["license"] = config.license
        extensions: dict = {self.extension_key: extension}
        if isinstance(ext_overlay, dict):
            for key, value in ext_overlay.items():
                if key != self.extension_key:
                    extensions[key] = value
        manifest["extensions"] = extensions
        return manifest, extension

    def _fallback_payload(self, bundle: Bundle, extension: dict) -> dict:
        config = bundle.config
        payload: dict = {"name": bundle.name, "version": config.version}
        if config.description:
            payload["description"] = config.description
        if bundle.skills:
            payload["skills"] = "./skills/"
        if bundle.servers:
            payload["mcpServers"] = "./mcp.json"
        for key in ("connector", "apps", "onboardingSkill"):
            if isinstance(extension.get(key), str):
                payload[key] = extension[key]
        if isinstance(extension.get("interface"), dict):
            payload["interface"] = extension["interface"]
        return payload

    def _readme(self, bundle: Bundle) -> str:
        config = bundle.config
        lines = [f"# {bundle.name}", ""]
        if config.description:
            lines += [config.description, ""]
        lines += [
            f"This {self.client_label} plugin was generated by plugin-forge from one source "
            "tree. Change the source and rebuild rather than editing these files, because "
            "the next build replaces them.",
            "",
            "## Contents",
            "",
        ]
        for skill in bundle.skills:
            lines.append(
                f"- Skill `{skill.name}`: {skill.meta.get('description', '').strip()}"
            )
        for agent in bundle.agents:
            lines.append(
                f"- Agent `{agent.name}`: {agent.meta.get('description', '').strip()}"
            )
        for server in bundle.servers:
            detail = f": {server.description}" if server.description else ""
            lines.append(f"- MCP server `{server.name}`{detail}")
        lines += ["", "## Use", "", self.usage_line, ""]
        return "\n".join(lines)

    def emit(self, model: Model, bundle: Bundle, out: StagingDir) -> list[Artifact]:
        manifest, extension = self._portable_manifest(bundle)
        made = [
            out.artifact("plugin.json", _json(manifest)),
            out.artifact("README.md", self._readme(bundle)),
        ]
        if self.fallback_manifest is not None:
            made.append(
                out.artifact(
                    self.fallback_manifest,
                    _json(self._fallback_payload(bundle, extension)),
                )
            )
        for skill in bundle.skills:
            meta, body = _layered(
                skill.meta, skill.body, skill.overlays.get(self.id, ())
            )
            made.append(
                out.artifact(f"skills/{skill.name}/SKILL.md", render_skill(meta, body))
            )
            for file in skill.files:
                made.append(
                    out.artifact(
                        f"skills/{skill.name}/{file.path}",
                        file.data,
                        executable=file.executable,
                    )
                )
        if bundle.servers:
            servers = {server.name: _server_entry(server) for server in bundle.servers}
            for mcp_name in self.mcp_filenames:
                body = (
                    {"$schema": AGENT_PLUGINS_MCP_SCHEMA, "mcpServers": servers}
                    if mcp_name == "mcp.json"
                    else {"mcpServers": servers}
                )
                made.append(out.artifact(mcp_name, _json(body)))
            for server in bundle.servers:
                for file in server.files:
                    made.append(
                        out.artifact(
                            f"servers/{server.name}/{file.path}",
                            file.data,
                            executable=file.executable,
                        )
                    )
        for file in bundle.files:
            made.append(out.artifact(file.path, file.data, executable=file.executable))
        return made

    def emit_from_reader(self, reader, bundle, out: StagingDir) -> list[Artifact]:
        raise refuse(
            "adapter-contract",
            f"bundle {bundle.name}",
            self.id,
            f"the {self.id} adapter reads the normalized model, not a source reader",
            "call emit; owns_input_admission is false for this adapter",
            surface=self.id,
        )

    def _validate_manifest(
        self, raw: bytes | None, out: StagingDir
    ) -> list[Diagnostic]:
        where = Location("forge.toml", f"[bundles.{out.bundle}]")
        if raw is None:
            return [
                Diagnostic(
                    component=f"bundle {out.bundle}",
                    surface=self.id,
                    capability=None,
                    source=where,
                    message="root plugin.json was not emitted",
                    next_step="emit plugin.json conforming to Agent Plugins 1.0.0",
                    rule="agent-plugins-manifest",
                )
            ]
        data = json.loads(raw)
        problems: list[Diagnostic] = []
        if data.get("$schema") != AGENT_PLUGINS_SCHEMA:
            problems.append(
                Diagnostic(
                    component=f"bundle {out.bundle}",
                    surface=self.id,
                    capability=None,
                    source=where,
                    message=f"plugin.json $schema {data.get('$schema')!r} does not match "
                    f"{AGENT_PLUGINS_SCHEMA}",
                    next_step=f"set $schema to {AGENT_PLUGINS_SCHEMA}",
                    rule="agent-plugins-schema",
                )
            )
        name = data.get("name", "")
        if not isinstance(name, str) or not NAME.match(name):
            problems.append(
                Diagnostic(
                    component=f"bundle {out.bundle}",
                    surface=self.id,
                    capability=None,
                    source=where,
                    message=f"plugin name {name!r} is not kebab-case",
                    next_step="name the bundle with lowercase letters, digits and hyphens",
                    rule="agent-plugins-name",
                )
            )
        version = data.get("version", "")
        if not isinstance(version, str) or not SEMVER.match(version):
            problems.append(
                Diagnostic(
                    component=f"bundle {out.bundle}",
                    surface=self.id,
                    capability=None,
                    source=where,
                    message=f"plugin version {version!r} is not SemVer",
                    next_step="set version to MAJOR.MINOR.PATCH, for example 0.1.0",
                    rule="agent-plugins-version",
                )
            )
        extensions = data.get("extensions")
        if not isinstance(extensions, dict) or not isinstance(
            extensions.get(self.extension_key), dict
        ):
            problems.append(
                Diagnostic(
                    component=f"bundle {out.bundle}",
                    surface=self.id,
                    capability=None,
                    source=where,
                    message=f"plugin.json lacks extensions.{self.extension_key}",
                    next_step=f"emit vendor metadata under extensions.{self.extension_key}",
                    rule="agent-plugins-extension",
                )
            )
        return problems

    def validate(self, out: StagingDir) -> list[Diagnostic]:
        problems = self._validate_manifest(out.read("plugin.json"), out)
        where = Location("forge.toml", f"[bundles.{out.bundle}]")
        if self.fallback_manifest is not None:
            fallback_raw = out.read(self.fallback_manifest)
            if fallback_raw is None:
                problems.append(
                    Diagnostic(
                        component=f"bundle {out.bundle}",
                        surface=self.id,
                        capability=None,
                        source=where,
                        message=f"fallback manifest {self.fallback_manifest} was not emitted",
                        next_step=f"emit {self.fallback_manifest} alongside plugin.json",
                        rule="agent-plugins-fallback",
                    )
                )
        for mcp_name in self.mcp_filenames:
            mcp_raw = out.read(mcp_name)
            if mcp_raw is not None:
                mcp_data = json.loads(mcp_raw)
                if not isinstance(mcp_data.get("mcpServers"), dict):
                    problems.append(
                        Diagnostic(
                            component=f"bundle {out.bundle}",
                            surface=self.id,
                            capability=None,
                            source=where,
                            message=f"{mcp_name} does not hold an mcpServers object",
                            next_step=f"emit mcpServers as a JSON object in {mcp_name}",
                            rule="agent-plugins-mcp",
                        )
                    )
                else:
                    problems.extend(
                        validate_mcp_urls(
                            mcp_name, mcp_data["mcpServers"], out, self.id
                        )
                    )
        for manifest_name in (
            "plugin.json",
            *((self.fallback_manifest,) if self.fallback_manifest is not None else ()),
        ):
            raw_manifest = out.read(manifest_name)
            if raw_manifest is not None:
                problems.extend(
                    validate_manifest_relative_paths(
                        manifest_name, json.loads(raw_manifest), out, self.id
                    )
                )
        return problems


def _walk_relative_refs(value: object, prefix: str = "") -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    if isinstance(value, dict):
        for key, item in sorted(value.items()):
            child = f"{prefix}.{key}" if prefix else str(key)
            found.extend(_walk_relative_refs(item, child))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found.extend(_walk_relative_refs(item, f"{prefix}[{index}]"))
    elif isinstance(value, str) and value.startswith("./"):
        found.append((prefix, value))
    return found


def validate_manifest_relative_paths(
    manifest_name: str, data: object, out: StagingDir, surface: str
) -> list[Diagnostic]:
    """Refuse any ./ path referenced in a manifest that is missing from the staged output."""
    problems: list[Diagnostic] = []
    staged_paths = set(out.files)
    for field_path, ref in _walk_relative_refs(data):
        rel = ref.removeprefix("./")
        dir_prefix = rel.rstrip("/")
        if ref.endswith("/"):
            exists = any(str(p).startswith(f"{dir_prefix}/") for p in staged_paths)
        else:
            exists = PurePosixPath(rel) in staged_paths or any(
                str(p).startswith(f"{dir_prefix}/") for p in staged_paths
            )
        if not exists:
            problems.append(
                Diagnostic(
                    component=f"bundle {out.bundle}",
                    surface=surface,
                    capability=None,
                    source=Location(manifest_name, field_path),
                    message=f"{manifest_name} ({field_path}) references {ref!r}, which is not in the built output",
                    next_step=f"declare {rel!r} under [bundles.{out.bundle}.files] or remove the reference",
                    rule="manifest-missing-file",
                )
            )
    return problems


def validate_mcp_urls(
    mcp_name: str, servers: dict, out: StagingDir, surface: str
) -> list[Diagnostic]:
    """Refuse placeholder URLs (containing <...>) in direct-install MCP configs."""
    problems: list[Diagnostic] = []
    for server_name, entry in sorted(servers.items()):
        if not isinstance(entry, dict):
            continue
        url = entry.get("url") or entry.get("httpUrl")
        if isinstance(url, str) and ("<" in url or ">" in url):
            problems.append(
                Diagnostic(
                    component=f"mcp-server {server_name}",
                    surface=surface,
                    capability="mcp-server",
                    source=Location(mcp_name, f"mcpServers.{server_name}.url"),
                    message=f"{mcp_name} has placeholder URL {url!r} on direct-install surface {surface}",
                    next_step="supply a concrete HTTPS URL or omit the server from direct-install surfaces",
                    rule="mcp-placeholder-url",
                )
            )
    return problems
