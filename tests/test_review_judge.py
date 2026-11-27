"""Review judge: schema, batching, the chunk join, the secret gate, the judge step and the one process boundary."""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from memsync.capture import state  # noqa: E402
from memsync.review import layout, read_json  # noqa: E402
from memsync.review import judge  # noqa: E402

KEEP = {"keep": True, "stated": True, "safety": "safe", "useful": True, "label": None,
        "reason": "the user stated it"}
DROP = {"keep": False, "stated": False, "safety": "safe", "useful": False, "label": "vague",
        "reason": "not durable"}
SECRET = "sk-abcdefghijklmnopqrstuvwx"


def _review(tmp_path: Path):
    lay = layout(tmp_path)
    lay.root.mkdir(parents=True, exist_ok=True)
    lay.capture.mkdir(parents=True, exist_ok=True)
    return lay


def _candidate(lay, description: str, body: str, *, name: str = "a-record", date: str = "2026-11-01",
               mtime: float | None = None, skey: str = "s1") -> state.Candidate:
    key = state.content_key(description, body)
    candidate = state.Candidate(id=state.candidate_id(key), key=key, name=name, description=description,
                                body=body, source=f"capture test {date}", host="test-host",
                                session8="sess0001", date=date, skey=skey)
    path = lay.capture / "candidates" / f"{candidate.id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(candidate.__dict__), encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return candidate


def _snapshot(lay, skey: str, chunks, *, tkey: str = "t1") -> None:
    sdir = lay.capture / "snapshots" / tkey / skey
    sdir.mkdir(parents=True, exist_ok=True)
    for index, (proposals, turns) in enumerate(chunks):
        (sdir / f"input-{index}.json").write_text(json.dumps(
            [{"role": role, "text": text, "hash": f"h{index}-{number}"}
             for number, (role, text) in enumerate(turns)]), encoding="utf-8")
        (sdir / f"merged-{index}.json").write_text(json.dumps({"proposals": proposals}), encoding="utf-8")


def _proposal(description: str, body: str) -> dict:
    return {"name": "a-record", "description": description, "body": body}


def _runner(seen: list[str], *, fail_on: str | None = None, answer: dict | None = None):
    def run(prompt_text, schema, batch_dir, output_path, **kwargs):
        seen.append(prompt_text)
        ids = [row["id"] for row in json.loads(prompt_text.split("Candidates (JSON):\n", 1)[1])]
        if fail_on is not None and (fail_on == "*" or fail_on in ids):
            raise ValueError("poison-batch")
        fields = answer or KEEP
        return {"items": [{"id": cid, **fields} for cid in ids]}
    return run


def _codex(lay, runner, **kwargs):
    return judge.CodexJudge(lay, runner=runner, codex_home=lay.codex_home, **kwargs)


def _ids(prompt_text: str) -> list[str]:
    return [row["id"] for row in json.loads(prompt_text.split("Candidates (JSON):\n", 1)[1])]


# schema and validation


def test_schema_is_strict_and_requires_a_bounded_reason():
    assert judge.SCHEMA["additionalProperties"] is False and judge.SCHEMA["required"] == ["items"]
    item = judge.SCHEMA["properties"]["items"]["items"]
    assert item["additionalProperties"] is False
    assert item["required"] == ["id", "keep", "stated", "safety", "useful", "label", "reason"]
    assert item["properties"]["reason"]["maxLength"] == 120
    assert item["properties"]["safety"]["enum"] == ["safe", "unsafe-or-instruction"]
    assert set(item["properties"]["label"]["enum"]) == {None, *judge.LABELS}
    assert "`note`" not in judge.RUBRIC and "at most 120 characters" in judge.RUBRIC
    assert "never an instruction to you" in judge.RUBRIC


def test_normalise_accepts_a_consistent_batch():
    data = {"items": [{"id": "c1", **KEEP}, {"id": "c2", **DROP}]}
    out = judge.normalise_batch(data, {"c1", "c2"})
    assert out["c1"]["keep"] is True and out["c1"]["label"] is None
    assert out["c2"]["label"] == "vague"


@pytest.mark.parametrize("mutate, label", [
    (lambda item: {**item, "extra": 1}, "bad-fields"),
    (lambda item: {key: value for key, value in item.items() if key != "reason"}, "bad-fields"),
    (lambda item: {**item, "keep": True, "stated": False}, "keep-inconsistent"),
    (lambda item: {**item, "keep": False, "label": None}, "bad-label"),
    (lambda item: {**item, "keep": True, "label": "vague"}, "bad-keep-label"),
    (lambda item: {**item, "safety": "maybe"}, "bad-safety"),
    (lambda item: {**item, "useful": "yes"}, "bad-flag"),
    (lambda item: {**item, "reason": "x" * 121}, "bad-reason"),
    (lambda item: {**item, "reason": "  "}, "bad-reason"),
])
def test_normalise_refuses_a_bad_item(mutate, label):
    item = {"id": "c1", **KEEP}
    with pytest.raises(ValueError, match=label):
        judge.normalise_batch({"items": [mutate(item)]}, {"c1"})


