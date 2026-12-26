"""build is idempotent, matches the golden tree, and refuses an invalid source untouched."""

from __future__ import annotations

from pathlib import Path

import pytest
from forge_helpers import GOLDEN, append_config, copy_source, forge, tree, tree_bytes


def test_build_preserves_structured_skill_frontmatter(tmp_path: Path) -> None:
    source = copy_source(tmp_path)
    skill = source / "skills" / "summarize" / "SKILL.md"
    skill.write_text(
        "---\nname: summarize\ndescription: Example skill\n"
        'metadata:\n  author: example-org\n  version: "1.0"\n'
        "spoken_aliases:\n  - sum it up\n"
        'context_cues: ["summarize document"]\n---\n\nBody.\n',
        encoding="utf-8",
    )
    out = tmp_path / "out"
    result = forge("build", "--config", source / "forge.toml", "--out", out)

    assert result.code == 0, result.err
    rendered = (
        out / "claude-code/research-tools/skills/summarize/SKILL.md"
    ).read_text()
    assert 'metadata:\n  author: example-org\n  version: "1.0"' in rendered
    assert "spoken_aliases:\n  - sum it up" in rendered
    assert 'context_cues: ["summarize document"]' in rendered


def test_build_keeps_indented_delimiter_and_unindented_sequence(tmp_path: Path) -> None:
    source = copy_source(tmp_path)
    skill = source / "skills" / "summarize" / "SKILL.md"
    skill.write_text(
        "---\nname: summarize\ndescription: |\n  First\n  ---\n  Last\n"
        "spoken_aliases:\n- sum up\n- summarize\n---\n\nBody.\n",
        encoding="utf-8",
    )
    out = tmp_path / "out"
    result = forge("build", "--config", source / "forge.toml", "--out", out)

    assert result.code == 0, result.err
    rendered = (
        out / "claude-code/research-tools/skills/summarize/SKILL.md"
    ).read_text()
    assert "description: |\n  First\n  ---\n  Last" in rendered
    assert "spoken_aliases:\n- sum up\n- summarize" in rendered
    assert "Body." in rendered


@pytest.mark.parametrize("indicator", ["|+", ">+"])
@pytest.mark.parametrize("last_field", [False, True])
def test_build_keeps_scalar_trailing_blank_lines(
    tmp_path: Path, indicator: str, last_field: bool
) -> None:
    source = copy_source(tmp_path)
    skill = source / "skills" / "summarize" / "SKILL.md"
    following = "" if last_field else "metadata:\n  author: example\n"
    skill.write_text(
        f"---\nname: summarize\ndescription: {indicator}\n  First\n\n\n"
        f"{following}---\n\nBody.\n",
        encoding="utf-8",
    )
    out = tmp_path / "out"
    result = forge("build", "--config", source / "forge.toml", "--out", out)
    assert result.code == 0, result.err
    rendered = (
        out / "claude-code/research-tools/skills/summarize/SKILL.md"
    ).read_text()
    assert f"description: {indicator}\n  First\n\n\n{following}---" in rendered


def test_build_overlay_replaces_structured_field_without_erasing_other_fields(
    tmp_path: Path,
) -> None:
    source = copy_source(tmp_path)
    skill_dir = source / "skills" / "summarize"
    (skill_dir / "SKILL.md").write_text(
        "---\nname: summarize\ndescription: Example\n"
        "metadata:\n  author: original\n  version: '1.0'\n"
        "spoken_aliases:\n  - sum up\n---\n\nBody.\n",
        encoding="utf-8",
    )
    overlays = skill_dir / "overlays"
    overlays.mkdir()
    (overlays / "claude-code.md").write_text(
        "---\nmetadata:\n  author: replacement\n---\n\nMore.\n", encoding="utf-8"
    )
    out = tmp_path / "out"
    result = forge("build", "--config", source / "forge.toml", "--out", out)

    assert result.code == 0, result.err
    rendered = (
        out / "claude-code/research-tools/skills/summarize/SKILL.md"
    ).read_text()
    assert "metadata:\n  author: replacement" in rendered
    assert "version:" not in rendered
    assert "spoken_aliases:\n  - sum up" in rendered
    assert "Body." in rendered and "More." in rendered


def test_given_an_unchanged_source_when_built_twice_then_the_second_build_changes_no_bytes_or_mtimes_and_reports_no_change(
    tmp_path: Path,
) -> None:
    source = copy_source(tmp_path)
    out = tmp_path / "out"

    first = forge("build", "--config", source / "forge.toml", "--out", out)
    before = tree(out)
    second = forge("build", "--config", source / "forge.toml", "--out", out)

    assert first.code == 0, first.err
    assert "wrote claude-code/research-tools/skills/summarize/SKILL.md" in first.out
    assert second.code == 0, second.err
    assert tree(out) == before
    assert "no change:" in second.out
    assert "wrote " not in second.out


def test_given_a_changed_source_when_rebuilt_then_only_the_changed_output_file_is_rewritten(
    tmp_path: Path,
) -> None:
    source = copy_source(tmp_path)
    out = tmp_path / "out"
    assert forge("build", "--config", source / "forge.toml", "--out", out).code == 0
    before = tree(out)
    skill = source / "skills" / "summarize" / "SKILL.md"
    skill.write_text(
        skill.read_text(encoding="utf-8") + "\nOne more line.\n", encoding="utf-8"
    )

    result = forge("build", "--config", source / "forge.toml", "--out", out)
    after = tree(out)

    assert result.code == 0, result.err
    changed = sorted(
        key for key in after if (out / key).is_file() and after[key] != before.get(key)
    )
    assert changed == [
        "claude-code/research-tools/skills/summarize/SKILL.md",
        "plugin-forge-build.json",
    ]


