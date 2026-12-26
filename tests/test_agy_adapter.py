"""The Antigravity (agy) adapter emits Agent Plugins 1.0.0 + mcp_config.json."""

from __future__ import annotations

import json
from pathlib import Path

from forge_helpers import append_config, copy_source, forge
from plugin_forge.adapters.agent_plugins import AGENT_PLUGINS_SCHEMA
from test_codex_adapter import SCHEMA_PATH, _validate_against_schema


def _enable_agy(source: Path, *, keep_agents: bool = False) -> Path:
    config = source / "forge.toml"
    text = config.read_text(encoding="utf-8").replace(
        'surfaces = ["claude-code", "codex"]',
        'surfaces = ["claude-code", "codex", "agy"]',
    )
    if not keep_agents:
        text = text.replace('agents = ["agents/reviewer.md"]\n', "")
    config.write_text(text, encoding="utf-8")
    append_config(source, "[surfaces.agy]\nenabled = true\n")
    return config


def test_given_the_example_bundle_when_built_for_agy_then_plugin_json_validates_and_mcp_config_json_is_emitted(
    tmp_path: Path,
) -> None:
    source = copy_source(tmp_path)
    config = _enable_agy(source)
    out = tmp_path / "out"

    result = forge("build", "--config", config, "--surface", "agy", "--out", out)

    assert result.code == 0, result.err
    assert "built agy/research-tools" in result.out
    bundle_dir = out / "agy" / "research-tools"
    portable = json.loads((bundle_dir / "plugin.json").read_text(encoding="utf-8"))
    mcp = json.loads((bundle_dir / "mcp.json").read_text(encoding="utf-8"))
    mcp_config = json.loads(
        (bundle_dir / "mcp_config.json").read_text(encoding="utf-8")
    )

    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    assert _validate_against_schema(portable, schema) == []

    assert portable["$schema"] == AGENT_PLUGINS_SCHEMA
    assert portable["name"] == "research-tools"
    assert portable["version"] == "0.1.0"
    assert portable["extensions"]["com.google.antigravity"]["interface"][
        "displayName"
    ] == ("Research Tools")
    assert not (bundle_dir / ".codex-plugin").exists()
    assert not (bundle_dir / "agents").exists()

    assert (bundle_dir / "skills" / "research-notes" / "SKILL.md").is_file()
    assert (bundle_dir / "skills" / "research-notes" / "template.md").is_file()
    assert (bundle_dir / "skills" / "summarize" / "SKILL.md").is_file()
    assert (bundle_dir / "servers" / "echo" / "echo_server.py").is_file()
    assert (bundle_dir / "README.md").is_file()

    assert mcp["mcpServers"] == mcp_config["mcpServers"]
    assert "$schema" not in mcp_config
    assert mcp_config["mcpServers"]["echo"]["type"] == "stdio"
    assert "${PLUGIN_ROOT}/servers/echo" in " ".join(
        mcp_config["mcpServers"]["echo"]["args"]
    )


def test_given_a_bundle_with_an_agent_when_built_for_agy_then_it_refuses_with_surface_capability(
    tmp_path: Path,
) -> None:
    source = copy_source(tmp_path)
    config = _enable_agy(source, keep_agents=True)

    result = forge(
        "build", "--config", config, "--surface", "agy", "--out", tmp_path / "out"
    )

    assert result.code == 1
    assert "[surface-capability]" in result.err
    assert "agy has no agent capability in this release" in result.err
    assert not (tmp_path / "out").exists()


def test_given_agy_overlay_in_forge_toml_and_skill_overlay_when_built_then_both_apply(
    tmp_path: Path,
) -> None:
    source = copy_source(tmp_path)
    config = _enable_agy(source)
    append_config(
        source,
        "[bundles.research-tools.overlay.agy]\n"
        'interface = { displayName = "AGY Research" }\n',
    )
    agy_overlay = source / "skills" / "research-notes" / "overlays" / "agy.md"
    agy_overlay.write_text(
        "---\nmode: append\n---\n\nAntigravity-specific guidance line.\n",
        encoding="utf-8",
    )
    out = tmp_path / "out"

    result = forge("build", "--config", config, "--surface", "agy", "--out", out)

    assert result.code == 0, result.err
    bundle_dir = out / "agy" / "research-tools"
    portable = json.loads((bundle_dir / "plugin.json").read_text(encoding="utf-8"))
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    assert _validate_against_schema(portable, schema) == []
    assert (
        portable["extensions"]["com.google.antigravity"]["interface"]["displayName"]
        == "AGY Research"
    )
    skill_text = (bundle_dir / "skills" / "research-notes" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    assert "Antigravity-specific guidance line." in skill_text


def test_given_unchanged_agy_build_when_checked_then_check_passes_and_drift_fails(
    tmp_path: Path,
) -> None:
    source = copy_source(tmp_path)
    config = _enable_agy(source)
    out = tmp_path / "out"
    assert (
        forge("build", "--config", config, "--surface", "agy", "--out", out).code == 0
    )

    clean = forge("check", "--config", config, "--surface", "agy", "--against", out)
    assert clean.code == 0, clean.err

    mcp_config = out / "agy" / "research-tools" / "mcp_config.json"
    mcp_config.write_text(
        mcp_config.read_text(encoding="utf-8") + "\n", encoding="utf-8"
    )
    drifted = forge("check", "--config", config, "--surface", "agy", "--against", out)
    assert drifted.code == 1
    assert "agy/research-tools/mcp_config.json: content differs" in drifted.out