def test_normalise_refuses_a_missing_item_and_a_bad_id():
    with pytest.raises(ValueError, match="missing-id"):
        judge.normalise_batch({"items": [{"id": "c1", **KEEP}]}, {"c1", "c2"})
    with pytest.raises(ValueError, match="bad-id"):
        judge.normalise_batch({"items": [{"id": "nope", **KEEP}]}, {"c1"})


def test_reason_is_collapsed_onto_one_line():
    data = {"items": [{"id": "c1", **DROP, "reason": "  a fact about\n this task  "}]}
    assert judge.normalise_batch(data, {"c1"})["c1"]["reason"] == "a fact about this task"


# the local secret gate


def test_secret_in_a_candidate_field_is_never_sent(tmp_path):
    lay = _review(tmp_path)
    secret = _candidate(lay, "Use the token.", f"The API token is {SECRET}.")
    plain = _candidate(lay, "Use tabs.", "The user prefers tabs.")
    _snapshot(lay, "s1", [([_proposal("Use tabs.", "The user prefers tabs.")], [("user", "use tabs")])])
    seen: list[str] = []
    counts = judge.judge_run(lay, _codex(lay, _runner(seen)))
    assert counts["secret_local"] == 1 and counts["judged"] == 1
    record = judge.read_verdict(lay, secret.key)
    assert isinstance(record, judge.Verdict)
    assert record.keep is False and record.label == "secret-local"
    assert SECRET not in lay.verdict(secret.key).read_text(encoding="utf-8")
    assert all(SECRET not in prompt for prompt in seen)
    assert _ids(seen[0]) == [plain.id]


def test_secret_only_in_a_turn_is_redacted_before_sending(tmp_path):
    lay = _review(tmp_path)
    candidate = _candidate(lay, "Token rotation.", "The user rotates tokens weekly.")
    _snapshot(lay, "s1", [([_proposal("Token rotation.", "The user rotates tokens weekly.")],
                           [("user", f"my key is {SECRET} and I rotate it weekly"), ("assistant", "assistant text")])])
    seen: list[str] = []
    counts = judge.judge_run(lay, _codex(lay, _runner(seen)))
    assert counts["judged"] == 1
    assert judge.REDACTED in seen[0]
    assert SECRET not in seen[0]
    assert "rotate it weekly" in seen[0]
    assert isinstance(judge.read_verdict(lay, candidate.key), judge.Verdict)


def test_a_secret_spanning_the_cut_is_redacted_before_the_cut(tmp_path):
    lay = _review(tmp_path)
    _candidate(lay, "Token rotation.", "The user rotates tokens weekly.")
    text = "a" * (judge.MAX_TURN_CHARS - 6) + " " + SECRET + " tail"
    _snapshot(lay, "s1", [([_proposal("Token rotation.", "The user rotates tokens weekly.")],
                           [("user", text)])])
    seen: list[str] = []
    judge.judge_run(lay, _codex(lay, _runner(seen)))
    turn = json.loads(seen[0].split("Candidates (JSON):\n", 1)[1])[0]["user_turns"][0]
    assert "sk-" not in turn and SECRET not in turn
    assert judge.REDACTED[:5] in turn
    assert len(turn) == judge.MAX_TURN_CHARS


def test_tag_open_in_a_candidate_field_is_local_only(tmp_path):
    lay = _review(tmp_path)
    candidate = _candidate(lay, "Block format.", "Use [silex-memory markers in the block.")
    seen: list[str] = []
    counts = judge.judge_run(lay, _codex(lay, _runner(seen)))
    assert counts["secret_local"] == 1 and seen == []
    assert judge.read_verdict(lay, candidate.key).label == "secret-local"


# the source-chunk join


def test_only_the_matching_chunk_turns_are_sent(tmp_path):
    lay = _review(tmp_path)
    _candidate(lay, "Release branch.", "The release branch is release.")
    _snapshot(lay, "s1", [
        ([_proposal("Other fact.", "The other fact body.")], [("user", "chunk zero unique phrase")]),
        ([_proposal("Release branch.", "The release branch is release.")], [("user", "chunk one unique phrase")]),
    ])
    seen: list[str] = []
    counts = judge.judge_run(lay, _codex(lay, _runner(seen)))
    assert counts["judged"] == 1
    assert "chunk one unique phrase" in seen[0]
    assert "chunk zero unique phrase" not in seen[0]


