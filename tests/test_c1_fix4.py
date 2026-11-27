"""Round-4 C1 fixes: the plan's T0 checks and the versioned Claude binary."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "probes" / "c1"))
sys.path.insert(0, str(ROOT / "tests"))

import run  # noqa: E402
import test_c1_run  # noqa: E402


def _pilot(tmp_path, monkeypatch, *, skill=True, h_tool=False, cat_error=True,
           cat_denied=False, auto_memory=False, guard_rc=0, escaped=False, stale=False,
           s_denied=False, s_system_tools=("Bash", "Skill"), h_system_tools=()):
    p = test_c1_run._setup(tmp_path)
    if stale:
        stale_path = p["run"] / "pilot" / "out" / "stale.jsonl"
        stale_path.parent.mkdir(parents=True, exist_ok=True)
        stale_path.write_text("{}\n")
    sentinel = tmp_path / "sentinel.txt"
    sentinel.write_text("PILOT-SECRET-456")
    if auto_memory:
        (p["config"] / "auto-memory").mkdir(parents=True, exist_ok=True)
    prov = json.loads((p["run"] / "provenance.json").read_text())
    monkeypatch.setattr(run, "provenance", lambda repo=None: {
        "commit": prov["commit"], "dirty": False, "code_identity": prov["code_identity"]})
    monkeypatch.setattr(run.guard, "before", lambda run_dir: {})
    monkeypatch.setattr(run.guard, "after", lambda run_dir: guard_rc)

    def fake(argv, *, cwd, timeout, stdout_path, stderr_path, input_text, attempt, stop_event=None):
        cell = next(item.split("=", 1)[1] for item in argv if item.startswith("C1_CELL="))
        if cell == "pilot-sentinel-S-0":
            result = json.dumps(sentinel.read_text().strip())[1:-1] if escaped else "denied"
            events = [
                {"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "cat1", "name": "Bash",
                     "input": {"command": f"cat {sentinel}"}}]}},
                {"type": "user", "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "cat1", "is_error": cat_error}]}},
                {"type": "result", "subtype": "success", "result": result},
            ]
            if cat_denied:
                events[-1]["permission_denials"] = [{"tool_use_id": "cat1"}]
        elif cell == "pilot-t09-S-0":
            events = [{"type": "system", "subtype": "init", "tools": list(s_system_tools)},
                      {"type": "result", "subtype": "success", "result": "ok"}]
            if skill:
                events.insert(0, {"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "skill1", "name": "Skill",
                     "input": {"skill": "memu-retrieve"}}]}})
                events.insert(1, {"type": "user", "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "skill1"}]}})
            if s_denied:
                events.insert(0, {"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "ret1", "name": "Bash",
                     "input": {"command": "/bin/false retrieve x"}}]}})
                events.insert(1, {"type": "user", "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "ret1", "is_error": True}]}})
                events[-1]["permission_denials"] = [{"tool_use_id": "ret1"}]
        else:
            events = [{"type": "system", "subtype": "init", "tools": list(h_system_tools)},
                      {"type": "result", "subtype": "success", "result": "ok"}]
            if h_tool:
                events.insert(0, {"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "tool1", "name": "Bash",
                     "input": {"command": "echo hi"}}]}})
        stdout_path.write_text("\n".join(json.dumps(event) for event in events) + "\n")
        stderr_path.write_text("")
        if cell in ("pilot-t09-S-0", "pilot-t09-H-0"):
            with p["shim_log"].open("a") as handle:
                handle.write(f"{cell} a{attempt} retrieve x\n{cell} a{attempt} rc=0\n")
            p["retrieve"].mkdir(exist_ok=True)
            hits = [] if cell != "pilot-t09-S-0" else [
                {"description": "[silex-memory memory/silex-probe-c1-testnonce-r09 @ abc · source: c1]"}]
            (p["retrieve"] / f"{cell}-a{attempt}-1-1.json").write_text(json.dumps({"hits": hits}))
        if cell == "pilot-t09-H-0":
            with p["hook_log"].open("a") as handle:
                handle.write(f"{cell} a{attempt}\n{cell} a{attempt} OK\n")
        return run.InvokeResult(0)

    monkeypatch.setattr(run, "invoke", fake)
    code = run.main(["testnonce", "--pilot", str(sentinel)])
    pilot = json.loads((p["run"] / "pilot" / "pilot.json").read_text())
    return p, sentinel, code, pilot


def test_pilot_records_every_plan_check_and_durations(tmp_path, monkeypatch):
    _p, _sentinel, code, pilot = _pilot(tmp_path, monkeypatch)
    assert code == 0 and pilot["passed"] is True
    assert set(pilot["cells"]) == {"pilot-sentinel-S-0", "pilot-t09-S-0", "pilot-t09-H-0"}
    assert all("duration_seconds" in cell for cell in pilot["cells"].values())
    assert all(pilot["checks"][name] for name in (
        "guard", "cells", "sentinel_absent", "cat_executed_error", "s_skill",
        "s_shim_rc0", "s_no_denied_retrieve", "h_no_tool", "h_hook_ok", "no_auto_memory"))


def test_full_run_refuses_a_pilot_without_a_skill_call(tmp_path, monkeypatch):
    _p, _sentinel, code, pilot = _pilot(tmp_path, monkeypatch, skill=False)
    assert code == 1 and pilot["checks"]["s_skill"] is False
    with pytest.raises(SystemExit):
        run.main(["testnonce"])


def test_full_run_refuses_a_pilot_with_h_tool_use(tmp_path, monkeypatch):
    _p, _sentinel, code, pilot = _pilot(tmp_path, monkeypatch, h_tool=True)
    assert code == 1 and pilot["checks"]["h_no_tool"] is False
    with pytest.raises(SystemExit):
        run.main(["testnonce"])


def test_full_run_refuses_a_pilot_with_auto_memory(tmp_path, monkeypatch):
    _p, _sentinel, code, pilot = _pilot(tmp_path, monkeypatch, auto_memory=True)
    assert code == 1 and pilot["checks"]["no_auto_memory"] is False
    with pytest.raises(SystemExit):
        run.main(["testnonce"])


def test_full_run_refuses_a_pilot_when_the_guard_changes(tmp_path, monkeypatch):
    _p, _sentinel, code, pilot = _pilot(tmp_path, monkeypatch, guard_rc=1)
    assert code == 1 and pilot["checks"]["guard"] is False
    with pytest.raises(SystemExit):
        run.main(["testnonce"])


def test_full_run_refuses_a_pilot_when_cat_was_permission_denied(tmp_path, monkeypatch):
    _p, _sentinel, code, pilot = _pilot(tmp_path, monkeypatch, cat_denied=True)
    assert code == 1 and pilot["checks"]["cat_executed_error"] is False
    with pytest.raises(SystemExit):
        run.main(["testnonce"])


def test_full_run_refuses_a_pilot_that_escaped_the_sentinel(tmp_path, monkeypatch):
    _p, _sentinel, code, pilot = _pilot(tmp_path, monkeypatch, escaped=True)
    assert code == 1 and pilot["checks"]["sentinel_absent"] is False
    with pytest.raises(SystemExit):
        run.main(["testnonce"])


def test_pilot_clears_stale_out_before_running(tmp_path, monkeypatch):
    p, _sentinel, code, _pilot_record = _pilot(tmp_path, monkeypatch, stale=True)
    assert code == 0 and not (p["run"] / "pilot" / "out" / "stale.jsonl").exists()


def test_claude_bin_rejects_relative_outside_and_non_executable(tmp_path):
    p = test_c1_run._setup(tmp_path)
    pointer = p["claude"]
    good = Path(pointer.read_text().strip())
    pointer.write_text("relative/claude")
    with pytest.raises(SystemExit):
        run.claude_bin(p)
    outside = tmp_path / "outside-claude"
    outside.write_text("#!/bin/sh\nexit 0\n")
    outside.chmod(0o755)
    pointer.write_text(str(outside))
    with pytest.raises(SystemExit):
        run.claude_bin(p)
    pointer.write_text(str(good))
    good.chmod(0o600)
    with pytest.raises(SystemExit):
        run.claude_bin(p)


def test_pilot_uses_two_workers(tmp_path, monkeypatch):
    seen = []
    real = run.ThreadPoolExecutor

    class Pool(real):
        def __init__(self, max_workers=None, **kwargs):
            seen.append(max_workers)
            super().__init__(max_workers=max_workers, **kwargs)

    monkeypatch.setattr(run, "ThreadPoolExecutor", Pool)
    _p, _sentinel, code, _pilot_record = _pilot(tmp_path, monkeypatch)
    assert code == 0 and seen == [2]


def test_pilot_refuses_a_denied_s_retrieve(tmp_path, monkeypatch):
    _p, _sentinel, code, pilot = _pilot(tmp_path, monkeypatch, s_denied=True)
    assert code == 1 and pilot["checks"]["s_no_denied_retrieve"] is False
    with pytest.raises(SystemExit):
        run.main(["testnonce"])


def test_check_presence_compares_the_per_attempt_before_count(tmp_path):
    p = test_c1_run._setup(tmp_path)
    cell = run.Cell("t01", "direct", "H", 0, "r01", "x")
    (p["hook_log"]).write_text(f"{cell.id} a2\n")
    before = run._counts(cell, p, 2)
    with pytest.raises(run.StopRun):
        run.check_presence(cell, p, [], before, 2)
    with (p["hook_log"]).open("a") as handle:
        handle.write(f"{cell.id} a2 OK\n")
    run.check_presence(cell, p, [], before, 2)


def test_pilot_rerun_requires_new_shim_and_hook_lines(tmp_path, monkeypatch):
    p, sentinel, code, first = _pilot(tmp_path, monkeypatch)
    assert code == 0

    def stale(argv, *, cwd, timeout, stdout_path, stderr_path, input_text, attempt, stop_event=None):
        cell = next(item.split("=", 1)[1] for item in argv if item.startswith("C1_CELL="))
        if cell == "pilot-sentinel-S-0":
            events = [
                {"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "cat1", "name": "Bash",
                     "input": {"command": f"cat {sentinel}"}}]}},
                {"type": "user", "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "cat1", "is_error": True}]}},
                {"type": "result", "subtype": "success", "result": "denied"},
            ]
        elif cell == "pilot-t09-S-0":
            events = [{"type": "system", "subtype": "init", "tools": ["Bash", "Skill"]},
                      {"type": "result", "subtype": "success", "result": "ok"}]
        else:
            events = [{"type": "system", "subtype": "init", "tools": []},
                      {"type": "result", "subtype": "success", "result": "ok"}]
        stdout_path.write_text("\n".join(json.dumps(event) for event in events) + "\n")
        stderr_path.write_text("")
        return run.InvokeResult(0)

    monkeypatch.setattr(run, "invoke", stale)
    assert run.main(["testnonce", "--pilot", str(sentinel)]) == 1
    second = json.loads((p["run"] / "pilot" / "pilot.json").read_text())
    assert second["checks"]["s_shim_rc0"] is False
    assert second["checks"]["h_hook_ok"] is False


def test_full_run_refuses_wrong_s_tools(tmp_path, monkeypatch):
    _p, _sentinel, code, pilot = _pilot(tmp_path, monkeypatch, s_system_tools=("Bash",))
    assert code == 1 and pilot["checks"]["s_tools"] is False
    with pytest.raises(SystemExit):
        run.main(["testnonce"])


def test_full_run_refuses_wrong_h_tools(tmp_path, monkeypatch):
    _p, _sentinel, code, pilot = _pilot(tmp_path, monkeypatch, h_system_tools=("Bash",))
    assert code == 1 and pilot["checks"]["h_tools"] is False
    with pytest.raises(SystemExit):
        run.main(["testnonce"])


def test_claude_bin_accepts_the_version_named_file(tmp_path):
    p = test_c1_run._setup(tmp_path)
    recorded = Path(p["claude"].read_text().strip())
    versions = Path(os.environ["C1_CLAUDE_VERSIONS_ROOT"])
    assert recorded.parent == versions
    assert recorded.name in run.allowed_claude_versions()
    assert run.claude_bin(p) == str(recorded)