def test_given_the_example_source_when_built_then_the_output_equals_the_committed_golden_tree(
    tmp_path: Path,
) -> None:
    source = copy_source(tmp_path)
    out = tmp_path / "out"

    result = forge("build", "--config", source / "forge.toml", "--out", out)

    assert result.code == 0, result.err
    assert tree_bytes(out) == tree_bytes(GOLDEN)
    server = (
        out / "claude-code" / "research-tools" / "servers" / "echo" / "echo_server.py"
    )
    assert server.stat().st_mode & 0o111


def _drop_skill_md(source: Path) -> None:
    (source / "skills" / "summarize" / "SKILL.md").unlink()


def _rename_skill(source: Path) -> None:
    skill = source / "skills" / "summarize" / "SKILL.md"
    skill.write_text(
        skill.read_text(encoding="utf-8").replace("name: summarize", "name: summary"),
        encoding="utf-8",
    )


def _unknown_key(source: Path) -> None:
    config = source / "forge.toml"
    config.write_text(
        config.read_text(encoding="utf-8").replace(
            'version = "0.1.0"', 'version = "0.1.0"\ncolour = "blue"'
        ),
        encoding="utf-8",
    )


@pytest.mark.parametrize(
    ("breakage", "component", "location", "rule"),
    [
        pytest.param(
            _drop_skill_md,
            "skill skills/summarize",
            "skills/summarize/SKILL.md",
            "skill-has-skill-md",
            id="missing-skill-md",
        ),
        pytest.param(
            _rename_skill,
            "skill skills/summarize",
            "skills/summarize/SKILL.md frontmatter name",
            "skill-name-matches-folder",
            id="name-differs-from-folder",
        ),
        pytest.param(
            _unknown_key,
            "forge.toml",
            "forge.toml [bundles.research-tools]",
            "forge-toml-known-keys",
            id="unknown-forge-toml-key",
        ),
    ],
)
def test_given_an_invalid_source_component_when_built_then_the_build_names_component_location_and_rule_and_leaves_the_output_as_it_was(
    tmp_path: Path, breakage, component: str, location: str, rule: str
) -> None:
    source = copy_source(tmp_path)
    out = tmp_path / "out"
    assert forge("build", "--config", source / "forge.toml", "--out", out).code == 0
    before = tree(out)
    breakage(source)

    result = forge("build", "--config", source / "forge.toml", "--out", out)

    assert result.code == 1
    assert f"[{rule}]" in result.err
    assert component in result.err
    assert f"at {location}:" in result.err
    assert tree(out) == before


def test_given_a_bundle_listing_a_hook_when_built_for_surface_without_hook_capability_then_the_missing_capability_is_named(
    tmp_path: Path,
) -> None:
    source = copy_source(tmp_path)
    config = source / "forge.toml"
    text = config.read_text(encoding="utf-8")
    text = text.replace(
        'surfaces = ["claude-code", "codex"]',
        'surfaces = ["gemini-cli"]',
    )
    text = text.replace(
        'agents = ["agents/reviewer.md"]',
        'hooks = ["hooks/guard"]',
    )
    config.write_text(
        text + "\n[surfaces.gemini-cli]\nenabled = true\n", encoding="utf-8"
    )

    result = forge("build", "--config", config, "--out", tmp_path / "out")

    assert result.code == 1
    assert "[surface-capability]" in result.err
    assert "gemini-cli has no hook capability" in result.err
    assert not (tmp_path / "out").exists()


def test_given_a_non_empty_folder_no_build_wrote_when_built_into_then_it_is_refused_untouched(
    tmp_path: Path,
) -> None:
    source = copy_source(tmp_path)
    out = tmp_path / "out"
    out.mkdir()
    (out / "notes.txt").write_text("mine\n", encoding="utf-8")

    result = forge("build", "--config", source / "forge.toml", "--out", out)

    assert result.code == 1
    assert "[out-dir-owned]" in result.err
    assert tree_bytes(out) == {"notes.txt": b"mine\n"}


def test_given_a_bundle_removed_from_forge_toml_when_rebuilt_then_its_earlier_output_is_removed(
    tmp_path: Path,
) -> None:
    source = copy_source(tmp_path)
    out = tmp_path / "out"
    append_config(
        source,
        '[bundles.notes-only]\nskills = ["skills/research-notes"]\nsurfaces = ["claude-code"]\n',
    )
    assert forge("build", "--config", source / "forge.toml", "--out", out).code == 0
    assert (
        out / "claude-code" / "notes-only" / ".claude-plugin" / "plugin.json"
    ).is_file()
    config = source / "forge.toml"
    text = config.read_text(encoding="utf-8")
    config.write_text(text[: text.index("[bundles.notes-only]")], encoding="utf-8")

    result = forge("build", "--config", config, "--out", out)

    assert result.code == 0, result.err
    assert "removed claude-code/notes-only/.claude-plugin/plugin.json" in result.out
    assert not (out / "claude-code" / "notes-only").exists()
    assert tree_bytes(out) == tree_bytes(GOLDEN)