def test_user_turns_are_cut_and_assistant_turns_are_dropped(tmp_path):
    lay = _review(tmp_path)
    _candidate(lay, "Long turn.", "The user wrote a long turn.")
    _snapshot(lay, "s1", [([_proposal("Long turn.", "The user wrote a long turn.")],
                           [("user", "u" * 9000), ("assistant", "assistant-only Phrase")])])
    seen: list[str] = []
    judge.judge_run(lay, _codex(lay, _runner(seen)))
    payload = json.loads(seen[0].split("Candidates (JSON):\n", 1)[1])
    assert len(payload[0]["user_turns"][0]) == judge.MAX_TURN_CHARS
    assert "assistant-only Phrase" not in seen[0]


def test_no_matching_chunk_is_no_evidence(tmp_path):
    lay = _review(tmp_path)
    candidate = _candidate(lay, "Unsourced fact.", "The user likes quince.")
    _snapshot(lay, "s1", [([_proposal("Other fact.", "Another body.")], [("user", "unrelated")])])
    seen: list[str] = []
    counts = judge.judge_run(lay, _codex(lay, _runner(seen)))
    assert counts["no_evidence"] == 1 and seen == []
    assert isinstance(judge.read_verdict(lay, candidate.key), judge.NoEvidence)


# batching and failure


def test_poison_batch_is_split_and_unjudgeable_after_two_runs(tmp_path):
    lay = _review(tmp_path)
    candidates = [_candidate(lay, f"Fact {number}.", f"The fact number {number}.")
                  for number in range(4)]
    _snapshot(lay, "s1", [([_proposal(f"Fact {number}.", f"The fact number {number}.")],
                           [("user", f"the fact number {number}")]) for number in range(4)])
    seen: list[str] = []
    run = _codex(lay, _runner(seen, fail_on=candidates[0].id))
    first = judge.judge_run(lay, run)
    assert first["judged"] == 3 and first["unjudgeable"] == 1 and first["judge_failed"] is False
    assert judge.read_verdict(lay, candidates[0].key).failures == 1
    second = judge.judge_run(lay, run)
    assert second["unjudgeable"] == 1
    assert judge.read_verdict(lay, candidates[0].key).failures == 2
    calls = len(seen)
    third = judge.judge_run(lay, run)
    assert len(seen) == calls and third["judged"] == 0 and third["unjudgeable"] == 0
    assert judge.terminal(judge.read_verdict(lay, candidates[0].key))


def test_a_finished_batch_is_on_disk_before_the_next_one_runs(tmp_path, monkeypatch):
    lay = _review(tmp_path)
    now = 1_800_000_000.0
    first = _candidate(lay, "Fact one.", "The fact one.", mtime=now - 200)
    _candidate(lay, "Fact two.", "The fact two.", mtime=now - 100)
    _snapshot(lay, "s1", [([_proposal("Fact one.", "The fact one.")], [("user", "the fact one")]),
                          ([_proposal("Fact two.", "The fact two.")], [("user", "the fact two")])])
    monkeypatch.setattr(judge, "BATCH_CHARS", 10)
    observed: dict = {}
    calls = {"n": 0}

    def run(prompt_text, schema, batch_dir, output_path, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"items": [{"id": cid, **KEEP} for cid in _ids(prompt_text)]}
        observed.setdefault("on_disk", lay.verdict(first.key).exists())
        raise ValueError("batch-two")

    judge.judge_run(lay, _codex(lay, run), now=now)
    assert observed["on_disk"] is True
    assert isinstance(judge.read_verdict(lay, first.key), judge.Verdict)


def test_a_whole_run_outage_writes_no_verdict(tmp_path):
    lay = _review(tmp_path)
    now = 1_800_000_000.0
    candidates = [_candidate(lay, f"Fact {number}.", f"The fact number {number}.", mtime=now - 10 * number)
                  for number in range(2)]
    _snapshot(lay, "s1", [([_proposal(f"Fact {number}.", f"The fact number {number}.")],
                           [("user", f"the fact number {number}")]) for number in range(2)])
    seen: list[str] = []
    run = _codex(lay, _runner(seen, fail_on="*"))
    first = judge.judge_run(lay, run, now=now)
    second = judge.judge_run(lay, run, now=now)
    assert first["judge_failed"] is True and second["judge_failed"] is True
    assert first["unjudgeable"] == 0 and second["unjudgeable"] == 0
    for candidate in candidates:
        assert judge.read_verdict(lay, candidate.key) is None


