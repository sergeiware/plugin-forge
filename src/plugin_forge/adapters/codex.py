"""The Codex adapter: Agent Plugins 1.0.0 with extensions.com.openai and .codex-plugin fallback."""

from __future__ import annotations

from plugin_forge.adapters.agent_plugins import AgentPluginsAdapter


class CodexAdapter(AgentPluginsAdapter):
    id = "codex"
    extension_key = "com.openai"
    fallback_manifest = ".codex-plugin/plugin.json"
    client_label = "Codex"
    usage_line = (
        "Add this folder to `~/.agents/plugins/marketplace.json` or register it with "
        "`codex plugin marketplace add <path>`."
    )


adapter = CodexAdapter()
