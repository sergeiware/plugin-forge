"""Standalone unit tests for plugin_forge.layered skill and role compilation."""

from __future__ import annotations

from pathlib import Path

import pytest

from plugin_forge import layered


def test_compile_skill_applies_append_prepend_replace_overlays(tmp_path: Path) -> None:
    skill_dir = tmp_path / "skills" / "demo"
    skill_dir.mkdir(parents=True)
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text(
        "---\nname: demo\ndescription: Demo skill\n---\n\nBase body line.\n",
        encoding="utf-8",
    )
    overlays = tmp_path / "overlays"
    for client, mode, text in (
        ("agy", "append", "Appended for agy."),
        ("codex", "prepend", "Prepended for codex."),
        ("pi", "replace", "Replaced for pi."),
    ):
        cdir = overlays / client
        cdir.mkdir(parents=True)
        (cdir / "demo.md").write_text(
            f"---\nmode: {mode}\n---\n\n{text}\n", encoding="utf-8"
        )

    agy_out = layered.compile_skill(skill_md, "agy", overlays_dir=overlays)
    assert agy_out.overlay_applied is True
    assert agy_out.content.index("Base body line.") < agy_out.content.index(
        "Appended for agy."
    )

    codex_out = layered.compile_skill(skill_md, "codex", overlays_dir=overlays)
    assert codex_out.overlay_applied is True
    assert codex_out.content.index("Prepended for codex.") < codex_out.content.index(
        "Base body line."
    )

    pi_out = layered.compile_skill(skill_md, "pi", overlays_dir=overlays)
    assert pi_out.overlay_applied is True
    assert "Base body line." not in pi_out.content
    assert "Replaced for pi." in pi_out.content

    claude_out = layered.compile_skill(skill_md, "claude", overlays_dir=overlays)
    assert claude_out.overlay_applied is False
    assert "Base body line." in claude_out.content


def test_compile_role_profile_maps_tools_and_emits_banner(tmp_path: Path) -> None:
    role_md = tmp_path / "researcher.md"
    role_md.write_text(
        "---\nname: researcher\ndescription: Research role\n"
        "model: sonnet\ntools: Read, Bash, AskUserQuestion\n---\n\nBody.\n",
        encoding="utf-8",
    )
    agy_role = layered.compile_role_profile(role_md, "agy")
    assert (
        "<!-- Generated for Antigravity CLI (agy) from agents/researcher.md. -->"
        in (agy_role.content)
    )
    assert "  - read_file" in agy_role.content
    assert "  - run_command" in agy_role.content
    assert "tool:AskUserQuestion" in agy_role.warnings
    assert "model: inherit" in agy_role.content


def test_resolve_client_spec_refuses_unknown_client() -> None:
    with pytest.raises(ValueError, match="unknown client"):
        layered.resolve_client_spec("nonexistent")


def test_write_compiled_skills_and_roles_prunes_stale_and_preserves_unmanaged(
    tmp_path: Path,
) -> None:
    skills_src = tmp_path / "src_skills"
    (skills_src / "alpha").mkdir(parents=True)
    (skills_src / "alpha" / "SKILL.md").write_text(
        "---\nname: alpha\ndescription: Alpha\n---\n\nAlpha.\n", encoding="utf-8"
    )
    dest_skills = tmp_path / "dest_skills"
    (dest_skills / "user-custom").mkdir(parents=True)
    (dest_skills / "user-custom" / "SKILL.md").write_text("mine\n", encoding="utf-8")

    compiled = layered.compile_skills_directory(skills_src, "codex")
    assert layered.write_compiled_skills(compiled, dest_skills) == ["alpha"]
    assert (dest_skills / "user-custom" / "SKILL.md").read_text(
        encoding="utf-8"
    ) == "mine\n"
    assert layered.write_compiled_skills({}, dest_skills) == []
    assert not (dest_skills / "alpha").exists()
