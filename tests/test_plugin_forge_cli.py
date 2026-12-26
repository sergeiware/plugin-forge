"""The commands a person runs on the example, and the package standing alone."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from forge_helpers import (
    PACKAGE,
    copy_source,
    forge,
    foreign_imports,
    opened_files,
    run,
)

from plugin_forge import __version__


def test_given_the_command_when_run_with_version_then_it_prints_the_version_and_opens_no_file(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.chdir(tmp_path)

    with opened_files() as opened:
        result = forge("version")

    assert result.code == 0
    assert result.out == f"plugin-forge {__version__}\n"
    assert opened == []
    assert list(tmp_path.iterdir()) == []


def test_given_the_example_source_when_each_listing_runs_then_it_prints_surfaces_bundles_and_components(
    tmp_path: Path,
) -> None:
    config = copy_source(tmp_path) / "forge.toml"

    surfaces = forge("list", "surfaces", "--config", config)
    bundles = forge("list", "bundles", "--config", config)
    components = forge("list", "components", "--config", config)

    assert surfaces.code == bundles.code == components.code == 0
    assert surfaces.out.splitlines() == [
        "SURFACE      STATE                       PROVIDER",
        "agy          not declared in forge.toml  plugin-forge (plugin_forge.adapters.agy:adapter)",
        "chatgpt      not declared in forge.toml  plugin-forge (plugin_forge.adapters.chatgpt:adapter)",
        "claude-app   not declared in forge.toml  plugin-forge (plugin_forge.adapters.claude_app:adapter)",
        "claude-code  enabled                     plugin-forge (plugin_forge.adapters.claude:adapter)",
        "codex        disabled                    plugin-forge (plugin_forge.adapters.codex:adapter)",
        "gemini-cli   not declared in forge.toml  plugin-forge (plugin_forge.adapters.gemini:adapter)",
        "pi           not declared in forge.toml  plugin-forge (plugin_forge.adapters.pi:adapter)",
    ]
    assert bundles.out.splitlines() == [
        "BUNDLE          SURFACES            COMPONENTS",
        "research-tools  claude-code, codex  skills 2, agents 1, mcp_servers 1",
    ]
    assert components.out.splitlines() == [
        "KIND        PATH                   BUNDLES",
        "agent       agents/reviewer.md     research-tools",
        "mcp-server  servers/echo           research-tools",
        "skill       skills/research-notes  research-tools",
        "skill       skills/summarize       research-tools",
    ]


@pytest.mark.parametrize(
    ("what", "header", "first_values"),
    [
        pytest.param(
            "surfaces",
            ("SURFACE", "STATE", "PROVIDER"),
            ("agy", "not declared in forge.toml", "plugin-forge"),
            id="surfaces",
        ),
        pytest.param(
            "bundles",
            ("BUNDLE", "SURFACES", "COMPONENTS"),
            ("research-tools", "claude-code, codex", "skills 2"),
            id="bundles",
        ),
        pytest.param(
            "components",
            ("KIND", "PATH", "BUNDLES"),
            ("agent", "agents/reviewer.md", "research-tools"),
            id="components",
        ),
    ],
)
def test_given_a_listing_when_printed_then_each_header_starts_at_the_offset_of_its_first_value(
    tmp_path: Path, what: str, header: tuple[str, ...], first_values: tuple[str, ...]
) -> None:
    config = copy_source(tmp_path) / "forge.toml"

    lines = forge("list", what, "--config", config).out.splitlines()

    head, first = lines[0], lines[1]
    assert [head.index(name) for name in header] == [
        first.index(value) for value in first_values
    ]
    assert "\t" not in head + first
    assert all(line == line.rstrip() for line in lines)


def test_given_a_listed_component_when_explained_for_an_enabled_surface_then_it_says_it_reaches_it(
    tmp_path: Path,
) -> None:
    config = copy_source(tmp_path) / "forge.toml"

    by_path = forge(
        "explain", "skills/summarize", "--surface", "claude-code", "--config", config
    )
    by_name = forge(
        "explain", "agent:reviewer", "--surface", "claude-code", "--config", config
    )

    assert by_path.code == 0
    assert by_path.out == (
        "skill skills/summarize in bundle research-tools: reaches claude-code through "
        "adapter plugin-forge (plugin_forge.adapters.claude:adapter)\n"
    )
    assert by_name.code == 0
    assert (
        "agent agents/reviewer.md in bundle research-tools: reaches claude-code"
        in by_name.out
    )


def test_given_a_component_that_cannot_reach_a_surface_when_explained_then_it_names_why_and_exits_one(
    tmp_path: Path,
) -> None:
    config = copy_source(tmp_path) / "forge.toml"

    disabled = forge("explain", "summarize", "--surface", "codex", "--config", config)
    unlisted = forge(
        "explain", "skills/missing", "--surface", "claude-code", "--config", config
    )
    undeclared = forge("explain", "summarize", "--surface", "pi", "--config", config)

    assert disabled.code == unlisted.code == undeclared.code == 1
    assert (
        "surface codex is disabled in forge.toml, so its adapter is not loaded"
        in disabled.out
    )
    assert "no bundle in forge.toml lists this component" in unlisted.out
    assert "surface pi is not declared in forge.toml" in undeclared.out


def test_given_no_forge_toml_when_a_command_runs_then_it_names_the_missing_file(
    tmp_path: Path,
) -> None:
    result = forge("list", "bundles", "--config", tmp_path / "forge.toml")

    assert result.code == 1
    assert "[forge-toml-exists]" in result.err


def test_given_the_package_source_when_its_imports_are_read_then_it_names_only_the_standard_library_and_itself() -> (
    None
):
    assert foreign_imports(PACKAGE / "src" / "plugin_forge") == []


def test_given_a_module_importing_a_host_package_when_its_imports_are_read_then_the_import_is_named(
    tmp_path: Path,
) -> None:
    (tmp_path / "leaky.py").write_text(
        "import json\nfrom host_pkg.layered_skills import compile_skill\n",
        encoding="utf-8",
    )

    assert foreign_imports(tmp_path) == ["leaky.py: host_pkg.layered_skills"]


def test_given_the_package_directory_when_installed_with_uv_tool_install_then_the_command_builds_the_example(
    tmp_path: Path,
) -> None:
    env = dict(os.environ) | {
        "UV_TOOL_DIR": str(tmp_path / "tools"),
        "UV_TOOL_BIN_DIR": str(tmp_path / "bin"),
    }
    installed = run(["uv", "tool", "install", PACKAGE], env=env)
    assert installed.returncode == 0, installed.stderr
    command = tmp_path / "bin" / "plugin-forge"
    source = copy_source(tmp_path)

    version = run([command, "version"], env=env, cwd=tmp_path)
    built = run([command, "build", "--out", tmp_path / "out"], env=env, cwd=source)

    assert version.stdout == f"plugin-forge {__version__}\n"
    assert built.returncode == 0, built.stderr
    assert "built claude-code/research-tools" in built.stdout
    assert (tmp_path / "out" / "claude-code" / "research-tools" / ".mcp.json").is_file()
