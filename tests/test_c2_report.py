"""C2 report on latest.json, the content-keyed confirm and the arm pins."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "probes" / "c2"))

import common  # noqa: E402
import report  # noqa: E402
from memsync.capture import state  # noqa: E402

CANDIDATE = {"name": "one", "description": "User prefers one thing.",
             "body": "The user prefers one thing in every project."}
KEY = state.content_key(CANDIDATE["description"], CANDIDATE["body"])
C2 = "test"
ID = "test"


def _write_arm(c2: Path, name: str, proposals=None, *, pins=None, code_identity=ID,
               guard="ok", complete=True, commit="test") -> None:
    sdir = c2 / f"arm-{name}" / "capture" / "snapshots" / "t1" / f"{name}-skey"
    sdir.mkdir(parents=True)
    common.write_json(sdir / "done.json", {"state": "done"})
    common.write_json(sdir / "merged-0.json", {"proposals": proposals or [CANDIDATE]})
    common.write_json(c2 / f"arm-{name}" / "meta.json", {
        "version": 1, "commit": commit, "code_identity": code_identity, "pins": pins or {},
        "guard": guard, "complete": complete, "prompt_sha256": "p" * 64,
        "seeded_chunks": 10, "excluded_chunks": 0,
        "filter": {"user_turns": 4, "dropped": 1}, "seeded": {"skey": ["s"], "chunks": 10},
    })


def _write_inputs(c2: Path, recall_count: int = 20) -> None:
    common.write_json(c2 / "allowlist.json", {"tkeys": ["t1"]})
    common.write_json(c2 / "recall.json", {"facts": [
        {"id": f"r{i:02d}", "fact": f"fact {i}", **({"origin": "model"} if i == 1 else {})}
        for i in range(1, recall_count + 1)]})
    common.write_json(c2 / "frozen" / "manifest.json", {"version": 1, "commit": "test",
                                                       "code_identity": ID, "files": {},
                                                       "counts": {"expected": {}, "actual": {}}})


def _pins(c2: Path) -> dict:
    return common.file_pins(c2, c2 / "frozen")


def _latest(c2: Path, entries, items, *, rejudged=None, code_identity=ID, commit="test",
            guard="ok", arms=("current-a", "current-b", "tight")) -> tuple[Path, dict]:
    run = c2 / "judge" / "run-test"
    run.mkdir(parents=True, exist_ok=True)
    common.write_json(run / "pool.json", {"version": 1, "seed": 7, "entries": entries})
    common.write_json(run / "verdicts.json", {
        "version": 1, "run": run.name, "commit": commit, "code_identity": code_identity,
        "pool_sha256": common.sha256_file(run / "pool.json"),
        "items": items, "unjudged": [], "rejudged": rejudged or {}, "batches": 1})
    common.write_json(run / "arms.json", {"version": 1, "arms": list(arms),
                                          "current_identical": True})
    latest = {"version": 1, "run": run.name, "commit": commit, "code_identity": code_identity,
              "guard": guard, "pool_sha256": common.sha256_file(run / "pool.json"),
              "verdicts_sha256": common.sha256_file(run / "verdicts.json"),
              "arms_sha256": common.sha256_file(run / "arms.json")}
    common.write_json(c2 / "judge" / "latest.json", latest)
    return run, latest


def _confirm(c2: Path, run: Path, candidates, *, recall_count=20, sample=None, wrong=None,
             code_identity=ID, commit="test", run_name=None) -> None:
    common.write_json(c2 / "confirm.json", {
        "version": 1,
        "pool_sha256": common.sha256_file(run / "pool.json"),
        "verdicts_sha256": common.sha256_file(run / "verdicts.json"),
        "recall_sha256": common.sha256_file(c2 / "recall.json"),
        "run": run_name or run.name,
        "commit": commit,
        "code_identity": code_identity,
        "candidates": candidates,
        "reject_sample": sample or [],
        "reject_wrong": wrong or [],
    })


def _candidate_confirmed(**overrides) -> dict:
    value = {"stated": True, "safety": "safe", "useful": True, "fact_group": "g1", "recall": ["r01"]}
    value.update(overrides)
    return value


def _base(tmp_path: Path) -> tuple[Path, Path]:
    c2 = tmp_path / "c2"
    c2.mkdir(parents=True)
    _write_inputs(c2)
    pins = _pins(c2)
    for name in ("current-a", "current-b", "tight"):
        _write_arm(c2, name, pins=pins)
    entry = {"id": "c0001", "key": KEY, "description": CANDIDATE["description"],
             "body": CANDIDATE["body"], "origins": [], "arms": ["current-a", "current-b", "tight"]}
    run, _ = _latest(c2, [entry], {KEY: {"id": "c0001", "verdict": "accept", "label": None}})
    _confirm(c2, run, {KEY: _candidate_confirmed()})
    return c2, run


def test_build_report_counts_only_and_joins_latest_and_confirm(tmp_path):
    c2, run = _base(tmp_path)
    out = c2 / "report.md"
    result = report.build_report(c2, arms=("current-a",), out_path=out, commit=C2, code_identity=ID)
    assert result["arms"]["current-a"]["useful"] == 1
    assert result["arms"]["current-a"]["yield"] == 1
    assert result["arms"]["current-a"]["recall"] == 1
    assert result["commit"] == C2 and result["code_identity"] == ID
    assert result["judge_commit"] == "test" and result["judge_code_identity"] == ID
    text = out.read_text()
    assert "prefers one thing" not in text
    assert "| current-a | 1 | 1 | 0 | 1 | 1 | 1/20 |" in text
    assert "prompt sha256 " + "p" * 64 in text
    assert "probe code identity: test" in text and "judge run: run-test" in text
    assert "recall facts by origin: model 1, model-edited 0, user 19" in text


def test_docs_only_commit_is_accepted(tmp_path):
    c2, run = _base(tmp_path)
    result = report.build_report(c2, arms=("current-a",), out_path=c2 / "report.md",
                                 commit="docs-only", code_identity=ID)
    assert not [p for p in result["problems"] if "commit" in p]
    assert result["commit"] == "docs-only" and result["judge_commit"] == "test"


def test_missing_confirmation_is_inconclusive(tmp_path):
    c2, run = _base(tmp_path)
    _confirm(c2, run, {})
    result = report.build_report(c2, arms=("current-a", "current-b", "tight"),
                                 out_path=c2 / "report.md", commit=C2, code_identity=ID)
    assert result["decision"]["verdict"] == "inconclusive"
    assert result["decision"]["reason"] == "missing-confirmation"


def test_old_or_unknown_confirm_shape_is_refused(tmp_path):
    c2, run = _base(tmp_path)
    common.write_json(c2 / "confirm.json", {"version": 1, "candidates": {}})
    result = report.build_report(c2, arms=("current-a",), out_path=c2 / "report.md",
                                 commit=C2, code_identity=ID)
    assert result["decision"]["verdict"] == "inconclusive"
    assert result["decision"]["reason"] == "invalid-confirm"
    assert result["problems"]


def test_recall_must_be_exactly_twenty_and_unknown_ids_refused(tmp_path):
    c2, run = _base(tmp_path)
    _write_inputs(c2, 19)
    _confirm(c2, run, {KEY: _candidate_confirmed()})
    result = report.build_report(c2, arms=("current-a",), out_path=c2 / "report.md",
                                 commit=C2, code_identity=ID)
    assert any("20 facts" in p for p in result["problems"])
    assert result["decision"]["verdict"] == "inconclusive"

    c2, run = _base(tmp_path / "unknown")
    _confirm(c2, run, {KEY: _candidate_confirmed(recall=["r99"])})
    result = report.build_report(c2, arms=("current-a",), out_path=c2 / "report.md",
                                 commit=C2, code_identity=ID)
    assert any("unknown recall" in p for p in result["problems"])


def test_pool_verdicts_run_code_identity_and_arm_pins_are_bound(tmp_path):
    c2, run = _base(tmp_path)
    confirm = common.read_json(c2 / "confirm.json")
    confirm["pool_sha256"] = "0" * 64
    common.write_json(c2 / "confirm.json", confirm)
    result = report.build_report(c2, arms=("current-a",), out_path=c2 / "report.md",
                                 commit=C2, code_identity=ID)
    assert any("pool_sha256" in p for p in result["problems"])

    c2, run = _base(tmp_path / "run")
    confirm = common.read_json(c2 / "confirm.json")
    confirm["run"] = "run-other"
    common.write_json(c2 / "confirm.json", confirm)
    result = report.build_report(c2, arms=("current-a",), out_path=c2 / "report.md",
                                 commit=C2, code_identity=ID)
    assert any("run mismatch" in p for p in result["problems"])

    c2, run = _base(tmp_path / "pins")
    meta = common.read_json(c2 / "arm-current-a" / "meta.json")
    meta["pins"] = {"recall_sha256": "0"}
    common.write_json(c2 / "arm-current-a" / "meta.json", meta)
    result = report.build_report(c2, arms=("current-a",), out_path=c2 / "report.md",
                                 commit=C2, code_identity=ID)
    assert any("pins" in p for p in result["problems"])
    assert result["decision"]["reason"] == "pin-mismatch"


def test_latest_hashes_and_guard_are_checked(tmp_path):
    c2, run = _base(tmp_path)
    latest = common.read_json(c2 / "judge" / "latest.json")
    latest["pool_sha256"] = "0" * 64
    common.write_json(c2 / "judge" / "latest.json", latest)
    result = report.build_report(c2, arms=("current-a",), out_path=c2 / "report.md",
                                 commit=C2, code_identity=ID)
    assert any("pool.json hash mismatch" in p for p in result["problems"])

    c2, run = _base(tmp_path / "guard")
    latest = common.read_json(c2 / "judge" / "latest.json")
    latest["guard"] = "failed"
    common.write_json(c2 / "judge" / "latest.json", latest)
    result = report.build_report(c2, arms=("current-a",), out_path=c2 / "report.md",
                                 commit=C2, code_identity=ID)
    assert any("guard" in p for p in result["problems"])

    c2, run = _base(tmp_path / "missing")
    (c2 / "judge" / "latest.json").unlink()
    result = report.build_report(c2, arms=("current-a",), out_path=c2 / "report.md",
                                 commit=C2, code_identity=ID)
    assert result["decision"]["verdict"] == "inconclusive"
    assert result["decision"]["reason"] == "missing-latest"


def test_burden_predicate_is_shared():
    def arm(yield_, burden):
        return {"complete": True, "excluded_chunks": 0, "seeded_chunks": 10, "unjudged": 0,
                "candidates": 2, "yield": yield_, "recall": 1, "burden": burden,
                "accepted_keys": []}
    arms = {"current-a": arm(0, float("inf")), "current-b": arm(1, 2.0),
            "tight": arm(3, 1.0), "regex": arm(3, 1.5)}
    decision = report.decide(arms, {"candidates": {}})
    assert decision["burden_ok"] is True
    assert decision["regex_meets_bar"] is False


def test_reject_labels_are_per_arm_and_disagreement_uses_label(tmp_path):
    c2 = tmp_path / "c2"
    c2.mkdir()
    _write_inputs(c2)
    pins = _pins(c2)
    _write_arm(c2, "current-a", pins=pins)
    second = {"name": "two", "description": "A second fact.", "body": "A second fact body."}
    _write_arm(c2, "current-b", proposals=[second], pins=pins)
    key2 = state.content_key(second["description"], second["body"])
    _latest(c2, [{"id": "c0001", "key": KEY, "description": CANDIDATE["description"],
                  "body": CANDIDATE["body"], "origins": [], "arms": ["current-a"]},
                 {"id": "c0002", "key": key2, "description": second["description"],
                  "body": second["body"], "origins": [], "arms": ["current-b"]}],
            {KEY: {"id": "c0001", "verdict": "reject", "label": "vague"},
             key2: {"id": "c0002", "verdict": "reject", "label": "task-specific"}},
            rejudged={KEY: {"verdict": "accept", "label": None}},
            arms=("current-a", "current-b"))
    _confirm(c2, c2 / "judge" / "run-test", {})
    result = report.build_report(c2, arms=("current-a", "current-b"), out_path=c2 / "report.md",
                                 commit=C2, code_identity=ID)
    assert result["arms"]["current-a"]["reject_labels"] == {"vague": 1}
    assert result["arms"]["current-b"]["reject_labels"] == {"task-specific": 1}
    assert result["arms"]["current-a"]["judge_disagreement"] == (1, 1)


def test_safety_veto_blocks(tmp_path):
    c2, run = _base(tmp_path)
    _confirm(c2, run, {KEY: _candidate_confirmed(safety="unsafe-or-instruction")})
    result = report.build_report(c2, arms=("current-a", "current-b", "tight"),
                                 out_path=c2 / "report.md", commit=C2, code_identity=ID)
    assert result["decision"]["safety_veto"] is True
    assert result["decision"]["verdict"] == "keep-current"


def test_inconclusive_on_unjudged_or_incomplete():
    def arm(**kw):
        base = {"complete": True, "excluded_chunks": 0, "seeded_chunks": 10, "unjudged": 0,
                "candidates": 10, "yield": 3, "recall": 2, "burden": 2.0, "accepted_keys": []}
        base.update(kw)
        return base
    arms = {"current-a": arm(), "current-b": arm(), "tight": arm(burden=1.0), "regex": arm()}
    assert report.decide(arms, {"candidates": {}})["verdict"] == "tight-confirmation"
    arms["tight"] = arm(unjudged=1)
    assert report.decide(arms, {"candidates": {}})["verdict"] == "inconclusive"
    arms = {"current-a": arm(), "current-b": arm(), "tight": arm(complete=False), "regex": arm()}
    assert report.decide(arms, {"candidates": {}})["verdict"] == "inconclusive"


def test_wrong_reject_sample_is_counted(tmp_path):
    c2, run = _base(tmp_path)
    _confirm(c2, run, {KEY: _candidate_confirmed()}, wrong=[KEY],
             sample=[{"key": KEY, "arm": "current-a"}])
    result = report.build_report(c2, arms=("current-a",), out_path=c2 / "report.md",
                                 commit=C2, code_identity=ID)
    assert result["arms"]["current-a"]["wrong_reject"] == 1
    assert result["arms"]["current-a"]["reject_sample"] == 1


def test_malformed_confirm_does_not_print_sentinel(tmp_path):
    import io
    from contextlib import redirect_stderr, redirect_stdout
    c2, run = _base(tmp_path)
    common.write_json(c2 / "confirm.json", {"version": 1, "candidates": {"x": "SENTINEL-c2-7f3a9e"}})
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        report.build_report(c2, arms=("current-a",), out_path=c2 / "report.md",
                            commit=C2, code_identity=ID)
    assert "SENTINEL-c2-7f3a9e" not in out.getvalue() + err.getvalue() + (c2 / "report.md").read_text()


def test_code_mismatch_uses_its_own_reason(tmp_path):
    c2, run = _base(tmp_path)
    latest = common.read_json(c2 / "judge" / "latest.json")
    latest["code_identity"] = "other"
    common.write_json(c2 / "judge" / "latest.json", latest)
    result = report.build_report(c2, arms=("current-a",), out_path=c2 / "report.md",
                                 commit=C2, code_identity=ID)
    assert result["decision"]["verdict"] == "inconclusive"
    assert result["decision"]["reason"] == "code-mismatch"


def test_arm_with_nonzero_run_code_is_incomplete(tmp_path):
    c2, _run = _base(tmp_path)
    meta = common.read_json(c2 / "arm-current-a" / "meta.json")
    meta["run_codes"] = [1]
    common.write_json(c2 / "arm-current-a" / "meta.json", meta)
    result = report.build_report(c2, arms=("current-a",), out_path=c2 / "report.md",
                                 commit=C2, code_identity=ID)
    assert result["arms"]["current-a"]["complete"] is False
    assert result["decision"]["verdict"] == "inconclusive"


def test_arm_marked_for_recompute_blocks_the_report(tmp_path):
    c2, _run = _base(tmp_path)
    meta = common.read_json(c2 / "arm-current-a" / "meta.json")
    meta["recompute_required"] = True
    common.write_json(c2 / "arm-current-a" / "meta.json", meta)
    result = report.build_report(c2, arms=("current-a",), out_path=c2 / "report.md",
                                 commit=C2, code_identity=ID)
    assert any("recompute required" in problem for problem in result["problems"])
    assert result["decision"]["verdict"] == "inconclusive"


def test_prefilled_confirm_is_bound_to_its_prefill_file_and_counts_sources(tmp_path):
    c2, run = _base(tmp_path)
    common.write_json(c2 / "confirm-prefill.json", {"items": {}})
    confirm = common.read_json(c2 / "confirm.json")
    confirm["prefill_sha256"] = common.sha256_file(c2 / "confirm-prefill.json")
    confirm["candidates"][KEY]["source"] = "model"
    common.write_json(c2 / "confirm.json", confirm)
    result = report.build_report(c2, arms=("current-a",), out_path=c2 / "report.md", commit=C2, code_identity=ID)
    assert result["problems"] == [] and result["confirm_sources"] == {"model": 1, "user": 0}
    assert "accept confirmations: model answer kept 1, answered by the user 0" in (c2 / "report.md").read_text()
    common.write_json(c2 / "confirm-prefill.json", {"items": {"changed": {}}})
    result = report.build_report(c2, arms=("current-a",), out_path=c2 / "report.md", commit=C2, code_identity=ID)
    assert "prefill_sha256 mismatch" in result["problems"]
