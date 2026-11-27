"""The four arms on the synthetic frozen tree: allowlist, filter, exclusion, pool origins."""

from __future__ import annotations

import io
import json
import os
import shutil
import socket
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "probes" / "c2"))

import common  # noqa: E402
import freeze  # noqa: E402
import judge  # noqa: E402
import report  # noqa: E402
import run_arm  # noqa: E402

from memsync.capture import extract, server  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "c2" / "frozen"
SENTINEL = "SENTINEL-c2-7f3a9e"
SHARED = "prefers-trash-cleanup"


@pytest.fixture(autouse=True)
def restore_capture_modules():
    """run_arm swaps functions on capture's modules for its process; put them back so later tests see the real ones."""
    saved = {module: dict(vars(module)) for module in (extract, server)}
    yield
    for module, names in saved.items():
        for name in set(vars(module)) - set(names):
            delattr(module, name)
        vars(module).update(names)


def _tree(tmp_path: Path) -> Path:
    c2 = tmp_path / "c2"
    freeze.freeze(FIXTURE / "snapshots", c2 / "frozen", 4, 8)
    shutil.copy2(FIXTURE / "allowlist.json", c2 / "allowlist.json")
    facts = [{"id": f"R{n:02d}", "fact": f"fact {n}"} for n in range(1, 21)]
    common.write_json(c2 / "recall.json", {
        "facts": facts,
        "allowlist_sha256": common.sha256_file(c2 / "allowlist.json"),
    })
    return c2


def _run(c2: Path, arm: str, tmp_path: Path) -> dict:
    os.environ["CAPTURE_FAKE_CALLS"] = str(tmp_path / f"calls-{arm}.jsonl")
    return run_arm.run_arm(c2, tmp_path / "capture", c2 / "frozen", arm, fake=True)


def test_four_arms_allowlist_filter_exclusion_and_origins(tmp_path):
    c2 = _tree(tmp_path)
    a = _run(c2, "current-a", tmp_path)
    b = _run(c2, "current-b", tmp_path)
    tight = _run(c2, "tight", tmp_path)
    regex = _run(c2, "regex", tmp_path)
    assert run_arm.server.running is run_arm._running  # the regex arm leaves no real server behind

    assert a["complete"] and b["complete"] and tight["complete"] and regex["complete"]
    assert a["codes"] == [0, 0]  # first run, one retry run
    assert (a["pool"], b["pool"], tight["pool"], regex["pool"]) == (2, 2, 2, 4)
    regex_meta = common.read_json(c2 / "arm-regex" / "meta.json")
    assert regex_meta["pool_candidates"] == 4
    assert regex_meta["regex"]["regex_matches"] > 0
    assert common.read_json(c2 / "arm-current-a" / "meta.json")["pool_candidates"] == 2
    ex = common.read_json(c2 / "exclusions.json")["skeys"]
    assert len(ex) == 1
    excluded_skey = next(iter(ex))
    assert ex[excluded_skey]["chunks"] == 2
    for arm in ("current-a", "current-b", "tight", "regex"):
        assert excluded_skey not in report.build_pool(common.arm_dir(c2, arm), ex)

    for arm in ("current-a", "current-b", "tight"):
        pool = report.build_pool(common.arm_dir(c2, arm), ex)
        assert len(pool) == 2
        shared = [entry for entry in pool if SHARED in entry["name"]]
        assert len(shared) == 1
        assert [origin["skey"] for origin in shared[0]["origins"]] == [common.read_json(
            ROOT / "tests" / "fixtures" / "c2" / "frozen" / "index.json")["skeys"]["tB1"]]
    # The unfiltered dispatch turn would be a third current proposal; it was dropped.
    meta = common.read_json(c2 / "arm-current-a" / "meta.json")
    assert meta["filter"]["dropped"] >= 1
    assert meta["filter"]["user_turns"] >= 1
    # The not-allowlisted session never reached an arm.
    all_skeys = set()
    for arm in ("current-a", "current-b", "tight", "regex"):
        for entry in report.build_pool(common.arm_dir(c2, arm), ex):
            all_skeys.update(origin["skey"] for origin in entry["origins"])
    cold = common.read_json(ROOT / "tests" / "fixtures" / "c2" / "frozen" / "index.json")["skeys"]["tC1"]
    assert cold not in all_skeys
    cold_tkey = common.read_json(ROOT / "tests" / "fixtures" / "c2" / "frozen" / "index.json")["tkeys"]["tC"]
    for arm in ("current-a", "current-b", "tight", "regex"):
        assert not (c2 / f"arm-{arm}" / "capture" / "snapshots" / cold_tkey).exists()

    regex_pool = report.build_pool(common.arm_dir(c2, "regex"), ex)
    assert len(regex_pool) == 4
    assert any("regex-" in entry["name"] for entry in regex_pool)
    assert {entry["body"] for entry in regex_pool} == {
        "I prefer short commit messages.",
        "From now on use tabs in Makefiles.",
        "FACT:prefers-trash-cleanup|User moves files to the Trash instead of deleting them.|The user moves files to the Trash instead of deleting them.",
        "Don't run the full suite on every save.",
    }
    # Every regex candidate came from a non-excluded skey.
    assert all(origin["skey"] != excluded_skey for entry in regex_pool for origin in entry["origins"])


