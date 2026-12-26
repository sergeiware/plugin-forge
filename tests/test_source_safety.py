"""Unsafe paths refuse before any open; drift fails; hosted targets need admission."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
from forge_helpers import (
    ADMISSION_GROUP,
    SURFACES_GROUP,
    append_config,
    copy_source,
    forge,
    install_distribution,
    opened_files,
    tree,
    under,
)

SURFACES = ("forge_test_surfaces",)


def _outside(tmp_path: Path) -> Path:
    outside = tmp_path / "outside"
    (outside / "stolen").mkdir(parents=True)
    (outside / "stolen" / "SKILL.md").write_text(
        "---\nname: stolen\ndescription: private bytes\n---\n\nPrivate.\n",
        encoding="utf-8",
    )
    (outside / "secret.txt").write_text("private\n", encoding="utf-8")
    return outside.resolve()


def _use_skill(source: Path, path: str) -> None:
    config = source / "forge.toml"
    config.write_text(
        config.read_text(encoding="utf-8").replace(
            '"skills/summarize"]', f'"skills/summarize", "{path}"]'
        ),
        encoding="utf-8",
    )


def _parent_path(source: Path, outside: Path) -> tuple[str, str]:
    _use_skill(source, "../outside/stolen")
    return "../outside/stolen", "path-no-parent"


def _absolute_path(source: Path, outside: Path) -> tuple[str, str]:
    _use_skill(source, str(outside / "stolen"))
    return str(outside / "stolen"), "path-relative"


def _linked_skill(source: Path, outside: Path) -> tuple[str, str]:
    (source / "skills" / "stolen").symlink_to(
        outside / "stolen", target_is_directory=True
    )
    _use_skill(source, "skills/stolen")
    return "skills/stolen", "path-no-symlink"


def _linked_parent(source: Path, outside: Path) -> tuple[str, str]:
    (source / "linked").symlink_to(outside, target_is_directory=True)
    _use_skill(source, "linked/stolen")
    return "linked", "path-no-symlink"


def _linked_file(source: Path, outside: Path) -> tuple[str, str]:
    (source / "skills" / "summarize" / "secret.txt").symlink_to(outside / "secret.txt")
    return "skills/summarize/secret.txt", "path-no-symlink"


def _linked_overlay(source: Path, outside: Path) -> tuple[str, str]:
    overlays = source / "skills" / "summarize" / "overlays"
    overlays.mkdir()
    (overlays / "claude-code.md").symlink_to(outside / "secret.txt")
    return "skills/summarize/overlays/claude-code.md", "path-no-symlink"


def _private_overlay_link(source: Path, outside: Path) -> tuple[str, str]:
    private = source / "private" / "claude-code" / "skills"
    private.mkdir(parents=True)
    (private / "summarize.md").symlink_to(outside / "secret.txt")
    config = source / "forge.toml"
    config.write_text(
        config.read_text(encoding="utf-8").replace(
            'source_root = "."', 'source_root = "."\noverlay_dir = "private"'
        ),
        encoding="utf-8",
    )
    return "claude-code/skills/summarize.md", "path-no-symlink"


def _fifo(source: Path, outside: Path) -> tuple[str, str]:
    os.mkfifo(source / "skills" / "summarize" / "pipe")
    return "skills/summarize/pipe", "path-regular-file"


@pytest.mark.parametrize(
    "arrange",
    [
        pytest.param(_parent_path, id="dot-dot"),
        pytest.param(_absolute_path, id="absolute"),
        pytest.param(_linked_skill, id="symlinked-skill-folder"),
        pytest.param(_linked_parent, id="symlink-above-the-skill"),
        pytest.param(_linked_file, id="symlinked-file-in-a-skill"),
        pytest.param(_linked_overlay, id="symlinked-overlay"),
        pytest.param(_private_overlay_link, id="symlinked-private-overlay"),
        pytest.param(_fifo, id="fifo"),
    ],
)
def test_given_an_unsafe_source_or_overlay_path_when_built_then_it_refuses_before_opening_it_and_names_path_and_rule(
    tmp_path: Path, arrange
) -> None:
    source = copy_source(tmp_path)
    outside = _outside(tmp_path)
    named, rule = arrange(source, outside)
    out = tmp_path / "out"

    with opened_files() as opened:
        result = forge("build", "--config", source / "forge.toml", "--out", out)

    assert result.code == 1
    assert f"[{rule}]" in result.err
    assert named in result.err
    assert under(opened, outside) == []
    assert [path for path in opened if path.endswith(os.sep + "pipe")] == []
    assert not out.exists()


def test_given_two_source_paths_that_differ_only_by_case_when_built_then_it_refuses_and_names_both(
    tmp_path: Path,
) -> None:
    source = copy_source(tmp_path)
    folder = source / "skills" / "summarize"
    (folder / "notes.md").write_text("lower\n", encoding="utf-8")
    (folder / "Notes.md").write_text("upper\n", encoding="utf-8")
    if len(list(folder.glob("*otes.md"))) != 2:
        pytest.skip("this filesystem folds case, so the two names cannot coexist")

    result = forge(
        "build", "--config", source / "forge.toml", "--out", tmp_path / "out"
    )

    assert result.code == 1
    assert "[path-case-collision]" in result.err
    assert "skills/summarize/Notes.md" in result.err
    assert "skills/summarize/notes.md" in result.err


def test_given_a_source_file_that_changes_during_the_build_when_built_then_it_fails_naming_the_file_and_leaves_the_output(
    tmp_path: Path, site
) -> None:
    install_distribution(
        site.path,
        "forge-test-surfaces",
        [(SURFACES_GROUP, "mutating-surface", "forge_test_surfaces:mutating")],
        SURFACES,
    )
    site.activate()
    source = copy_source(tmp_path)
    out = tmp_path / "out"
    assert forge("build", "--config", source / "forge.toml", "--out", out).code == 0
    before = tree(out)
    append_config(
        source,
        '[surfaces.mutating-surface]\n\n[bundles.notes-only]\nskills = ["skills/research-notes"]\n'
        'surfaces = ["claude-code", "mutating-surface"]\n',
    )

    result = forge("build", "--config", source / "forge.toml", "--out", out)

    assert result.code == 1
    assert "[source-unchanged-during-build]" in result.err
    assert "skills/research-notes/SKILL.md changed while the build ran" in result.err
    assert tree(out) == before


def _hosted_bundle(source: Path, surface: str) -> Path:
    private = source / "skills" / "hosted-only"
    private.mkdir()
    (private / "SKILL.md").write_text(
        "---\nname: hosted-only\ndescription: A skill bound for a hosted surface.\n---\n\nBody.\n",
        encoding="utf-8",
    )
    (private / "data.txt").write_text("hosted bytes\n", encoding="utf-8")
    append_config(
        source,
        f'[surfaces.{surface}]\n\n[bundles.hosted-tools]\nskills = ["skills/hosted-only"]\n'
        f'surfaces = ["{surface}"]\n',
    )
    return private


def test_given_a_hosted_target_and_no_admission_policy_when_built_then_that_target_is_refused_with_the_capability_named_and_the_rest_build(
    tmp_path: Path, site
) -> None:
    install_distribution(
        site.path,
        "forge-test-surfaces",
        [(SURFACES_GROUP, "hosted-surface", "forge_test_surfaces:hosted")],
        SURFACES,
    )
    site.activate()
    source = copy_source(tmp_path)
    _hosted_bundle(source, "hosted-surface")
    out = tmp_path / "out"

    result = forge("build", "--config", source / "forge.toml", "--out", out)

    assert result.code == 3
    assert "[admission-policy-registered]" in result.err
    assert f"no admission policy is registered in {ADMISSION_GROUP}" in result.err
    assert "hosted-surface" in result.err
    assert "built claude-code/research-tools" in result.out
    assert (
        out / "claude-code" / "research-tools" / ".claude-plugin" / "plugin.json"
    ).is_file()
    assert not (out / "hosted-surface").exists()


def test_given_an_admission_policy_that_denies_a_hosted_selection_when_built_then_no_file_of_that_bundle_is_opened(
    tmp_path: Path, site
) -> None:
    install_distribution(
        site.path,
        "forge-test-surfaces",
        [(SURFACES_GROUP, "hosted-surface", "forge_test_surfaces:hosted")],
        SURFACES,
    )
    install_distribution(
        site.path,
        "forge-test-policies",
        [(ADMISSION_GROUP, "deny", "forge_test_policies:deny")],
        ("forge_test_policies",),
    )
    site.activate()
    source = copy_source(tmp_path)
    private = _hosted_bundle(source, "hosted-surface")
    out = tmp_path / "out"

    with opened_files() as opened:
        result = forge("build", "--config", source / "forge.toml", "--out", out)

    seen = sys.modules["forge_test_policies"].SEEN
    assert result.code == 3
    assert "[test-policy-denied]" in result.err
    assert under(opened, private) == []
    assert [entry[0] for entry in seen] == ["selection"]
    selection = seen[0][1]
    assert selection.surface == "hosted-surface"
    assert [str(path) for path in selection.paths] == ["skills/hosted-only"]
    assert selection.components == ("skill:skills/hosted-only",)
    assert not (out / "hosted-surface").exists()
    assert (out / "claude-code" / "research-tools").is_dir()


def test_given_an_adapter_that_owns_input_admission_when_built_then_no_bundle_file_is_opened_and_emit_from_reader_gets_an_unopened_reader(
    tmp_path: Path, site
) -> None:
    install_distribution(
        site.path,
        "forge-test-surfaces",
        [(SURFACES_GROUP, "reader-surface", "forge_test_surfaces:reader_owner")],
        SURFACES,
    )
    site.activate()
    source = copy_source(tmp_path)
    private = _hosted_bundle(source, "reader-surface")
    out = tmp_path / "out"

    with opened_files() as opened:
        result = forge("build", "--config", source / "forge.toml", "--out", out)

    calls = sys.modules["forge_test_surfaces"].CALLS
    assert result.code == 0, result.err
    assert under(opened, private) == []
    assert [call[:3] for call in calls] == [
        ("emit_from_reader", "reader-surface", "hosted-tools")
    ]
    reader, reference = calls[0][3], calls[0][4]
    assert type(reader).__name__ == "SourceReader"
    assert sorted(vars(reader)) == ["paths", "revision", "root"]
    assert reader.root == source
    assert [str(path) for path in reader.paths] == ["skills/hosted-only"]
    assert reference.name == "hosted-tools"
    emitted = json.loads(
        (out / "reader-surface" / "hosted-tools" / "selection.json").read_text()
    )
    assert emitted["revision"] == reader.revision
    assert emitted["selection"] == reference.selection_digest
