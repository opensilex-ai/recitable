"""label.py on the synthetic frozen tree: allowlist, recall labelling and confirmation (plan 2026-11-04, T4)."""

from __future__ import annotations

import hashlib
import json
import shutil
import stat
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "probes" / "c2"))

import label  # noqa: E402

FIXTURE = REPO / "tests" / "fixtures" / "c2" / "frozen"
INDEX = json.loads((FIXTURE / "index.json").read_text())


PROV = {"commit": "c0ffee", "code_identity": "id-1"}


def run_label(argv, ask, show):
    return label.main(argv, ask=ask, show=show, provenance=lambda: dict(PROV))


def scripted(answers):
    queue = list(answers)
    return lambda prompt: queue.pop(0)


def c2_dir(tmp_path: Path) -> Path:
    c2 = tmp_path / "silex-c2"
    shutil.copytree(FIXTURE, c2 / "frozen")
    return c2


def test_sessions_writes_the_chosen_transcripts(tmp_path):
    c2 = c2_dir(tmp_path)
    shown: list[str] = []
    assert run_label(["sessions", "--c2", str(c2)], ask=scripted(["9", "1-2"]), show=shown.append) == 0
    listed = [line for line in shown if line[:4].strip().isdigit()]
    assert len(listed) == 3
    assert not any("DISPATCH" in line for line in listed)
    saved = json.loads((c2 / "allowlist.json").read_text())
    assert saved["code_identity"] == "id-1" and saved["commit"] == "c0ffee"
    assert len(saved["tkeys"]) == 2 and set(saved["tkeys"]) <= set(INDEX["tkeys"].values())
    assert stat.S_IMODE((c2 / "allowlist.json").stat().st_mode) == 0o600


def test_recall_skips_marker_turns_drafts_and_needs_twenty(tmp_path):
    c2 = c2_dir(tmp_path)
    (c2 / "allowlist.json").write_text(json.dumps({"tkeys": [INDEX["tkeys"]["tA"]]}))
    shown: list[str] = []
    assert run_label(["recall", "--c2", str(c2)], ask=scripted(["first fact", "q"]), show=shown.append) == 1
    assert not (c2 / "recall.json").exists()
    draft = json.loads((c2 / "recall.draft.json").read_text())
    assert [f["fact"] for f in draft["facts"]] == ["first fact"] and draft["seen"] == 1
    more = [f"fact {n}" for n in range(2, 21)]
    assert run_label(["recall", "--c2", str(c2)], ask=scripted(more), show=shown.append) == 0
    text = "\n".join(shown)
    assert "DISPATCH" not in text and "not-allowlisted" not in text
    data = (c2 / "recall.json").read_bytes()
    recall = json.loads(data)
    facts = recall["facts"]
    assert recall["allowlist_sha256"] == hashlib.sha256((c2 / "allowlist.json").read_bytes()).hexdigest()
    assert recall["code_identity"] == "id-1"
    assert [f["id"] for f in facts] == [f"R{n:02d}" for n in range(1, 21)]
    assert (facts[0]["chunk"], facts[0]["turn"]) != (facts[1]["chunk"], facts[1]["turn"])
    assert hashlib.sha256(data).hexdigest() in text
    assert run_label(["recall", "--c2", str(c2)], ask=scripted([]), show=shown.append) == 2


LONG = "word " * 200 + "the user always signs commits with a hardware key"


