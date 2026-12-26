"""Connector kit emitter and validator for UI-only remote MCP surfaces."""

from __future__ import annotations

import json
from dataclasses import dataclass

from plugin_forge.errors import Diagnostic, Location
from plugin_forge.model import Artifact, McpServer, StagingDir


@dataclass(frozen=True)
class RedirectSpec:
    uri: str
    user_pasted: bool = False
    note: str = ""


@dataclass(frozen=True)
class ProviderContract:
    provider: str
    add_route: str
    registration: str
    requires_s256: bool
    redirects: tuple[RedirectSpec, ...]
    sources: tuple[str, ...]
    fetched_at: str
    supports_custom_headers: bool = False
    unknown_redirect_reason: str | None = None


PROVIDER_CONTRACTS: dict[str, ProviderContract] = {
    "chatgpt": ProviderContract(
        provider="chatgpt",
        add_route='chatgpt.com/plugins -> "Add custom MCP server"',
        registration="CIMD preferred, DCR otherwise; metadata must list S256; resource sent",
        requires_s256=True,
        redirects=(
            RedirectSpec(
                uri="https://chatgpt.com/connector_platform_oauth_redirect",
                user_pasted=False,
                note="Use when the server implements RFC 9207.",
            ),
            RedirectSpec(
                uri="https://chatgpt.com/connector/oauth/{callback_id}",
                user_pasted=True,
                note="Per-callback redirect; copy the generated callback URL from the ChatGPT connector page and paste it into your server allowlist.",
            ),
        ),
        sources=(
            "https://developers.openai.com/apps-sdk/build/auth",
            "https://developers.openai.com/apps-sdk/deploy/connect-chatgpt",
        ),
        fetched_at="2026-12-14",
        supports_custom_headers=False,
    ),
    "claude-app": ProviderContract(
        provider="claude-app",
        add_route="Customize > Connectors > Add custom connector (Team/Enterprise: Organization settings > Connectors)",
        registration="CIMD, DCR or owner-supplied OAuth client; request offline_access for refresh",
        requires_s256=False,
        redirects=(
            RedirectSpec(
                uri="https://claude.ai/api/mcp/auth_callback",
                user_pasted=False,
                note="Fixed Claude custom connector OAuth callback.",
            ),
        ),
        sources=(
            "https://support.claude.com/en/articles/11175166-getting-started-with-custom-connectors-using-remote-mcp",
        ),
        fetched_at="2026-12-14",
        supports_custom_headers=False,
    ),
    "gemini": ProviderContract(
        provider="gemini",
        add_route='Settings > Gemini Apps Developer Mode -> "+ Create new"',
        registration="DCR, or manually entered OAuth client id and secret",
        requires_s256=False,
        redirects=(),
        sources=("https://developers.google.com/connected-apps/mcp/dev-mode/usage",),
        fetched_at="2026-12-14",
        supports_custom_headers=False,
        unknown_redirect_reason=(
            "Gemini Apps Developer Mode documentation "
            "(https://developers.google.com/connected-apps/mcp/dev-mode/usage, "
            "fetched 2026-12-14) does not publish an OAuth redirect URI"
        ),
    ),
}


def _json(value: object) -> str:
    return json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def _checklist(contract: ProviderContract, server: McpServer) -> str:
    remote = server.remote
    lines = [
        f"# {server.name} connector setup ({contract.provider})",
        "",
        f"Server URL: `{remote.url}`",
        f"Transport: `{remote.transport}`",
        f"Auth mode: `{remote.auth}`",
        f"Contract fetched: `{contract.fetched_at}`",
        "",
        "## Steps",
        "",
        f"1. Open `{contract.add_route}`.",
        f"2. Enter the HTTPS MCP URL `{remote.url}`.",
        f"3. Complete client registration ({contract.registration}).",
    ]
    step = 4
    if contract.requires_s256:
        lines.append(
            f"{step}. Confirm the authorization server metadata advertises PKCE `S256`."
        )
        step += 1
    for redirect in contract.redirects:
        if redirect.user_pasted:
            lines.append(
                f"{step}. Copy the per-callback redirect `{redirect.uri}` from the "
                f"{contract.provider} setup page and paste it into the server's redirect allowlist."
            )
        else:
            lines.append(
                f"{step}. Add `{redirect.uri}` to the server's OAuth redirect allowlist."
            )
        step += 1
    lines.append(
        f"{step}. Save the connector and run one real tool call against `{server.name}` to verify."
    )
    lines += ["", "## Sources", ""]
    for src in contract.sources:
        lines.append(f"- {src} (fetched {contract.fetched_at})")
    lines.append("")
    return "\n".join(lines)


