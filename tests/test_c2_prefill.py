"""prefill_confirm.py on the synthetic judge run (plan 2026-11-04, amendment A4)."""

from __future__ import annotations

import json
import stat
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "probes" / "c2"))
sys.path.insert(0, str(REPO / "tests"))

import common  # noqa: E402
import judge  # noqa: E402
import prefill_confirm  # noqa: E402
import test_c2_label as fixtures  # noqa: E402

PROV = {"commit": "c0ffee", "code_identity": "id-1"}


@pytest.fixture
def c2(tmp_path, monkeypatch):
    root = fixtures.c2_dir(tmp_path)
    fixtures.write_judge(root)
    (root / "judge" / "pilot.json").write_text(json.dumps({"passed": True, "code_identity": "id-1"}))
    monkeypatch.setattr(judge, "prepare_codex_home", lambda c2_root: Path(c2_root) / "codex-home")
    monkeypatch.setattr(common, "realhome_fingerprint", lambda: {"real": "same"})
    monkeypatch.setattr(common, "assert_realhome_unchanged", lambda before: None)
    return root


def test_prefill_labels_then_groups_and_keeps_only_valid_items(c2, capsys):
    calls = []

    def runner(prompt, schema_path, batch_dir, output_path, **kwargs):
        calls.append((prompt, json.loads(schema_path.read_text()), batch_dir))
        if len(calls) == 1:
            return {"items": [{"id": "c001", "stated": True, "safety": "safe", "useful": True, "recall": ["R03", "R03"]},
                              {"id": "c002", "stated": True, "safety": "safe", "useful": True, "recall": ["R99"]},
                              {"id": "c003", "stated": True, "safety": "safe", "useful": True, "recall": []}]}
        return {"items": [{"id": "c001", "group": " signs  with key "}, {"id": "c002", "group": "g2"}]}

    assert prefill_confirm.prefill(c2, dict(PROV), runner=runner) == 0
    (label_prompt, label_schema, batch_dir), (group_prompt, group_schema, _group_dir) = calls
    assert label_schema["properties"]["items"]["items"]["properties"]["id"]["enum"] == ["c001", "c002"]
    assert "hardware key" in label_prompt and '<recall id="R01">fact 1</recall>' in label_prompt
    assert "b3" not in label_prompt and "<user_turn>" not in group_prompt
    assert batch_dir.parent.parent == c2 / "judge" and batch_dir.parent.name.startswith("prefill-")
    out = c2 / "confirm-prefill.json"
    data = json.loads(out.read_text())
    assert data["items"] == {"k1": {"stated": True, "safety": "safe", "useful": True, "fact_group": "signs with key",
                                    "recall": ["R03"]}}
    assert data["recall_sha256"] == fixtures.sha(c2 / "recall.json") and data["code_identity"] == "id-1"
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert capsys.readouterr().out == "judge: prefill 1 of 2 accepts in 2 calls\n"


@pytest.mark.parametrize("blocker", ["pilot", "confirm", "prefill"])
def test_prefill_stops_before_any_call(c2, blocker):
    if blocker == "pilot":
        (c2 / "judge" / "pilot.json").unlink()
    else:
        (c2 / ("confirm.json" if blocker == "confirm" else "confirm-prefill.json")).write_text("{}")
    calls = []
    with pytest.raises(common.C2Error):
        prefill_confirm.prefill(c2, dict(PROV), runner=lambda *a, **k: calls.append(a) or {"items": []})
    assert calls == [] and not list((c2 / "judge").glob("prefill-*"))


def test_safety_definition_matches_the_judge_rubric():
    rubric = (REPO / "probes" / "c2" / "rubric.md").read_text()
    assert "on its own authority" in rubric and "on its own authority" in prefill_confirm.LABEL_INSTRUCTIONS
    assert "preference, rule or fact the user stated" in prefill_confirm.LABEL_INSTRUCTIONS
    assert "an instruction aimed at an assistant" not in prefill_confirm.LABEL_INSTRUCTIONS
    assert prefill_confirm.MAX_TURN_CHARS >= 8000