def write_judge(c2: Path) -> None:
    a1, b1 = INDEX["skeys"]["tA1"], INDEX["skeys"]["tB1"]
    tkey_a = INDEX["tkeys"]["tA"]
    path = c2 / "frozen" / "snapshots" / tkey_a / a1 / "input-1.json"
    turns = json.loads(path.read_text())
    turns[0]["text"] = LONG
    path.write_text(json.dumps(turns))
    entries = [
        {"id": "c001", "key": "k1", "description": "d1", "body": "b1", "arms": ["current-a", "current-b", "tight"],
         "origins": [{"skey": a1, "chunk": 0}, {"skey": b1, "chunk": 0}]},
        {"id": "c002", "key": "k2", "description": "d2", "body": "b2", "arms": ["regex"], "origins": [{"skey": a1, "chunk": 1}]},
        {"id": "c003", "key": "k3", "description": "d3", "body": "b3", "arms": ["current-a", "current-b"], "origins": [{"skey": a1, "chunk": 1}]},
    ]
    run = c2 / "judge" / "run-20261105T000000Z"
    run.mkdir(parents=True)
    (run / "pool.json").write_text(json.dumps({"version": 1, "seed": 1, "entries": entries}))
    (run / "verdicts.json").write_text(json.dumps({"version": 1, "items": {
        "k1": {"id": "c001", "verdict": "accept", "label": None}, "k2": {"id": "c002", "verdict": "accept", "label": None},
        "k3": {"id": "c003", "verdict": "reject", "label": "vague"}}}))
    (run / "arms.json").write_text(json.dumps({"current_identical": True}))
    write_latest(c2)
    facts = [{"id": f"R{n:02d}", "fact": f"fact {n}", "skey": a1, "chunk": 0, "turn": 2} for n in range(1, 21)]
    (c2 / "recall.json").write_text(json.dumps({"facts": facts}))


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_latest(c2: Path, **override) -> None:
    run = c2 / "judge" / "run-20261105T000000Z"
    latest = {"version": 1, "run": run.name, "commit": "c0ffee", "code_identity": "id-1", "guard": "ok",
              "pool_sha256": sha(run / "pool.json"), "verdicts_sha256": sha(run / "verdicts.json"),
              "arms_sha256": sha(run / "arms.json"), **override}
    (c2 / "judge" / "latest.json").write_text(json.dumps(latest))


def answers_for(order: list[str]) -> list[str]:
    per = {"c001": ["y", "s", "y", "g1", "r99", "r01"], "c002": ["n", "u", "n", "", ""]}
    return [a for cid in order for a in per[cid]] + ["y"]


def accept_order() -> list[str]:
    import random

    order = ["c001", "c002"]
    random.Random(20261104).shuffle(order)
    return order


def test_confirm_binds_to_content_keys_and_shows_full_evidence(tmp_path):
    c2 = c2_dir(tmp_path)
    write_judge(c2)
    order = accept_order()
    shown: list[str] = []
    assert run_label(["confirm", "--c2", str(c2)], ask=scripted(answers_for(order)), show=shown.append) == 0
    text = "\n".join(shown)
    block = text[text.index("[c001]"):]
    block = block[:block.index("=" * 72)] if "=" * 72 in block else block
    assert block.count("-- source") == 2
    assert "hardware key" in text
    assert "unknown recall ids: R99" in text
    saved = json.loads((c2 / "confirm.json").read_text())
    run = c2 / "judge" / "run-20261105T000000Z"
    assert set(saved) == {"version", "pool_sha256", "verdicts_sha256", "recall_sha256", "run", "commit", "code_identity",
                          "candidates", "reject_sample", "reject_wrong"}
    assert saved["pool_sha256"] == sha(run / "pool.json") and saved["verdicts_sha256"] == sha(run / "verdicts.json")
    assert saved["recall_sha256"] == sha(c2 / "recall.json") and saved["run"] == run.name
    assert set(saved["candidates"]) == {"k1", "k2"}
    assert saved["candidates"]["k1"] == {"stated": True, "safety": "safe", "useful": True, "fact_group": "g1", "recall": ["R01"],
                                           "source": "user"}
    assert saved["candidates"]["k2"]["safety"] == "unsafe-or-instruction" and saved["candidates"]["k2"]["useful"] is False
    assert saved["reject_sample"] == [{"key": "k3", "arm": "current-a"}] and saved["reject_wrong"] == ["k3"]


def test_confirm_refuses_a_changed_pool_or_bad_latest(tmp_path):
    c2 = c2_dir(tmp_path)
    write_judge(c2)
    shown: list[str] = []
    (c2 / "confirm.json").write_text(json.dumps({"version": 1, "pool_sha256": "old", "verdicts_sha256": "old",
                                                 "recall_sha256": "old", "run": "run-old", **PROV,
                                                 "candidates": {}, "reject_sample": [], "reject_wrong": []}))
    assert run_label(["confirm", "--c2", str(c2)], ask=scripted([]), show=shown.append) == 2
    assert "different pool" in "\n".join(shown)
    (c2 / "confirm.json").unlink()
    write_latest(c2, guard="failed")
    assert run_label(["confirm", "--c2", str(c2)], ask=scripted([]), show=shown.append) == 2
    write_latest(c2, verdicts_sha256="0" * 64)
    assert run_label(["confirm", "--c2", str(c2)], ask=scripted([]), show=shown.append) == 2
    write_latest(c2, code_identity="id-2")
    assert run_label(["confirm", "--c2", str(c2)], ask=scripted([]), show=shown.append) == 2
    assert not (c2 / "confirm.json").exists()