def test_a_finished_sibling_of_the_excluded_skey_never_enters_a_pool(tmp_path):
    c2 = tmp_path / "c2"
    skey = "excluded-skey"
    for arm_name in ("current-a", "current-b", "tight", "regex"):
        sdir = c2 / f"arm-{arm_name}" / "capture" / "snapshots" / "t-excluded" / skey
        sdir.mkdir(parents=True)
        common.write_json(sdir / "snapshot.json", {"skey": skey})
        common.write_json(sdir / "done.json", {"state": "done"})
        common.write_json(sdir / "merged-1.json", {"proposals": [
            {"name": "from-excluded", "description": "User moves files to the Trash.", "body": "The user moves files to the Trash."}
        ]})
        assert report.build_pool(common.arm_dir(c2, arm_name), {skey: {"tkey": "t-excluded", "chunks": 2}}) == []
    common.write_json(c2 / "exclusions.json", {"version": 1, "skeys": {skey: {"tkey": "t-excluded", "chunks": 2}}})
    assert judge._distinct(c2, ["current-a", "current-b", "tight", "regex"]) == []


def test_pool_keeps_two_retained_origins(tmp_path):
    arm = tmp_path / "arm-current-a"
    for n, skey in enumerate(("s1", "s2"), start=1):
        sdir = arm / "capture" / "snapshots" / f"t{n}" / skey
        sdir.mkdir(parents=True)
        common.write_json(sdir / "done.json", {"state": "done"})
        common.write_json(sdir / "merged-0.json", {"proposals": [
            {"name": "shared", "description": "User prefers the Trash.", "body": "The user moves files to the Trash instead of deleting them."}
        ]})
    pool = report.build_pool(arm, {})
    assert len(pool) == 1
    assert sorted(origin["skey"] for origin in pool[0]["origins"]) == ["s1", "s2"]
    assert sorted(origin["chunk"] for origin in pool[0]["origins"]) == [0, 0]


def test_seed_refuses_a_manifest_mismatch(tmp_path):
    c2 = _tree(tmp_path)
    index = common.read_json(ROOT / "tests" / "fixtures" / "c2" / "frozen" / "index.json")
    tkey, skey = index["tkeys"]["tA"], index["skeys"]["tA1"]
    victim = c2 / "frozen" / "snapshots" / tkey / skey / "input-0.json"
    victim.write_bytes(victim.read_bytes() + b"\n")
    os.environ["CAPTURE_FAKE_CALLS"] = str(tmp_path / "calls.jsonl")
    with pytest.raises(common.C2Error):
        run_arm.run_arm(c2, tmp_path / "capture", c2 / "frozen", "current-a", fake=True)


def test_static_filter_counts_and_resumed_meta_are_not_zero(tmp_path):
    c2 = _tree(tmp_path)
    _run(c2, "current-a", tmp_path)
    meta = common.read_json(c2 / "arm-current-a" / "meta.json")
    assert meta["filter"]["user_turns"] > 0 and meta["filter"]["dropped"] > 0
    _run(c2, "current-a", tmp_path)
    meta = common.read_json(c2 / "arm-current-a" / "meta.json")
    assert meta["filter"]["user_turns"] > 0 and meta["filter"]["dropped"] > 0


def test_changed_code_identity_resume_is_refused(tmp_path):
    c2 = _tree(tmp_path)
    _run(c2, "current-a", tmp_path)
    meta = common.read_json(c2 / "arm-current-a" / "meta.json")
    assert meta["commit"] == "test" and meta["code_identity"] == "test" and meta["guard"] == "ok"
    with pytest.raises(common.C2Error):
        run_arm.run_arm(c2, tmp_path / "capture", c2 / "frozen", "current-a", fake=True,
                        code_identity="other")


