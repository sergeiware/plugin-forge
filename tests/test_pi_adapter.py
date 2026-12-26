"""Tests for the Pi CLI adapter."""

from __future__ import annotations

import json
from pathlib import Path

from forge_helpers import append_config, copy_source, forge
from plugin_forge.adapters.pi import PI_MCP_SCHEMA


def _enable_pi(source: Path, *, keep_agents: bool = False) -> Path:
    config = source / "forge.toml"
    text = config.read_text(encoding="utf-8").replace(
        'surfaces = ["claude-code", "codex"]',
        'surfaces = ["claude-code", "codex", "pi"]',
    )
    if not keep_agents:
        text = text.replace('agents = ["agents/reviewer.md"]\n', "")
    config.write_text(text, encoding="utf-8")
    append_config(source, "[surfaces.pi]\nenabled = true\n")
    return config


def test_pi_adapter_emits_package_json_skills_and_native_mcp_json(
    tmp_path: Path,
) -> None:
    source = copy_source(tmp_path)
    config = _enable_pi(source)
    out = tmp_path / "out"

    result = forge("build", "--config", config, "--surface", "pi", "--out", out)

    assert result.code == 0, result.err
    bundle_dir = out / "pi" / "research-tools"
    pkg = json.loads((bundle_dir / "package.json").read_text(encoding="utf-8"))
    mcp = json.loads((bundle_dir / "mcp.json").read_text(encoding="utf-8"))
    readme = (bundle_dir / "README.md").read_text(encoding="utf-8")

    assert pkg["name"] == "research-tools"
    assert pkg["version"] == "0.1.0"
    assert pkg["keywords"] == ["pi-package"]
    assert pkg["pi"] == {"skills": ["./skills"]}
    assert "mcp" not in pkg["pi"]
    assert "dependencies" not in pkg
    assert mcp["$schema"] == PI_MCP_SCHEMA
    assert mcp["mcpServers"]["echo"]["command"] == "python3"
    assert "servers/echo/echo_server.py" in " ".join(mcp["mcpServers"]["echo"]["args"])
    assert "pi mcp add echo --cwd /abs/path/to/research-tools" in readme
    assert (bundle_dir / "skills" / "research-notes" / "SKILL.md").is_file()
    assert (bundle_dir / "servers" / "echo" / "echo_server.py").is_file()

    check_result = forge(
        "check", "--config", config, "--surface", "pi", "--against", out
    )
    assert check_result.code == 0, check_result.err


def test_pi_adapter_refuses_sse_transport_and_placeholder_url(
    tmp_path: Path,
) -> None:
    source_sse = copy_source(tmp_path / "sse")
    config_sse = _enable_pi(source_sse)
    sse_dir = source_sse / "servers" / "legacy-sse"
    sse_dir.mkdir(parents=True)
    (sse_dir / "server.toml").write_text(
        '[server]\nid = "legacy-sse"\ndescription = "Legacy SSE."\n\n'
        "[server.remote]\n"
        'url = "https://mcp.example.com/sse"\n'
        'transport = "sse"\n'
        'auth = "none"\n',
        encoding="utf-8",
    )
    config_sse.write_text(
        config_sse.read_text(encoding="utf-8").replace(
            'mcp_servers = ["servers/echo"]',
            'mcp_servers = ["servers/echo", "servers/legacy-sse"]',
        ),
        encoding="utf-8",
    )
    res_sse = forge(
        "build",
        "--config",
        config_sse,
        "--surface",
        "pi",
        "--out",
        tmp_path / "out-sse",
    )
    assert res_sse.code == 1
    assert "[pi-mcp-sse-unsupported]" in res_sse.err

    source_url = copy_source(tmp_path / "placeholder")
    config_url = _enable_pi(source_url)
    bridge_dir = source_url / "servers" / "bridge"
    bridge_dir.mkdir(parents=True)
    (bridge_dir / "server.toml").write_text(
        '[server]\nid = "bridge"\ndescription = "Remote."\n\n'
        "[server.remote]\n"
        'url = "https://<tunnel-hostname>/mcp"\n'
        'transport = "streamable-http"\n'
        'auth = "none"\n',
        encoding="utf-8",
    )
    config_url.write_text(
        config_url.read_text(encoding="utf-8").replace(
            'mcp_servers = ["servers/echo"]',
            'mcp_servers = ["servers/echo", "servers/bridge"]',
        ),
        encoding="utf-8",
    )
    res_url = forge(
        "build",
        "--config",
        config_url,
        "--surface",
        "pi",
        "--out",
        tmp_path / "out-url",
    )
    assert res_url.code == 1
    assert "[mcp-placeholder-url]" in res_url.err