def emit_connector_kit(
    provider: str, server: McpServer, out: StagingDir
) -> list[Artifact]:
    """Emit a connector kit for one remote MCP server under connectors/<name>/."""
    contract = PROVIDER_CONTRACTS[provider]
    remote = server.remote
    payload = {
        "schema": "plugin-forge-connector-kit/1",
        "provider": contract.provider,
        "server": server.name,
        "description": server.description,
        "add_route": contract.add_route,
        "registration": contract.registration,
        "requires_s256": contract.requires_s256,
        "endpoint": {
            "url": remote.url,
            "transport": remote.transport,
            "auth": remote.auth,
            "headers": {
                key: {"env": env_name}
                for key, env_name in sorted(remote.headers.items())
            },
        },
        "redirect_allowlist": [
            {
                "uri": item.uri,
                "user_pasted": item.user_pasted,
                "note": item.note,
            }
            for item in contract.redirects
        ],
        "sources": list(contract.sources),
        "fetched_at": contract.fetched_at,
    }
    if contract.unknown_redirect_reason:
        payload["unknown_redirect_reason"] = contract.unknown_redirect_reason
    prefix = f"connectors/{server.name}"
    return [
        out.artifact(f"{prefix}/connector-kit.json", _json(payload)),
        out.artifact(f"{prefix}/SETUP.md", _checklist(contract, server)),
    ]


def validate_connector_kits(
    provider: str, out: StagingDir, surface: str
) -> list[Diagnostic]:
    """Validate every emitted connector kit against its provider contract."""
    contract = PROVIDER_CONTRACTS[provider]
    problems: list[Diagnostic] = []
    for path, artifact in sorted(out.files.items()):
        if not (
            len(path.parts) == 3
            and path.parts[0] == "connectors"
            and path.parts[2] == "connector-kit.json"
        ):
            continue
        server_name = path.parts[1]
        where = Location(str(path), f"connectors/{server_name}")
        data = json.loads(artifact.data)
        if contract.unknown_redirect_reason:
            problems.append(
                Diagnostic(
                    component=f"mcp-server {server_name}",
                    surface=surface,
                    capability="connector-kit",
                    source=where,
                    message=contract.unknown_redirect_reason,
                    next_step="add a cited provider redirect URI before emitting this kit",
                    rule="connector-kit-citation",
                )
            )
        headers = data.get("endpoint", {}).get("headers", {})
        if headers and not contract.supports_custom_headers:
            header_names = ", ".join(sorted(headers))
            sources = ", ".join(contract.sources)
            problems.append(
                Diagnostic(
                    component=f"mcp-server {server_name}",
                    surface=surface,
                    capability="connector-kit",
                    source=where,
                    message=(
                        f"{contract.provider} connector documentation ({sources}, fetched "
                        f"{contract.fetched_at}) does not document custom HTTP header fields "
                        f"for {header_names}"
                    ),
                    next_step=(
                        f"use OAuth 2.1 without custom headers on {contract.provider}, or "
                        "cite a provider page that documents custom header fields"
                    ),
                    rule="connector-kit-headers-unsupported",
                )
            )
        url = data.get("endpoint", {}).get("url", "")
        if not isinstance(url, str) or not url.startswith("https://"):
            problems.append(
                Diagnostic(
                    component=f"mcp-server {server_name}",
                    surface=surface,
                    capability="connector-kit",
                    source=where,
                    message=f"remote connector URL {url!r} must use HTTPS",
                    next_step="set [server.remote].url to an https:// endpoint",
                    rule="connector-kit-https",
                )
            )
    return problems
