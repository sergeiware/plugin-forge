"""Standalone tests for hooks rendering, agy guard derivation, and portability reports."""

from __future__ import annotations

import json
from pathlib import Path

from forge_helpers import append_config, copy_source, forge
from plugin_forge.hooks import (
    FAILURE_POLICY_FAIL_CLOSED,
    FAILURE_POLICY_FAIL_OPEN,
    build_portability_report,
    derive_agy_guard_set,
    reconcile_claude_settings,
    render_claude_hook_block,
    render_codex_hooks,
    validate_manifest,
)


def _sample_manifest() -> dict:
    return {
        "_machines": ["linux-workstation", "macos-laptop"],
        "_default_timeout": 60,
        "_codex_only": [
            {
                "name": "codex-turn-end",
                "event": "Stop",
                "target": "codex",
                "machines": "all",
                "codex": {
                    "status": "yes",
                    "command": "python3 scripts/turn_end.py",
                    "timeout": 30,
                },
            }
        ],
        "hooks": [
            {
                "name": "sample-bash-guard",
                "class": "guard",
                "event": "PreToolUse",
                "matcher": "Bash",
                "target": "user",
                "script": "sample-guard.sh",
                "machines": "all",
                "codex": {"status": "yes", "command": "bash sample-guard.sh"},
            },
            {
                "name": "sample-write-guard",
                "class": "guard",
                "event": "PreToolUse",
                "matcher": "Write|Edit",
                "target": "user",
                "script": "write-guard.py",
                "machines": ["linux-workstation"],
                "codex": {"status": "no", "reason": "Write matcher is Claude-only."},
            },
            {
                "name": "excluded-dispatcher",
                "class": "guard",
                "event": "PreToolUse",
                "matcher": "Bash",
                "target": "user",
                "script": "dispatch.sh",
                "machines": "all",
                "codex": {"status": "no", "reason": "Dispatcher is Claude-only."},
            },
            {
                "name": "sample-compact-hook",
                "class": "advisory",
                "event": "PreCompact",
                "target": "user",
                "script": "sample-compact.sh",
                "machines": "all",
                "codex": {"status": "no", "reason": "No PreCompact in Codex."},
            },
            {
                "name": "sample-session-end",
                "class": "advisory",
                "event": "SessionEnd",
                "target": "user",
                "script": "session-end.sh",
                "timeout": 15,
                "machines": "all",
                "codex": {"status": "no", "reason": "No SessionEnd in Codex."},
            },
        ],
    }


def test_reconcile_claude_settings_preserves_unmanaged_and_sets_session_end_budget(
    tmp_path: Path,
) -> None:
    manifest = _sample_manifest()
    validate_manifest(manifest)

    user_settings = tmp_path / "settings.json"
    local_settings = tmp_path / "settings.local.json"
    user_settings.write_text(
        json.dumps(
            {
                "theme": "dark",
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "Bash",
                            "hooks": [{"type": "command", "command": "echo custom"}],
                        }
                    ]
                },
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    report = reconcile_claude_settings(
        "linux-workstation",
        user_settings,
        local_settings,
        "/home/test/.claude/hooks",
        manifest,
        {},
    )
    assert "5 user, 0 project" in report
    data = json.loads(user_settings.read_text(encoding="utf-8"))
    assert data["theme"] == "dark"
    assert data["env"]["CLAUDE_CODE_SESSIONEND_HOOKS_TIMEOUT_MS"] == "15000"
    assert data["hooks"]["PreToolUse"][0]["hooks"][0]["command"] == "echo custom"
    assert "PreCompact" in data["hooks"]


def test_derive_agy_guard_set_records_exclusions_and_policies() -> None:
    manifest = _sample_manifest()
    excluded_bash = {"excluded-dispatcher": "Dispatcher runs guards already delegated."}
    policies = {"sample-bash-guard": FAILURE_POLICY_FAIL_CLOSED}

    derived = derive_agy_guard_set(
        manifest,
        excluded_bash=excluded_bash,
        failure_policies=policies,
        machine="linux-workstation",
    )
    assert [g.name for g in derived.bash_guards] == ["sample-bash-guard"]
    assert derived.bash_guards[0].failure_policy == FAILURE_POLICY_FAIL_CLOSED
    assert [g.name for g in derived.write_guards] == ["sample-write-guard"]
    assert derived.write_guards[0].failure_policy == FAILURE_POLICY_FAIL_OPEN
    assert [e.name for e in derived.excluded_bash] == ["excluded-dispatcher"]
    assert derived.excluded_bash[0].reason == excluded_bash["excluded-dispatcher"]

    macos_laptop = derive_agy_guard_set(
        manifest, excluded_bash=excluded_bash, machine="macos-laptop"
    )
    assert macos_laptop.write_guards == ()


