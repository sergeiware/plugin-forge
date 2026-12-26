"""The ChatGPT adapter: Agent Plugins 1.0.0 with OpenAI overlay and connector kits."""

from __future__ import annotations

import json

from plugin_forge.adapters.agent_plugins import (
    AGENT_PLUGINS_MCP_SCHEMA,
    AgentPluginsAdapter,
    _json,
    _layered,
    _server_entry,
)
from plugin_forge.adapters.connectors import emit_connector_kit, validate_connector_kits
from plugin_forge.errors import Diagnostic
from plugin_forge.markdown import render_skill
from plugin_forge.model import Artifact, Bundle, Model, StagingDir


class ChatGptAdapter(AgentPluginsAdapter):
    id = "chatgpt"
    extension_key = "com.openai"
    fallback_manifest = ".codex-plugin/plugin.json"
    client_label = "ChatGPT"
    usage_line = (
        "Add this folder through a local marketplace in the ChatGPT desktop app, and "
        "follow `connectors/<server>/SETUP.md` for any remote MCP server."
    )

    def _portable_manifest(self, bundle: Bundle) -> tuple[dict, dict]:
        overlay = dict(bundle.config.overlay.get(self.id, {}))
        overlay.pop("app_json", None)
        saved = bundle.config.overlay.get(self.id)
        if saved is not None and "app_json" in saved:
            bundle_overlay = dict(bundle.config.overlay)
            bundle_overlay[self.id] = overlay
            patched = Bundle(
                config=type(bundle.config)(
                    name=bundle.config.name,
                    description=bundle.config.description,
                    version=bundle.config.version,
                    license=bundle.config.license,
                    author=bundle.config.author,
                    skills=bundle.config.skills,
                    agents=bundle.config.agents,
                    mcp_servers=bundle.config.mcp_servers,
                    hooks=bundle.config.hooks,
                    surfaces=bundle.config.surfaces,
                    overlay=bundle_overlay,
                ),
                skills=bundle.skills,
                agents=bundle.agents,
                servers=bundle.servers,
            )
            return super()._portable_manifest(patched)
        return super()._portable_manifest(bundle)

    def emit(self, model: Model, bundle: Bundle, out: StagingDir) -> list[Artifact]:
        manifest, extension = self._portable_manifest(bundle)
        made = [
            out.artifact("plugin.json", _json(manifest)),
            out.artifact("README.md", self._readme(bundle)),
        ]
        if self.fallback_manifest is not None:
            local_only = Bundle(
                config=bundle.config,
                skills=bundle.skills,
                agents=bundle.agents,
                servers=tuple(s for s in bundle.servers if s.local is not None),
            )
            made.append(
                out.artifact(
                    self.fallback_manifest,
                    _json(self._fallback_payload(local_only, extension)),
                )
            )
        app_json = bundle.config.overlay.get(self.id, {}).get("app_json")
        if isinstance(app_json, dict):
            made.append(
                out.artifact(
                    ".app.json",
                    json.dumps(app_json, indent=2, sort_keys=True) + "\n",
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
        local_servers = [s for s in bundle.servers if s.local is not None]
        remote_servers = [s for s in bundle.servers if s.remote is not None]
        if local_servers:
            servers = {server.name: _server_entry(server) for server in local_servers}
            made.append(
                out.artifact(
                    "mcp.json",
                    _json({"$schema": AGENT_PLUGINS_MCP_SCHEMA, "mcpServers": servers}),
                )
            )
            for server in local_servers:
                for file in server.files:
                    made.append(
                        out.artifact(
                            f"servers/{server.name}/{file.path}",
                            file.data,
                            executable=file.executable,
                        )
                    )
        for server in remote_servers:
            made.extend(emit_connector_kit("chatgpt", server, out))
        return made

    def validate(self, out: StagingDir) -> list[Diagnostic]:
        problems = super().validate(out)
        problems.extend(validate_connector_kits("chatgpt", out, self.id))
        return problems


adapter = ChatGptAdapter()
