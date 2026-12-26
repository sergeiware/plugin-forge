"""The Codex adapter emits an Agent Plugins 1.0.0 tree with OpenAI metadata."""

from __future__ import annotations

import json
import re
from pathlib import Path

from forge_helpers import PACKAGE, append_config, copy_source, forge
from plugin_forge.adapters.agent_plugins import (
    AGENT_PLUGINS_MCP_SCHEMA,
    AGENT_PLUGINS_SCHEMA,
)

SCHEMA_PATH = (
    PACKAGE / "tests" / "fixtures" / "schemas" / "agent-plugins-1.0.0.schema.json"
)
MCP_SCHEMA_PATH = (
    PACKAGE / "tests" / "fixtures" / "schemas" / "agent-plugins-1.0.0-mcp.schema.json"
)


def _validate_against_schema(
    instance: object, schema: dict, path: str = "$"
) -> list[str]:
    errors: list[str] = []
    expected_type = schema.get("type")
    if expected_type == "object" and not isinstance(instance, dict):
        return [f"{path}: expected object"]
    if expected_type == "string" and not isinstance(instance, str):
        return [f"{path}: expected string"]
    if expected_type == "array" and not isinstance(instance, list):
        return [f"{path}: expected array"]
    if "const" in schema and instance != schema["const"]:
        errors.append(f"{path}: expected const {schema['const']!r}, got {instance!r}")
    if isinstance(instance, str):
        if "minLength" in schema and len(instance) < schema["minLength"]:
            errors.append(f"{path}: shorter than {schema['minLength']}")
        if "maxLength" in schema and len(instance) > schema["maxLength"]:
            errors.append(f"{path}: longer than {schema['maxLength']}")
        if "pattern" in schema and not re.search(schema["pattern"], instance):
            errors.append(f"{path}: {instance!r} does not match {schema['pattern']!r}")
    if isinstance(instance, list) and isinstance(schema.get("items"), dict):
        for idx, item in enumerate(instance):
            errors.extend(
                _validate_against_schema(item, schema["items"], f"{path}[{idx}]")
            )
    if isinstance(instance, dict):
        for req in schema.get("required", ()):
            if req not in instance:
                errors.append(f"{path}: missing required key {req!r}")
        props = schema.get("properties", {})
        additional = schema.get("additionalProperties", True)
        for key, value in instance.items():
            if key in props:
                errors.extend(
                    _validate_against_schema(value, props[key], f"{path}.{key}")
                )
            elif additional is False:
                errors.append(f"{path}: unexpected property {key!r}")
            elif isinstance(additional, dict):
                errors.extend(
                    _validate_against_schema(value, additional, f"{path}.{key}")
                )
    return errors


def _enable_codex(source: Path, *, keep_agents: bool = False) -> Path:
    config = source / "forge.toml"
    text = config.read_text(encoding="utf-8").replace(
        "[surfaces.codex]\nenabled = false",
        "[surfaces.codex]\nenabled = true",
    )
    if not keep_agents:
        text = text.replace('agents = ["agents/reviewer.md"]\n', "")
    config.write_text(text, encoding="utf-8")
    return config


