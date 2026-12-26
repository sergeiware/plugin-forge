"""The Claude Code plugin passes the vendor validator, and reserved names refuse."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest
from forge_helpers import copy_source, forge, run


def test_given_the_example_bundle_when_built_for_claude_code_then_claude_plugin_validate_strict_passes(
    tmp_path: Path,
) -> None:
    claude = shutil.which("claude")
    if claude is None:
        pytest.skip("the Claude Code CLI is not on PATH, so its validator cannot run")
    source = copy_source(tmp_path)
    out = tmp_path / "out"
    assert forge("build", "--config", source / "forge.toml", "--out", out).code == 0
    home = tmp_path / "home"
    home.mkdir()
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(home)}

    result = run(
        [
            claude,
            "plugin",
            "validate",
            "--strict",
            out / "claude-code" / "research-tools",
        ],
        env=env,
        cwd=tmp_path,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Validation passed" in result.stdout
    assert "skills: research-tools:summarize" in result.stdout
    assert "agents: research-tools:reviewer" in result.stdout
    assert "mcpServers: echo" in result.stdout


@pytest.mark.parametrize("name", ["claude-helpers", "anthropic-helpers"])
def test_given_a_bundle_name_with_a_reserved_prefix_when_built_for_claude_code_then_the_build_refuses_with_the_rule_named(
    tmp_path: Path, name: str
) -> None:
    source = copy_source(tmp_path)
    config = source / "forge.toml"
    config.write_text(
        config.read_text(encoding="utf-8").replace("research-tools", name),
        encoding="utf-8",
    )

    result = forge("build", "--config", config, "--out", tmp_path / "out")

    assert result.code == 1
    assert "[claude-reserved-name]" in result.err
    assert (
        f"plugin name '{name}' starts with a prefix Claude Code reserves" in result.err
    )
    assert not (tmp_path / "out").exists()


def test_given_a_bundle_name_holding_claude_after_its_start_when_built_then_it_builds(
    tmp_path: Path,
) -> None:
    source = copy_source(tmp_path)
    config = source / "forge.toml"
    config.write_text(
        config.read_text(encoding="utf-8").replace(
            "research-tools", "my-claude-helpers"
        ),
        encoding="utf-8",
    )

    result = forge("build", "--config", config, "--out", tmp_path / "out")

    assert result.code == 0, result.err
    manifest = (
        tmp_path
        / "out"
        / "claude-code"
        / "my-claude-helpers"
        / ".claude-plugin"
        / "plugin.json"
    )
    assert json.loads(manifest.read_text())["name"] == "my-claude-helpers"


def test_given_a_server_with_only_a_remote_block_when_built_for_claude_code_then_mcp_json_holds_an_http_entry(
    tmp_path: Path,
) -> None:
    source = copy_source(tmp_path)
    (source / "servers" / "echo" / "server.toml").write_text(
        '[server]\nid = "echo"\n\n[server.remote]\nurl = "https://echo.example.org/mcp"\n'
        'transport = "streamable-http"\nauth = "oauth2.1"\nheaders = { "X-Team" = "ECHO_TEAM" }\n',
        encoding="utf-8",
    )

    result = forge(
        "build", "--config", source / "forge.toml", "--out", tmp_path / "out"
    )

    assert result.code == 0, result.err
    mcp = tmp_path / "out" / "claude-code" / "research-tools" / ".mcp.json"
    assert json.loads(mcp.read_text()) == {
        "mcpServers": {
            "echo": {
                "headers": {"X-Team": "${ECHO_TEAM}"},
                "type": "http",
                "url": "https://echo.example.org/mcp",
            }
        }
    }


def test_given_a_remote_block_without_https_when_built_then_the_build_refuses_naming_the_rule(
    tmp_path: Path,
) -> None:
    source = copy_source(tmp_path)
    (source / "servers" / "echo" / "server.toml").write_text(
        '[server]\nid = "echo"\n\n[server.remote]\nurl = "http://echo.example.org/mcp"\n',
        encoding="utf-8",
    )

    result = forge(
        "build", "--config", source / "forge.toml", "--out", tmp_path / "out"
    )

    assert result.code == 1
    assert "[server-remote-https]" in result.err
    assert "servers/echo/server.toml" in result.err