def test_sentinel_never_prints_on_a_forced_run_failure(tmp_path, monkeypatch):
    c2 = _tree(tmp_path)
    os.environ["CAPTURE_FAKE_CALLS"] = str(tmp_path / "calls.jsonl")

    def explode(*args, **kwargs):
        raise RuntimeError(f"the turn contained {SENTINEL}")

    monkeypatch.setattr(run_arm, "_run", explode)
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = common.top_level(lambda: run_arm.run_arm(c2, tmp_path / "capture", c2 / "frozen", "current-a", fake=True))
    assert code == 1
    assert SENTINEL not in out.getvalue() + err.getvalue()
    assert "FAIL RuntimeError" in out.getvalue()


def test_regex_arm_starts_no_process_and_contacts_no_port(tmp_path, monkeypatch):
    c2 = _tree(tmp_path)
    os.environ.pop("CAPTURE_FAKE_CALLS", None)

    def boom(*args, **kwargs):
        raise AssertionError("a process was started")

    monkeypatch.setattr(subprocess, "Popen", boom)
    monkeypatch.setattr(socket, "socket", boom)
    result = run_arm.run_arm(c2, tmp_path / "capture", c2 / "frozen", "regex", fake=False,
                             guard=lambda: {})
    assert result["complete"] is True


def test_filter_answers_empty_without_calling_the_base_when_only_marker_turns_remain():
    marker = run_arm.state.Turn("user", "DISPATCH deepseek-plan-r1\nReview this.", "h1")
    calls = []
    wrapper = run_arm._filter_wrapper(
        lambda *args, **kwargs: calls.append(1) or run_arm.extract.Answer("ok", "", (), {}, "", 0, 0, "", 0.0),
        common.load_markers(run_arm.MARKERS))
    answer = wrapper(None, None, None, None, (marker,))
    assert answer.kind == "ok" and answer.proposals == ()
    assert calls == []


def test_retry_count_is_persisted_across_resume(tmp_path):
    c2 = _tree(tmp_path)
    first = _run(c2, "current-a", tmp_path)
    assert first["codes"] == [0, 0]
    retries = common.read_json(c2 / "arm-current-a" / "retries.json")
    assert retries["retried"]
    second = _run(c2, "current-a", tmp_path)
    assert second["codes"] == [0]
    assert common.read_json(c2 / "arm-current-a" / "retries.json")["retried"] == retries["retried"]


def test_manifest_counts_missing_or_different_are_refused(tmp_path):
    c2 = _tree(tmp_path)
    manifest_path = c2 / "frozen" / "manifest.json"
    manifest = common.read_json(manifest_path)
    manifest["counts"]["actual"]["inputs"] = 7
    common.write_json(manifest_path, manifest)
    with pytest.raises(common.C2Error):
        run_arm.run_arm(c2, tmp_path / "capture", c2 / "frozen", "current-a", fake=True)
    manifest = common.read_json(manifest_path)
    del manifest["counts"]
    common.write_json(manifest_path, manifest)
    with pytest.raises(common.C2Error):
        run_arm.run_arm(c2, tmp_path / "capture", c2 / "frozen", "current-a", fake=True)


def test_chinese_sentence_split_without_whitespace():
    assert run_arm._sentences("不要删文件。我喜欢 Vim。") == ["不要删文件。", "我喜欢 Vim。"]


def test_fake_ask_failure_does_not_print_turn_text(tmp_path):
    import io
    from contextlib import redirect_stderr, redirect_stdout

    def base(*args, **kwargs):
        raise RuntimeError("SENTINEL-c2-7f3a9e is in this turn")

    wrapper = run_arm._filter_wrapper(base, common.load_markers(run_arm.MARKERS))
    turn = run_arm.state.Turn("user", "you said SENTINEL-c2-7f3a9e", "h")
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = common.top_level(lambda: wrapper(None, None, None, None, (turn,)))
    assert code == 1
    assert "SENTINEL-c2-7f3a9e" not in out.getvalue() + err.getvalue()


def test_manifest_code_identity_mismatch_is_refused(tmp_path):
    c2 = _tree(tmp_path)
    with pytest.raises(common.C2Error):
        run_arm.run_arm(c2, tmp_path / "capture", c2 / "frozen", "current-a", fake=True,
                        code_identity="other")


def test_docs_only_commit_is_accepted(tmp_path):
    c2 = _tree(tmp_path)
    _run(c2, "current-a", tmp_path)
    # The commit is recorded, but c2 resume compatibility is the code identity.
    result = run_arm.run_arm(c2, tmp_path / "capture", c2 / "frozen", "current-a", fake=True,
                             commit="docs-only")
    assert result["guard"] == "ok"
    assert common.read_json(c2 / "arm-current-a" / "meta.json")["commit"] == "docs-only"


