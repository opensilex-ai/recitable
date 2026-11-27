"""propose_recall.py on the synthetic frozen tree (plan 2026-11-04, amendment A3)."""

from __future__ import annotations

import json
import shutil
import stat
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "probes" / "c2"))

import common  # noqa: E402
import judge  # noqa: E402
import label  # noqa: E402
import propose_recall  # noqa: E402

FIXTURE = REPO / "tests" / "fixtures" / "c2" / "frozen"
INDEX = json.loads((FIXTURE / "index.json").read_text())
PROV = {"commit": "c0ffee", "code_identity": "id-1"}


@pytest.fixture
def c2(tmp_path, monkeypatch):
    root = tmp_path / "silex-c2"
    shutil.copytree(FIXTURE, root / "frozen")
    (root / "allowlist.json").write_text(json.dumps({"tkeys": [INDEX["tkeys"]["tA"]]}))
    monkeypatch.setattr(judge, "prepare_codex_home", lambda c2_root: Path(c2_root) / "codex-home")
    monkeypatch.setattr(common, "realhome_fingerprint", lambda: {"real": "same"})
    monkeypatch.setattr(common, "assert_realhome_unchanged", lambda before: None)
    (root / "judge").mkdir()
    (root / "judge" / "pilot.json").write_text(json.dumps({"passed": True, "code_identity": "id-1"}))
    return root


def test_proposals_keep_valid_items_and_print_counts_only(c2, capsys):
    calls = []

    def runner(prompt, schema_path, batch_dir, output_path, **kwargs):
        calls.append((prompt, json.loads(schema_path.read_text()), batch_dir, kwargs))
        ids = calls[-1][1]["properties"]["proposals"]["items"]["properties"]["turn"]["enum"]
        return {"proposals": [{"turn": ids[0], "fact": "  uses   tabs "}, {"turn": "T999", "fact": "ghost"},
                              {"turn": ids[1], "fact": " "}]}

    assert propose_recall.propose(c2, dict(PROV), runner=runner) == 0
    (prompt, schema, batch_dir, kwargs), = calls
    turns = list(label.allowed_turns(c2 / "frozen", c2 / "allowlist.json"))
    assert all(text[:propose_recall.MAX_TURN_CHARS] in prompt for *_, text in turns)
    assert "DISPATCH" not in prompt and "not-allowlisted" not in prompt
    assert schema["properties"]["proposals"]["items"]["properties"]["turn"]["enum"] == [
        f"T{n:03d}" for n in range(1, len(turns) + 1)]
    assert batch_dir.parent.parent == c2 / "judge" and batch_dir.parent.name.startswith("propose-")
    assert kwargs["c2_root"] == c2
    out = c2 / "recall-proposals.json"
    data = json.loads(out.read_text())
    assert [(p["pid"], p["fact"]) for p in data["proposals"]] == [("P01", "uses tabs")]
    assert (data["proposals"][0]["skey"], data["proposals"][0]["chunk"], data["proposals"][0]["turn"]) == turns[0][:3]
    assert data["allowlist_sha256"] == label.file_sha256(c2 / "allowlist.json") and data["code_identity"] == "id-1"
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    printed = capsys.readouterr().out
    assert printed == f"judge: proposals 1 from {len(turns)} turns in 1 batches\n"
    assert INDEX["sentinel"] not in printed


def test_refuses_to_overwrite_proposals_or_follow_a_finished_recall(c2):
    (c2 / "recall.json").write_text("{}")
    with pytest.raises(common.C2Error):
        propose_recall.propose(c2, dict(PROV), runner=lambda *a, **k: {"proposals": []})
    (c2 / "recall.json").unlink()
    (c2 / "recall-proposals.json").write_text("{}")
    with pytest.raises(common.C2Error):
        propose_recall.propose(c2, dict(PROV), runner=lambda *a, **k: {"proposals": []})


def test_batches_split_by_size():
    turns = [{"id": f"T{n}", "text": "x" * 25000} for n in range(40)]
    per = propose_recall.BATCH_CHARS // propose_recall.MAX_TURN_CHARS
    assert [len(b) for b in propose_recall.batches(turns)] == [per, per, 40 - 2 * per]


@pytest.mark.parametrize("pilot", [None, {"passed": False, "code_identity": "id-1"}, {"passed": True, "code_identity": "id-0"}])
def test_missing_failed_or_stale_pilot_stops_before_any_call(c2, pilot):
    path = c2 / "judge" / "pilot.json"
    if pilot is None:
        path.unlink()
    else:
        path.write_text(json.dumps(pilot))
    calls = []
    with pytest.raises(common.C2Error):
        propose_recall.propose(c2, dict(PROV), runner=lambda *a, **k: calls.append(a) or {"proposals": []})
    assert calls == [] and not (c2 / "recall-proposals.json").exists()
    assert not list((c2 / "judge").glob("propose-*"))


def test_main_refuses_a_repo_local_root_before_any_call(tmp_path, monkeypatch):
    root = REPO / "tests" / f"tmp-c2-{tmp_path.name}"
    monkeypatch.setattr(common, "git_provenance", lambda *a, **k: {"commit": "c0ffee", "dirty": False, "code_identity": "id-1"})
    monkeypatch.setattr(common, "_launchctl_list", lambda: "")
    calls = []
    monkeypatch.setattr(judge, "run_batch", lambda *a, **k: calls.append(a) or {"proposals": []})
    with pytest.raises(common.C2Error, match="c2-root-in-repo"):
        propose_recall.main(["--c2-root", str(root)])
    assert calls == [] and not root.exists()