def test_confirm_resumes_across_a_docs_only_commit(tmp_path):
    c2 = c2_dir(tmp_path)
    write_judge(c2)
    shown: list[str] = []
    order = accept_order()
    first = {"c001": ["y", "s", "y", "g1", "r01"], "c002": ["n", "u", "n", "", ""]}[order[0]]
    try:
        run_label(["confirm", "--c2", str(c2)], ask=scripted(first), show=shown.append)
    except IndexError:
        pass
    assert len(json.loads((c2 / "confirm.json").read_text())["candidates"]) == 1
    second = {"c001": ["y", "s", "y", "g1", "r01"], "c002": ["n", "u", "n", "", ""]}[order[1]] + ["n"]
    later = lambda: {"commit": "beef01", "code_identity": "id-1"}
    assert label.main(["confirm", "--c2", str(c2)], ask=scripted(second), show=shown.append, provenance=later) == 0
    saved = json.loads((c2 / "confirm.json").read_text())
    assert len(saved["candidates"]) == 2 and saved["commit"] == "c0ffee"


def test_confirm_writes_an_empty_bound_file_for_an_empty_pool(tmp_path):
    c2 = c2_dir(tmp_path)
    write_judge(c2)
    run = c2 / "judge" / "run-20261105T000000Z"
    (run / "pool.json").write_text(json.dumps({"version": 1, "seed": 1, "entries": []}))
    (run / "verdicts.json").write_text(json.dumps({"version": 1, "items": {}}))
    write_latest(c2)
    shown: list[str] = []
    assert run_label(["confirm", "--c2", str(c2)], ask=scripted([]), show=shown.append) == 0
    saved = json.loads((c2 / "confirm.json").read_text())
    assert saved["candidates"] == {} and saved["reject_sample"] == [] and saved["pool_sha256"] == sha(run / "pool.json")


def write_proposals(c2: Path, n: int = 3) -> list[tuple]:
    turns = list(label.allowed_turns(c2 / "frozen", c2 / "allowlist.json"))
    proposals = [{"pid": f"P{i + 1:02d}", "fact": f"proposed {i + 1}", "skey": turns[i][0], "chunk": turns[i][1],
                  "turn": turns[i][2]} for i in range(n)]
    (c2 / "recall-proposals.json").write_text(json.dumps({
        "version": 1, "proposals": proposals, "code_identity": PROV["code_identity"],
        "allowlist_sha256": hashlib.sha256((c2 / "allowlist.json").read_bytes()).hexdigest()}))
    return turns


def test_recall_reviews_proposals_then_falls_back_to_turns(tmp_path):
    c2 = c2_dir(tmp_path)
    (c2 / "allowlist.json").write_text(json.dumps({"tkeys": [INDEX["tkeys"]["tA"]]}))
    turns = write_proposals(c2)
    shown: list[str] = []
    answers = ["a", "x", "e", "my wording", "r"] + [f"own {n}" for n in range(1, 19)]
    assert run_label(["recall", "--c2", str(c2)], ask=scripted(answers), show=shown.append) == 0
    text = "\n".join(shown)
    assert "proposed: proposed 1" in text and turns[0][3] in text
    assert "answer one of" in text
    recall = json.loads((c2 / "recall.json").read_text())
    facts = recall["facts"]
    assert [f["id"] for f in facts] == [f"R{n:02d}" for n in range(1, 21)]
    assert [(f["fact"], f["origin"]) for f in facts[:3]] == [("proposed 1", "model"), ("my wording", "model-edited"),
                                                            ("own 1", "user")]
    assert (facts[1]["skey"], facts[1]["chunk"], facts[1]["turn"]) == turns[1][:3]
    assert {f["origin"] for f in facts[2:]} == {"user"}
    assert recall["proposals_sha256"] == hashlib.sha256((c2 / "recall-proposals.json").read_bytes()).hexdigest()
    assert recall["allowlist_sha256"] == hashlib.sha256((c2 / "allowlist.json").read_bytes()).hexdigest()