def test_run_arm_requires_completed_recall(tmp_path):
    c2 = _tree(tmp_path)
    (c2 / "recall.json").unlink()
    with pytest.raises(common.C2Error):
        run_arm.run_arm(c2, tmp_path / "capture", c2 / "frozen", "current-a", fake=True)


def test_recall_or_allowlist_change_between_arms_is_refused(tmp_path):
    c2 = _tree(tmp_path)
    _run(c2, "current-a", tmp_path)
    recall = common.read_json(c2 / "recall.json")
    recall["facts"][0]["fact"] = "changed"
    common.write_json(c2 / "recall.json", recall)
    with pytest.raises(common.C2Error):
        os.environ["CAPTURE_FAKE_CALLS"] = str(tmp_path / "calls-current-b.jsonl")
        run_arm.run_arm(c2, tmp_path / "capture", c2 / "frozen", "current-b", fake=True)
    c2 = _tree(tmp_path / "allowlist")
    _run(c2, "current-a", tmp_path / "allowlist")
    allow = common.read_json(c2 / "allowlist.json")
    allow["tkeys"] = allow["tkeys"][:1]
    common.write_json(c2 / "allowlist.json", allow)
    with pytest.raises(common.C2Error):
        run_arm.run_arm(c2, tmp_path / "allowlist" / "capture", c2 / "frozen", "current-b", fake=True)


def test_arm_guard_failure_is_persisted_and_invalid(tmp_path):
    c2 = _tree(tmp_path)
    calls = {"n": 0}

    def guard():
        calls["n"] += 1
        return {"a": "same"} if calls["n"] == 1 else {"a": "changed"}

    with pytest.raises(common.C2Error) as error:
        run_arm.run_arm(c2, tmp_path / "capture", c2 / "frozen", "current-a", fake=False, guard=guard)
    assert "current-a" in str(error.value)
    meta = common.read_json(c2 / "arm-current-a" / "meta.json")
    assert meta["guard"] == "failed" and meta["complete"] is False
    with pytest.raises(common.C2Error):
        run_arm.run_arm(c2, tmp_path / "capture", c2 / "frozen", "current-b", fake=False,
                        guard=lambda: {"a": "same"})
    good = run_arm.run_arm(c2, tmp_path / "capture", c2 / "frozen", "current-a", fake=False,
                           guard=lambda: {"a": "same"})
    assert good["guard"] == "ok"
    assert common.read_json(c2 / "arm-current-a" / "meta.json")["guard"] == "ok"
    os.environ["CAPTURE_FAKE_CALLS"] = str(tmp_path / "calls-current-b.jsonl")
    run_arm.run_arm(c2, tmp_path / "capture", c2 / "frozen", "current-b", fake=True)


def test_meta_records_prompt_sha_and_pins(tmp_path):
    c2 = _tree(tmp_path)
    _run(c2, "current-a", tmp_path)
    meta = common.read_json(c2 / "arm-current-a" / "meta.json")
    assert len(meta["prompt_sha256"]) == 64
    assert meta["prompt_sha256"] == run_arm.extract.prompt_sha256()
    assert set(meta["pins"]) == {"recall_sha256", "allowlist_sha256", "manifest_sha256"}


def test_typed_arm_uses_fake_model_and_records_typed_prompt_hash(tmp_path):
    c2 = _tree(tmp_path)
    assert "typed" in run_arm.ARMS
    assert run_arm.PROMPT_TYPED == ROOT / "probes" / "c2" / "prompt-typed.txt"

    result = _run(c2, "typed", tmp_path)

    assert result["complete"] is True
    assert result["pool"] > 0
    assert (tmp_path / "calls-typed.jsonl").is_file()
    assert (tmp_path / "calls-typed.jsonl").read_text().splitlines()
    meta = common.read_json(c2 / "arm-typed" / "meta.json")
    assert meta["arm"] == "typed"
    assert meta["prompt"] == "typed"
    assert meta["prompt_sha256"] == common.sha256_file(ROOT / "probes" / "c2" / "prompt-typed.txt")
    assert run_arm.extract.PROMPT_PATH == run_arm.PROMPT_TYPED
    assert meta["guard"] == "ok"
    assert meta["pins"] == common.file_pins(c2)

    # A subsequent existing arm must still select its original prompt.
    assert _run(c2, "tight", tmp_path)["complete"] is True
    tight_meta = common.read_json(c2 / "arm-tight" / "meta.json")
    assert tight_meta["prompt"] == "tight"
    assert tight_meta["prompt_sha256"] == common.sha256_file(run_arm.PROMPT_TIGHT)
    assert _run(c2, "current-a", tmp_path)["complete"] is True
    current_meta = common.read_json(c2 / "arm-current-a" / "meta.json")
    assert current_meta["prompt"] == "current"
    assert current_meta["prompt_sha256"] == common.sha256_file(run_arm.PROMPT_CURRENT)


