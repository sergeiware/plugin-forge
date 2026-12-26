"""Tests for the install layer: receipts, idempotency, rollback, locking, and crash recovery."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest
from forge_helpers import append_config, copy_source, forge
from plugin_forge.errors import ForgeError
from plugin_forge.install import (
    GENERATIONS_DIR,
    JOURNAL_FILE,
    STATE_FILE,
    _state_lock,
    install_generation,
    rollback_generation,
)


def _build_gen(
    source: Path, out: Path, surfaces: tuple[str, ...] = ("claude-code",)
) -> Path:
    args = ["build", "--config", source / "forge.toml", "--out", out]
    for surface in surfaces:
        args += ["--surface", surface]
    res = forge(*args)
    assert res.code == 0, res.err
    return out


def _enable_codex_and_pi(source: Path) -> None:
    cfg = source / "forge.toml"
    text = cfg.read_text(encoding="utf-8")
    text = text.replace(
        'surfaces = ["claude-code", "codex"]',
        'surfaces = ["claude-code", "codex", "pi"]',
    )
    text = text.replace(
        "[surfaces.codex]\nenabled = false", "[surfaces.codex]\nenabled = true"
    )
    text = text.replace('agents = ["agents/reviewer.md"]\n', "")
    cfg.write_text(text, encoding="utf-8")
    append_config(source, "[surfaces.pi]\nenabled = true\n")


def test_double_install_preserves_bytes_and_mtime(tmp_path: Path) -> None:
    source = copy_source(tmp_path / "src")
    gen = _build_gen(source, tmp_path / "gen1")
    target = tmp_path / "target"
    state = tmp_path / "state"

    first = install_generation(gen, target, state)
    assert first.written
    mtimes_before = {
        p.relative_to(target).as_posix(): p.stat().st_mtime_ns
        for p in target.rglob("*")
        if p.is_file()
    }
    bytes_before = {
        p.relative_to(target).as_posix(): p.read_bytes()
        for p in target.rglob("*")
        if p.is_file()
    }

    second = install_generation(gen, target, state)
    assert second.written == ()
    assert second.removed == ()
    assert second.unchanged == len(bytes_before)

    mtimes_after = {
        p.relative_to(target).as_posix(): p.stat().st_mtime_ns
        for p in target.rglob("*")
        if p.is_file()
    }
    bytes_after = {
        p.relative_to(target).as_posix(): p.read_bytes()
        for p in target.rglob("*")
        if p.is_file()
    }
    assert mtimes_after == mtimes_before
    assert bytes_after == bytes_before


def test_unowned_or_drifted_target_is_refused_before_any_write(tmp_path: Path) -> None:
    source = copy_source(tmp_path / "src")
    gen = _build_gen(source, tmp_path / "gen1")
    target = tmp_path / "target"
    state = tmp_path / "state"

    unowned = target / "claude-code/research-tools/README.md"
    unowned.parent.mkdir(parents=True, exist_ok=True)
    unowned.write_text("user owned\n", encoding="utf-8")

    with pytest.raises(ForgeError) as exc_unowned:
        install_generation(gen, target, state)
    assert any(
        d.rule == "install-unowned-target" for d in exc_unowned.value.diagnostics
    )
    assert unowned.read_text(encoding="utf-8") == "user owned\n"
    assert not (
        target / "claude-code/research-tools/.claude-plugin/plugin.json"
    ).exists()

    unowned.unlink()
    install_generation(gen, target, state)

    skill = target / "claude-code/research-tools/skills/summarize/SKILL.md"
    skill.write_text("drifted local edit\n", encoding="utf-8")

    with pytest.raises(ForgeError) as exc_drifted:
        install_generation(gen, target, state)
    assert any(
        d.rule == "install-target-drifted" for d in exc_drifted.value.diagnostics
    )
    assert skill.read_text(encoding="utf-8") == "drifted local edit\n"


def test_rollback_restores_first_generation_and_refuses_without_previous_or_on_drift(
    tmp_path: Path,
) -> None:
    source = copy_source(tmp_path / "src")
    gen1 = _build_gen(source, tmp_path / "gen1")
    target = tmp_path / "target"
    state = tmp_path / "state"

    r1 = install_generation(gen1, target, state)
    with pytest.raises(ForgeError) as exc_no_prev:
        rollback_generation(state)
    assert exc_no_prev.value.diagnostics[0].rule == "rollback-no-previous"

    skill_src = source / "skills/summarize/SKILL.md"
    original_skill_bytes = (
        target / "claude-code/research-tools/skills/summarize/SKILL.md"
    ).read_bytes()
    skill_src.write_text(
        skill_src.read_text(encoding="utf-8") + "\nSecond generation note.\n",
        encoding="utf-8",
    )
    gen2 = _build_gen(source, tmp_path / "gen2")
    r2 = install_generation(gen2, target, state)
    assert r2.generation != r1.generation
    assert (
        b"Second generation note."
        in (
            target / "claude-code/research-tools/skills/summarize/SKILL.md"
        ).read_bytes()
    )

    target_skill = target / "claude-code/research-tools/skills/summarize/SKILL.md"
    saved_v2 = target_skill.read_bytes()
    target_skill.write_bytes(b"manual drift\n")
    with pytest.raises(ForgeError) as exc_drift:
        rollback_generation(state)
    assert exc_drift.value.diagnostics[0].rule == "rollback-target-drifted"
    assert target_skill.read_bytes() == b"manual drift\n"

    target_skill.write_bytes(saved_v2)
    rb = rollback_generation(state)
    assert rb.generation == r1.generation
    assert rb.previous == r2.generation
    assert target_skill.read_bytes() == original_skill_bytes

    state_data = json.loads((state / STATE_FILE).read_text(encoding="utf-8"))
    assert state_data["current"] == r1.generation
    assert state_data["previous"] == r2.generation


def test_interrupted_journal_is_finished_by_next_install_or_rollback(
    tmp_path: Path,
) -> None:
    source = copy_source(tmp_path / "src")
    gen1 = _build_gen(source, tmp_path / "gen1")
    target = tmp_path / "target"
    state = tmp_path / "state"
    r1 = install_generation(gen1, target, state)
    old_skill_bytes = (
        target / "claude-code/research-tools/skills/summarize/SKILL.md"
    ).read_bytes()

    skill_src = source / "skills/summarize/SKILL.md"
    skill_src.write_text(
        skill_src.read_text(encoding="utf-8") + "\nGeneration two.\n",
        encoding="utf-8",
    )
    gen2 = _build_gen(source, tmp_path / "gen2")
    r2 = install_generation(gen2, target, state)

    state_data = json.loads((state / STATE_FILE).read_text(encoding="utf-8"))
    key = "claude-code/research-tools/skills/summarize/SKILL.md"
    (state / JOURNAL_FILE).write_text(
        json.dumps(
            {
                "op": "install",
                "target_generation": r2.generation,
                "previous_generation": r1.generation,
                "target_root": str(target),
                "removed": [],
                "old_digests": {key: hashlib.sha256(old_skill_bytes).hexdigest()},
                "new_digests": {
                    rel: rec["digest"] for rel, rec in state_data["receipts"].items()
                },
                "receipts": state_data["receipts"],
            }
        ),
        encoding="utf-8",
    )
    target_skill = target / key
    target_skill.write_bytes(old_skill_bytes)

    recovered = install_generation(gen2, target, state)
    assert recovered.recovered_journal is True
    assert not (state / JOURNAL_FILE).exists()
    assert b"Generation two." in target_skill.read_bytes()


def test_mid_apply_write_failure_restores_previous_generation(tmp_path: Path) -> None:
    source = copy_source(tmp_path / "src")
    gen1 = _build_gen(source, tmp_path / "gen1")
    target = tmp_path / "target"
    state = tmp_path / "state"
    install_generation(gen1, target, state)

    before = {
        p.relative_to(target).as_posix(): p.read_bytes()
        for p in target.rglob("*")
        if p.is_file()
    }
    for rel in ("skills/summarize/SKILL.md", "skills/research-notes/SKILL.md"):
        p = source / rel
        p.write_text(p.read_text(encoding="utf-8") + "\nGen 2.\n", encoding="utf-8")
    gen2 = _build_gen(source, tmp_path / "gen2")

    calls = 0

    def flaky_writer(dest: Path, data: bytes, executable: bool) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("simulated disk full")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)

    with pytest.raises(ForgeError) as exc_fail:
        install_generation(gen2, target, state, writer=flaky_writer)
    assert exc_fail.value.diagnostics[0].rule == "install-write-failed"
    assert not (state / JOURNAL_FILE).exists()
    after = {
        p.relative_to(target).as_posix(): p.read_bytes()
        for p in target.rglob("*")
        if p.is_file()
    }
    assert after == before


def test_cli_install_dry_run_list_generations_and_rollback(tmp_path: Path) -> None:
    source = copy_source(tmp_path / "src")
    gen1 = _build_gen(source, tmp_path / "gen1")
    target = tmp_path / "target"
    state = tmp_path / "state"

    dry = forge(
        "install",
        "--generation",
        gen1,
        "--target",
        target,
        "--state",
        state,
        "--dry-run",
    )
    assert dry.code == 0, dry.err
    assert not target.exists()

    live = forge("install", "--generation", gen1, "--target", target, "--state", state)
    assert live.code == 0, live.err

    skill_src = source / "skills/summarize/SKILL.md"
    skill_src.write_text(
        skill_src.read_text(encoding="utf-8") + "\nV2.\n", encoding="utf-8"
    )
    gen2 = _build_gen(source, tmp_path / "gen2")
    live2 = forge("install", "--generation", gen2, "--target", target, "--state", state)
    assert live2.code == 0, live2.err

    listed = forge("list", "generations", "--state", state)
    assert listed.code == 0, listed.err
    assert "current" in listed.out
    assert "previous" in listed.out

    rb = forge("rollback", "--state", state)
    assert rb.code == 0, rb.err
    assert "rolled back to" in rb.out


def test_point1_surface_scoped_install_preserves_other_surfaces_and_receipts(
    tmp_path: Path,
) -> None:
    source = copy_source(tmp_path / "src")
    _enable_codex_and_pi(source)
    gen1 = _build_gen(source, tmp_path / "gen1", ("claude-code", "codex", "pi"))
    target = tmp_path / "target"
    state = tmp_path / "state"

    install_generation(gen1, target, state)
    assert (target / "claude-code/research-tools/README.md").is_file()
    assert (target / "codex/research-tools/plugin.json").is_file()
    assert (target / "pi/research-tools/package.json").is_file()

    skill_src = source / "skills/summarize/SKILL.md"
    skill_src.write_text(
        skill_src.read_text(encoding="utf-8") + "\nPi update.\n", encoding="utf-8"
    )
    gen2 = _build_gen(source, tmp_path / "gen2", ("claude-code", "codex", "pi"))
    res = install_generation(gen2, target, state, surfaces=("pi",))
    assert res.removed == ()
    assert (target / "claude-code/research-tools/README.md").is_file()
    assert (target / "codex/research-tools/plugin.json").is_file()
    assert (
        b"Pi update."
        in (target / "pi/research-tools/skills/summarize/SKILL.md").read_bytes()
    )
    assert (
        b"Pi update."
        not in (target / "codex/research-tools/skills/summarize/SKILL.md").read_bytes()
    )
    state_data = json.loads((state / STATE_FILE).read_text(encoding="utf-8"))
    assert "codex/research-tools/plugin.json" in state_data["receipts"]
    assert "claude-code/research-tools/README.md" in state_data["receipts"]


def test_point2_different_target_with_same_state_is_refused(tmp_path: Path) -> None:
    source = copy_source(tmp_path / "src")
    gen = _build_gen(source, tmp_path / "gen1")
    target_a = tmp_path / "target-a"
    target_b = tmp_path / "target-b"
    state = tmp_path / "state"

    install_generation(gen, target_a, state)
    with pytest.raises(ForgeError) as exc_info:
        install_generation(gen, target_b, state)
    assert exc_info.value.diagnostics[0].rule == "install-target-mismatch"
    assert not target_b.exists()


def test_point3_repairing_missing_file_of_same_generation_keeps_previous(
    tmp_path: Path,
) -> None:
    source = copy_source(tmp_path / "src")
    gen1 = _build_gen(source, tmp_path / "gen1")
    target = tmp_path / "target"
    state = tmp_path / "state"
    r1 = install_generation(gen1, target, state)

    skill_src = source / "skills/summarize/SKILL.md"
    skill_src.write_text(
        skill_src.read_text(encoding="utf-8") + "\nGen 2.\n", encoding="utf-8"
    )
    gen2 = _build_gen(source, tmp_path / "gen2")
    r2 = install_generation(gen2, target, state)
    assert r2.previous == r1.generation

    missing = target / "claude-code/research-tools/README.md"
    missing.unlink()
    repaired = install_generation(gen2, target, state)
    assert missing.is_file()
    assert repaired.generation == r2.generation
    assert repaired.previous == r1.generation

    rb = rollback_generation(state)
    assert rb.generation == r1.generation


def test_point4_journal_replay_refuses_post_crash_edit_and_keeps_journal(
    tmp_path: Path,
) -> None:
    source = copy_source(tmp_path / "src")
    gen1 = _build_gen(source, tmp_path / "gen1")
    target = tmp_path / "target"
    state = tmp_path / "state"
    r1 = install_generation(gen1, target, state)
    old_bytes = (
        target / "claude-code/research-tools/skills/summarize/SKILL.md"
    ).read_bytes()

    skill_src = source / "skills/summarize/SKILL.md"
    skill_src.write_text(
        skill_src.read_text(encoding="utf-8") + "\nGen 2.\n", encoding="utf-8"
    )
    gen2 = _build_gen(source, tmp_path / "gen2")
    r2 = install_generation(gen2, target, state)

    state_data = json.loads((state / STATE_FILE).read_text(encoding="utf-8"))
    key = "claude-code/research-tools/skills/summarize/SKILL.md"
    (state / JOURNAL_FILE).write_text(
        json.dumps(
            {
                "op": "install",
                "target_generation": r2.generation,
                "previous_generation": r1.generation,
                "target_root": str(target),
                "removed": [],
                "old_digests": {key: hashlib.sha256(old_bytes).hexdigest()},
                "new_digests": {
                    rel: rec["digest"] for rel, rec in state_data["receipts"].items()
                },
                "receipts": state_data["receipts"],
            }
        ),
        encoding="utf-8",
    )
    target_skill = target / key
    target_skill.write_bytes(b"human edit after crash\n")

    with pytest.raises(ForgeError) as exc_info:
        install_generation(gen2, target, state)
    assert exc_info.value.diagnostics[0].rule == "journal-replay-drifted"
    assert (state / JOURNAL_FILE).is_file()
    assert target_skill.read_bytes() == b"human edit after crash\n"


def test_point5_foreign_state_dir_and_foreign_generation_subdir_are_protected(
    tmp_path: Path,
) -> None:
    source = copy_source(tmp_path / "src")
    gen1 = _build_gen(source, tmp_path / "gen1")
    target = tmp_path / "target"
    foreign_state = tmp_path / "foreign-state"
    foreign_state.mkdir()
    (foreign_state / "unrelated.txt").write_text("do not touch\n", encoding="utf-8")

    with pytest.raises(ForgeError) as exc_foreign:
        install_generation(gen1, target, foreign_state)
    assert exc_foreign.value.diagnostics[0].rule == "install-foreign-state-dir"

    state = tmp_path / "state"
    install_generation(gen1, target, state)
    bystander = state / GENERATIONS_DIR / "not-ours"
    bystander.mkdir(parents=True)
    (bystander / "keep.txt").write_text("keep\n", encoding="utf-8")

    skill_src = source / "skills/summarize/SKILL.md"
    skill_src.write_text(
        skill_src.read_text(encoding="utf-8") + "\nGen 2.\n", encoding="utf-8"
    )
    gen2 = _build_gen(source, tmp_path / "gen2")
    install_generation(gen2, target, state)
    skill_src.write_text(
        skill_src.read_text(encoding="utf-8") + "\nGen 3.\n", encoding="utf-8"
    )
    gen3 = _build_gen(source, tmp_path / "gen3")
    install_generation(gen3, target, state)

    assert (bystander / "keep.txt").read_text(encoding="utf-8") == "keep\n"


def test_point6_concurrent_install_is_refused_by_exclusive_lock(tmp_path: Path) -> None:
    source = copy_source(tmp_path / "src")
    gen = _build_gen(source, tmp_path / "gen1")
    target = tmp_path / "target"
    state = tmp_path / "state"
    state.mkdir()

    with _state_lock(state), pytest.raises(ForgeError) as exc_info:
        install_generation(gen, target, state)
    assert exc_info.value.diagnostics[0].rule == "install-locked"


def test_point7_executable_bit_only_change_is_applied(tmp_path: Path) -> None:
    if os.name == "nt":
        pytest.skip("POSIX executable bit test")
    source = copy_source(tmp_path / "src")
    gen1 = _build_gen(source, tmp_path / "gen1")
    target = tmp_path / "target"
    state = tmp_path / "state"
    install_generation(gen1, target, state)

    installed_script = target / "claude-code/research-tools/servers/echo/echo_server.py"
    was_exec = bool(installed_script.stat().st_mode & 0o111)
    src_script = source / "servers/echo/echo_server.py"
    os.chmod(src_script, 0o644 if was_exec else 0o755)
    gen2 = _build_gen(source, tmp_path / "gen2")

    res = install_generation(gen2, target, state)
    assert "claude-code/research-tools/servers/echo/echo_server.py" in res.written
    assert bool(installed_script.stat().st_mode & 0o111) is (not was_exec)


def _make_simple_gen(root: Path, files: dict[str, str]) -> Path:
    from plugin_forge.output import MANIFEST

    root.mkdir(parents=True, exist_ok=True)
    (root / str(MANIFEST)).write_text("{}\n", encoding="utf-8")
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def test_round2_point1_surface_scoped_crash_replay_recovers(tmp_path: Path) -> None:
    g1 = _make_simple_gen(tmp_path / "g1", {"claude-code/a": "1", "pi/b": "1"})
    g2 = _make_simple_gen(tmp_path / "g2", {"claude-code/a": "2", "pi/b": "2"})
    target = tmp_path / "target"
    state = tmp_path / "state"

    r1 = install_generation(g1, target, state)
    assert set(r1.written) == {"claude-code/a", "pi/b"}

    class _SimulatedCrash(BaseException):
        pass

    def _crash(path: Path, data: bytes, executable: bool) -> None:
        raise _SimulatedCrash("power loss")

    with pytest.raises(_SimulatedCrash):
        install_generation(g2, target, state, surfaces=("pi",), writer=_crash)
    assert (state / JOURNAL_FILE).is_file()

    retried = install_generation(g2, target, state, surfaces=("pi",))
    assert retried.recovered_journal is True
    assert not (state / JOURNAL_FILE).exists()
    assert (target / "claude-code/a").read_text(encoding="utf-8") == "1"
    assert (target / "pi/b").read_text(encoding="utf-8") == "2"
    state_data = json.loads((state / STATE_FILE).read_text(encoding="utf-8"))
    assert set(state_data["receipts"]) == {"claude-code/a", "pi/b"}


def test_round2_point2_first_install_failure_and_retry_succeeds(
    tmp_path: Path,
) -> None:
    g1 = _make_simple_gen(tmp_path / "g1", {"claude-code/a": "1", "pi/b": "1"})
    target = tmp_path / "target"
    state = tmp_path / "state"

    def _fail(path: Path, data: bytes, executable: bool) -> None:
        raise OSError("disk full")

    with pytest.raises(ForgeError) as exc_info:
        install_generation(g1, target, state, writer=_fail)
    assert exc_info.value.diagnostics[0].rule == "install-write-failed"
    assert not (state / STATE_FILE).exists()
    assert not (state / JOURNAL_FILE).exists()

    retried = install_generation(g1, target, state)
    assert set(retried.written) == {"claude-code/a", "pi/b"}
    assert (target / "claude-code/a").read_text(encoding="utf-8") == "1"
    assert (target / "pi/b").read_text(encoding="utf-8") == "1"


def test_round2_point3_build_manifest_is_not_installed_into_target(
    tmp_path: Path,
) -> None:
    from plugin_forge.output import MANIFEST

    g1 = _make_simple_gen(tmp_path / "g1", {"claude-code/a": "1", "pi/b": "1"})
    target = tmp_path / "target"
    state = tmp_path / "state"

    res = install_generation(g1, target, state)
    assert str(MANIFEST) not in res.written
    installed = {
        p.relative_to(target).as_posix() for p in target.rglob("*") if p.is_file()
    }
    assert installed == {"claude-code/a", "pi/b"}
    state_data = json.loads((state / STATE_FILE).read_text(encoding="utf-8"))
    assert set(state_data["receipts"]) == {"claude-code/a", "pi/b"}


def _assert_good_install(target: Path, state: Path, expected: dict[str, str]) -> None:
    actual = {
        p.relative_to(target).as_posix(): p.read_text(encoding="utf-8")
        for p in target.rglob("*")
        if p.is_file()
    }
    assert actual == expected
    assert not (state / JOURNAL_FILE).exists()
    state_data = json.loads((state / STATE_FILE).read_text(encoding="utf-8"))
    assert set(state_data["receipts"]) == set(expected)


def test_crash_after_lock_snapshot_and_writes_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from plugin_forge import install as install_mod

    class _Crash(BaseException):
        pass

    expected = {"claude-code/a": "1", "claude-code/b": "1", "claude-code/c": "1"}
    g1 = _make_simple_gen(tmp_path / "g1", expected)

    t1, s1 = tmp_path / "t-lock", tmp_path / "s-lock"
    orig_save = install_mod._save_snapshot

    def _crash_before_snapshot(*args, **kwargs):
        raise _Crash("after lock")

    monkeypatch.setattr(install_mod, "_save_snapshot", _crash_before_snapshot)
    with pytest.raises(_Crash):
        install_generation(g1, t1, s1)
    monkeypatch.undo()
    install_generation(g1, t1, s1)
    _assert_good_install(t1, s1, expected)

    t2, s2 = tmp_path / "t-snap", tmp_path / "s-snap"

    def _crash_after_snapshot(*args, **kwargs):
        orig_save(*args, **kwargs)
        raise _Crash("after snapshot")

    monkeypatch.setattr(install_mod, "_save_snapshot", _crash_after_snapshot)
    with pytest.raises(_Crash):
        install_generation(g1, t2, s2)
    monkeypatch.undo()
    install_generation(g1, t2, s2)
    _assert_good_install(t2, s2, expected)

    for crash_after_n in (0, 1, 2):
        tw = tmp_path / f"t-write-{crash_after_n}"
        sw = tmp_path / f"s-write-{crash_after_n}"
        count = 0

        def _write_then_crash(
            path: Path, data: bytes, executable: bool, limit: int = crash_after_n
        ) -> None:
            nonlocal count
            if count == limit:
                raise _Crash(f"write {limit}")
            install_mod._atomic_write_bytes(path, data, executable=executable)
            count += 1

        with pytest.raises(_Crash):
            install_generation(g1, tw, sw, writer=_write_then_crash)
        res = install_generation(g1, tw, sw)
        assert res.recovered_journal is True
        _assert_good_install(tw, sw, expected)


def test_crash_after_deletes_and_state_file_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Crash(BaseException):
        pass

    g1 = _make_simple_gen(
        tmp_path / "g1",
        {"claude-code/a": "1", "claude-code/b": "1", "claude-code/c": "1"},
    )
    expected_v2 = {"claude-code/a": "2", "claude-code/d": "2"}
    g2 = _make_simple_gen(tmp_path / "g2", expected_v2)
    orig_unlink = Path.unlink

    for delete_limit in (0, 1):
        td = tmp_path / f"t-del-{delete_limit}"
        sd = tmp_path / f"s-del-{delete_limit}"
        install_generation(g1, td, sd)
        del_count = 0

        def _unlink_crash(
            self: Path,
            missing_ok: bool = False,
            limit: int = delete_limit,
            target_root: Path = td,
        ) -> None:
            nonlocal del_count
            if target_root in self.parents:
                if del_count == limit:
                    raise _Crash(f"delete {limit}")
                del_count += 1
            orig_unlink(self, missing_ok=missing_ok)

        monkeypatch.setattr(Path, "unlink", _unlink_crash)
        with pytest.raises(_Crash):
            install_generation(g2, td, sd)
        monkeypatch.undo()
        res = install_generation(g2, td, sd)
        assert res.recovered_journal is True
        _assert_good_install(td, sd, expected_v2)

    ts, ss = tmp_path / "t-state", tmp_path / "s-state"
    install_generation(g1, ts, ss)

    def _crash_on_journal_unlink(self: Path, missing_ok: bool = False) -> None:
        if self.name == JOURNAL_FILE:
            raise _Crash("after state file")
        orig_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", _crash_on_journal_unlink)
    with pytest.raises(_Crash):
        install_generation(g2, ts, ss)
    monkeypatch.undo()
    assert (ss / STATE_FILE).is_file()
    assert (ss / JOURNAL_FILE).is_file()
    res = install_generation(g2, ts, ss)
    assert res.recovered_journal is True
    _assert_good_install(ts, ss, expected_v2)


def test_lock_plus_temp_file_from_owner_marker_crash_is_accepted_on_retry(
    tmp_path: Path,
) -> None:
    from plugin_forge.install import LOCK_FILE

    g1 = _make_simple_gen(tmp_path / "g1", {"claude-code/a": "1"})
    target = tmp_path / "target"
    state = tmp_path / "state"
    state.mkdir()
    (state / LOCK_FILE).write_bytes(b"")
    (state / ".plugin-forge-partialtmp").write_bytes(b"{")

    res = install_generation(g1, target, state)
    assert res.written == ("claude-code/a",)
    _assert_good_install(target, state, {"claude-code/a": "1"})