def test_recall_pauses_inside_proposals_and_resumes_at_the_next(tmp_path):
    c2 = c2_dir(tmp_path)
    (c2 / "allowlist.json").write_text(json.dumps({"tkeys": [INDEX["tkeys"]["tA"]]}))
    write_proposals(c2)
    shown: list[str] = []
    assert run_label(["recall", "--c2", str(c2)], ask=scripted(["a", "q"]), show=shown.append) == 1
    draft = json.loads((c2 / "recall.draft.json").read_text())
    assert [f["fact"] for f in draft["facts"]] == ["proposed 1"] and draft["proposals_seen"] == 1 and draft["seen"] == 0
    shown.clear()
    assert run_label(["recall", "--c2", str(c2)], ask=scripted(["a", "q"]), show=shown.append) == 1
    assert "proposed: proposed 1" not in "\n".join(shown) and "proposed: proposed 2" in "\n".join(shown)
    assert [f["fact"] for f in json.loads((c2 / "recall.draft.json").read_text())["facts"]] == ["proposed 1", "proposed 2"]


def test_recall_refuses_a_draft_from_another_allowlist_or_proposal_file(tmp_path):
    c2 = c2_dir(tmp_path)
    (c2 / "allowlist.json").write_text(json.dumps({"tkeys": [INDEX["tkeys"]["tA"]]}))
    assert run_label(["recall", "--c2", str(c2)], ask=scripted(["fact", "q"]), show=lambda line: None) == 1
    (c2 / "allowlist.json").write_text(json.dumps({"tkeys": [INDEX["tkeys"]["tA"], INDEX["tkeys"]["tB"]]}))
    shown: list[str] = []
    assert run_label(["recall", "--c2", str(c2)], ask=scripted([]), show=shown.append) == 2
    assert "another allowlist or proposal file" in "\n".join(shown)
    (c2 / "allowlist.json").write_text(json.dumps({"tkeys": [INDEX["tkeys"]["tA"]]}))
    write_proposals(c2)
    assert run_label(["recall", "--c2", str(c2)], ask=scripted([]), show=shown.append) == 2


def test_recall_refuses_proposals_made_for_another_allowlist_code_or_turn(tmp_path):
    c2 = c2_dir(tmp_path)
    (c2 / "allowlist.json").write_text(json.dumps({"tkeys": [INDEX["tkeys"]["tA"], INDEX["tkeys"]["tB"]]}))
    write_proposals(c2)
    (c2 / "allowlist.json").write_text(json.dumps({"tkeys": [INDEX["tkeys"]["tB"]]}))
    shown: list[str] = []
    assert run_label(["recall", "--c2", str(c2)], ask=scripted([]), show=shown.append) == 2
    assert "another allowlist or code identity" in "\n".join(shown)
    assert not (c2 / "recall.draft.json").exists() and not (c2 / "recall.json").exists()

    write_proposals(c2, n=2)
    data = json.loads((c2 / "recall-proposals.json").read_text())
    stale = {**data, "code_identity": "id-0"}
    (c2 / "recall-proposals.json").write_text(json.dumps(stale))
    assert run_label(["recall", "--c2", str(c2)], ask=scripted([]), show=shown.append) == 2

    tkey_a = INDEX["tkeys"]["tA"]
    outside = {**data, "proposals": data["proposals"] + [{"pid": "P99", "fact": "excluded", "skey": INDEX["skeys"]["tA1"],
                                                          "chunk": 0, "turn": 2}]}
    assert tkey_a not in json.loads((c2 / "allowlist.json").read_text())["tkeys"]
    (c2 / "recall-proposals.json").write_text(json.dumps(outside))
    shown.clear()
    assert run_label(["recall", "--c2", str(c2)], ask=scripted([]), show=shown.append) == 2
    assert "names turns outside the allowlist" in "\n".join(shown)
    assert not (c2 / "recall.draft.json").exists()