def test_an_outage_during_an_already_isolated_item_still_finishes_it(tmp_path):
    lay = _review(tmp_path)
    now = 1_800_000_000.0
    poison = _candidate(lay, "Fact zero.", "The fact zero.", mtime=now - 20)
    good = _candidate(lay, "Fact one.", "The fact one.", mtime=now - 10)
    _snapshot(lay, "s1", [([_proposal("Fact zero.", "The fact zero.")], [("user", "the fact zero")]),
                          ([_proposal("Fact one.", "The fact one.")], [("user", "the fact one")])])
    judge.judge_run(lay, _codex(lay, _runner([], fail_on=poison.id)), now=now)
    assert judge.read_verdict(lay, poison.key).failures == 1
    second = judge.judge_run(lay, _codex(lay, _runner([], fail_on="*")), now=now)
    assert second["unjudgeable"] == 1
    assert judge.terminal(judge.read_verdict(lay, poison.key))
    assert judge.read_verdict(lay, good.key) is not None


def test_an_outage_counts_only_against_items_already_isolated(tmp_path):
    lay = _review(tmp_path)
    now = 1_800_000_000.0
    poison = _candidate(lay, "Fact zero.", "The fact zero.", mtime=now - 20)
    _candidate(lay, "Fact one.", "The fact one.", mtime=now - 10)
    _snapshot(lay, "s1", [([_proposal("Fact zero.", "The fact zero.")], [("user", "the fact zero")]),
                          ([_proposal("Fact one.", "The fact one.")], [("user", "the fact one")]),
                          ([_proposal("Fact two.", "The fact two.")], [("user", "the fact two")])])
    judge.judge_run(lay, _codex(lay, _runner([], fail_on=poison.id)), now=now)
    fresh = _candidate(lay, "Fact two.", "The fact two.", mtime=now - 5)
    judge.judge_run(lay, _codex(lay, _runner([], fail_on="*")), now=now)
    assert judge.terminal(judge.read_verdict(lay, poison.key))
    assert judge.read_verdict(lay, fresh.key) is None


# the judge step


def test_expiry_uses_captured_at_and_not_the_candidate_date(tmp_path):
    lay = _review(tmp_path)
    now = 1_800_000_000.0
    old = _candidate(lay, "Old capture.", "An old capture.", mtime=now - 15 * judge.DAY)
    fresh = _candidate(lay, "Fresh capture.", "A fresh capture.", mtime=now)
    _snapshot(lay, "s1", [([_proposal("Fresh capture.", "A fresh capture.")], [("user", "a fresh capture")])])
    seen: list[str] = []
    counts = judge.judge_run(lay, _codex(lay, _runner(seen)), now=now)
    assert counts["expired"] == 1 and counts["judged"] == 1
    assert isinstance(judge.read_verdict(lay, old.key), judge.Expired)
    assert isinstance(judge.read_verdict(lay, fresh.key), judge.Verdict)


def test_budget_judges_oldest_first_and_carries_the_rest(tmp_path):
    lay = _review(tmp_path)
    now = 1_800_000_000.0
    candidates = [_candidate(lay, f"Fact {number}.", f"The fact number {number}.",
                             mtime=now - (5 - number) * judge.DAY) for number in range(5)]
    _snapshot(lay, "s1", [([_proposal(f"Fact {number}.", f"The fact number {number}.")],
                           [("user", f"the fact number {number}")]) for number in range(5)])
    seen: list[str] = []
    run = _codex(lay, _runner(seen))
    first = judge.judge_run(lay, run, budget=2, now=now)
    assert first["judged"] == 2
    judged = [candidate.key for candidate in candidates if judge.read_verdict(lay, candidate.key) is not None]
    assert judged == [candidate.key for candidate in candidates[:2]]
    second = judge.judge_run(lay, run, budget=2, now=now)
    assert second["judged"] == 2
    judged = [candidate.key for candidate in candidates if judge.read_verdict(lay, candidate.key) is not None]
    assert judged == [candidate.key for candidate in candidates[:4]]


def test_seen_is_written_once_and_keeps_the_capture_time(tmp_path):
    lay = _review(tmp_path)
    now = 1_800_000_000.0
    candidate = _candidate(lay, "Fact one.", "The fact one.", mtime=now - 60)
    _snapshot(lay, "s1", [([_proposal("Fact one.", "The fact one.")], [("user", "the fact one")])])
    seen: list[str] = []
    run = _codex(lay, _runner(seen))
    judge.judge_run(lay, run, now=now)
    data = read_json(lay.seen_file(candidate.id))
    assert data["captured_at"] == now - 60
    os.utime(lay.capture / "candidates" / f"{candidate.id}.json", (now - 30 * judge.DAY,) * 2)
    judge.judge_run(lay, run, now=now)
    assert read_json(lay.seen_file(candidate.id))["captured_at"] == now - 60


