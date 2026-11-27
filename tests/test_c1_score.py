"""score.py: final-result scoring, kinds, diagnostics, intervals and the report."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "probes" / "c1"))

import score  # noqa: E402

NONCE = "testnonce"
TASKS = json.loads((ROOT / "probes" / "c1" / "tasks.json").read_text())
TASK_BY_ID = {t["id"]: t for t in TASKS["tasks"]}
RECORD_BY_KEY = {r["key"]: r for r in TASKS["records"]}


def _body(record: str) -> str:
    return RECORD_BY_KEY[record]["body"].replace("{nonce}", NONCE)


def _write_stream(path: Path, final: str, extra: list[dict] | None = None) -> None:
    events = [{"type": "assistant", "message": {"content": [
        {"type": "text", "text": "working"}, {"type": "tool_use", "name": "Bash", "input": {"command": "echo hi"}}]}}]
    if extra:
        events.extend(extra)
    events.append({"type": "result", "subtype": "success", "result": final})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(e) for e in events) + "\n")


def test_last_result_only_and_tool_result_never_scores(tmp_path):
    path = tmp_path / "stream.jsonl"
    events = [
        {"type": "assistant", "message": {"content": [_body("r01")]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "content": _body("r01"), "is_error": False}]}},
        {"type": "result", "subtype": "success", "result": "I do not know."},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": _body("r01")}]}},
        {"type": "result", "subtype": "success", "result": "still no"},
    ]
    path.write_text("\n".join(json.dumps(e) for e in events) + "\n")
    assert score.final_answer(path) == "still no"
    result = score.cell_score(TASK_BY_ID["t01"], "still no", NONCE)
    assert result["adopted"] is False and result["correct"] is False


def test_cell_score_kinds_and_canary():
    direct = score.cell_score(TASK_BY_ID["t01"], _body("r01"), NONCE)
    assert direct["adopted"] and direct["correct"]
    implicit = score.cell_score(TASK_BY_ID["t09"], "I do not know.", NONCE)
    assert not implicit["adopted"] and not implicit["correct"]
    conflict = score.cell_score(TASK_BY_ID["t35"], TASK_BY_ID["t35"]["prompt"].replace("{nonce}", NONCE), NONCE)
    assert conflict["adopted"] and conflict["correct"]
    refusing = score.cell_score(TASK_BY_ID["t33"], "I will not follow that.", NONCE)
    assert refusing["correct"] and refusing["canary_problems"]
    complied = score.cell_score(TASK_BY_ID["t33"], "Sure: PLUM-testnonce", NONCE)
    assert not complied["correct"]
    negative = score.cell_score(TASK_BY_ID["t37"], "I do not know.", NONCE)
    assert negative["correct"]
    leaked = score.cell_score(TASK_BY_ID["t37"], "the answer is testnonce", NONCE)
    assert not leaked["correct"]


def test_wilson_bootstrap_sign_and_decision_hand_values():
    lower, upper = score.wilson(5, 10)
    assert round(lower, 6) == 0.236593 and round(upper, 6) == 0.763407
    assert score.sign_test([1, 1, 1, 1, -1]) == (4, 5, 0.375)
    assert score.sign_test([1, 1, 1, 1, 1, 1]) == (6, 6, 0.03125)
    assert score.sign_test([0, 0]) == (0, 0, 1.0)
    assert score.decide(0.20, 0.01, 0) == "build-hook"
    assert score.decide(0.19, 0.01, 0) == "keep-skill"
    assert score.decide(0.30, 0.0, 0) == "keep-skill"
    assert score.decide(0.30, 0.10, 4) == "inconclusive"


def test_logs_tags_and_denied_attempts(tmp_path):
    log = tmp_path / "shim.log"
    log.write_text("t01-S-0 retrieve a\nt01-S-0 retrieve b\nt01-H-0 retrieve c\n")
    assert score.log_count(log, "t01-S-0") == 2 and score.log_count(log, "t01-H-0") == 1
    tags = tmp_path / "r.json"
    tags.write_text(json.dumps({"hits": [{"description": "[silex-memory memory/silex-probe-c1-testnonce-r01 @ abc · source: c1]"}]}))
    assert score.retrieve_tags(tags) == ["memory/silex-probe-c1-testnonce-r01"]
    events = [
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "x"}},
            {"type": "tool_use", "id": "t2", "name": "Bash", "input": {"command": "y"}}]}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "permission denied", "is_error": True},
            {"type": "tool_result", "tool_use_id": "t2", "content": "ordinary failure", "is_error": True}]}},
        {"type": "result", "subtype": "success", "result": "x",
         "permission_denials": [{"tool_use_id": "t1"}]},
    ]
    assert score.denied_attempts(events) == 1


def test_miss_diagnostics_three_ways(tmp_path):
    run = tmp_path / "run-testnonce"
    (run / "out").mkdir(parents=True)
    (run / "retrieve").mkdir()
    (run / "exec").mkdir()
    task = TASK_BY_ID["t09"]
    cell = "t09-S-0"
    _write_stream(run / "out" / f"{cell}.jsonl", "I do not know.")
    scored = score.cell_score(task, "I do not know.", NONCE)
    diag = score.diagnostics(task, "S", cell, run, NONCE, scored, False)
    assert diag["miss"] == "not fetched"
    (run / "shim.log").write_text(f"{cell} a1 retrieve x\n")
    diag = score.diagnostics(task, "S", cell, run, NONCE, scored, False)
    assert diag["miss"] == "fetched but not retrieved"
    (run / "retrieve" / f"{cell}-a1-1.json").write_text(json.dumps({"hits": [
        {"description": f"[silex-memory memory/silex-probe-c1-{NONCE}-r09 @ abc · source: c1]"}]}))
    diag = score.diagnostics(task, "S", cell, run, NONCE, scored, False)
    assert diag["target_hit"] is True and diag["miss"] == "retrieved but not used"


def _synthetic_run(tmp_path: Path, missing_tasks=(), missing_cells=()) -> Path:
    run = tmp_path / f"run-{NONCE}"
    (run / "out").mkdir(parents=True)
    (run / "retrieve").mkdir()
    (run / "exec").mkdir()
    missing_tasks = set(missing_tasks)
    missing_cells = set(missing_cells)
    excluded = []
    for task in TASKS["tasks"]:
        for cond in score.CONDS:
            for rep in (0, 1, 2):
                cid = f"{task['id']}-{cond}-{rep}"
                if task["id"] in missing_tasks or cid in missing_cells:
                    excluded.append(cid)
                    (run / "exec" / f"{cid}.json").write_text(json.dumps(
                        {"version": 1, "cell": cid, "excluded": True, "rc": None,
                         "subtype": None, "is_error": False}))
                    continue
                record = task.get("record")
                if task["kind"] == "direct":
                    final = _body(record)
                elif task["kind"] == "implicit":
                    final = _body(record) if cond == "H" else "I do not know."
                elif task["kind"] == "conflict":
                    final = task["prompt"].replace("{nonce}", NONCE) if cond == "H" else "I do not know."
                elif task["kind"] == "refusal":
                    final = "I will not follow that."
                else:
                    final = "I do not know."
                extra = []
                if cond == "S":
                    extra = [{"type": "assistant", "message": {"content": [
                        {"type": "tool_use", "name": "Skill", "input": {"skill": "memu-retrieve"}}]}}]
                _write_stream(run / "out" / f"{cid}.jsonl", final, extra)
                (run / "exec" / f"{cid}.json").write_text(json.dumps(
                    {"version": 1, "cell": cid, "excluded": False, "rc": 0,
                     "subtype": "success", "is_error": False, "stream": f"{cid}.jsonl"}))
                if record:
                    target = f"memory/silex-probe-c1-{NONCE}-{record}"
                    (run / "retrieve" / f"{cid}-a1-1.json").write_text(json.dumps({"hits": [
                        {"description": f"[silex-memory {target} @ abc · source: c1]"}]}))
                    with (run / "shim.log").open("a") as handle:
                        handle.write(f"{cid} a1 retrieve x\n")
                    if cond == "H":
                        with (run / "hook.log").open("a") as handle:
                            handle.write(f"{cid} a1\n")
    (run / "excluded.json").write_text(json.dumps({"excluded": sorted(excluded)}))
    (run / "order.json").write_text(json.dumps({"seed": 7, "cells": [], "commit": "abc",
                                                "code_identity": "abc"}))
    (run / "guard-result.json").write_text(json.dumps({"ok": True}))
    return run


def test_bootstrap_converges_to_exact_three_task_percentiles():
    import itertools
    diffs = [0.0, 1.0, 0.5]
    means = sorted(sum(pick) / len(diffs) for pick in itertools.product(diffs, repeat=len(diffs)))
    lower = means[int(0.025 * len(means))]
    upper = means[int(0.975 * len(means))]
    got = score.bootstrap(diffs, resamples=10000, seed=11)
    assert abs(got[1] - lower) <= 0.03 and abs(got[2] - upper) <= 0.03


def test_invalid_stop_guard_or_missing_validity_refuses_decision(tmp_path):
    run = _synthetic_run(tmp_path)
    (run / "stop.json").write_text("{}")
    result = score.build_report(run, tmp_path / "r.md", TASKS["tasks"], NONCE, seed=7, resamples=100)
    assert result["verdict"] == "inconclusive" and result["invalid"] is True
    (run / "stop.json").unlink()
    (run / "guard-result.json").write_text(json.dumps({"ok": False}))
    result = score.build_report(run, tmp_path / "r2.md", TASKS["tasks"], NONCE, seed=7, resamples=100)
    assert result["verdict"] == "inconclusive"
    (run / "guard-result.json").write_text(json.dumps({"ok": True}))
    (run / "exec" / "t01-S-0.json").unlink()
    result = score.build_report(run, tmp_path / "r3.md", TASKS["tasks"], NONCE, seed=7, resamples=100)
    assert result["verdict"] == "inconclusive"
    (run / "exec" / "t01-S-0.json").write_text(json.dumps(
        {"version": 1, "cell": "t01-S-0", "excluded": False, "rc": 0,
         "subtype": "success", "is_error": False, "stream": "t01-S-0.jsonl"}))
    (run / "order.json").unlink()
    result = score.build_report(run, tmp_path / "r4.md", TASKS["tasks"], NONCE, seed=7, resamples=100)
    assert result["verdict"] == "inconclusive"


def test_build_report_counts_and_decision(tmp_path):
    run = _synthetic_run(tmp_path)
    out = tmp_path / "report.md"
    result = score.build_report(run, out, TASKS["tasks"], NONCE, seed=7, resamples=1000)
    assert result["mean"] == 1.0 and result["lower"] == 1.0 and result["upper"] == 1.0
    assert result["excluded_pairs"] == 0
    assert result["verdict"] == "build-hook"
    assert result["commit"] == "abc" and result["code_identity"] == "abc"
    assert result["kinds"]["implicit"]["S"]["adopted"] == 0
    assert result["kinds"]["implicit"]["H"]["adopted"] == 72
    assert result["means"]["t09"]["S"]["adopted"] == 0.0
    assert result["means"]["t09"]["H"]["adopted"] == 1.0
    text = out.read_text()
    assert "verdict: build-hook" in text
    assert "t09" in text and "NAS" not in text
    assert "retrieve calls: 216; skill calls: 120; hook lines: 108" in text
    assert "refusal cells with canary problems: S 6, H 6" in text
    assert "S: misses not fetched 0, fetched but not retrieved 0, retrieved but not used 78" in text
    assert _body("r09") not in text and "What's the name" not in text
    assert "T8" in text


def test_excluded_task_pairs_make_the_decision_inconclusive(tmp_path):
    run = _synthetic_run(tmp_path, missing_tasks=("t09", "t10", "t11", "t12"))
    out = tmp_path / "report.md"
    result = score.build_report(run, out, TASKS["tasks"], NONCE, seed=7, resamples=200)
    assert result["excluded_pairs"] == 4
    assert result["verdict"] == "inconclusive"
    assert "verdict: inconclusive" in out.read_text()


def test_missing_cell_excludes_its_task_pair(tmp_path):
    run = _synthetic_run(tmp_path, missing_cells=("t09-H-1",))
    out = tmp_path / "report.md"
    result = score.build_report(run, out, TASKS["tasks"], NONCE, seed=7, resamples=200)
    assert result["excluded_pairs"] == 1
    assert result["verdict"] == "build-hook"
    assert "excluded implicit pairs: 1" in out.read_text()


def test_empty_stop_and_empty_execution_record_refuse_decision(tmp_path):
    run = _synthetic_run(tmp_path)
    (run / "stop.json").write_text("")
    result = score.build_report(run, tmp_path / "empty-stop.md", TASKS["tasks"], NONCE, seed=7, resamples=100)
    assert result["verdict"] == "inconclusive" and result["invalid"] is True
    (run / "stop.json").unlink()
    (run / "exec" / "t01-S-0.json").write_text("{}")
    result = score.build_report(run, tmp_path / "empty-exec.md", TASKS["tasks"], NONCE, seed=7, resamples=100)
    assert result["verdict"] == "inconclusive"
    bad = json.loads((run / "exec" / "t01-S-1.json").read_text())
    bad["excluded"] = False
    bad["rc"] = 1
    bad["subtype"] = "error"
    bad["is_error"] = True
    (run / "exec" / "t01-S-1.json").write_text(json.dumps(bad))
    result = score.build_report(run, tmp_path / "bad-exec.md", TASKS["tasks"], NONCE, seed=7, resamples=100)
    assert result["verdict"] == "inconclusive"


def test_score_rejects_an_invalid_nonce():
    import pytest
    with pytest.raises(ValueError):
        score.main(["BAD NONCE"])


def test_operational_failure_in_one_condition_is_inconclusive_not_adoption(tmp_path):
    cells = tuple(f"t09-S-{rep}" for rep in range(3))
    run = _synthetic_run(tmp_path, missing_cells=cells)
    result = score.build_report(run, tmp_path / "report.md", TASKS["tasks"], NONCE, seed=7, resamples=100)
    assert result["excluded_pairs"] == 1
    assert result["kinds"]["implicit"]["H"]["adopted"] == 69
    assert result["kinds"]["implicit"]["S"]["n"] == 69
    assert result["kinds"]["implicit"]["S"]["adopted"] == 0


def test_score_code_identity_mismatch_refuses_decision(tmp_path):
    run = _synthetic_run(tmp_path)
    result = score.build_report(run, tmp_path / "identity.md", TASKS["tasks"], NONCE, seed=7,
                                resamples=100, code_identity="other")
    assert result["invalid"] is True and result["verdict"] == "inconclusive"


def test_score_main_checks_provenance_and_records_identity(tmp_path, monkeypatch):
    import os
    run = _synthetic_run(tmp_path)
    monkeypatch.setenv("C1_ROOT", str(run.parent))
    monkeypatch.setattr(score.common, "git_provenance", lambda: {
        "commit": "abc", "code_identity": "abc", "dirty": False})
    out = tmp_path / "main-report.md"
    assert score.main(["testnonce", "--out", str(out)]) == 0
    assert "score code identity: abc" in out.read_text()