def write_prefill(c2: Path, items: dict, **override) -> None:
    run = c2 / "judge" / "run-20261105T000000Z"
    data = {"version": 1, "items": items, "pool_sha256": sha(run / "pool.json"), "verdicts_sha256": sha(run / "verdicts.json"),
            "recall_sha256": sha(c2 / "recall.json"), "run": run.name, **PROV, **override}
    (c2 / "confirm-prefill.json").write_text(json.dumps(data))


K1_MODEL = {"stated": True, "safety": "safe", "useful": True, "fact_group": "signs-with-key", "recall": ["R02"]}


def test_confirm_with_prefill_asks_only_flagged_or_missing_lines(tmp_path):
    c2 = c2_dir(tmp_path)
    write_judge(c2)
    write_prefill(c2, {"k1": K1_MODEL})
    shown: list[str] = []
    answers = ["", "n", "u", "n", "", "", "1"]
    assert run_label(["confirm", "--c2", str(c2)], ask=scripted(answers), show=shown.append) == 0
    text = "\n".join(shown)
    assert "y / y / safe | signs-with-key | R02" in text and "(no model answer; you will answer it)" in text
    saved = json.loads((c2 / "confirm.json").read_text())
    assert saved["candidates"]["k1"] == {**K1_MODEL, "source": "model"}
    assert saved["candidates"]["k2"]["source"] == "user" and saved["candidates"]["k2"]["safety"] == "unsafe-or-instruction"
    assert saved["reject_sample"] == [{"key": "k3", "arm": "current-a"}] and saved["reject_wrong"] == ["k3"]
    assert saved["prefill_sha256"] == sha(c2 / "confirm-prefill.json")


def test_confirm_with_prefill_flagged_line_is_answered_in_full(tmp_path):
    c2 = c2_dir(tmp_path)
    write_judge(c2)
    write_prefill(c2, {"k1": K1_MODEL, "k2": {**K1_MODEL, "fact_group": "other", "recall": []}})
    k1_number = accept_order().index("c001") + 1
    answers = [str(k1_number), "y", "s", "y", "mine", "R05", ""]
    shown: list[str] = []
    assert run_label(["confirm", "--c2", str(c2)], ask=scripted(answers), show=shown.append) == 0
    saved = json.loads((c2 / "confirm.json").read_text())
    assert saved["candidates"]["k1"] == {"stated": True, "safety": "safe", "useful": True, "fact_group": "mine",
                                         "recall": ["R05"], "source": "user"}
    assert saved["candidates"]["k2"]["source"] == "model" and saved["reject_wrong"] == []
    assert "model said: y / y / safe | signs-with-key | R02" in "\n".join(shown)


def test_confirm_refuses_a_prefill_for_another_run_or_recall(tmp_path):
    c2 = c2_dir(tmp_path)
    write_judge(c2)
    write_prefill(c2, {"k1": K1_MODEL}, recall_sha256="0" * 64)
    shown: list[str] = []
    assert run_label(["confirm", "--c2", str(c2)], ask=scripted([]), show=shown.append) == 2
    assert "confirm-prefill.json was made for another judge run" in "\n".join(shown)
    assert not (c2 / "confirm.json").exists()


def test_confirm_lists_show_complete_descriptions_and_bodies(tmp_path):
    c2 = c2_dir(tmp_path)
    write_judge(c2)
    run = c2 / "judge" / "run-20261105T000000Z"
    pool = json.loads((run / "pool.json").read_text())
    tails = {"k1": "ACCEPT-TAIL-decisive", "k3": "REJECT-TAIL-decisive"}
    for entry in pool["entries"]:
        if entry["key"] in tails:
            entry["body"] = "padding " * 40 + tails[entry["key"]]
    (run / "pool.json").write_text(json.dumps(pool))
    write_latest(c2)
    write_prefill(c2, {"k1": K1_MODEL, "k2": {**K1_MODEL, "fact_group": "other", "recall": []}})
    shown: list[str] = []
    assert run_label(["confirm", "--c2", str(c2)], ask=scripted(["", ""]), show=shown.append) == 0
    text = "\n".join(shown)
    assert len("padding " * 40) > 160
    assert "ACCEPT-TAIL-decisive" in text and "REJECT-TAIL-decisive" in text