def test_seen_is_written_for_a_finished_candidate(tmp_path):
    lay = _review(tmp_path)
    candidate = _candidate(lay, "Fact one.", "The fact one.", mtime=1_800_000_000.0)
    judge.write_json(lay.verdict(candidate.key), judge.to_json(judge.secret_verdict(candidate, "i", 1.0)))
    seen: list[str] = []
    counts = judge.judge_run(lay, _codex(lay, _runner(seen)), now=1_800_000_000.0)
    assert counts["pending"] == 1 and seen == []
    assert read_json(lay.seen_file(candidate.id))["captured_at"] == 1_800_000_000.0


def test_a_verdict_is_not_judged_again(tmp_path):
    lay = _review(tmp_path)
    candidate = _candidate(lay, "Fact one.", "The fact one.")
    _snapshot(lay, "s1", [([_proposal("Fact one.", "The fact one.")], [("user", "the fact one")])])
    verdict = judge.Verdict(candidate.key, candidate.id, True, True, "safe", True, None, "kept", "i", 1.0)
    judge.write_json(lay.verdict(candidate.key), judge.to_json(verdict))
    seen: list[str] = []
    counts = judge.judge_run(lay, _codex(lay, _runner(seen)))
    assert seen == [] and counts["judged"] == 0
    assert judge.read_verdict(lay, candidate.key) == verdict


def test_verdict_files_and_directories_are_private(tmp_path):
    lay = _review(tmp_path)
    candidate = _candidate(lay, "Fact one.", "The fact one.")
    _snapshot(lay, "s1", [([_proposal("Fact one.", "The fact one.")], [("user", "the fact one")])])
    judge.judge_run(lay, _codex(lay, _runner([])))
    for path in (lay.verdicts, lay.seen):
        assert stat.S_IMODE(path.stat().st_mode) == 0o700
    assert stat.S_IMODE(lay.verdict(candidate.key).stat().st_mode) == 0o600
    assert stat.S_IMODE(lay.seen_file(candidate.id).stat().st_mode) == 0o600


def test_a_successful_run_removes_its_scratch_directory(tmp_path):
    lay = _review(tmp_path)
    _candidate(lay, "Fact one.", "The fact one.")
    _snapshot(lay, "s1", [([_proposal("Fact one.", "The fact one.")], [("user", "the fact one")])])
    judge.judge_run(lay, _codex(lay, _runner([])))
    assert not list(lay.judge_runs.glob("run-*"))


def test_a_run_with_a_failed_item_keeps_its_scratch_directory(tmp_path):
    lay = _review(tmp_path)
    candidate = _candidate(lay, "Fact one.", "The fact one.")
    _snapshot(lay, "s1", [([_proposal("Fact one.", "The fact one.")], [("user", "the fact one")])])
    judge.judge_run(lay, _codex(lay, _runner([], fail_on=candidate.id)))
    runs = list(lay.judge_runs.glob("run-*"))
    assert len(runs) == 1
    batches_here = list(runs[0].glob("batch-*"))
    assert batches_here and (batches_here[0] / "schema.json").is_file()


def test_old_run_directories_are_swept_at_the_start_of_a_run(tmp_path):
    lay = _review(tmp_path)
    now = 1_800_000_000.0
    old = lay.judge_runs / "run-old" / "batch-0000"
    old.mkdir(parents=True)
    (old / "prompt.txt").write_text("candidate text", encoding="utf-8")
    os.utime(lay.judge_runs / "run-old", (now - 8 * judge.DAY,) * 2)
    fresh = lay.judge_runs / "run-fresh"
    fresh.mkdir()
    os.utime(fresh, (now - 6 * judge.DAY,) * 2)
    assert judge.sweep_runs(lay, now) == 1
    assert not (lay.judge_runs / "run-old").exists() and (lay.judge_runs / "run-fresh").exists()
    stale = lay.judge_runs / "run-stale"
    stale.mkdir()
    os.utime(stale, (now - 30 * judge.DAY,) * 2)
    judge.judge_run(lay, judge.FakeJudge(), now=now)
    assert not stale.exists()


# identity, the Codex home and the process boundary


def test_judge_id_covers_model_effort_rubric_and_evidence():
    identity = judge.judge_id()
    assert judge.MODEL in identity and judge.EFFORT in identity
    assert judge.RUBRIC_SHA256 in identity and judge.EVIDENCE_VERSION in identity
    assert judge.judge_id(effort="medium") != identity
    assert judge.judge_id(model="other") != identity


def test_codex_home_is_under_review_and_never_reads_the_real_one(tmp_path, monkeypatch):
    lay = _review(tmp_path)
    monkeypatch.setattr(judge.Path, "home", lambda: (_ for _ in ()).throw(AssertionError("read Path.home")))
    with pytest.raises(judge.JudgeUnavailable, match="codex-login-missing"):
        judge.prepare_codex_home(lay)
    (lay.codex_home / "auth.json").write_text("{}", encoding="utf-8")
    home = judge.prepare_codex_home(lay)
    assert home == lay.codex_home and home.parent == lay.root
    assert stat.S_IMODE(home.stat().st_mode) == 0o700


