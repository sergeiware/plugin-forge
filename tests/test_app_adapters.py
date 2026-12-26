"""Tests for ChatGPT, Claude app, Gemini CLI adapters and connector kits."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

from forge_helpers import append_config, copy_source, forge
from plugin_forge.adapters.agent_plugins import AGENT_PLUGINS_SCHEMA
from plugin_forge.adapters.claude_app import ZIP_UNIX_SYSTEM
from plugin_forge.adapters.connectors import emit_connector_kit, validate_connector_kits
from plugin_forge.model import McpServer, RemoteServer, StagingDir
from test_codex_adapter import SCHEMA_PATH, _validate_against_schema

MCPB_SCHEMA_PATH = (
    Path(__file__).resolve().parent
    / "fixtures"
    / "schemas"
    / "mcpb-manifest-v0.4.schema.json"
)


def _with_surfaces(source: Path, surfaces: tuple[str, ...]) -> Path:
    config = source / "forge.toml"
    surface_list = ", ".join(f'"{s}"' for s in ("claude-code", "codex", *surfaces))
    text = config.read_text(encoding="utf-8").replace(
        'surfaces = ["claude-code", "codex"]',
        f"surfaces = [{surface_list}]",
    )
    text = text.replace(
        "[surfaces.codex]\nenabled = false", "[surfaces.codex]\nenabled = true"
    )
    text = text.replace('agents = ["agents/reviewer.md"]\n', "")
    config.write_text(text, encoding="utf-8")
    extra = "".join(f"[surfaces.{s}]\nenabled = true\n" for s in surfaces)
    append_config(source, extra)
    return config


def _add_remote_server(
    source: Path, name: str = "remote-api", *, headers: dict[str, str] | None = None
) -> None:
    server_dir = source / "servers" / name
    server_dir.mkdir(parents=True, exist_ok=True)
    body = (
        f'[server]\nid = "{name}"\ndescription = "Remote hosted MCP server."\n\n'
        "[server.remote]\n"
        'url = "https://mcp.example.com/mcp"\n'
        'transport = "streamable-http"\n'
        'auth = "oauth2.1"\n'
    )
    if headers:
        body += "\n[server.remote.headers]\n"
        for key, env_name in headers.items():
            body += f'"{key}" = "{env_name}"\n'
    (server_dir / "server.toml").write_text(body, encoding="utf-8")
    config = source / "forge.toml"
    text = config.read_text(encoding="utf-8").replace(
        'mcp_servers = ["servers/echo"]',
        f'mcp_servers = ["servers/echo", "servers/{name}"]',
    )
    config.write_text(text, encoding="utf-8")


def _assert_portable_zip(zip_path: Path) -> None:
    with zipfile.ZipFile(zip_path) as archive:
        infos = archive.infolist()
        assert infos
        for info in infos:
            assert info.compress_type == zipfile.ZIP_STORED, (
                f"{zip_path.name}:{info.filename} must use ZIP_STORED"
            )
            assert info.create_system == ZIP_UNIX_SYSTEM, (
                f"{zip_path.name}:{info.filename} must set create_system={ZIP_UNIX_SYSTEM}"
            )


def test_chatgpt_shares_codex_files_byte_for_byte_and_emits_connector_kit(
    tmp_path: Path,
) -> None:
    source = copy_source(tmp_path)
    config = _with_surfaces(source, ("chatgpt",))
    _add_remote_server(source)
    append_config(
        source,
        "[bundles.research-tools.overlay.chatgpt.app_json.apps.github]\n"
        'id = "connector_example"\n'
        "required = true\n",
    )
    out = tmp_path / "out"

    result = forge(
        "build",
        "--config",
        config,
        "--surface",
        "codex",
        "--surface",
        "chatgpt",
        "--out",
        out,
    )

    assert result.code == 0, result.err
    codex_dir = out / "codex" / "research-tools"
    chatgpt_dir = out / "chatgpt" / "research-tools"

    for rel in (
        "plugin.json",
        ".codex-plugin/plugin.json",
        "skills/research-notes/SKILL.md",
        "skills/research-notes/template.md",
        "skills/summarize/SKILL.md",
        "servers/echo/echo_server.py",
    ):
        assert (chatgpt_dir / rel).read_bytes() == (codex_dir / rel).read_bytes()

    portable = json.loads((chatgpt_dir / "plugin.json").read_text(encoding="utf-8"))
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    assert _validate_against_schema(portable, schema) == []
    assert portable["$schema"] == AGENT_PLUGINS_SCHEMA

    app_json = json.loads((chatgpt_dir / ".app.json").read_text(encoding="utf-8"))
    assert app_json == {
        "apps": {"github": {"id": "connector_example", "required": True}}
    }

    mcp = json.loads((chatgpt_dir / "mcp.json").read_text(encoding="utf-8"))
    assert set(mcp["mcpServers"]) == {"echo"}

    kit = json.loads(
        (chatgpt_dir / "connectors" / "remote-api" / "connector-kit.json").read_text(
            encoding="utf-8"
        )
    )
    assert kit["provider"] == "chatgpt"
    assert kit["requires_s256"] is True
    assert kit["endpoint"]["url"] == "https://mcp.example.com/mcp"
    assert any(item["user_pasted"] for item in kit["redirect_allowlist"])
    setup = (chatgpt_dir / "connectors" / "remote-api" / "SETUP.md").read_text(
        encoding="utf-8"
    )
    assert "S256" in setup
    assert "paste it into the server's redirect allowlist" in setup
    assert "header values" not in setup
    assert not (codex_dir / "connectors").exists()


def test_claude_app_emits_schema_valid_mcpb_portable_zips_and_connector_kit(
    tmp_path: Path,
) -> None:
    source = copy_source(tmp_path)
    config = _with_surfaces(source, ("claude-app",))
    _add_remote_server(source)
    echo_toml = source / "servers" / "echo" / "server.toml"
    echo_text = (
        echo_toml.read_text(encoding="utf-8") + '\nenv = ["API_KEY", "LOG_LEVEL"]\n'
    )
    echo_toml.write_text(echo_text, encoding="utf-8")
    out = tmp_path / "out"

    first = forge("build", "--config", config, "--surface", "claude-app", "--out", out)
    assert first.code == 0, first.err
    bundle_dir = out / "claude-app" / "research-tools"

    plugin_zip_path = bundle_dir / "plugin.zip"
    assert plugin_zip_path.is_file()
    _assert_portable_zip(plugin_zip_path)
    with zipfile.ZipFile(plugin_zip_path) as archive:
        names = set(archive.namelist())
        assert ".claude-plugin/plugin.json" in names
        assert "skills/research-notes/SKILL.md" in names
        assert not any(name.startswith("bin/") for name in names)

    skill_zip = bundle_dir / "skills" / "research-notes.zip"
    assert skill_zip.is_file()
    _assert_portable_zip(skill_zip)
    with zipfile.ZipFile(skill_zip) as archive:
        assert "research-notes/SKILL.md" in archive.namelist()

    mcpb_path = bundle_dir / "mcpb" / "echo.mcpb"
    assert mcpb_path.is_file()
    _assert_portable_zip(mcpb_path)
    with zipfile.ZipFile(mcpb_path) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        assert "server/echo_server.py" in archive.namelist()

    mcpb_schema = json.loads(MCPB_SCHEMA_PATH.read_text(encoding="utf-8"))
    assert _validate_against_schema(manifest, mcpb_schema) == []
    assert manifest["manifest_version"] == "0.4"
    assert "dxt_version" not in manifest
    assert manifest["server"]["type"] == "python"
    assert manifest["server"]["entry_point"] == "server/echo_server.py"
    assert manifest["server"]["mcp_config"]["env"] == {
        "API_KEY": "${user_config.api_key}",
        "LOG_LEVEL": "${user_config.log_level}",
    }
    assert manifest["user_config"]["api_key"]["sensitive"] is True
    assert manifest["user_config"]["log_level"]["sensitive"] is False

    kit = json.loads(
        (bundle_dir / "connectors" / "remote-api" / "connector-kit.json").read_text(
            encoding="utf-8"
        )
    )
    assert kit["provider"] == "claude-app"
    assert (
        kit["redirect_allowlist"][0]["uri"] == "https://claude.ai/api/mcp/auth_callback"
    )

    check_result = forge(
        "check", "--config", config, "--surface", "claude-app", "--against", out
    )
    assert check_result.code == 0, check_result.err


def test_claude_app_refuses_mcpb_without_author_or_with_unknown_runtime(
    tmp_path: Path,
) -> None:
    source_no_author = copy_source(tmp_path / "no-author")
    config_no_author = _with_surfaces(source_no_author, ("claude-app",))
    config_no_author.write_text(
        "\n".join(
            line
            for line in config_no_author.read_text(encoding="utf-8").splitlines()
            if not line.startswith("author =")
        )
        + "\n",
        encoding="utf-8",
    )
    res_author = forge(
        "build",
        "--config",
        config_no_author,
        "--surface",
        "claude-app",
        "--out",
        tmp_path / "out-no-author",
    )
    assert res_author.code == 1
    assert "[claude-app-mcpb-author]" in res_author.err

    source_unknown = copy_source(tmp_path / "unknown-rt")
    config_unknown = _with_surfaces(source_unknown, ("claude-app",))
    echo_toml = source_unknown / "servers" / "echo" / "server.toml"
    echo_toml.write_text(
        echo_toml.read_text(encoding="utf-8").replace(
            'command = "python3"', 'command = "ruby"'
        ),
        encoding="utf-8",
    )
    res_rt = forge(
        "build",
        "--config",
        config_unknown,
        "--surface",
        "claude-app",
        "--out",
        tmp_path / "out-unknown-rt",
    )
    assert res_rt.code == 1
    assert "[claude-app-mcpb-server-type]" in res_rt.err


def test_claude_app_refuses_absolute_path_mcpb_commands(tmp_path: Path) -> None:
    for abs_cmd in ("/usr/bin/tool", "/usr/bin/python3"):
        source = copy_source(tmp_path / abs_cmd.replace("/", "_"))
        config = _with_surfaces(source, ("claude-app",))
        echo_toml = source / "servers" / "echo" / "server.toml"
        echo_toml.write_text(
            echo_toml.read_text(encoding="utf-8").replace(
                'command = "python3"', f'command = "{abs_cmd}"'
            ),
            encoding="utf-8",
        )
        result = forge(
            "build",
            "--config",
            config,
            "--surface",
            "claude-app",
            "--out",
            tmp_path / f"out-{abs_cmd.replace('/', '_')}",
        )
        assert result.code == 1, abs_cmd
        assert "[claude-app-mcpb-server-type]" in result.err


def test_connector_kits_refuse_custom_headers_on_chatgpt_and_claude_app(
    tmp_path: Path,
) -> None:
    source = copy_source(tmp_path)
    config = _with_surfaces(source, ("chatgpt", "claude-app"))
    _add_remote_server(source, headers={"Authorization": "REMOTE_API_TOKEN"})

    for surface in ("chatgpt", "claude-app"):
        result = forge(
            "build",
            "--config",
            config,
            "--surface",
            surface,
            "--out",
            tmp_path / f"out-{surface}",
        )
        assert result.code == 1
        assert "[connector-kit-headers-unsupported]" in result.err
        assert "Authorization" in result.err


def test_gemini_connector_kit_refuses_unknown_redirect_with_citation(
    tmp_path: Path,
) -> None:
    staging = StagingDir("gemini-apps", "research-tools")
    server = McpServer(
        id="servers/remote-api",
        name="remote-api",
        path=Path("servers/remote-api"),
        description="Remote hosted MCP server.",
        local=None,
        remote=RemoteServer(
            url="https://mcp.example.com/mcp",
            transport="streamable-http",
            auth="oauth2.1",
            headers={},
        ),
        files=(),
    )
    emit_connector_kit("gemini", server, staging)
    problems = validate_connector_kits("gemini", staging, "gemini-apps")

    assert len(problems) == 1
    assert problems[0].rule == "connector-kit-citation"
    assert (
        "developers.google.com/connected-apps/mcp/dev-mode/usage" in problems[0].message
    )


def test_gemini_cli_emits_extension_manifest_skills_and_mcp_servers(
    tmp_path: Path,
) -> None:
    source = copy_source(tmp_path)
    config = _with_surfaces(source, ("gemini-cli",))
    _add_remote_server(source, headers={"Authorization": "REMOTE_API_TOKEN"})
    out = tmp_path / "out"

    result = forge("build", "--config", config, "--surface", "gemini-cli", "--out", out)

    assert result.code == 0, result.err
    bundle_dir = out / "gemini-cli" / "research-tools"
    manifest = json.loads(
        (bundle_dir / "gemini-extension.json").read_text(encoding="utf-8")
    )
    assert manifest["name"] == "research-tools"
    assert manifest["version"] == "0.1.0"
    assert "${extensionPath}/servers/echo" in " ".join(
        manifest["mcpServers"]["echo"]["args"]
    )
    assert (
        manifest["mcpServers"]["remote-api"]["httpUrl"] == "https://mcp.example.com/mcp"
    )
    assert manifest["mcpServers"]["remote-api"]["headers"] == {
        "Authorization": "${REMOTE_API_TOKEN}"
    }
    assert (bundle_dir / "skills" / "research-notes" / "SKILL.md").is_file()
    assert (bundle_dir / "servers" / "echo" / "echo_server.py").is_file()

    check_result = forge(
        "check", "--config", config, "--surface", "gemini-cli", "--against", out
    )
    assert check_result.code == 0, check_result.err


def test_claude_app_dual_mode_host_command_emits_connector_kit_without_mcpb(
    tmp_path: Path,
) -> None:
    source = copy_source(tmp_path)
    config = _with_surfaces(source, ("claude-app",))
    server_dir = source / "servers" / "dual-search"
    server_dir.mkdir(parents=True)
    (server_dir / "server.toml").write_text(
        '[server]\nid = "dual-search"\ndescription = "Dual-mode search server."\n\n'
        '[server.local]\ncommand = "/usr/local/bin/search-cli"\nargs = ["mcp"]\n\n'
        '[server.remote]\nurl = "https://mcp.example.com/mcp"\n'
        'transport = "streamable-http"\nauth = "oauth2.1"\n',
        encoding="utf-8",
    )
    text = config.read_text(encoding="utf-8").replace(
        'mcp_servers = ["servers/echo"]',
        'mcp_servers = ["servers/dual-search"]',
    )
    config.write_text(text, encoding="utf-8")
    out = tmp_path / "out"

    result = forge("build", "--config", config, "--surface", "claude-app", "--out", out)

    assert result.code == 0, result.err
    bundle_dir = out / "claude-app" / "research-tools"
    assert not (bundle_dir / "mcpb" / "dual-search.mcpb").exists()
    kit = json.loads(
        (bundle_dir / "connectors" / "dual-search" / "connector-kit.json").read_text(
            encoding="utf-8"
        )
    )
    assert kit["provider"] == "claude-app"
    assert kit["endpoint"]["url"] == "https://mcp.example.com/mcp"
    assert (bundle_dir / "connectors" / "dual-search" / "SETUP.md").is_file()