def test_portability_report_names_every_unmapped_event() -> None:
    manifest = _sample_manifest()
    total = len(manifest["hooks"])

    claude_report = build_portability_report(
        manifest,
        "claude-code",
        machine="all",
        target="user",
        capability_states={},
    )
    assert len(claude_report.mapped) + len(claude_report.excluded) == total
    assert claude_report.unmapped == ()
    assert [e.name for e in claude_report.excluded] == ["sample-write-guard"]
    assert "scoped to machines" in claude_report.excluded[0].reason

    agy_report = build_portability_report(
        manifest,
        "agy",
        excluded={"excluded-dispatcher": "Dispatcher is Claude-only."},
    )
    assert (
        len(agy_report.mapped) + len(agy_report.excluded) + len(agy_report.unmapped)
        == total
    )
    assert {e.event for e in agy_report.unmapped} == {"PreCompact", "SessionEnd"}
    for entry in agy_report.unmapped:
        assert "has no equivalent on surface 'agy'" in entry.reason

    gemini_report = build_portability_report(manifest, "gemini-cli")
    assert gemini_report.mapped == ()
    assert len(gemini_report.unmapped) == total


def test_codex_hooks_render_emits_declared_rows() -> None:
    rendered = render_codex_hooks(_sample_manifest())
    assert set(rendered["hooks"]) == {"PreToolUse", "Stop"}


def test_plugin_forge_build_emits_hooks_and_portability_report_for_claude_and_agy(
    tmp_path: Path,
) -> None:
    source = copy_source(tmp_path / "src")
    mini_manifest = _sample_manifest()
    hooks_path = source / "hooks" / "hooks-manifest.json"
    hooks_path.parent.mkdir(parents=True, exist_ok=True)
    hooks_path.write_text(json.dumps(mini_manifest, indent=2) + "\n", encoding="utf-8")

    cfg = source / "forge.toml"
    text = cfg.read_text(encoding="utf-8")
    text = text.replace(
        'surfaces = ["claude-code", "codex"]',
        'surfaces = ["claude-code", "agy"]',
    )
    text = text.replace(
        'agents = ["agents/reviewer.md"]',
        'hooks = ["hooks/hooks-manifest.json"]',
    )
    cfg.write_text(text, encoding="utf-8")
    append_config(source, "[surfaces.agy]\nenabled = true\n")

    out = tmp_path / "out"
    res = forge(
        "build",
        "--config",
        cfg,
        "--out",
        out,
        "--surface",
        "claude-code",
        "--surface",
        "agy",
    )
    assert res.code == 0, res.err

    claude_hooks = json.loads(
        (out / "claude-code/research-tools/hooks/settings-hooks.json").read_text(
            encoding="utf-8"
        )
    )
    assert "PreToolUse" in claude_hooks["hooks"]
    assert "PreCompact" in claude_hooks["hooks"]

    agy_guards = json.loads(
        (out / "agy/research-tools/hooks/agy-guards.json").read_text(encoding="utf-8")
    )
    assert [g["name"] for g in agy_guards["bash_guards"]] == [
        "sample-bash-guard",
        "excluded-dispatcher",
    ]

    agy_report = json.loads(
        (out / "agy/research-tools/hooks/portability-report.json").read_text(
            encoding="utf-8"
        )
    )
    assert {e["event"] for e in agy_report["unmapped"]} == {"PreCompact", "SessionEnd"}

    direct_block = render_claude_hook_block(
        {}, mini_manifest, "all", "user", "${CLAUDE_PLUGIN_ROOT}/hooks"
    )
    assert claude_hooks["hooks"] == direct_block