def test_given_the_example_bundle_when_built_for_codex_then_root_plugin_json_validates_against_pinned_schema_and_local_mcp_sets_stdio(
    tmp_path: Path,
) -> None:
    source = copy_source(tmp_path)
    config = _enable_codex(source)
    out = tmp_path / "out"

    result = forge("build", "--config", config, "--surface", "codex", "--out", out)

    assert result.code == 0, result.err
    assert "built codex/research-tools" in result.out
    bundle_dir = out / "codex" / "research-tools"
    portable = json.loads((bundle_dir / "plugin.json").read_text(encoding="utf-8"))
    fallback = json.loads(
        (bundle_dir / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8")
    )
    mcp = json.loads((bundle_dir / "mcp.json").read_text(encoding="utf-8"))

    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    assert _validate_against_schema(portable, schema) == []
    assert _validate_against_schema({**portable, "extra": 1}, schema) != []

    assert portable["$schema"] == AGENT_PLUGINS_SCHEMA
    assert portable["name"] == "research-tools"
    assert portable["version"] == "0.1.0"
    assert portable["license"] == "Apache-2.0"
    assert portable["author"] == {"name": "plugin-forge example"}
    assert portable["extensions"]["com.openai"]["interface"]["displayName"] == (
        "Research Tools"
    )

    assert fallback["name"] == "research-tools"
    assert fallback["version"] == "0.1.0"
    assert fallback["skills"] == "./skills/"
    assert fallback["mcpServers"] == "./mcp.json"
    assert fallback["interface"] == portable["extensions"]["com.openai"]["interface"]

    assert (bundle_dir / "skills" / "research-notes" / "SKILL.md").is_file()
    assert (bundle_dir / "skills" / "research-notes" / "template.md").is_file()
    assert (bundle_dir / "skills" / "summarize" / "SKILL.md").is_file()
    assert not (bundle_dir / "agents").exists()
    assert (bundle_dir / "servers" / "echo" / "echo_server.py").is_file()
    assert (bundle_dir / "README.md").is_file()
    assert mcp["$schema"] == AGENT_PLUGINS_MCP_SCHEMA
    assert mcp["mcpServers"]["echo"]["type"] == "stdio"
    assert "${PLUGIN_ROOT}/servers/echo" in " ".join(mcp["mcpServers"]["echo"]["args"])
    mcp_schema = json.loads(MCP_SCHEMA_PATH.read_text(encoding="utf-8"))
    assert mcp_schema["$id"] == AGENT_PLUGINS_MCP_SCHEMA
    assert set(mcp_schema["required"]) <= set(mcp)


def test_given_a_bundle_with_an_agent_when_built_for_codex_then_it_refuses_with_surface_capability(
    tmp_path: Path,
) -> None:
    source = copy_source(tmp_path)
    config = _enable_codex(source, keep_agents=True)

    result = forge(
        "build", "--config", config, "--surface", "codex", "--out", tmp_path / "out"
    )

    assert result.code == 1
    assert "[surface-capability]" in result.err
    assert "codex has no agent capability in this release" in result.err
    assert not (tmp_path / "out").exists()


def test_given_codex_overlay_in_forge_toml_and_skill_overlay_when_built_then_both_apply(
    tmp_path: Path,
) -> None:
    source = copy_source(tmp_path)
    config = _enable_codex(source)
    append_config(
        source,
        "[bundles.research-tools.overlay.codex]\n"
        'interface = { displayName = "Custom Research", category = "Developer Tools" }\n',
    )
    codex_overlay = source / "skills" / "research-notes" / "overlays" / "codex.md"
    codex_overlay.write_text(
        "---\nmode: append\n---\n\nCodex-specific guidance line.\n",
        encoding="utf-8",
    )
    out = tmp_path / "out"

    result = forge("build", "--config", config, "--surface", "codex", "--out", out)

    assert result.code == 0, result.err
    bundle_dir = out / "codex" / "research-tools"
    portable = json.loads((bundle_dir / "plugin.json").read_text(encoding="utf-8"))
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    assert _validate_against_schema(portable, schema) == []
    interface = portable["extensions"]["com.openai"]["interface"]
    assert interface["displayName"] == "Custom Research"
    assert interface["category"] == "Developer Tools"
    skill_text = (bundle_dir / "skills" / "research-notes" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    assert "Codex-specific guidance line." in skill_text


def test_given_invalid_semver_version_when_built_for_codex_then_validation_refuses(
    tmp_path: Path,
) -> None:
    source = copy_source(tmp_path)
    config = _enable_codex(source)
    config.write_text(
        config.read_text(encoding="utf-8").replace(
            'version = "0.1.0"', 'version = "not-semver"'
        ),
        encoding="utf-8",
    )

    result = forge(
        "build", "--config", config, "--surface", "codex", "--out", tmp_path / "out"
    )

    assert result.code == 1
    assert "[agent-plugins-version]" in result.err
    assert not (tmp_path / "out").exists()


def test_given_codex_remote_server_when_built_then_mcp_json_holds_http_entry(
    tmp_path: Path,
) -> None:
    source = copy_source(tmp_path)
    config = _enable_codex(source)
    (source / "servers" / "echo" / "server.toml").write_text(
        '[server]\nid = "echo"\n\n[server.remote]\nurl = "https://echo.example.org/mcp"\n'
        'transport = "streamable-http"\nauth = "oauth2.1"\nheaders = { "X-Team" = "ECHO_TEAM" }\n',
        encoding="utf-8",
    )
    out = tmp_path / "out"

    result = forge("build", "--config", config, "--surface", "codex", "--out", out)

    assert result.code == 0, result.err
    mcp = json.loads((out / "codex" / "research-tools" / "mcp.json").read_text())
    assert mcp == {
        "$schema": AGENT_PLUGINS_MCP_SCHEMA,
        "mcpServers": {
            "echo": {
                "headers": {"X-Team": "${ECHO_TEAM}"},
                "type": "streamable-http",
                "url": "https://echo.example.org/mcp",
            }
        },
    }


def test_given_unchanged_codex_build_when_checked_then_check_passes_and_drift_fails(
    tmp_path: Path,
) -> None:
    source = copy_source(tmp_path)
    config = _enable_codex(source)
    out = tmp_path / "out"
    assert (
        forge("build", "--config", config, "--surface", "codex", "--out", out).code == 0
    )

    clean = forge("check", "--config", config, "--surface", "codex", "--against", out)
    assert clean.code == 0, clean.err

    manifest = out / "codex" / "research-tools" / "plugin.json"
    manifest.write_text(manifest.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    drifted = forge("check", "--config", config, "--surface", "codex", "--against", out)
    assert drifted.code == 1
    assert "codex/research-tools/plugin.json: content differs" in drifted.out
