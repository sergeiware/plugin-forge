"""Standalone tests for plugin_forge.context."""

from __future__ import annotations

from pathlib import Path

import pytest
from plugin_forge.context import (
    DO_NOT_EDIT,
    ContextIdentityError,
    ContextSizeBudget,
    ContextSizeError,
    ContextValidationError,
    RenderPart,
    assemble,
    check_context_size_budgets,
    client_segments,
    compile_context_outputs,
    module_list,
    output_clients,
    overlay_sources,
    resolve_static_targets,
    select_feature_modules,
    select_for_output,
    static_fingerprint_inputs,
    strip_tier_markers,
    write_if_changed,
    write_tree_if_changed,
)


def test_client_segments_output_clients_and_select_for_output() -> None:
    text = "\n".join(
        [
            "Shared line",
            "<!-- client: claude; reason: Claude tool name -->",
            "Claude only",
            "<!-- /client -->",
            "<!-- client: agents; reason: Codex and agy wording -->",
            "Agents only",
            "<!-- /client -->",
            "<!-- parity-exception: intentional note -->",
            "Tail line",
        ]
    )
    segments = client_segments(text, "base.md")
    assert len(segments) == 4
    assert output_clients("AGENTS.md") == frozenset({"codex"})
    assert output_clients("CLAUDE.linux-workstation.md") == frozenset({"claude"})
    assert output_clients("AGENTS.linux-workstation.md") == frozenset({"codex"})
    assert output_clients("GEMINI.linux-workstation.md") == frozenset({"agy"})

    claude_text = select_for_output(text, "base.md", "CLAUDE.linux-workstation.md")
    assert "Claude only" in claude_text
    assert "Agents only" not in claude_text
    assert "parity-exception" not in claude_text

    gemini_text = select_for_output(text, "base.md", "GEMINI.linux-workstation.md")
    assert "Agents only" in gemini_text
    assert "Claude only" not in gemini_text

    with pytest.raises(ContextValidationError, match="unknown client"):
        client_segments(
            "<!-- client: nope; reason: bad -->\nx\n<!-- /client -->", "a.md"
        )
    with pytest.raises(ContextValidationError, match="not closed"):
        client_segments("<!-- client: claude; reason: unclosed -->\nx", "a.md")
    with pytest.raises(ContextValidationError, match="must carry its reason"):
        client_segments("<!-- client: claude -->\nx\n<!-- /client -->", "a.md")


def test_strip_tier_markers_assemble_and_write_if_changed(tmp_path: Path) -> None:
    raw = "<!-- [STABLE] -->\nHello\n\n\n<!-- [VOLATILE] -->\nWorld"
    assert strip_tier_markers(raw) == "\nHello\n\nWorld"
    built = assemble(["Part A\n", "<!-- [STABLE] -->\nPart B\n"])
    assert built == DO_NOT_EDIT + "Part A\n\nPart B\n"

    dest = tmp_path / "out.md"
    assert write_if_changed(dest, built) is True
    mtime = dest.stat().st_mtime_ns
    assert write_if_changed(dest, built) is False
    assert dest.stat().st_mtime_ns == mtime

    with pytest.raises(ContextValidationError, match="changed during compilation"):
        write_if_changed(dest, "new", expected=b"stale")

    tree_root = tmp_path / "tree"
    assert write_tree_if_changed(tree_root, ("sub",), {"sub/a.txt": b"hi"}) is True
    assert write_tree_if_changed(tree_root, ("sub",), {"sub/a.txt": b"hi"}) is False


def test_module_list_overlay_sources_and_feature_modules() -> None:
    assert module_list(["a.md", "b.md"], "m") == [Path("a.md"), Path("b.md")]
    assert overlay_sources({"overlay_from": {"codex": "claude"}}) == {"codex": "claude"}
    with pytest.raises(ContextValidationError, match="both must be known agents"):
        overlay_sources({"overlay_from": {"codex": "bogus"}})
    with pytest.raises(ContextValidationError, match="both set"):
        overlay_sources({"overlay_from": {"codex": "claude"}, "overlay": {"codex": {}}})

    selected = select_feature_modules(
        {"jira": {"claude": ["jira-claude.md"], "codex": ["jira-codex.md"]}},
        "linux-workstation",
        "claude",
        is_enabled=lambda machine, skill: (
            machine == "linux-workstation" and skill == "jira"
        ),
    )
    assert selected == [Path("jira-claude.md")]


def test_resolve_static_targets_and_fingerprint_inputs(tmp_path: Path) -> None:
    (tmp_path / "file.txt").write_bytes(b"hello")
    rules = tmp_path / "rules"
    rules.mkdir()
    (rules / "a.md").write_bytes(b"rule a")

    static = resolve_static_targets(
        tmp_path,
        [
            {"output": "file.txt", "source": "file.txt"},
            {"output": "rules", "source": "rules"},
        ],
    )
    assert Path("file.txt") in static.consumed_paths()
    assert Path("rules/a.md") in static.consumed_paths()
    fp = static_fingerprint_inputs(static, {"file.txt": 0o755})
    assert "static_targets" in fp
    assert "static_modes" in fp
    assert "static_tree_dirs" in fp

    with pytest.raises(ContextIdentityError, match="escapes config root"):
        resolve_static_targets(tmp_path, [{"output": "x", "source": "../outside"}])


def test_compile_context_outputs_refuses_when_size_budget_exceeded() -> None:
    parts = {
        "CLAUDE.linux-workstation.md": [
            RenderPart("base", "base.md", "line1\nline2\nline3\n")
        ],
        "AGENTS.md": [RenderPart("base", "base.md", "ok\n")],
    }
    outputs, _ = compile_context_outputs(parts)
    check_context_size_budgets(outputs, ContextSizeBudget(max_lines=20, max_bytes=2048))

    with pytest.raises(ContextSizeError) as exc_lines:
        compile_context_outputs(parts, budget=ContextSizeBudget(max_lines=3))
    assert any(
        v.output == "CLAUDE.linux-workstation.md" and v.metric == "lines"
        for v in exc_lines.value.violations
    )

    with pytest.raises(ContextSizeError) as exc_bytes:
        compile_context_outputs(
            parts, budget=ContextSizeBudget(per_output_max_bytes={"AGENTS.md": 10})
        )
    assert any(
        v.output == "AGENTS.md" and v.metric == "bytes"
        for v in exc_bytes.value.violations
    )
