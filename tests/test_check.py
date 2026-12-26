"""check names every path that differs from a fresh build and writes nothing."""

from __future__ import annotations

from pathlib import Path

from forge_helpers import copy_source, forge, tree


def test_given_an_output_that_differs_from_a_fresh_build_when_checked_then_it_exits_nonzero_names_each_path_and_writes_nothing(
    tmp_path: Path,
) -> None:
    source = copy_source(tmp_path)
    out = tmp_path / "out"
    assert forge("build", "--config", source / "forge.toml", "--out", out).code == 0
    plugin = out / "claude-code" / "research-tools"
    (plugin / "skills" / "summarize" / "SKILL.md").write_text(
        "edited\n", encoding="utf-8"
    )
    (plugin / "agents" / "reviewer.md").unlink()
    (plugin / "stray.txt").write_text("not built\n", encoding="utf-8")
    out_before, source_before = tree(out), tree(source)

    result = forge("check", "--config", source / "forge.toml", "--against", out)

    assert result.code == 1
    assert (
        "differs: claude-code/research-tools/skills/summarize/SKILL.md: content differs"
        in result.out
    )
    assert (
        "differs: claude-code/research-tools/agents/reviewer.md: missing" in result.out
    )
    assert (
        "differs: claude-code/research-tools/stray.txt: not produced by the build"
        in result.out
    )
    assert "3 paths differ" in result.out
    assert tree(out) == out_before
    assert tree(source) == source_before


def test_given_an_output_from_the_same_source_when_checked_then_it_exits_zero_and_writes_nothing(
    tmp_path: Path,
) -> None:
    source = copy_source(tmp_path)
    out = tmp_path / "out"
    assert forge("build", "--config", source / "forge.toml", "--out", out).code == 0
    before = tree(out)

    result = forge("check", "--config", source / "forge.toml", "--against", out)

    assert result.code == 0, result.out + result.err
    assert "matches a fresh build of claude-code/research-tools" in result.out
    assert tree(out) == before


def test_given_an_empty_folder_when_checked_then_every_built_path_is_named_missing_and_none_is_created(
    tmp_path: Path,
) -> None:
    source = copy_source(tmp_path)
    against = tmp_path / "empty"
    against.mkdir()

    result = forge("check", "--config", source / "forge.toml", "--against", against)

    assert result.code == 1
    assert "differs: plugin-forge-build.json: missing" in result.out
    assert "differs: claude-code/research-tools/.mcp.json: missing" in result.out
    assert list(against.iterdir()) == []