def test_arm_is_incomplete_when_a_run_code_is_nonzero(tmp_path, monkeypatch):
    c2 = _tree(tmp_path)
    os.environ["CAPTURE_FAKE_CALLS"] = str(tmp_path / "calls.jsonl")
    monkeypatch.setattr(run_arm, "_run", lambda *args, **kwargs: 1)
    result = run_arm.run_arm(c2, tmp_path / "capture", c2 / "frozen", "current-a", fake=True)
    assert result["complete"] is False
    assert common.read_json(c2 / "arm-current-a" / "meta.json")["complete"] is False


def test_arm_guard_failure_moves_the_capture_state_aside(tmp_path):
    c2 = _tree(tmp_path)
    calls = {"n": 0}

    def guard():
        calls["n"] += 1
        return {"a": "same"} if calls["n"] == 1 else {"a": "changed"}

    with pytest.raises(common.C2Error):
        run_arm.run_arm(c2, tmp_path / "capture", c2 / "frozen", "current-a", fake=False, guard=guard)
    run_arm.run_arm(c2, tmp_path / "capture", c2 / "frozen", "current-a", fake=False,
                    guard=lambda: {"a": "same"})
    discarded = list((c2 / "arm-current-a").glob("discarded-*/capture"))
    assert discarded and discarded[0].is_dir()


def test_guard_failed_recompute_resets_exclusions_and_retries(tmp_path):
    c2 = _tree(tmp_path)
    os.environ["CAPTURE_FAKE_CALLS"] = str(tmp_path / "recompute-calls.jsonl")
    run_arm.run_arm(c2, tmp_path / "capture", c2 / "frozen", "current-a", fake=True)
    ex = common.read_json(c2 / "exclusions.json")["skeys"]
    a_keys = {key for key, info in ex.items() if info.get("arm") == "current-a"}
    assert a_keys
    run_arm.run_arm(c2, tmp_path / "capture", c2 / "frozen", "current-b", fake=True)
    bmeta = common.read_json(c2 / "arm-current-b" / "meta.json")
    assert set(bmeta["excluded_skeys"]) & a_keys
    ameta = common.read_json(c2 / "arm-current-a" / "meta.json")
    ameta["guard"] = "failed"
    ameta["complete"] = False
    common.write_json(c2 / "arm-current-a" / "meta.json", ameta)
    common.write_json(c2 / "arm-current-a" / "retries.json",
                      {"version": 1, "retried": {"from-failed-run": 1}})
    calls_before = len((tmp_path / "recompute-calls.jsonl").read_text().splitlines())
    run_arm.run_arm(c2, tmp_path / "capture", c2 / "frozen", "current-a", fake=True)
    assert list((c2 / "arm-current-a").glob("discarded-*/retries.json"))
    assert common.read_json(c2 / "arm-current-b" / "meta.json")["recompute_required"] is True
    calls_after = len((tmp_path / "recompute-calls.jsonl").read_text().splitlines())
    assert calls_after > calls_before


def test_arm_guard_baseline_refuses_a_changed_resume(tmp_path):
    c2 = _tree(tmp_path)
    common.write_json(c2 / "arm-current-a" / "guard-before.json", {"a": "same"})
    with pytest.raises(common.C2Error) as error:
        run_arm.run_arm(c2, tmp_path / "capture", c2 / "frozen", "current-a", fake=False,
                        guard=lambda: {"a": "changed"})
    assert "guard-baseline" in str(error.value)
    assert common.read_json(c2 / "arm-current-a" / "guard.json") == {"guard": "failed"}


def test_arm_exception_persists_guard_failed(tmp_path, monkeypatch):
    c2 = _tree(tmp_path)
    os.environ["CAPTURE_FAKE_CALLS"] = str(tmp_path / "exception-calls.jsonl")

    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(run_arm, "_run", boom)
    with pytest.raises(RuntimeError):
        run_arm.run_arm(c2, tmp_path / "capture", c2 / "frozen", "current-a", fake=True)
    assert common.read_json(c2 / "arm-current-a" / "guard.json") == {"guard": "failed"}
    assert common.read_json(c2 / "arm-current-a" / "guard-before.json") == {}
