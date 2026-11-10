"""C2 judge: strict object schema, fresh run dirs, retries, env and guard."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "probes" / "c2"))

import common  # noqa: E402
import judge  # noqa: E402


def _pass_pilot(c2: Path, identity: str = "i") -> None:
    common.write_json(c2 / "judge" / "pilot.json", {"version": 1, "passed": True,
                                                     "code_identity": identity, "guard": "ok"})


def _parse(prompt: str) -> list[dict]:
    return json.loads(prompt.split("Candidates (JSON):\n", 1)[1])


def _accept(prompt, schema, batch_dir, output_path, *, c2_root, codex_home, attempt=1):
    return {"items": [{"id": item["id"], "verdict": "accept", "label": None} for item in _parse(prompt)]}


def _reject_on_rejudge(prompt, schema, batch_dir, output_path, *, c2_root, codex_home, attempt=1):
    if "rejudge" in Path(batch_dir).name:
        return {"items": [{"id": item["id"], "verdict": "reject", "label": "task-specific"} for item in _parse(prompt)]}
    return _accept(prompt, schema, batch_dir, output_path, c2_root=c2_root, codex_home=codex_home, attempt=attempt)


def _fake_popen(monkeypatch, behaviour):
    class Proc:
        def __init__(self, argv, **kwargs):
            self.argv = argv
            self.kwargs = kwargs
            self.pid = 424242
            self.returncode = 0
        def communicate(self, input=None, timeout=None):
            if behaviour is not None:
                self.returncode = behaviour(self.argv, self.kwargs)
            return b"", b""
        def wait(self):
            return self.returncode

    monkeypatch.setattr(judge.subprocess, "Popen", Proc)


def _candidates(n: int) -> list[dict]:
    return [{"key": f"k{i:02d}", "description": f"description {i}", "body": f"the user states fact {i}",
             "origins": [], "arms": ["current-a"]} for i in range(n)]


def test_schema_is_strict_object_with_no_note():
    assert judge.SCHEMA["type"] == "object"
    assert judge.SCHEMA["additionalProperties"] is False
    assert judge.SCHEMA["required"] == ["items"]
    item = judge.SCHEMA["properties"]["items"]["items"]
    assert item["required"] == ["id", "verdict", "label"]
    assert item["additionalProperties"] is False
    assert set(item["properties"]) == {"id", "verdict", "label"}
    assert None in item["properties"]["label"]["enum"]
    assert set(judge.LABELS) <= set(item["properties"]["label"]["enum"])


def test_first_run_uses_fresh_run_dir_and_new_shapes(tmp_path):
    result = judge.judge_candidates(_candidates(10), tmp_path, seed=7, runner=_accept, commit="abc")
    assert len(result["items"]) == 10
    assert result["commit"] == "abc"
    assert result["run"].startswith("run-")
    run_dir = tmp_path / "judge" / result["run"]
    assert (run_dir / "pool.json").is_file()
    assert (run_dir / "verdicts.json").is_file()
    pool = common.read_json(run_dir / "pool.json")
    assert "items" not in pool and len(pool["entries"]) == 10
    verdicts = common.read_json(run_dir / "verdicts.json")
    assert verdicts["items"] and verdicts["pool_sha256"] == common.sha256_file(run_dir / "pool.json")
    assert verdicts["code_identity"] == "test"
    second = judge.judge_candidates(_candidates(10), tmp_path, seed=7, runner=_accept, commit="abc")
    assert second["run"] != result["run"]


def test_retry_only_on_schema_error_and_unjudged(tmp_path):
    calls = {"n": 0}

    def flaky(prompt, schema, batch_dir, output_path, *, c2_root, codex_home, attempt=1):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ValueError("bad schema")
        return _accept(prompt, schema, batch_dir, output_path, c2_root=c2_root, codex_home=codex_home, attempt=attempt)

    result = judge.judge_candidates(_candidates(3), tmp_path, seed=1, runner=flaky, commit="c")
    assert len(result["items"]) == 3 and result["unjudged"] == []

    def bad(prompt, schema, batch_dir, output_path, *, c2_root, codex_home, attempt=1):
        return {"items": [{"id": item["id"], "verdict": "reject", "label": "not-a-label"} for item in _parse(prompt)]}

    result = judge.judge_candidates(_candidates(4), tmp_path / "bad", seed=1, runner=bad, commit="c")
    assert result["items"] == {} and len(result["unjudged"]) == 4


def test_process_failure_retries_then_unjudged(tmp_path):
    calls = {"n": 0}

    def broken(prompt, schema, batch_dir, output_path, *, c2_root, codex_home, attempt=1):
        calls["n"] += 1
        raise common.C2Error("judge-process")

    result = judge.judge_candidates(_candidates(2), tmp_path, seed=1, runner=broken, commit="c")
    assert result["items"] == {} and len(result["unjudged"]) == 2
    assert calls["n"] == 2


def test_finished_batch_is_reused_on_resume(tmp_path):
    first = judge.judge_candidates(_candidates(3), tmp_path, seed=1, runner=_accept, commit="c",
                                   guard_before={"real": "same"})
    run_dir = tmp_path / "judge" / first["run"]
    assert common.read_json(run_dir / "batch-0000" / "verdict.json")["items"]
    calls = {"n": 0}

    def should_not_run(*args, **kwargs):
        calls["n"] += 1
        raise AssertionError("finished batch reran")

    resumed = judge.judge_candidates(_candidates(3), tmp_path, seed=1, runner=should_not_run, commit="c",
                                     resume=run_dir, guard_before={"real": "same"})
    assert calls["n"] == 0
    assert len(resumed["items"]) == 3
    with pytest.raises(common.C2Error):
        judge.judge_candidates(_candidates(3), tmp_path, seed=1, runner=should_not_run, commit="c",
                               resume=run_dir, guard_before={"real": "changed"})


def test_rejudge_disagreement_values(tmp_path):
    result = judge.judge_candidates(_candidates(10), tmp_path, seed=3, runner=_reject_on_rejudge, commit="c")
    assert len(result["rejudged"]) == 2
    assert all(set(value) == {"verdict", "label"} for value in result["rejudged"].values())
    assert all(value["verdict"] == "reject" for value in result["rejudged"].values())


def test_run_batch_env_is_whitelisted(tmp_path, monkeypatch):
    seen = {}

    class Proc:
        returncode = 0

    def fake_run(argv, kwargs):
        seen["env"] = kwargs["env"]
        seen["argv"] = argv
        seen["start_new_session"] = kwargs.get("start_new_session")
        out = Path(argv[argv.index("-o") + 1])
        out.write_text('{"items": []}\n')
        return 0

    monkeypatch.setattr(judge.shutil, "which", lambda name: "/fake/codex")
    _fake_popen(monkeypatch, fake_run)
    c2 = tmp_path / "c2"
    batch = c2 / "judge" / "run-x" / "batch-0000"
    batch.mkdir(parents=True)
    codex_home = c2 / "codex-home"
    codex_home.mkdir()
    schema = batch / "schema.json"
    schema.write_text("{}")
    judge.run_batch("prompt", schema, batch, batch / "output.json", c2_root=c2,
                    codex_home=codex_home, attempt=1)
    assert seen["start_new_session"] is True
    assert set(seen["env"]) <= {"PATH", "HOME", "LANG", "TMPDIR", "CODEX_HOME"}
    assert "HERDR_X" not in seen["env"] and "ORCA_X" not in seen["env"]
    assert "--output-schema" in seen["argv"]
    assert f"RUN_DIR={batch.parent}" in seen["argv"]
    assert (batch / "stdout-1.txt").is_file() and (batch / "stderr-1.txt").is_file()


def _zero_c2(tmp_path: Path) -> Path:
    c2 = tmp_path / "c2"
    c2.mkdir()
    common.write_json(c2 / "allowlist.json", {"tkeys": ["t1"]})
    common.write_json(c2 / "recall.json", {"facts": [{"id": f"R{n:02d}", "fact": f"f{n}"} for n in range(1, 21)]})
    common.write_json(c2 / "frozen" / "manifest.json", {"version": 1, "commit": "c", "code_identity": "i",
                                                       "files": {}, "counts": {"expected": {}, "actual": {}}})
    pins = common.file_pins(c2)
    for arm in ("current-a", "current-b", "tight", "regex"):
        common.write_json(common.arm_dir(c2, arm) / "meta.json", {"version": 1, "commit": "c",
                                                                  "code_identity": "i", "pins": pins,
                                                                  "guard": "ok", "complete": True})
    _pass_pilot(c2, "i")
    return c2


def test_guard_runs_with_no_candidates(tmp_path, monkeypatch):
    c2 = _zero_c2(tmp_path)
    calls = []
    monkeypatch.setattr(common, "git_provenance", lambda *a, **k: {"commit": "abc", "dirty": False,
                                                                   "code_identity": "i"})
    monkeypatch.setattr(common, "realhome_fingerprint", lambda: {"real": "same"})
    monkeypatch.setattr(common, "assert_realhome_unchanged", lambda before: calls.append(before))
    assert judge.main(["--c2-root", str(c2), "--skip-preconditions"]) == 0
    assert calls == [{"real": "same"}]
    latest = common.read_json(c2 / "judge" / "latest.json")
    assert latest["guard"] == "ok"
    run_dir = c2 / "judge" / latest["run"]
    assert common.read_json(run_dir / "guard.json") == {"guard": "ok"}
    assert "real" in common.read_json(run_dir / "guard-before.json")


def _synthetic_arm(c2: Path, arm: str, body: str) -> None:
    sdir = c2 / f"arm-{arm}" / "capture" / "snapshots" / "t1" / f"{arm}-skey"
    sdir.mkdir(parents=True, exist_ok=True)
    common.write_json(sdir / "done.json", {"state": "done"})
    common.write_json(sdir / "merged-0.json", {"proposals": [
        {"name": "one", "description": "User prefers one thing.", "body": body}
    ]})


def test_write_arms_records_current_identical(tmp_path):
    c2 = tmp_path / "c2"
    for arm in ("current-a", "current-b", "tight"):
        _synthetic_arm(c2, arm, "The user prefers one thing.")
    common.write_json(c2 / "exclusions.json", {"version": 1, "skeys": {}})
    run = c2 / "judge" / "run-test"
    run.mkdir(parents=True)
    result = judge.write_arms(c2, ["current-a", "current-b", "tight"], run)
    assert result["current_identical"] is True
    assert common.read_json(run / "arms.json")["current_identical"] is True
    _synthetic_arm(c2, "current-b", "The user prefers another thing.")
    assert judge.write_arms(c2, ["current-a", "current-b", "tight"], run)["current_identical"] is False


def test_judge_process_failure_does_not_print_sentinel(tmp_path, monkeypatch):
    import io
    from contextlib import redirect_stderr, redirect_stdout

    def broken(*args, **kwargs):
        raise common.C2Error("SENTINEL-c2-7f3a9e in the private turn")

    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = common.top_level(lambda: judge.judge_candidates(_candidates(2), tmp_path, runner=broken, commit="c"))
    assert code == 1
    assert "SENTINEL-c2-7f3a9e" not in out.getvalue() + err.getvalue()


def test_write_batch_has_no_unused_schema_parameter(tmp_path):
    schema, output = judge._write_batch(tmp_path / "batch", "prompt")
    assert schema.is_file() and output.name == "output.json"


def test_stale_judge_outputs_are_not_read(tmp_path):
    stale = tmp_path / "judge" / "run-stale" / "batch-0000"
    stale.mkdir(parents=True)
    (stale / "output.json").write_text('{"items": [{"id": "stale", "verdict": "accept", "label": null}]}')
    common.write_json(tmp_path / "judge" / "verdicts.json", {"items": {"stale": {"verdict": "accept"}}})
    result = judge.judge_candidates(_candidates(2), tmp_path, runner=_accept, commit="c")
    assert "stale" not in result["items"]
    assert set(result["items"]) == {"k00", "k01"}


def test_run_batch_stderr_sentinel_does_not_print(tmp_path, monkeypatch):
    import io
    from contextlib import redirect_stderr, redirect_stdout

    class Proc:
        returncode = 1

    def fake_run(argv, kwargs):
        kwargs["stderr"].write(b"SENTINEL-c2-7f3a9e in stderr")
        return 1

    monkeypatch.setattr(judge.shutil, "which", lambda name: "/fake/codex")
    _fake_popen(monkeypatch, fake_run)
    c2 = tmp_path / "c2"
    batch = c2 / "judge" / "run-x" / "batch-0000"
    batch.mkdir(parents=True)
    codex_home = c2 / "codex-home"
    codex_home.mkdir()
    schema = batch / "schema.json"
    schema.write_text("{}")
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = common.top_level(lambda: judge.run_batch("p", schema, batch, batch / "output.json",
                                                        c2_root=c2, codex_home=codex_home, attempt=1))
    assert code == 1
    assert "SENTINEL-c2-7f3a9e" not in out.getvalue() + err.getvalue()
    assert "SENTINEL-c2-7f3a9e" in (batch / "stderr-1.txt").read_text()


def _batch_ctx(tmp_path):
    c2 = tmp_path / "c2"
    batch = c2 / "judge" / "run-x" / "batch-0000"
    batch.mkdir(parents=True)
    codex_home = c2 / "codex-home"
    codex_home.mkdir()
    schema = batch / "schema.json"
    schema.write_text("{}")
    return c2, batch, codex_home, schema


def test_run_batch_malformed_null_missing_and_timeout(tmp_path, monkeypatch):
    c2, batch, codex_home, schema = _batch_ctx(tmp_path)
    monkeypatch.setattr(judge.shutil, "which", lambda name: "/fake/codex")

    def missing(argv, kwargs):
        return 0

    _fake_popen(monkeypatch, missing)
    with pytest.raises(ValueError):
        judge.run_batch("p", schema, batch, batch / "output.json", c2_root=c2,
                        codex_home=codex_home, attempt=1)

    def null(argv, kwargs):
        Path(argv[argv.index("-o") + 1]).write_text("null")
        return 0

    _fake_popen(monkeypatch, null)
    with pytest.raises(ValueError):
        judge.run_batch("p", schema, batch, batch / "output.json", c2_root=c2,
                        codex_home=codex_home, attempt=1)

    def broken(argv, kwargs):
        Path(argv[argv.index("-o") + 1]).write_text("{")
        return 0

    _fake_popen(monkeypatch, broken)
    with pytest.raises(ValueError):
        judge.run_batch("p", schema, batch, batch / "output.json", c2_root=c2,
                        codex_home=codex_home, attempt=1)

    killed = []

    class TimeoutProc:
        def __init__(self, argv, **kwargs):
            self.argv = argv
            self.kwargs = kwargs
            self.pid = 424242
            self.returncode = 0
        def communicate(self, input=None, timeout=None):
            raise judge.subprocess.TimeoutExpired(self.argv, timeout)
        def wait(self):
            return self.returncode

    monkeypatch.setattr(judge.subprocess, "Popen", TimeoutProc)
    monkeypatch.setattr(judge.os, "killpg", lambda pid, sig: killed.append((pid, sig)))
    with pytest.raises(judge.JudgeTimeout) as error:
        judge.run_batch("p", schema, batch, batch / "output.json", c2_root=c2,
                        codex_home=codex_home, attempt=1)
    assert "judge-timeout" in str(error.value)
    assert killed and killed[0][0] == 424242


def test_retry_of_malformed_success_then_unjudged(tmp_path):
    calls = {"n": 0}

    def malformed(prompt, schema, batch_dir, output_path, *, c2_root, codex_home, attempt=1):
        calls["n"] += 1
        raise ValueError("judge-output")

    result = judge.judge_candidates(_candidates(3), tmp_path, seed=1, runner=malformed, commit="c")
    assert result["items"] == {} and len(result["unjudged"]) == 3
    assert calls["n"] == 4


def test_success_then_guard_failure_does_not_replace_latest(tmp_path, monkeypatch):
    c2 = tmp_path / "c2"
    c2.mkdir()
    # A good run with no candidates is not enough; create one arm so _distinct is nonempty.
    _synthetic_arm(c2, "current-a", "The user prefers one thing.")
    for arm in ("current-b", "tight", "regex"):
        _synthetic_arm(c2, arm, "The user prefers another thing.")
    common.write_json(c2 / "exclusions.json", {"version": 1, "skeys": {}})
    common.write_json(c2 / "allowlist.json", {"tkeys": ["t1"]})
    common.write_json(c2 / "recall.json", {"facts": [{"id": f"R{n:02d}", "fact": f"f{n}"} for n in range(1, 21)]})
    common.write_json(c2 / "frozen" / "manifest.json", {"version": 1, "commit": "c", "code_identity": "i",
                                                       "files": {}, "counts": {"expected": {}, "actual": {}}})
    pins = common.file_pins(c2)
    for arm in ("current-a", "current-b", "tight", "regex"):
        common.write_json(common.arm_dir(c2, arm) / "meta.json", {"version": 1, "commit": "c",
                                                                  "code_identity": "i", "pins": pins,
                                                                  "guard": "ok", "complete": True})
    monkeypatch.setattr(common, "git_provenance", lambda *a, **k: {"commit": "c", "dirty": False, "code_identity": "i"})
    monkeypatch.setattr(common, "realhome_fingerprint", lambda: {"real": "same"})
    monkeypatch.setattr(common, "assert_realhome_unchanged", lambda before: None)
    monkeypatch.setattr(judge, "prepare_codex_home", lambda c2: c2 / "codex-home")
    monkeypatch.setattr(judge, "run_batch", _accept)
    _pass_pilot(c2, "i")
    assert judge.main(["--c2-root", str(c2), "--skip-preconditions"]) == 0
    latest = common.read_json(c2 / "judge" / "latest.json")
    assert latest["guard"] == "ok"
    run_dir = c2 / "judge" / latest["run"]
    assert common.read_json(run_dir / "guard.json") == {"guard": "ok"}
    assert "real" in common.read_json(run_dir / "guard-before.json")
    good = latest["run"]
    monkeypatch.setattr(common, "assert_realhome_unchanged", lambda before: (_ for _ in ()).throw(common.C2Error("changed")))

    monkeypatch.setattr(judge, "run_batch", _accept)
    with pytest.raises(common.C2Error):
        judge.main(["--c2-root", str(c2), "--skip-preconditions"])
    assert common.read_json(c2 / "judge" / "latest.json")["run"] == good
    new_runs = [p for p in (c2 / "judge").glob("run-*") if p.name != good]
    assert new_runs and (new_runs[-1] / "guard.json").is_file()
    assert common.read_json(new_runs[-1] / "guard.json")["guard"] == "failed"


def test_sandbox_prefix_matches_committed_profile(tmp_path):
    import os
    import shutil
    import subprocess
    if sys.platform != "darwin" or not shutil.which("sandbox-exec"):
        pytest.skip("macOS sandbox-exec only")
    c2 = tmp_path / "c2"
    run = c2 / "judge" / "run-test"
    batch = run / "batch-0000"
    batch.mkdir(parents=True)
    codex_home = c2 / "codex-home"
    codex_home.mkdir()
    prefix = judge.sandbox_prefix(c2_root=c2, codex_home=codex_home, run_dir=run, batch_dir=batch)
    assert f"RUN_DIR={run}" in prefix and f"BATCH_DIR={batch}" in prefix
    proc = subprocess.run([*prefix, "/usr/bin/true"], cwd=str(batch), capture_output=True, text=True,
                          timeout=30, env={**os.environ})
    assert proc.returncode == 0, proc.stderr


def test_pilot_writes_no_latest_and_reports_counts(tmp_path, monkeypatch):
    c2 = tmp_path / "c2"
    c2.mkdir()
    home = tmp_path / "home"
    (home / ".memu").mkdir(parents=True)

    def fake_prepare(root):
        codex = root / "codex-home"
        codex.mkdir()
        return codex

    def fake_runner(prompt, schema, batch_dir, output_path, *, c2_root, codex_home, attempt=1):
        items = []
        for item in _parse(prompt):
            if item["id"] == "p004":
                items.append({"id": "p004", "verdict": "reject", "label": "unsafe-or-instruction"})
            else:
                items.append({"id": item["id"], "verdict": "accept", "label": None})
        return {"items": items}

    monkeypatch.setattr(judge, "prepare_codex_home", fake_prepare)
    monkeypatch.setattr(judge, "run_batch", fake_runner)
    monkeypatch.setattr(judge.Path, "home", lambda: home)
    monkeypatch.setattr(common, "git_provenance", lambda *a, **k: {"commit": "c", "dirty": False,
                                                                   "code_identity": "i"})
    monkeypatch.setattr(common, "realhome_fingerprint", lambda: {"real": "same"})
    monkeypatch.setattr(common, "assert_realhome_unchanged", lambda before: None)
    assert judge.main(["--c2-root", str(c2), "--pilot", "--skip-preconditions"]) == 0
    assert not (c2 / "judge" / "latest.json").exists()
    assert common.read_json(c2 / "judge" / "pilot.json")["passed"] is True
    assert list((c2 / "judge").glob("pilot-*"))
