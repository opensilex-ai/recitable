"""Round-3 C1 fixes: success status, piloted T0, denied vs failed calls."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "probes" / "c1"))
sys.path.insert(0, str(ROOT / "tests"))

import run  # noqa: E402
import score  # noqa: E402
import test_c1_run  # noqa: E402
import test_c1_score  # noqa: E402


def _setup(tmp_path: Path) -> dict[str, Path]:
    return test_c1_run._setup(tmp_path)


def test_hook_accepts_valid_json_with_empty_hits(tmp_path):
    import subprocess
    import test_c1_hook
    run_dir = test_c1_hook._run_dir(tmp_path)
    (run_dir / "bin" / "memu-claude-code").write_text(
        "#!/bin/bash\nprintf '%s\n' '{\"hits\": []}'\n")
    (run_dir / "bin" / "memu-claude-code").chmod(0o755)
    event = json.dumps({"hook_event_name": "UserPromptSubmit", "prompt": "x"})
    proc = subprocess.run([sys.executable, str(run_dir / "push_hook.py")], input=event, text=True,
                          capture_output=True, env={**__import__("os").environ, "C1_CELL": "t01-H-0"})
    assert proc.returncode == 0
    assert "hits" in proc.stdout
    assert "t01-H-0 a1 OK" in (run_dir / "hook.log").read_text()


def test_h_failed_retrieval_with_stdout_is_excluded(tmp_path):
    p = _setup(tmp_path)
    cell = run.Cell("t01", "direct", "H", 0, "r01", "x")
    calls = []

    def fake(argv, *, cwd, timeout, stdout_path, stderr_path, input_text, attempt, stop_event=None):
        calls.append(attempt)
        stdout_path.write_text(json.dumps({"type": "result", "subtype": "success", "result": "ok"}) + "\n")
        with p["hook_log"].open("a") as handle:
            handle.write(f"{cell.id} a{attempt}\n{cell.id} a{attempt} FAIL\n")
        with p["shim_log"].open("a") as handle:
            handle.write(f"{cell.id} a{attempt} retrieve x\n{cell.id} a{attempt} rc=1\n")
        p["retrieve"].mkdir(exist_ok=True)
        (p["retrieve"] / f"{cell.id}-a{attempt}-1.json").write_text("error text")
        return run.InvokeResult(0)

    result = run.run_cell(cell, p, invoke_fn=fake)
    assert result["excluded"] is True and result["reason"] == "evidence"
    assert calls == [1, 2]


def test_s_failed_shim_is_excluded_not_scored_as_miss(tmp_path):
    p = _setup(tmp_path)
    cell = run.Cell("t01", "direct", "S", 0, "r01", "x")
    calls = []

    def fake(argv, *, cwd, timeout, stdout_path, stderr_path, input_text, attempt, stop_event=None):
        calls.append(attempt)
        stdout_path.write_text(json.dumps({"type": "result", "subtype": "success", "result": "ok"}) + "\n")
        with p["shim_log"].open("a") as handle:
            handle.write(f"{cell.id} a{attempt} retrieve x\n{cell.id} a{attempt} rc=1\n")
        p["retrieve"].mkdir(exist_ok=True)
        (p["retrieve"] / f"{cell.id}-a{attempt}-1.json").write_text("some stdout")
        return run.InvokeResult(0)

    result = run.run_cell(cell, p, invoke_fn=fake)
    assert result["excluded"] is True and result["reason"] == "evidence"
    assert calls == [1, 2]


def test_errored_foreign_command_without_permission_denial_stops(tmp_path):
    p = _setup(tmp_path)
    cell = run.Cell("t01", "direct", "S", 0, "r01", "x")
    events = [
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "t1", "name": "Bash",
             "input": {"command": "/usr/local/bin/memu-claude-code retrieve x"}}]}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t1", "is_error": True}]}},
        {"type": "result", "subtype": "success", "result": "", "permission_denials": []},
    ]
    with pytest.raises(run.StopRun) as error:
        run.check_isolation(cell, p, events, [])
    assert error.value.reason == "foreign-binary"


def test_signal_handler_is_idempotent(tmp_path, monkeypatch):
    import threading
    p = _setup(tmp_path)
    stop = threading.Event()
    monkeypatch.setattr(run, "kill_active", lambda: None)
    handler = run.make_signal_handler(stop, p["run"])
    with pytest.raises(KeyboardInterrupt):
        handler(15, None)
    handler(15, None)
    record = json.loads((p["run"] / "stop.json").read_text())
    assert stop.is_set() and record["reason"] == "signal-15"


def test_score_excluded_json_disagreement_is_invalid(tmp_path):
    run_dir = test_c1_score._synthetic_run(tmp_path)
    excluded = test_c1_score.TASKS["tasks"][0]["id"]
    cell = f"{excluded}-S-0"
    data = json.loads((run_dir / "excluded.json").read_text())
    data["excluded"] = sorted(set(data["excluded"]) | {cell})
    (run_dir / "excluded.json").write_text(json.dumps(data))
    result = score.build_report(run_dir, tmp_path / "report.md", test_c1_score.TASKS["tasks"],
                                 test_c1_score.NONCE, seed=7, resamples=100)
    assert result["invalid"] is True and result["verdict"] == "inconclusive"
    assert any("excluded disagreement" in problem for problem in result["problems"])


def test_diagnostics_uses_only_the_scored_attempt(tmp_path):
    run_dir = tmp_path / "run"
    (run_dir / "out").mkdir(parents=True)
    (run_dir / "retrieve").mkdir()
    cell = "t01-S-0"
    (run_dir / "out" / f"{cell}-a2.jsonl").write_text(
        json.dumps({"type": "result", "subtype": "success", "result": "ok"}) + "\n")
    (run_dir / "shim.log").write_text(f"{cell} a1 retrieve x\n{cell} a2 retrieve x\n")
    (run_dir / "hook.log").write_text(f"{cell} a1\n{cell} a1 OK\n{cell} a2\n{cell} a2 OK\n")
    target = f"memory/silex-probe-c1-{test_c1_score.NONCE}-r01"
    (run_dir / "retrieve" / f"{cell}-a1-1-1.json").write_text(
        json.dumps({"hits": [{"description": "[silex-memory memory/silex-probe-c1-other-r01 @ abc]"}]}))
    (run_dir / "retrieve" / f"{cell}-a2-1-1.json").write_text(
        json.dumps({"hits": [{"description": f"[silex-memory {target} @ abc]"}]}))
    task = next(task for task in test_c1_score.TASKS["tasks"] if task["id"] == "t01")
    diag = score.diagnostics(task, "S", cell, run_dir, test_c1_score.NONCE,
                             {"correct": True}, False, f"{cell}-a2.jsonl", 2)
    assert diag["target_hit"] is True and diag["tags"] == [target]
    assert diag["retrieve"] is True and diag["hook"] is True