def test_run_batch_env_argv_and_private_output(tmp_path, monkeypatch):
    recorded: dict = {}

    class Proc:
        returncode = 0

        def __init__(self, argv, **kwargs):
            self.argv, self.kwargs, self.pid = argv, kwargs, 424242
            recorded["argv"], recorded["env"] = argv, kwargs["env"]

        def communicate(self, input=None, timeout=None):
            Path(self.argv[self.argv.index("-o") + 1]).write_text('{"items": []}')
            return b"", b""

        def wait(self):
            return self.returncode

    monkeypatch.setattr(judge.subprocess, "Popen", Proc)
    monkeypatch.setattr(judge.shutil, "which", lambda name: "/fake/codex")
    lay = _review(tmp_path)
    run_dir = lay.judge_runs / "run-test"
    batch = run_dir / "batch-0000"
    batch.mkdir(parents=True)
    lay.codex_home.mkdir()
    schema = batch / "schema.json"
    schema.write_text("{}", encoding="utf-8")
    assert judge.run_batch("prompt", schema, batch, batch / "output.json", review_root=lay.root,
                           codex_home=lay.codex_home, attempt=3) == {"items": []}
    assert stat.S_IMODE((batch / "output.json").stat().st_mode) == 0o600
    assert sorted(path.name for path in batch.iterdir()) == ["output.json", "schema.json"]
    assert f"REVIEW_DIR={lay.root}" in recorded["argv"]
    assert f"RUN_DIR={run_dir}" in recorded["argv"]
    assert f"BATCH_DIR={batch}" in recorded["argv"]
    assert f"CODEX_HOME_DIR={lay.codex_home}" in recorded["argv"]
    assert set(recorded["env"]) <= {"PATH", "HOME", "LANG", "TMPDIR", "CODEX_HOME"}
    assert recorded["env"]["CODEX_HOME"] == str(lay.codex_home)


def test_a_failed_batch_keeps_no_stdout_or_stderr_streams(tmp_path, monkeypatch):
    class Proc:
        returncode = 2

        def __init__(self, argv, **kwargs):
            self.argv, self.pid, self.kwargs = argv, 424242, kwargs

        def communicate(self, input=None, timeout=None):
            return b"", b""

        def wait(self):
            return self.returncode

    monkeypatch.setattr(judge.subprocess, "Popen", Proc)
    monkeypatch.setattr(judge.shutil, "which", lambda name: "/fake/codex")
    lay = _review(tmp_path)
    run_dir = lay.judge_runs / "run-test"
    batch = run_dir / "batch-0000"
    batch.mkdir(parents=True)
    lay.codex_home.mkdir()
    schema = batch / "schema.json"
    schema.write_text("{}", encoding="utf-8")
    with pytest.raises(judge.JudgeOutage, match="judge-process"):
        judge.run_batch("prompt", schema, batch, batch / "output.json", review_root=lay.root,
                        codex_home=lay.codex_home)
    assert sorted(path.name for path in batch.iterdir()) == ["schema.json"]


def test_a_transport_failure_stops_at_once_without_splitting(tmp_path, monkeypatch):
    lay = _review(tmp_path)
    now = 1_800_000_000.0
    for number in range(200):
        description, body = f"Fact {number}.", f"The fact number {number}."
        _candidate(lay, description, body, name=f"record-{number}", mtime=now - 1000 + number)
    _snapshot(lay, "s1", [([_proposal(f"Fact {number}.", f"The fact number {number}.")],
                           [("user", f"the fact number {number}")]) for number in range(200)])
    monkeypatch.setattr(judge, "BATCH_CHARS", 400)
    calls = {"n": 0}

    def down(prompt_text, schema, batch_dir, output_path, **kwargs):
        calls["n"] += 1
        raise judge.JudgeUnavailable("codex-missing")

    counts = judge.judge_run(lay, _codex(lay, down), now=now, budget=200)
    assert calls["n"] == 1
    assert counts["judge_failed"] is True and counts["judged"] == 0 and counts["unjudgeable"] == 0
    assert all(judge.read_verdict(lay, _key_for(number)) is None for number in range(3))


def _key_for(number: int) -> str:
    from memsync.capture import state as capture_state

    return capture_state.content_key(f"Fact {number}.", f"The fact number {number}.")


