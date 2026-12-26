"""The Antigravity (agy) adapter: Agent Plugins 1.0.0 with extensions.com.google.antigravity and mcp_config.json."""

from __future__ import annotations

import json

from plugin_forge.adapters.agent_plugins import AgentPluginsAdapter
from plugin_forge.hooks import build_portability_report, derive_agy_guard_set
from plugin_forge.model import Artifact, Bundle, Model, StagingDir


class AgyAdapter(AgentPluginsAdapter):
    id = "agy"
    extension_key = "com.google.antigravity"
    fallback_manifest = None
    mcp_filenames = ("mcp.json", "mcp_config.json")
    client_label = "Antigravity (agy)"
    usage_line = "Install into Antigravity with `agy plugin install <this folder>`."

    def capabilities(self) -> frozenset[str]:
        return super().capabilities() | {"hook"}

    def emit(self, model: Model, bundle: Bundle, out: StagingDir) -> list[Artifact]:
        made = super().emit(model, bundle, out)
        if bundle.hooks:
            guard_sets = []
            reports = []
            for manifest_item in bundle.hooks:
                guard_sets.append(
                    derive_agy_guard_set(
                        manifest_item.data, repo_root=model.root
                    ).to_dict()
                )
                reports.append(
                    build_portability_report(manifest_item.data, self.id).to_dict()
                )
            guards_payload = (
                guard_sets[0] if len(guard_sets) == 1 else {"manifests": guard_sets}
            )
            report_payload = reports[0] if len(reports) == 1 else {"reports": reports}
            made.append(
                out.artifact(
                    "hooks/agy-guards.json",
                    json.dumps(guards_payload, indent=2, sort_keys=True) + "\n",
                )
            )
            made.append(
                out.artifact(
                    "hooks/portability-report.json",
                    json.dumps(report_payload, indent=2, sort_keys=True) + "\n",
                )
            )
        return made


adapter = AgyAdapter()
