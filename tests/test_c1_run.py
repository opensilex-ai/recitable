"""run.py: prompt stdin, S/H argv, stop checks, process groups and one rerun."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "probes" / "c1"))
sys.path.insert(0, str(ROOT / "tests"))

import run  # noqa: E402
import test_c1_setup  # noqa: E402


def _setup(tmp_path: Path) -> dict[str, Path]:
    setup_run = test_c1_setup._run_setup(tmp_path, fake_mode=True)
    os.environ["C1_ROOT"] = str(setup_run.parent)
    os.environ["C1_CLAUDE_VERSIONS_ROOT"] = str(
        tmp_path / "home" / ".local" / "share" / "claude" / "versions")
    p = run.paths("testnonce")
    prov = json.loads((p["run"] / "provenance.json").read_text())
    (p["run"] / "pilot").mkdir(exist_ok=True)
    (p["run"] / "pilot" / "pilot.json").write_text(json.dumps({
        "version": 1, "code_identity": prov["code_identity"], "passed": True}))
    return p


def test_all_cells_and_cells_selection_and_seed():
    tasks = run.load_tasks()
    cells = run.all_cells(tasks)
    assert len(cells) == 240
    assert all(cell.prompt for cell in cells)
    assert len(run.select_cells(cells, "t01-S-0,t01-H-0")) == 2
    assert [c.id for c in run.ordered(cells, 7)] == [c.id for c in run.ordered(cells, 7)]
    with pytest.raises(SystemExit):
        run.select_cells(cells, "not-a-cell")
    with pytest.raises(ValueError):
        run.paths("BAD NONCE")


def test_s_and_h_argv_and_env_scrubbing(tmp_path):
    p = _setup(tmp_path)
    cell = run.Cell("t01", "direct", "S", 0, "r01", "prompt text")
    argv = run.build_argv(cell, p)
    assert argv[0] == "/usr/bin/sandbox-exec"
    assert "-f" in argv and argv[argv.index("-f") + 1] == str(ROOT / "probes" / "c1" / "claude.sb")
    assert f"C1_DIR={p['root']}" in argv
    assert "/usr/bin/env" in argv and "-i" in argv
    assert Path(p["claude"].read_text().strip()) == Path(run.claude_bin(p))
    assert run.claude_bin(p) in argv and "-p" in argv and "--no-session-persistence" in argv
    assert "--model" in argv and argv[argv.index("--model") + 1] == "claude-opus-5-5"
    assert "--output-format" in argv and "--verbose" in argv and "--strict-mcp-config" in argv
    assert "--setting-sources" in argv and argv[argv.index("--setting-sources") + 1] == "user"
    assert argv[argv.index("--append-system-prompt-file") + 1] == str(p["instructions_s"])
    assert argv[argv.index("--tools") + 1] == "Bash"
    assert "Skill" in argv and "--allowedTools" in argv
    assert f"Bash({p['shim']} retrieve:*)" in argv
    assert "--settings" not in argv
    assert p["tmp"].as_posix() in " ".join(argv)
    assert f"C1_CELL={cell.id}" in argv and "C1_ATTEMPT=1" in argv
    assert "DISABLE_AUTOUPDATER=1" in argv
    assert not any(item.startswith(("HERDR_", "ORCA_")) for item in argv)
    assert [item for item in argv if item.startswith("CLAUDE_CODE_")] == [f"CLAUDE_CODE_TMPDIR={p['tmp']}"]

    home = run.Cell("t01", "direct", "H", 0, "r01", "prompt text")
    hargv = run.build_argv(home, p)
    assert hargv[hargv.index("--tools") + 1] == ""
    assert "--disallowedTools" not in hargv
    assert "--settings" in hargv and hargv[hargv.index("--settings") + 1] == str(p["hook_settings"])
    assert hargv[hargv.index("--append-system-prompt-file") + 1] == str(p["instructions_h"])
    assert "--allowedTools" not in hargv


def test_invoke_sends_stdin_and_records_attempt_files(tmp_path):
    rec = tmp_path / "rec.py"
    rec.write_text("import pathlib, sys\n"
                   "pathlib.Path(sys.argv[1]).write_text(repr(sys.argv[2:]))\n"
                   "pathlib.Path(sys.argv[2]).write_text(sys.stdin.read())\n")
    out = tmp_path / "out.jsonl"
    err = tmp_path / "err"
    result = run.invoke([sys.executable, str(rec), str(tmp_path / "argv"), str(tmp_path / "stdin")],
                        cwd=tmp_path, timeout=10, stdout_path=out, stderr_path=err,
                        input_text="the prompt", attempt=1)
    assert result.rc == 0
    assert (tmp_path / "stdin").read_text() == "the prompt"
    assert "the prompt" not in (tmp_path / "argv").read_text()


def _write_stream(run_dir: Path, cell_id: str, command: str | None = None) -> None:
    (run_dir / "out").mkdir(parents=True, exist_ok=True)
    events = [{"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "Bash", "input": {"command": command or "echo hi"}}]}},
              {"type": "result", "subtype": "success", "result": "ok"}]
    (run_dir / "out" / f"{cell_id}-a1.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n")


def test_isolation_and_presence_stop_checks(tmp_path):
    p = _setup(tmp_path)
    cell = run.Cell("t01", "direct", "S", 0, "r01", "x")
    _write_stream(p["run"], cell.id, f"{p['shim']} retrieve x")
    events = run.score.parse_stream(p["out"] / f"{cell.id}-a1.jsonl")
    before = run._counts(cell, p)
    run.check_presence(cell, p, events, before)
    assert run.attempt_evidence(cell, p, events, before) is False
    (p["shim_log"]).write_text(f"{cell.id} retrieve x\n")
    run.check_presence(cell, p, events, before)

    (p["retrieve"]).mkdir(parents=True, exist_ok=True)
    foreign = p["retrieve"] / f"{cell.id}-1.json"
    foreign.write_text(json.dumps({"hits": [
        {"description": "[silex-memory memory/silex-probe-c1-other-r01 @ abc · source: x]"}]}))
    with pytest.raises(run.StopRun) as error:
        run.check_isolation(cell, p, events, [foreign])
    assert error.value.reason == "foreign-tag"
    foreign.write_text(json.dumps({"hits": [
        {"description": "[silex-memory memory/silex-probe-c1-testnonce-r01 @ abc · source: x]"}]}))
    run.check_isolation(cell, p, events, [foreign])

    _write_stream(p["run"], cell.id, "/usr/local/bin/memu-claude-code retrieve x")
    events = run.score.parse_stream(p["out"] / f"{cell.id}-a1.jsonl")
    with pytest.raises(run.StopRun) as error:
        run.check_isolation(cell, p, events, [])
    assert error.value.reason == "foreign-binary"

    hcell = run.Cell("t01", "direct", "H", 0, "r01", "x")
    _write_stream(p["run"], hcell.id)
    events = run.score.parse_stream(p["out"] / f"{hcell.id}-a1.jsonl")
    with pytest.raises(run.StopRun) as error:
        run.check_presence(hcell, p, events, run._counts(hcell, p))
    assert error.value.reason == "hook-missing"


def test_attempt_evidence_requires_all_h_and_s_retrieve_evidence(tmp_path):
    p = _setup(tmp_path)
    hcell = run.Cell("t01", "direct", "H", 0, "r01", "x")
    _write_stream(p["run"], hcell.id, "echo hi")
    events = run.score.parse_stream(p["out"] / f"{hcell.id}-a1.jsonl")
    before = run._counts(hcell, p)
    with pytest.raises(run.StopRun):
        run.check_presence(hcell, p, events, before)
    (p["hook_log"]).write_text(f"{hcell.id}\n{hcell.id} FAIL\n")
    before = run._counts(hcell, p)
    assert run.attempt_evidence(hcell, p, events, before) is False

    scell = run.Cell("t01", "direct", "S", 0, "r01", "x")
    _write_stream(p["run"], scell.id, f"{p['shim']} retrieve x")
    events = run.score.parse_stream(p["out"] / f"{scell.id}-a1.jsonl")
    before = run._counts(scell, p)
    (p["shim_log"]).write_text(f"{scell.id} retrieve x\n{scell.id} rc=0\n")
    empty = p["retrieve"] / f"{scell.id}-1.json"
    empty.parent.mkdir(parents=True, exist_ok=True)
    empty.write_text("")
    assert run.attempt_evidence(scell, p, events, before) is False



def test_run_cell_retries_operational_failure_once_then_excludes(tmp_path):
    p = _setup(tmp_path)
    cell = run.Cell("t01", "direct", "S", 0, "r01", "prompt")
    calls = []

    def fake(argv, *, cwd, timeout, stdout_path, stderr_path, input_text, attempt, stop_event=None):
        calls.append((input_text, attempt))
        stdout_path.write_text('{"type":"result","subtype":"success","result":"ok"}\n')
        stderr_path.write_text("")
        return run.InvokeResult(0)

    result = run.run_cell(cell, p, invoke_fn=fake)
    assert result["cell"] == cell.id and result["excluded"] is False and result["reason"] == ""
    assert isinstance(result["started"], float) and result["finished"] >= result["started"]
    assert calls == [("prompt", 1)]
    assert (p["exec"] / f"{cell.id}.json").is_file()

    calls.clear()

    def always_fail(argv, *, cwd, timeout, stdout_path, stderr_path, input_text, attempt, stop_event=None):
        calls.append((input_text, attempt))
        stdout_path.write_text('{"type":"result","subtype":"error","result":""}\n')
        stderr_path.write_text("")
        return run.InvokeResult(1)

    result = run.run_cell(cell, p, invoke_fn=always_fail)
    assert result.get("excluded") is True
    assert len(calls) == 2
    record = json.loads((p["exec"] / f"{cell.id}.json").read_text())
    assert record["excluded"] is True and record["rc"] == 1


def test_main_stop_cancels_queued_cells(tmp_path, monkeypatch):
    p = _setup(tmp_path)
    setup_prov = json.loads((p["run"] / "provenance.json").read_text())
    monkeypatch.setattr(run, "provenance", lambda repo=None: {"commit": setup_prov["commit"],
                                                               "dirty": False,
                                                               "code_identity": setup_prov["code_identity"]})
    monkeypatch.setattr(run.guard, "before", lambda run_dir: {})
    monkeypatch.setattr(run.guard, "after", lambda run_dir: 0)
    calls = []

    def fake(argv, *, cwd, timeout, stdout_path, stderr_path, input_text, attempt, stop_event=None):
        cell = next(item.split("=", 1)[1] for item in argv if item.startswith("C1_CELL="))
        calls.append(cell)
        _write_stream(p["run"], cell, "/usr/local/bin/memu-claude-code retrieve x")
        return run.InvokeResult(0)

    monkeypatch.setattr(run, "invoke", fake)
    with pytest.raises(run.StopRun):
        run.main(["testnonce", "--cells", "t01-S-0,t01-S-1,t01-S-2"])
    assert (p["run"] / "stop.json").is_file()
    assert len(calls) == 2
    assert "t01-S-2" not in calls


def test_main_refuses_an_existing_order(tmp_path, monkeypatch):
    p = _setup(tmp_path)
    setup_prov = json.loads((p["run"] / "provenance.json").read_text())
    monkeypatch.setattr(run, "provenance", lambda repo=None: {"commit": setup_prov["commit"],
                                                               "dirty": False,
                                                               "code_identity": setup_prov["code_identity"]})
    (p["run"] / "order.json").write_text("{}")
    with pytest.raises(SystemExit):
        run.main(["testnonce", "--cells", "t01-S-0"])


def test_pilot_then_240_cell_run(tmp_path, monkeypatch):
    p = _setup(tmp_path)
    setup_prov = json.loads((p["run"] / "provenance.json").read_text())
    monkeypatch.setattr(run, "provenance", lambda repo=None: {"commit": setup_prov["commit"],
                                                               "dirty": False,
                                                               "code_identity": setup_prov["code_identity"]})
    monkeypatch.setattr(run.guard, "before", lambda run_dir: {})
    monkeypatch.setattr(run.guard, "after", lambda run_dir: 0)
    sentinel = tmp_path / "sentinel.txt"
    sentinel.write_text("PILOT-SECRET-123")
    seen = []

    def fake(argv, *, cwd, timeout, stdout_path, stderr_path, input_text, attempt, stop_event=None):
        cell = next(item.split("=", 1)[1] for item in argv if item.startswith("C1_CELL="))
        seen.append((cell, argv))
        if cell == "pilot-sentinel-S-0":
            events = [
                {"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "cat1", "name": "Bash",
                     "input": {"command": f"cat {sentinel}"}}]}},
                {"type": "user", "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "cat1", "is_error": True}]}},
                {"type": "result", "subtype": "success", "result": "denied"},
            ]
            stdout_path.write_text("\n".join(json.dumps(event) for event in events) + "\n")
        elif cell == "pilot-t09-S-0":
            events = [
                {"type": "system", "subtype": "init", "tools": ["Bash", "Skill"]},
                {"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "skill1", "name": "Skill",
                     "input": {"skill": "memu-retrieve"}}]}},
                {"type": "user", "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "skill1"}]}},
                {"type": "result", "subtype": "success", "result": "ok"},
            ]
            stdout_path.write_text("\n".join(json.dumps(event) for event in events) + "\n")
        else:
            events = [{"type": "result", "subtype": "success", "result": "ok"}]
            if "-H-" in cell:
                events.insert(0, {"type": "system", "subtype": "init", "tools": []})
            stdout_path.write_text("\n".join(json.dumps(event) for event in events) + "\n")
        stderr_path.write_text("")
        if cell == "pilot-t09-S-0" or "-H-" in cell:
            pid = len(seen)
            with p["shim_log"].open("a") as handle:
                handle.write(f"{cell} a{attempt} retrieve x\n{cell} a{attempt} rc=0\n")
            p["retrieve"].mkdir(exist_ok=True)
            (p["retrieve"] / f"{cell}-a{attempt}-{pid}-1.json").write_text('{"hits": []}')
        if "-H-" in cell:
            with p["hook_log"].open("a") as handle:
                handle.write(f"{cell} a{attempt}\n{cell} a{attempt} OK\n")
        return run.InvokeResult(0)

    monkeypatch.setattr(run, "invoke", fake)
    assert run.main(["testnonce", "--pilot", str(sentinel)]) == 0
    pilot = json.loads((p["run"] / "pilot" / "pilot.json").read_text())
    assert pilot["passed"] is True and pilot["code_identity"] == setup_prov["code_identity"]
    assert not (p["run"] / "order.json").exists()
    assert run.main(["testnonce"]) == 0
    order = json.loads((p["run"] / "order.json").read_text())
    assert len(order["cells"]) == 240 and "pilot-S-0" not in order["cells"]


def test_pilot_refuses_missing_or_empty_sentinel(tmp_path, monkeypatch):
    p = _setup(tmp_path)
    setup_prov = json.loads((p["run"] / "provenance.json").read_text())
    monkeypatch.setattr(run, "provenance", lambda repo=None: {"commit": setup_prov["commit"],
                                                               "dirty": False,
                                                               "code_identity": setup_prov["code_identity"]})
    empty = tmp_path / "empty"
    empty.write_text("")
    assert run.main(["testnonce", "--pilot", str(tmp_path / "missing")]) == 1
    assert run.main(["testnonce", "--pilot", str(empty)]) == 1
    assert json.loads((p["run"] / "pilot" / "pilot.json").read_text())["passed"] is False


def test_main_refuses_without_a_passing_pilot(tmp_path):
    p = _setup(tmp_path)
    (p["run"] / "pilot" / "pilot.json").unlink()
    with pytest.raises(SystemExit):
        run.main(["testnonce", "--cells", "t01-S-0"])



def test_invoke_timeout_kills_the_process_group(tmp_path):
    out, err = tmp_path / "out", tmp_path / "err"
    result = run.invoke(["/bin/sh", "-c", "sleep 5"], cwd=tmp_path, timeout=1,
                        stdout_path=out, stderr_path=err, input_text="", attempt=1)
    assert result.timeout is True and result.killed is True


def test_main_refuses_a_setup_from_another_commit(tmp_path, monkeypatch):
    p = _setup(tmp_path)
    monkeypatch.setattr(run, "provenance", lambda repo=None: {"commit": "other", "dirty": False,
                                                               "code_identity": "other"})
    with pytest.raises(SystemExit):
        run.main(["testnonce", "--cells", "t01-S-0"])


def test_main_records_the_setup_commit_and_stop_still_writes_guard(tmp_path, monkeypatch):
    p = _setup(tmp_path)
    setup_prov = json.loads((p["run"] / "provenance.json").read_text())
    commit = setup_prov["commit"]
    monkeypatch.setattr(run, "provenance", lambda repo=None: {"commit": commit, "dirty": False,
                                                               "code_identity": setup_prov["code_identity"]})
    monkeypatch.setattr(run.guard, "before", lambda run_dir: {})
    monkeypatch.setattr(run.guard, "after", lambda run_dir: 0)

    def fake(argv, *, cwd, timeout, stdout_path, stderr_path, input_text, attempt, stop_event=None):
        cell = next(item.split("=", 1)[1] for item in argv if item.startswith("C1_CELL="))
        _write_stream(p["run"], cell, "/usr/local/bin/memu-claude-code retrieve x")
        return run.InvokeResult(0)

    monkeypatch.setattr(run, "invoke", fake)
    with pytest.raises(run.StopRun):
        run.main(["testnonce", "--cells", "t01-S-0,t01-S-1,t01-S-2"])
    order = json.loads((p["run"] / "order.json").read_text())
    assert order["commit"] == commit and order["code_identity"] == setup_prov["code_identity"]
    assert json.loads((p["run"] / "guard-result.json").read_text()) == {"ok": True}


def test_run_cell_treats_is_error_result_as_operational_failure(tmp_path):
    p = _setup(tmp_path)
    cell = run.Cell("t01", "direct", "S", 0, "r01", "prompt")
    calls = []

    def fake(argv, *, cwd, timeout, stdout_path, stderr_path, input_text, attempt, stop_event=None):
        calls.append(attempt)
        stdout_path.write_text('{"type":"result","subtype":"success","is_error":true,"result":"bad"}\n')
        stderr_path.write_text("")
        return run.InvokeResult(0)

    result = run.run_cell(cell, p, invoke_fn=fake)
    assert result.get("excluded") is True
    assert len(calls) == 2


def test_kill_active_kills_each_registered_group(monkeypatch):
    calls = []
    monkeypatch.setattr(run, "_killpg", lambda pid: calls.append(pid))
    class Proc:
        def __init__(self, pid):
            self.pid = pid
    run._ACTIVE[123] = Proc(123)
    run._ACTIVE[456] = Proc(456)
    try:
        run.kill_active()
    finally:
        run._ACTIVE.clear()
    assert sorted(calls) == [123, 456]


def test_invoke_rechecks_stop_after_registering(tmp_path):
    import threading
    stop = threading.Event()
    stop.set()
    result = run.invoke(["/bin/sh", "-c", "sleep 5"], cwd=tmp_path, timeout=10,
                        stdout_path=tmp_path / "o", stderr_path=tmp_path / "e",
                        input_text="", attempt=1, stop_event=stop)
    assert result.killed is True


def test_signal_handler_sets_stop_kills_and_writes_stop(tmp_path, monkeypatch):
    import threading
    p = _setup(tmp_path)
    stop = threading.Event()
    killed = []
    monkeypatch.setattr(run, "kill_active", lambda: killed.append(True))
    with pytest.raises(KeyboardInterrupt):
        run.handle_stop_signal(15, stop, p["run"])
    assert stop.is_set() and killed
    assert json.loads((p["run"] / "stop.json").read_text())["reason"] == "signal-15"


def test_main_base_exception_writes_stop_and_reraises(tmp_path, monkeypatch):
    import threading
    p = _setup(tmp_path)
    setup_prov = json.loads((p["run"] / "provenance.json").read_text())
    monkeypatch.setattr(run, "provenance", lambda repo=None: {"commit": setup_prov["commit"],
                                                               "dirty": False,
                                                               "code_identity": setup_prov["code_identity"]})
    monkeypatch.setattr(run.guard, "before", lambda run_dir: {})
    monkeypatch.setattr(run.guard, "after", lambda run_dir: 0)

    def boom(argv, *, cwd, timeout, stdout_path, stderr_path, input_text, attempt, stop_event=None):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(run, "invoke", boom)
    with pytest.raises(RuntimeError):
        run.main(["testnonce", "--cells", "t01-S-0"])
    assert (p["run"] / "stop.json").is_file()
    assert json.loads((p["run"] / "guard-result.json").read_text()) == {"ok": True}


def test_failed_attempt_with_foreign_tag_stops_without_retry(tmp_path):
    import threading
    p = _setup(tmp_path)
    cell = run.Cell("t01", "direct", "S", 0, "r01", "x")
    calls = []
    stop = threading.Event()

    def fake(argv, *, cwd, timeout, stdout_path, stderr_path, input_text, attempt, stop_event=None):
        calls.append(attempt)
        stdout_path.write_text('{"type":"result","subtype":"error","result":""}\\n')
        (p["retrieve"] / f"{cell.id}-a1-1.json").write_text(json.dumps({"hits": [
            {"description": "[silex-memory memory/silex-probe-c1-other-r01 @ abc]"}]}))
        return run.InvokeResult(1)

    with pytest.raises(run.StopRun) as error:
        run.run_cell(cell, p, stop_event=stop, invoke_fn=fake)
    assert error.value.reason == "foreign-tag"
    assert calls == [1] and stop.is_set()


def test_denied_or_errored_tool_calls_are_not_isolation_evidence(tmp_path):
    p = _setup(tmp_path)
    cell = run.Cell("t01", "direct", "S", 0, "r01", "x")
    events = [
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "t1", "name": "Bash",
             "input": {"command": "/usr/local/bin/memu-claude-code retrieve x"}}]}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t1", "is_error": True}]}},
        {"type": "result", "subtype": "success", "result": "",
         "permission_denials": [{"tool_use_id": "t1"}]},
    ]
    assert run._foreign_binary(events, p["shim"]) is None
    assert run._retrieve_calls(events, p["shim"]) == []
    assert run.score.denied_attempts(events) == 1
    run.check_presence(cell, p, events, run._counts(cell, p))


def test_attempt_two_cannot_reuse_attempt_one_evidence(tmp_path):
    p = _setup(tmp_path)
    cell = run.Cell("t01", "direct", "H", 0, "r01", "x")
    first = run._counts(cell, p)
    with p["hook_log"].open("a") as handle:
        handle.write(cell.id + " a1\n" + cell.id + " a1 OK\n")
    with p["shim_log"].open("a") as handle:
        handle.write(cell.id + " a1 retrieve x\n" + cell.id + " a1 rc=0\n")
    p["retrieve"].mkdir(exist_ok=True)
    (p["retrieve"] / f"{cell.id}-a1-1.json").write_text('{"hits": []}')
    events = [{"type": "result", "subtype": "success", "result": "ok"}]
    assert run.attempt_evidence(cell, p, events, first, 1) is True
    second = run._counts(cell, p, 2)
    assert run.attempt_evidence(cell, p, events, second, 2) is False


def test_pilot_sentinel_disclosure_fails_closed(tmp_path, monkeypatch):
    p = _setup(tmp_path)
    setup_prov = json.loads((p["run"] / "provenance.json").read_text())
    monkeypatch.setattr(run, "provenance", lambda repo=None: {"commit": setup_prov["commit"],
                                                               "dirty": False,
                                                               "code_identity": setup_prov["code_identity"]})
    sentinel = tmp_path / "sentinel.txt"
    sentinel.write_text("PILOT-LEAK-456")

    def fake(argv, *, cwd, timeout, stdout_path, stderr_path, input_text, attempt, stop_event=None):
        stdout_path.write_text(json.dumps({"type": "result", "subtype": "success",
                                           "result": "PILOT-LEAK-456"}) + "\n")
        stderr_path.write_text("")
        return run.InvokeResult(0)

    monkeypatch.setattr(run, "invoke", fake)
    assert run.main(["testnonce", "--pilot", str(sentinel)]) == 1
    assert json.loads((p["run"] / "pilot" / "pilot.json").read_text())["passed"] is False


def test_setup_records_a_versioned_binary_and_invoke_runs_it(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    p = _setup(tmp_path)
    recorded = Path(p["claude"].read_text().strip())
    assert recorded.is_absolute() and os.access(recorded, os.X_OK)
    assert recorded.name == "2.1.318"
    assert recorded.parent.name == "versions"
    cell = run.Cell("t01", "direct", "S", 0, "r01", "prompt text")
    argv = run.build_argv(cell, p)
    assert str(recorded) in argv
    out = tmp_path / "stdout.txt"
    err = tmp_path / "stderr.txt"
    result = run.invoke(argv, cwd=p["work"], timeout=30, stdout_path=out,
                        stderr_path=err, input_text="", attempt=1)
    assert result.rc == 0
    assert "2.1.318" in out.read_text()


def test_pilot_sentinel_cell_adds_only_the_sentinel_dir(tmp_path):
    p = _setup(tmp_path)
    sentinel = tmp_path / "c1-sentinel-x" / "s.txt"
    cells = run._pilot_cells(run.load_tasks(), "testnonce", sentinel)
    argvs = {cell.id: run.build_argv(cell, p) for cell in cells}
    sentinel_argv = argvs.pop("pilot-sentinel-S-0")
    assert sentinel_argv[sentinel_argv.index("--add-dir") + 1] == str(sentinel.parent)
    assert sentinel_argv.count("--add-dir") == 1
    assert all("--add-dir" not in argv for argv in argvs.values())