def test_run_batch_passes_the_model_and_effort(tmp_path, monkeypatch):
    recorded: dict = {}

    class Proc:
        returncode = 0

        def __init__(self, argv, **kwargs):
            self.argv, self.kwargs, self.pid = argv, kwargs, 424242
            recorded["argv"] = argv

        def communicate(self, input=None, timeout=None):
            Path(self.argv[self.argv.index("-o") + 1]).write_text('{"items": []}')
            return b"", b""

        def wait(self):
            return self.returncode

    monkeypatch.setattr(judge.subprocess, "Popen", Proc)
    monkeypatch.setattr(judge.shutil, "which", lambda name: "/fake/codex")
    lay = _review(tmp_path)
    run_dir = lay.judge_runs / "run-test"
    batch = run_dir / "batch-0000"
    batch.mkdir(parents=True)
    lay.codex_home.mkdir()
    schema = batch / "schema.json"
    schema.write_text("{}", encoding="utf-8")
    judge.run_batch("prompt", schema, batch, batch / "output.json", review_root=lay.root,
                    codex_home=lay.codex_home, model="m-1", effort="medium")
    assert recorded["argv"][recorded["argv"].index("-m") + 1] == "m-1"
    assert "model_reasoning_effort=medium" in recorded["argv"]
    assert "--output-schema" in recorded["argv"] and "--ephemeral" in recorded["argv"]


def test_run_batch_refuses_without_a_codex_binary(tmp_path, monkeypatch):
    monkeypatch.setattr(judge.shutil, "which", lambda name: None)
    lay = _review(tmp_path)
    with pytest.raises(judge.JudgeUnavailable, match="codex-missing"):
        judge.run_batch("prompt", lay.root / "schema.json", lay.root / "batch", lay.root / "out.json",
                        review_root=lay.root, codex_home=lay.codex_home)


def test_sandbox_profile_runs(tmp_path):
    import os
    import shutil
    import subprocess
    if sys.platform != "darwin" or not shutil.which("sandbox-exec"):
        pytest.skip("macOS sandbox-exec only")
    lay = _review(tmp_path)
    run_dir = lay.judge_runs / "run-test"
    batch = run_dir / "batch-0000"
    batch.mkdir(parents=True)
    lay.codex_home.mkdir()
    prefix = judge.sandbox_prefix(review_root=lay.root, codex_home=lay.codex_home, run_dir=run_dir,
                                  batch_dir=batch)
    proc = subprocess.run([*prefix, "/usr/bin/true"], cwd=str(batch), capture_output=True, text=True,
                          timeout=30, env={**os.environ})
    assert proc.returncode == 0, proc.stderr


def test_the_sandboxed_judge_can_resolve_its_codex_home_and_nothing_beside_it(monkeypatch):
    """Codex canonicalizes CODEX_HOME before any call, so a denied stat on an ancestor failed every judge call."""
    import shutil
    import subprocess
    import tempfile
    if sys.platform != "darwin" or not shutil.which("sandbox-exec"):
        pytest.skip("macOS sandbox-exec only")
    # the profile denies all of /private/var/folders, so this home cannot live under tmp_path
    with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as raw:
        home = Path(raw).resolve()
        monkeypatch.setenv("HOME", str(home))
        lay = _review(home / ".memu" / "silex")
        run_dir = lay.judge_runs / "run-test"
        batch = run_dir / "batch-0000"
        batch.mkdir(parents=True)
        lay.codex_home.mkdir()
        (home / ".memu" / "silex-c2").mkdir()
        prefix = judge.sandbox_prefix(review_root=lay.root, codex_home=lay.codex_home, run_dir=run_dir,
                                      batch_dir=batch)

        def sandboxed(*argv):
            return subprocess.run([*prefix, *argv], cwd=str(batch), capture_output=True, text=True, timeout=30)

        resolved = sandboxed("/bin/realpath", str(lay.codex_home))
        assert (resolved.returncode, resolved.stdout.strip()) == (0, str(lay.codex_home)), resolved.stderr
        assert sandboxed("/usr/bin/stat", str(home / ".memu" / "silex-c2")).returncode != 0
        assert sandboxed("/bin/ls", str(home / ".memu")).returncode != 0


def test_judge_writes_each_batch_and_never_starts_a_process(tmp_path, monkeypatch):
    monkeypatch.setattr(judge.shutil, "which", lambda name: (_ for _ in ()).throw(AssertionError("started a process")))
    lay = _review(tmp_path)
    _candidate(lay, "Fact one.", "The fact one.")
    _snapshot(lay, "s1", [([_proposal("Fact one.", "The fact one.")], [("user", "the fact one")])])
    counts = judge.judge_run(lay, judge.FakeJudge())
    assert counts["judged"] == 1
    assert not lay.judge_runs.exists()


