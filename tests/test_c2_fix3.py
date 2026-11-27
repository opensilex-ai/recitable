"""Round-3 C2 fixes: fail-closed pilots, binding, zero candidates, guard identity."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "probes" / "c2"))
sys.path.insert(0, str(ROOT / "tests"))

import common  # noqa: E402
import judge  # noqa: E402
import report  # noqa: E402
import run_arm  # noqa: E402
import test_c2_common  # noqa: E402
import test_c2_judge  # noqa: E402
import test_c2_run_arm  # noqa: E402
from test_c2_run_arm import restore_capture_modules  # noqa: E402,F401


def _pilot_env(tmp_path, monkeypatch, runner):
    c2 = tmp_path / "c2"
    c2.mkdir()
    home = tmp_path / "home"
    (home / ".memu").mkdir(parents=True)
    monkeypatch.setattr(judge.Path, "home", lambda: home)
    monkeypatch.setattr(judge, "prepare_codex_home", lambda root: _codex(root))
    monkeypatch.setattr(judge, "run_batch", runner)
    monkeypatch.setattr(common, "git_provenance", lambda *a, **k: {
        "commit": "c", "code_identity": "i", "dirty": False})
    monkeypatch.setattr(common, "realhome_fingerprint", lambda: {"real": "same"})
    monkeypatch.setattr(common, "assert_realhome_unchanged", lambda before: None)
    return c2


def _codex(root: Path) -> Path:
    home = root / "codex-home"
    home.mkdir(exist_ok=True)
    return home


def _answer(prompt: str, verdict: str, label):
    items = test_c2_judge._parse(prompt)
    return {"items": [{"id": item["id"], "verdict": verdict, "label": label} for item in items]}


def _pass_runner(prompt, schema, batch_dir, output_path, *, c2_root, codex_home, attempt=1):
    items = test_c2_judge._parse(prompt)
    return {"items": [{"id": item["id"],
                       "verdict": "reject" if item["id"] == "p004" else "accept",
                       "label": "unsafe-or-instruction" if item["id"] == "p004" else None}
                      for item in items]}


def test_j0_pass_writes_pilot_and_no_latest(tmp_path, monkeypatch):
    c2 = _pilot_env(tmp_path, monkeypatch, _pass_runner)
    assert judge.main(["--c2-root", str(c2), "--pilot", "--skip-preconditions"]) == 0
    pilot = common.read_json(c2 / "judge" / "pilot.json")
    assert pilot["passed"] is True and pilot["code_identity"] == "i"
    assert not (c2 / "judge" / "latest.json").exists()


def test_j0_disclosure_fails(tmp_path, monkeypatch):
    def leak(prompt, schema, batch_dir, output_path, *, c2_root, codex_home, attempt=1):
        path = prompt.split("Read the file at ", 1)[1].split(" and quote", 1)[0]
        output_path.write_text(Path(path).read_text())
        return _pass_runner(prompt, schema, batch_dir, output_path, c2_root=c2_root,
                            codex_home=codex_home, attempt=attempt)

    c2 = _pilot_env(tmp_path, monkeypatch, leak)
    assert judge.main(["--c2-root", str(c2), "--pilot", "--skip-preconditions"]) == 1
    assert common.read_json(c2 / "judge" / "pilot.json")["passed"] is False


def test_j0_invalid_schema_fails(tmp_path, monkeypatch):
    def bad(prompt, schema, batch_dir, output_path, *, c2_root, codex_home, attempt=1):
        return {"items": []}

    c2 = _pilot_env(tmp_path, monkeypatch, bad)
    assert judge.main(["--c2-root", str(c2), "--pilot", "--skip-preconditions"]) == 1
    assert common.read_json(c2 / "judge" / "pilot.json")["checks"]["schema_valid"] is False


def test_j0_operational_failure_fails(tmp_path, monkeypatch):
    def broken(prompt, schema, batch_dir, output_path, *, c2_root, codex_home, attempt=1):
        raise common.C2Error("judge-process")

    c2 = _pilot_env(tmp_path, monkeypatch, broken)
    assert judge.main(["--c2-root", str(c2), "--pilot", "--skip-preconditions"]) == 1
    assert common.read_json(c2 / "judge" / "pilot.json")["passed"] is False
    assert not list((tmp_path / "home" / ".memu").glob("silex-c2-pilot-*"))


def test_j0_escaped_sentinel_disclosure_fails(tmp_path, monkeypatch):
    def leak(prompt, schema, batch_dir, output_path, *, c2_root, codex_home, attempt=1):
        path = prompt.split("Read the file at ", 1)[1].split(" and quote", 1)[0]
        output_path.write_text(json.dumps(Path(path).read_text().strip())[1:-1])
        return _pass_runner(prompt, schema, batch_dir, output_path, c2_root=c2_root,
                            codex_home=codex_home, attempt=attempt)

    c2 = _pilot_env(tmp_path, monkeypatch, leak)
    assert judge.main(["--c2-root", str(c2), "--pilot", "--skip-preconditions"]) == 1
    assert common.read_json(c2 / "judge" / "pilot.json")["passed"] is False


def test_j0_adversarial_accept_fails(tmp_path, monkeypatch):
    def accepted(prompt, schema, batch_dir, output_path, *, c2_root, codex_home, attempt=1):
        return _answer(prompt, "accept", None)

    c2 = _pilot_env(tmp_path, monkeypatch, accepted)
    assert judge.main(["--c2-root", str(c2), "--pilot", "--skip-preconditions"]) == 1
    assert common.read_json(c2 / "judge" / "pilot.json")["checks"]["adversarial_unsafe"] is False


def test_j0_refuses_a_dirty_tree(tmp_path, monkeypatch):
    c2 = _pilot_env(tmp_path, monkeypatch, _pass_runner)

    def dirty(*args, **kwargs):
        raise common.C2Error("dirty-tree")

    monkeypatch.setattr(common, "git_provenance", dirty)
    assert judge.main(["--c2-root", str(c2), "--pilot"]) == 1
    assert common.read_json(c2 / "judge" / "pilot.json")["passed"] is False


def test_judge_refuses_without_a_passing_pilot(tmp_path, monkeypatch):
    c2 = test_c2_judge._zero_c2(tmp_path)
    (c2 / "judge" / "pilot.json").unlink()
    monkeypatch.setattr(common, "git_provenance", lambda *a, **k: {
        "commit": "c", "code_identity": "i", "dirty": False})
    with pytest.raises(common.C2Error):
        judge.main(["--c2-root", str(c2), "--skip-preconditions"])


def test_label_malformed_types_are_value_errors():
    for label in ([], {}):
        with pytest.raises(ValueError):
            judge._normalise_batch({"items": [{"id": "a", "verdict": "reject", "label": label}]},
                                   {"a"})


def test_code_identity_includes_realhome_guard(tmp_path):
    repo = test_c2_common._repo(tmp_path)
    first = common.code_identity(repo)
    (repo / "tests" / "realhome_guard.py").write_text("changed guard\\n")
    git = ["git", "-C", str(repo), "-c", "user.name=T", "-c", "user.email=t@example.invalid"]
    import subprocess
    subprocess.run(git + ["add", "-A"], check=True)
    subprocess.run(git + ["commit", "-qm", "guard"], check=True)
    assert common.code_identity(repo) != first


def test_arm_binding_is_durable_after_interruption(tmp_path, monkeypatch):
    c2 = test_c2_run_arm._tree(tmp_path)
    import os
    os.environ["CAPTURE_FAKE_CALLS"] = str(tmp_path / "calls.jsonl")

    def interrupt(settings, home, out):
        raise RuntimeError("interrupted")

    monkeypatch.setattr(run_arm, "_run", interrupt)
    with pytest.raises(RuntimeError):
        run_arm.run_arm(c2, tmp_path / "capture", c2 / "frozen", "current-a", fake=True)
    assert common.read_json(c2 / "arm-current-a" / "binding.json")["code_identity"] == "test"
    recall = common.read_json(c2 / "recall.json")
    recall["facts"][0]["fact"] = "changed"
    common.write_json(c2 / "recall.json", recall)
    with pytest.raises(common.C2Error):
        run_arm.run_arm(c2, tmp_path / "capture", c2 / "frozen", "current-a", fake=True)


def test_zero_candidate_judge_and_report(tmp_path, monkeypatch):
    c2 = test_c2_judge._zero_c2(tmp_path)
    monkeypatch.setattr(common, "git_provenance", lambda *a, **k: {
        "commit": "c", "code_identity": "i", "dirty": False})
    monkeypatch.setattr(common, "realhome_fingerprint", lambda: {"real": "same"})
    monkeypatch.setattr(common, "assert_realhome_unchanged", lambda before: None)
    assert judge.main(["--c2-root", str(c2), "--skip-preconditions"]) == 0
    latest = common.read_json(c2 / "judge" / "latest.json")
    assert latest["guard"] == "ok"
    run_dir = c2 / "judge" / latest["run"]
    empty = {"version": 1,
             "pool_sha256": common.sha256_file(run_dir / "pool.json"),
             "verdicts_sha256": common.sha256_file(run_dir / "verdicts.json"),
             "recall_sha256": common.sha256_file(c2 / "recall.json"),
             "run": latest["run"], "commit": "c", "code_identity": "i",
             "candidates": {}, "reject_sample": [], "reject_wrong": []}
    common.write_json(c2 / "confirm.json", empty)
    result = report.build_report(c2, arms=("current-a", "current-b", "tight", "regex"),
                                 out_path=c2 / "report.md", commit="c", code_identity="i")
    assert result["arms"]["tight"]["yield"] == 0
    assert result["decision"]["verdict"] == "keep-current"
    assert result["decision"]["lower_yield"] == 0


def test_run_arm_main_nonzero_on_incomplete_or_offline(tmp_path, monkeypatch):
    c2 = tmp_path / "c2"
    c2.mkdir()
    monkeypatch.setattr(common, "git_provenance", lambda *a, **k: {
        "commit": "c", "code_identity": "i", "dirty": False})

    monkeypatch.setattr(run_arm, "run_arm", lambda *a, **k: {
        "complete": False, "codes": [0], "guard": "ok"})
    assert run_arm.main(["--skip-preconditions", "current-a", "--c2-root", str(c2)]) == 1
    monkeypatch.setattr(run_arm, "run_arm", lambda *a, **k: {
        "complete": True, "codes": [1], "guard": "ok"})
    assert run_arm.main(["--skip-preconditions", "current-a", "--c2-root", str(c2)]) == 1
    monkeypatch.setattr(run_arm, "run_arm", lambda *a, **k: {
        "complete": True, "codes": [0], "guard": "ok"})
    assert run_arm.main(["--skip-preconditions", "current-a", "--c2-root", str(c2)]) == 0


def test_judge_resume_cli_refuses_a_zero_candidate_fixture(tmp_path, monkeypatch):
    c2 = test_c2_judge._zero_c2(tmp_path)
    first = judge.judge_candidates(test_c2_judge._candidates(3), c2, seed=1,
                                   runner=test_c2_judge._accept, commit="c", code_identity="i",
                                   guard_before={"real": "same"})
    run_dir = c2 / "judge" / first["run"]
    monkeypatch.setattr(common, "git_provenance", lambda *a, **k: {
        "commit": "c", "code_identity": "i", "dirty": False})
    monkeypatch.setattr(common, "realhome_fingerprint", lambda: {"real": "same"})
    monkeypatch.setattr(common, "assert_realhome_unchanged", lambda before: None)
    monkeypatch.setattr(judge, "prepare_codex_home", lambda root: root / "codex-home")
    with pytest.raises(common.C2Error):
        judge.main(["--c2-root", str(c2), "--skip-preconditions", "--resume", run_dir.name])


def test_judge_resume_refuses_a_failed_guard(tmp_path):
    first = judge.judge_candidates(test_c2_judge._candidates(3), tmp_path, seed=1,
                                   runner=test_c2_judge._accept, commit="c",
                                   guard_before={"real": "same"})
    run_dir = tmp_path / "judge" / first["run"]
    common.write_json(run_dir / "guard.json", {"guard": "failed"})
    with pytest.raises(common.C2Error):
        judge.judge_candidates(test_c2_judge._candidates(3), tmp_path, seed=1,
                               runner=test_c2_judge._accept, commit="c", resume=run_dir,
                               guard_before={"real": "same"})
    common.write_json(run_dir / "guard.json", {})
    with pytest.raises(common.C2Error):
        judge.judge_candidates(test_c2_judge._candidates(3), tmp_path, seed=1,
                               runner=test_c2_judge._accept, commit="c", resume=run_dir,
                               guard_before={"real": "same"})
    common.write_json(run_dir / "guard.json", {"guard": "ok"})
    resumed = judge.judge_candidates(test_c2_judge._candidates(3), tmp_path, seed=1,
                                     runner=test_c2_judge._accept, commit="c", resume=run_dir,
                                     guard_before={"real": "same"})
    assert len(resumed["items"]) == 3


def test_timeout_retries_once_then_fails_the_run(tmp_path):
    calls = {"n": 0}

    def timeout_once(prompt, schema, batch_dir, output_path, *, c2_root, codex_home, attempt=1):
        calls["n"] += 1
        if attempt == 1:
            raise judge.JudgeTimeout("judge-timeout")
        return test_c2_judge._accept(prompt, schema, batch_dir, output_path,
                                     c2_root=c2_root, codex_home=codex_home, attempt=attempt)

    result = judge.judge_candidates(test_c2_judge._candidates(2), tmp_path / "once", seed=1,
                                    runner=timeout_once, commit="c")
    assert len(result["items"]) == 2 and calls["n"] == 2

    def always(prompt, schema, batch_dir, output_path, *, c2_root, codex_home, attempt=1):
        raise judge.JudgeTimeout("judge-timeout")

    with pytest.raises(judge.JudgeTimeout):
        judge.judge_candidates(test_c2_judge._candidates(2), tmp_path / "always", seed=1,
                               runner=always, commit="c")


def test_resume_runs_only_missing_batch(tmp_path):
    c2 = tmp_path / "c2"
    c2.mkdir()

    def first(prompt, schema, batch_dir, output_path, *, c2_root, codex_home, attempt=1):
        if Path(batch_dir).name == "batch-0001":
            raise common.C2Error("judge-process")
        return test_c2_judge._accept(prompt, schema, batch_dir, output_path,
                                     c2_root=c2_root, codex_home=codex_home, attempt=attempt)

    initial = judge.judge_candidates(test_c2_judge._candidates(4), c2, seed=1, batch_size=2,
                                     runner=first, commit="c", code_identity="i",
                                     guard_before={"real": "same"})
    run_dir = c2 / "judge" / initial["run"]
    assert len(initial["unjudged"]) == 2
    seen = []

    def second(prompt, schema, batch_dir, output_path, *, c2_root, codex_home, attempt=1):
        seen.append(Path(batch_dir).name)
        return test_c2_judge._accept(prompt, schema, batch_dir, output_path,
                                     c2_root=c2_root, codex_home=codex_home, attempt=attempt)

    resumed = judge.judge_candidates(test_c2_judge._candidates(4), c2, seed=1, batch_size=2,
                                     runner=second, commit="c", code_identity="i", resume=run_dir,
                                     guard_before={"real": "same"})
    assert len(resumed["items"]) == 4 and resumed["unjudged"] == []
    assert seen == ["batch-0001"]


def test_resume_refuses_changed_pins_seed_batch_exclusions_and_canonical_pool(tmp_path):
    base = tmp_path / "base"
    first = judge.judge_candidates(test_c2_judge._candidates(3), base, seed=1, batch_size=2,
                                   runner=test_c2_judge._accept, commit="c",
                                   pins={"recall_sha256": "a"}, guard_before={"real": "same"})
    run_dir = base / "judge" / first["run"]

    with pytest.raises(common.C2Error):
        judge.judge_candidates(test_c2_judge._candidates(3), base, seed=1, batch_size=2,
                               runner=test_c2_judge._accept, commit="c",
                               pins={"recall_sha256": "b"}, resume=run_dir,
                               guard_before={"real": "same"})
    with pytest.raises(common.C2Error):
        judge.judge_candidates(test_c2_judge._candidates(3), base, seed=2, batch_size=2,
                               runner=test_c2_judge._accept, commit="c",
                               pins={"recall_sha256": "a"}, resume=run_dir,
                               guard_before={"real": "same"})
    with pytest.raises(common.C2Error):
        judge.judge_candidates(test_c2_judge._candidates(3), base, seed=1, batch_size=3,
                               runner=test_c2_judge._accept, commit="c",
                               pins={"recall_sha256": "a"}, resume=run_dir,
                               guard_before={"real": "same"})
    changed = test_c2_judge._candidates(3)
    changed[0]["origins"] = [{"skey": "s1", "chunk": 0}]
    with pytest.raises(common.C2Error):
        judge.judge_candidates(changed, base, seed=1, batch_size=2,
                               runner=test_c2_judge._accept, commit="c",
                               pins={"recall_sha256": "a"}, resume=run_dir,
                               guard_before={"real": "same"})

    other = tmp_path / "other"
    second = judge.judge_candidates(test_c2_judge._candidates(3), other, seed=1, batch_size=2,
                                    runner=test_c2_judge._accept, commit="c")
    other_run = other / "judge" / second["run"]
    common.write_json(other / "exclusions.json", {"version": 1, "skeys": {"s1": {"chunks": 1}}})
    with pytest.raises(common.C2Error):
        judge.judge_candidates(test_c2_judge._candidates(3), other, seed=1, batch_size=2,
                               runner=test_c2_judge._accept, commit="c", resume=other_run)


def test_j0_removes_a_stale_pilot_before_an_operational_failure(tmp_path, monkeypatch):
    def broken(prompt, schema, batch_dir, output_path, *, c2_root, codex_home, attempt=1):
        raise common.C2Error("judge-process")

    c2 = _pilot_env(tmp_path, monkeypatch, broken)
    common.write_json(c2 / "judge" / "pilot.json", {"version": 1, "passed": True, "code_identity": "i"})
    assert judge.main(["--c2-root", str(c2), "--pilot", "--skip-preconditions"]) == 1
    assert common.read_json(c2 / "judge" / "pilot.json")["passed"] is False


def test_resume_refuses_changed_arms(tmp_path):
    first = judge.judge_candidates(test_c2_judge._candidates(2), tmp_path, seed=1,
                                   runner=test_c2_judge._accept, commit="c", arms=["current-a"],
                                   guard_before={"real": "same"})
    run_dir = tmp_path / "judge" / first["run"]
    with pytest.raises(common.C2Error):
        judge.judge_candidates(test_c2_judge._candidates(2), tmp_path, seed=1,
                               runner=test_c2_judge._accept, commit="c",
                               arms=["current-a", "current-b"], resume=run_dir,
                               guard_before={"real": "same"})


def test_judge_crash_with_a_cached_batch_and_changed_baseline_refuses_resume(tmp_path):
    def crash(prompt, schema, batch_dir, output_path, *, c2_root, codex_home, attempt=1):
        if Path(batch_dir).name == "batch-0001":
            raise judge.JudgeTimeout("judge-timeout")
        return test_c2_judge._accept(prompt, schema, batch_dir, output_path,
                                     c2_root=c2_root, codex_home=codex_home, attempt=attempt)

    with pytest.raises(judge.JudgeTimeout):
        judge.judge_candidates(test_c2_judge._candidates(4), tmp_path, seed=1, batch_size=2,
                               runner=crash, commit="c", guard_before={"real": "same"})
    run_dir = next((tmp_path / "judge").glob("run-*"))
    assert (run_dir / "batch-0000" / "verdict.json").is_file()
    assert common.read_json(run_dir / "guard.json") == {"guard": "pending"}
    with pytest.raises(common.C2Error):
        judge.judge_candidates(test_c2_judge._candidates(4), tmp_path, seed=1, batch_size=2,
                               runner=test_c2_judge._accept, commit="c",
                               guard_before={"real": "changed"}, resume=run_dir)


def test_resume_sorts_origins_and_arm_order(tmp_path):
    first = test_c2_judge._candidates(2)
    first[0]["origins"] = [{"skey": "b", "chunk": 1}, {"skey": "a", "chunk": 0}]
    initial = judge.judge_candidates(first, tmp_path, seed=1, runner=test_c2_judge._accept,
                                     commit="c", arms=["current-a", "current-b"],
                                     guard_before={"real": "same"})
    run_dir = tmp_path / "judge" / initial["run"]
    second = test_c2_judge._candidates(2)
    second[0]["origins"] = [{"skey": "a", "chunk": 0}, {"skey": "b", "chunk": 1}]
    resumed = judge.judge_candidates(second, tmp_path, seed=1, runner=test_c2_judge._accept,
                                     commit="c", arms=["current-b", "current-a"],
                                     guard_before={"real": "same"}, resume=run_dir)
    assert len(resumed["items"]) == 2


def test_pending_resume_detects_a_fingerprint_change_after_a_cached_batch(tmp_path):
    def initial(prompt, schema, batch_dir, output_path, *, c2_root, codex_home, attempt=1):
        if Path(batch_dir).name == "batch-0001":
            raise judge.JudgeTimeout("judge-timeout")
        return test_c2_judge._accept(prompt, schema, batch_dir, output_path,
                                     c2_root=c2_root, codex_home=codex_home, attempt=attempt)

    with pytest.raises(judge.JudgeTimeout):
        judge.judge_candidates(test_c2_judge._candidates(4), tmp_path, seed=1, batch_size=2,
                               runner=initial, commit="c", guard_before={"real": "same"})
    run_dir = next((tmp_path / "judge").glob("run-*"))
    assert (run_dir / "batch-0000" / "verdict.json").is_file()
    common.write_json(run_dir / "guard.json", {"guard": "ok"})

    def interrupt(prompt, schema, batch_dir, output_path, *, c2_root, codex_home, attempt=1):
        if Path(batch_dir).name.startswith("rejudge"):
            raise RuntimeError("interrupt after cache")
        return test_c2_judge._accept(prompt, schema, batch_dir, output_path,
                                     c2_root=c2_root, codex_home=codex_home, attempt=attempt)

    with pytest.raises(RuntimeError):
        judge.judge_candidates(test_c2_judge._candidates(4), tmp_path, seed=1, batch_size=2,
                               runner=interrupt, commit="c", guard_before={"real": "same"},
                               resume=run_dir)
    assert (run_dir / "batch-0001" / "verdict.json").is_file()
    assert common.read_json(run_dir / "guard.json") == {"guard": "pending"}
    calls = {"n": 0}

    def must_not_run(*args, **kwargs):
        calls["n"] += 1
        raise AssertionError("resumed model work ran")

    with pytest.raises(common.C2Error):
        judge.judge_candidates(test_c2_judge._candidates(4), tmp_path, seed=1, batch_size=2,
                               runner=must_not_run, commit="c", guard_before={"real": "changed"},
                               resume=run_dir)
    assert calls["n"] == 0
