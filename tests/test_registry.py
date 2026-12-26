"""Adapters come from the entry-point group, by the integration layer's loader rules."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from forge_helpers import (
    SURFACES_GROUP,
    append_config,
    copy_source,
    forge,
    install_distribution,
)

RECORDING = "forge_test_surfaces:recording"


def _columns(listing: str) -> list[list[str]]:
    return [re.split(r" {2,}", line) for line in listing.splitlines()]


def _select(source: Path, surface: str, *, enabled: bool = True) -> None:
    config = source / "forge.toml"
    text = config.read_text(encoding="utf-8").replace(
        'surfaces = ["claude-code", "codex"]',
        f'surfaces = ["claude-code", "codex", "{surface}"]',
    )
    config.write_text(text, encoding="utf-8")
    append_config(source, f"[surfaces.{surface}]\nenabled = {str(enabled).lower()}\n")


def test_given_a_test_package_registering_an_adapter_when_listed_and_built_then_list_shows_it_and_build_uses_it(
    tmp_path: Path, site
) -> None:
    install_distribution(
        site.path,
        "forge-test-surfaces",
        [(SURFACES_GROUP, "recording-surface", RECORDING)],
        ("forge_test_surfaces",),
    )
    site.activate()
    source = copy_source(tmp_path)
    _select(source, "recording-surface")
    out = tmp_path / "out"

    listed = forge("list", "surfaces", "--config", source / "forge.toml")
    built = forge(
        "build",
        "--config",
        source / "forge.toml",
        "--surface",
        "recording-surface",
        "--out",
        out,
    )

    assert listed.code == 0, listed.err
    assert [
        "recording-surface",
        "enabled",
        f"forge-test-surfaces ({RECORDING})",
    ] in _columns(listed.out)
    assert built.code == 0, built.err
    assert "built recording-surface/research-tools" in built.out
    emitted = json.loads(
        (out / "recording-surface" / "research-tools" / "components.json").read_text()
    )
    assert emitted == {
        "agents": ["reviewer"],
        "servers": ["echo"],
        "skills": ["research-notes", "summarize"],
    }
    assert not (out / "claude-code").exists()


def test_given_two_packages_registering_one_surface_id_when_loaded_then_both_are_refused_and_named(
    tmp_path: Path, site
) -> None:
    install_distribution(
        site.path,
        "forge-test-surfaces",
        [(SURFACES_GROUP, "recording-surface", RECORDING)],
        ("forge_test_surfaces",),
    )
    install_distribution(
        site.path,
        "forge-test-duplicate",
        [(SURFACES_GROUP, "recording-surface", "forge_test_duplicate:duplicate")],
        ("forge_test_duplicate",),
    )
    site.activate()
    source = copy_source(tmp_path)
    _select(source, "recording-surface")

    result = forge(
        "build", "--config", source / "forge.toml", "--out", tmp_path / "out"
    )

    assert result.code == 1
    assert "[adapter-unique]" in result.err
    assert "forge-test-duplicate (forge_test_duplicate:duplicate)" in result.err
    assert f"forge-test-surfaces ({RECORDING})" in result.err
    assert "both are refused" in result.err
    assert "forge_test_surfaces" not in sys.modules
    assert "forge_test_duplicate" not in sys.modules
    assert not (tmp_path / "out").exists()


def test_given_a_disabled_surface_when_built_then_its_adapter_module_is_not_imported(
    tmp_path: Path, site
) -> None:
    install_distribution(
        site.path,
        "forge-test-disabled",
        [(SURFACES_GROUP, "disabled-surface", "forge_test_disabled:disabled")],
        ("forge_test_disabled",),
    )
    site.activate()
    source = copy_source(tmp_path)
    _select(source, "disabled-surface", enabled=False)
    out = tmp_path / "out"

    built = forge("build", "--config", source / "forge.toml", "--out", out)
    listed = forge("list", "surfaces", "--config", source / "forge.toml")
    explained = forge(
        "explain",
        "skills/summarize",
        "--surface",
        "disabled-surface",
        "--config",
        source / "forge.toml",
    )

    assert built.code == 0, built.err
    assert (
        "disabled-surface/research-tools: skipped, surface disabled in forge.toml"
        in built.out
    )
    assert [
        "disabled-surface",
        "disabled",
        "forge-test-disabled (forge_test_disabled:disabled)",
    ] in _columns(listed.out)
    assert "is disabled in forge.toml, so its adapter is not loaded" in explained.out
    assert "forge_test_disabled" not in sys.modules
    assert not (out / "disabled-surface").exists()


def test_given_an_adapter_registered_for_another_contract_when_selected_then_it_is_refused_before_import_with_the_contract_named(
    tmp_path: Path, site
) -> None:
    install_distribution(
        site.path,
        "forge-test-surfaces",
        [("plugin_forge.surfaces.v2", "recording-surface", RECORDING)],
        ("forge_test_surfaces",),
    )
    site.activate()
    source = copy_source(tmp_path)
    _select(source, "recording-surface")

    result = forge(
        "build", "--config", source / "forge.toml", "--out", tmp_path / "out"
    )

    assert result.code == 1
    assert "[adapter-contract]" in result.err
    assert "declares contract 2; this release reads contract 1" in result.err
    assert "forge_test_surfaces" not in sys.modules


def test_given_a_declared_surface_no_package_registers_when_built_then_the_build_names_the_missing_adapter(
    tmp_path: Path,
) -> None:
    source = copy_source(tmp_path)
    _select(source, "unregistered-surface")

    result = forge(
        "build", "--config", source / "forge.toml", "--out", tmp_path / "out"
    )

    assert result.code == 1
    assert "[adapter-registered]" in result.err
    assert "no installed package registers surface 'unregistered-surface'" in result.err