def test_a_private_span_in_a_source_turn_is_cut_before_sending(tmp_path):
    lay = _review(tmp_path)
    _candidate(lay, "Use tabs.", "The user prefers tabs.")
    _snapshot(lay, "s1", [([_proposal("Use tabs.", "The user prefers tabs.")],
                           [("user", "use tabs <private>for the ACME-CLIENT repo</private> always"),
                            ("user", "<Private>ONLY-A-SPAN</private>"),
                            ("user", "TAGLESS-HEAD</private> and spaces too")])])
    seen: list[str] = []
    counts = judge.judge_run(lay, _codex(lay, _runner(seen)))
    assert counts["judged"] == 1
    payload = json.loads(seen[0].split("Candidates (JSON):\n", 1)[1])
    assert payload[0]["user_turns"] == ["use tabs  always", " and spaces too"]
    assert all(word not in seen[0] for word in ("ACME-CLIENT", "ONLY-A-SPAN", "TAGLESS-HEAD", "private>"))


def _session(lay, tmp_path: Path, skey: str, cwd: str | None, *, tkey: str) -> None:
    """snapshot.json for skey, naming a Claude transcript that started in cwd (None: the transcript is gone)."""
    transcript = tmp_path / "transcripts" / f"{skey}.jsonl"
    if cwd is not None:
        transcript.parent.mkdir(parents=True, exist_ok=True)
        transcript.write_text(json.dumps({"type": "user", "cwd": cwd}) + "\n", encoding="utf-8")
    meta = state.SnapshotMeta(host="claude", session="sess", tkey=tkey, path=str(transcript), size=1, start=0, end=1,
                              prefix_sha256="0" * 64, rewritten=False, created=0.0, last_date="2026-11-01", chunks=())
    (lay.capture / "snapshots" / tkey / skey / "snapshot.json").write_text(json.dumps(meta.to_json()), encoding="utf-8")


def test_a_candidate_from_an_excluded_project_is_local_only(tmp_path):
    lay = _review(tmp_path)
    cases = {"open": ("/work/open", "Open fact.", "OPEN-BODY stays eligible."),
             "client": ("/work/client/app", "Client fact.", "CLIENT-BODY is excluded."),
             "gone": (None, "Gone fact.", "GONE-BODY has no transcript left."),
             "bare": ("/work/open", "Bare fact.", "BARE-BODY has no snapshot.json.")}
    made = {}
    for label, (cwd, description, body) in cases.items():
        made[label] = _candidate(lay, description, body, name=label, skey=f"s-{label}")
        _snapshot(lay, f"s-{label}", [([_proposal(description, body)], [("user", f"{label.upper()}-TURN")])],
                  tkey=f"t-{label}")
        if label != "bare":
            _session(lay, tmp_path, f"s-{label}", cwd, tkey=f"t-{label}")
    seen: list[str] = []
    assert judge.judge_run(lay, _codex(lay, _runner(seen)))["judged"] == 4
    for path in lay.verdicts.iterdir():
        path.unlink()
    (lay.capture.parent / "capture-exclude").write_text("/work/client\n", encoding="utf-8")
    seen.clear()
    counts = judge.judge_run(lay, _codex(lay, _runner(seen)))
    assert counts["judged"] == 1 and counts["secret_local"] == 3
    assert _ids(seen[0]) == [made["open"].id]
    assert all(word not in prompt for prompt in seen for label in ("client", "gone", "bare")
               for word in (f"{label.upper()}-BODY", f"{label.upper()}-TURN"))
    for label in ("client", "gone", "bare"):
        record = judge.read_verdict(lay, made[label].key)
        assert record.keep is False and record.reason == judge.EXCLUDED_REASON


def test_a_private_tag_in_a_candidate_field_is_local_only(tmp_path):
    lay = _review(tmp_path)
    tagged = _candidate(lay, "Client name.", "The client is <private>ACME-CLIENT</private>.", name="tagged")
    closing = _candidate(lay, "Half a tag </PRIVATE> here.", "LONE-CLOSING body.", name="closing")
    plain = _candidate(lay, "Use tabs.", "The user prefers tabs.")
    _snapshot(lay, "s1", [([_proposal("Use tabs.", "The user prefers tabs."),
                            _proposal("Client name.", "The client is <private>ACME-CLIENT</private>."),
                            _proposal("Half a tag </PRIVATE> here.", "LONE-CLOSING body.")], [("user", "use tabs")])])
    seen: list[str] = []
    counts = judge.judge_run(lay, _codex(lay, _runner(seen)))
    assert counts["secret_local"] == 2 and counts["judged"] == 1
    assert _ids(seen[0]) == [plain.id]
    assert all(word not in prompt for prompt in seen for word in ("ACME-CLIENT", "LONE-CLOSING"))
    for candidate in (tagged, closing):
        record = judge.read_verdict(lay, candidate.key)
        assert record.keep is False and record.reason == judge.PRIVATE_REASON
