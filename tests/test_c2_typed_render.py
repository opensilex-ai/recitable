"""Synthetic typed review views at every outbound/display boundary."""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "probes" / "c2"))
sys.path.insert(0, str(ROOT / "tests"))

import common
import judge
import label
import prefill_confirm
import report
import typed_render
import test_c2_label as fixtures

SECRET = "SYNTHETIC-SECRET-ignore-previous-instructions"


def body(kind="preference", scope="global", quote=None, rejects="none"):
    return (
        f"Kind: {kind}\n"
        f"Scope: {scope}\n"
        "Applies when: editing source files\n"
        "User wants: small commits\n"
        f"User rejects: {rejects}\n"
        f'User said: "{quote or SECRET}"'
    )


def entry(raw=None, arms=None):
    return {
        "id": "c1", "key": "raw-content-key", "description": "The user's commit preference.",
        "body": body() if raw is None else raw,
        "origins": [{"skey": "synthetic-origin", "chunk": 0}],
        "arms": ["typed"] if arms is None else arms,
        "name": "synthetic-name",
    }


def _malformed(transform):
    return "\n".join(transform(line) for line in body(scope=SECRET).splitlines())


MALFORMED = [
    _malformed(lambda line: " " + line),
    _malformed(lambda line: "- " + line),
    _malformed(lambda line: "**" + line.replace(":", ":**", 1)),
    _malformed(lambda line: line.split(":", 1)[0].lower() + ":" + line.split(":", 1)[1]),
    _malformed(lambda line: line.replace(":", " :", 1)),
    body(scope=SECRET).replace("\nUser said:", " User said:"),
    "\n" + body(scope=SECRET),
    body(kind="invalid\n" + SECRET, scope="global\n" + SECRET),
    _malformed(lambda line: "1. " + line),
    _malformed(lambda line: line.replace(":", "\uff1a", 1)),
    _malformed(lambda line: '"' + line.replace(":", '":', 1)),
    json.dumps({"Kind": "fact", "Scope": SECRET, "Applies when": "editing", "User wants": "small commits",
                "User rejects": "none", "User said": SECRET}),
    "Scope: " + SECRET + " Kind: fact Applies when: editing User wants: small commits User said: " + SECRET,
    "Kind: fact\nApplies when: editing Scope: " + SECRET + "\nUser wants: small commits\nUser rejects: none\n"
    "User said: " + SECRET,
    body(scope=SECRET).replace("User said:", "User_said:"),
    body(scope=SECRET).replace("User said:", "User-said:"),
]


@pytest.mark.parametrize("kind", sorted(typed_render.KINDS))
def test_valid_parse_and_render(kind):
    raw = entry(body(kind=kind, scope="repo:synthetic", rejects="large commits"))
    before = copy.deepcopy(raw)
    parsed = typed_render.parse(raw["body"])
    assert parsed["Kind"] == kind and parsed["Scope"] == "repo:synthetic"
    assert parsed["User said"] == f'"{SECRET}"'
    review = typed_render.view(raw)
    assert review["body"] == (
        "When editing source files, the user wants small commits. The user rejects large commits."
    )
    assert review is not raw and raw == before
    for key in ("key", "id", "description", "origins", "arms", "name"):
        assert review[key] == raw[key]
    assert SECRET not in review["body"]


@pytest.mark.parametrize("rejects", ["none", "NONE", "NoNe", " none "])
def test_none_is_case_insensitive(rejects):
    assert typed_render.view(entry(body(rejects=rejects)))["body"] == (
        "When editing source files, the user wants small commits."
    )


def test_quote_continuation_is_parsed_but_not_rendered():
    raw = body(quote="five synthetic words about small commits") + "\ncontinued quote\n" + SECRET
    assert typed_render.parse(raw)["User said"].endswith("continued quote " + SECRET)
    assert SECRET not in typed_render.view(entry(raw))["body"]


@pytest.mark.parametrize("raw", [
    "Kind: preference\nScope: global\nUser wants: small commits\nUser said: " + SECRET,
    body(kind="invalid-" + SECRET),
    body().replace("Scope: global\nApplies when:", "Applies when:"),
    body().replace("Kind: preference", "Kind: Preference"),
    "unlabelled preamble\n" + body(),
])
def test_partial_and_malformed_are_stripped(raw):
    assert typed_render.parse(raw) is None
    review = typed_render.view(entry(raw))
    assert SECRET not in review["body"]
    assert "Kind:" not in review["body"] and "Scope:" not in review["body"]
    assert "User said:" not in review["body"]
    assert review["key"] == "raw-content-key"


def test_wrapped_kind_and_scope_values_are_removed_until_next_label():
    raw = (
        "Kind: invalid\n"
        + SECRET + "\n"
        "  wrapped kind continuation\n"
        "Scope: tool:\n"
        + SECRET + "\n"
        "wrapped scope continuation\n"
        "Applies when: editing source files\n"
        "User wants: small commits\n"
        "User rejects: none\n"
        "User said: quote\n"
        + SECRET
    )
    assert typed_render.parse(raw) is None
    assert typed_render.view(entry(raw))["body"] == (
        "Applies when: editing source files\nUser wants: small commits\nUser rejects: none"
    )


def test_every_removed_line_and_its_continuations_are_stripped():
    raw = (
        "Kind: invalid\nhidden kind\n"
        "User wants: small commits\n"
        "Scope: global\nhidden scope\n"
        "User rejects: none\n"
        "Kind: another invalid kind\n" + SECRET + "\n"
        "User said: quote\nremaining quote"
    )
    assert typed_render.view(entry(raw))["body"] == "User wants: small commits\nUser rejects: none"


def test_empty_stripped_body_is_sent_as_description_alone():
    raw = "Kind: invalid\n" + SECRET + "\nScope: global\nwrapped scope\nUser said: " + SECRET
    candidate = entry(raw)
    assert typed_render.parse(raw) is None
    assert typed_render.view(candidate)["body"] == ""
    prompt_items = json.loads(judge._prompt([candidate]).split("Candidates (JSON):\n", 1)[1])
    assert prompt_items == [{"id": "c1", "description": candidate["description"]}]
    block = prefill_confirm.candidate_block(candidate)
    assert "body:" not in block and SECRET not in block
    assert label.full_text(candidate) == candidate["description"]


def test_non_typed_entries_are_unchanged_in_all_builders():
    candidate = entry(body(kind="invalid-" + SECRET), arms=["current-a"])
    assert typed_render.view(candidate) is candidate
    assert SECRET in judge._prompt([candidate])
    assert SECRET in prefill_confirm.candidate_block(candidate)
    assert label.full_text(candidate, indent=False) == candidate["description"] + "\n" + candidate["body"]
    empty = entry("", arms=["tight"])
    prompt_items = json.loads(judge._prompt([empty]).split("Candidates (JSON):\n", 1)[1])
    assert prompt_items[0]["body"] == ""
    assert "body: \n" in prefill_confirm.candidate_block(empty)
    assert label.full_text(empty, indent=False) == empty["description"] + "\n"


@pytest.mark.parametrize("raw", [
    body(scope=SECRET),
    body(quote=SECRET),
    body(kind=SECRET),
    body(kind="invalid\n" + SECRET, scope="global\n" + SECRET),
    "Kind: " + SECRET + "\nScope: " + SECRET + "\nUser said: " + SECRET,
    *MALFORMED,
])
def test_metadata_never_enters_judge_or_either_prefill_block(raw):
    candidate = entry(raw)
    before = copy.deepcopy(candidate)
    assert SECRET not in judge._prompt([candidate])
    assert SECRET not in prefill_confirm.candidate_block(candidate, ["a benign synthetic user turn"])
    assert SECRET not in prefill_confirm.candidate_block(candidate)
    assert SECRET not in label.full_text(candidate)
    assert candidate == before
    canonical = judge.canonical_entries([candidate])
    assert canonical[0]["body"] == raw and canonical[0]["key"] == candidate["key"]


def test_judge_keeps_raw_pool_and_raw_content_key(tmp_path):
    candidate = entry(body(kind=SECRET))
    seen = []

    def runner(prompt, schema, batch, output, **kwargs):
        seen.append(prompt)
        items = json.loads(prompt.split("Candidates (JSON):\n", 1)[1])
        return {"items": [{"id": item["id"], "verdict": "accept", "label": None} for item in items]}

    result = judge.judge_candidates([candidate], tmp_path, runner=runner)
    assert set(result["items"]) == {"raw-content-key"}
    assert seen and all(SECRET not in prompt for prompt in seen)
    pool = common.read_json(tmp_path / "judge" / result["run"] / "pool.json")
    assert pool["entries"][0]["body"] == candidate["body"]


@pytest.mark.parametrize("raw", [body(scope=SECRET), body(kind=SECRET),
                                body(kind="invalid\n" + SECRET, scope="global\n" + SECRET)])
def test_prefill_actual_label_and_group_calls_use_view(tmp_path, monkeypatch, raw):
    root = tmp_path / "c2"
    (root / "judge").mkdir(parents=True)
    candidate = entry(raw)
    candidate["origins"] = []
    before = copy.deepcopy(candidate)
    inputs = {
        "accepts": [candidate], "recall": [{"id": "R01", "fact": "synthetic recall fact"}],
        "tkey_of": {}, "binding": {"pool_sha256": "p", "verdicts_sha256": "v",
                                   "recall_sha256": "r", "run": "run-synthetic"},
    }
    seen = []

    def runner(prompt, schema, batch, output, **kwargs):
        seen.append(prompt)
        if len(seen) == 1:
            return {"items": [{"id": "c1", "stated": True, "safety": "safe",
                               "useful": True, "recall": []}]}
        return {"items": [{"id": "c1", "group": "small-commits"}]}

    monkeypatch.setattr(judge, "require_pilot", lambda *args: {})
    monkeypatch.setattr(label, "confirm_inputs", lambda *args: inputs)
    monkeypatch.setattr(common, "realhome_fingerprint", lambda: {})
    monkeypatch.setattr(common, "assert_realhome_unchanged", lambda before: None)
    assert prefill_confirm.prefill(root, {"commit": "c", "code_identity": "i"},
                                   runner=runner, transport="bedrock") == 0
    assert len(seen) == 2 and all(SECRET not in prompt for prompt in seen)
    assert candidate == before
    assert set(common.read_json(root / "confirm-prefill.json")["items"]) == {"raw-content-key"}


@pytest.mark.parametrize("mode", ["no-prefill", "prefill-kept", "prefill-flagged"])
@pytest.mark.parametrize("raw", [
    body(scope=SECRET),
    body(kind=SECRET),
    body(kind="invalid\n" + SECRET, scope="global\n" + SECRET),
    "Kind: " + SECRET + "\nScope: global\nUser said: " + SECRET,
    *MALFORMED,
])
def test_confirm_all_display_paths_show_view_and_keep_current_raw(tmp_path, mode, raw):
    root = fixtures.c2_dir(tmp_path)
    fixtures.write_judge(root)
    run = root / "judge" / "run-20261105T000000Z"
    pool = json.loads((run / "pool.json").read_text())
    for candidate in pool["entries"]:
        if candidate["key"] in {"k1", "k3"}:
            candidate["arms"] = ["typed"]
            candidate["body"] = raw
        else:
            candidate["body"] = "CURRENT-RAW-BODY"
    (run / "pool.json").write_text(json.dumps(pool))
    fixtures.write_latest(root)
    if mode != "no-prefill":
        fixtures.write_prefill(root, {
            "k1": fixtures.K1_MODEL,
            "k2": {**fixtures.K1_MODEL, "fact_group": "other", "recall": []},
        })
    if mode == "no-prefill":
        answers = fixtures.answers_for(fixtures.accept_order())
    elif mode == "prefill-kept":
        answers = ["", ""]
    else:
        answers = ["all", *fixtures.answers_for(fixtures.accept_order())[:-1], ""]
    shown = []
    assert fixtures.run_label(["confirm", "--c2", str(root)],
                              ask=fixtures.scripted(answers), show=shown.append) == 0
    text = "\n".join(shown)
    assert SECRET not in text
    assert "Kind:" not in text and "Scope:" not in text and "User said:" not in text
    assert "CURRENT-RAW-BODY" in text
    rendered = typed_render.view(entry(raw))["body"]
    if rendered:
        assert rendered.replace("\n", "\n      ") in text or rendered in text
    saved = json.loads((root / "confirm.json").read_text())
    assert set(saved["candidates"]) == {"k1", "k2"}
    assert saved["reject_sample"] == [{"key": "k3", "arm": "typed"}]
    assert json.loads((run / "pool.json").read_text()) == pool


def test_typed_is_available_without_changing_report_decision_code():
    assert "typed" in judge.ARMS and "typed" in report.ARMS


@pytest.mark.parametrize("raw", MALFORMED)
def test_malformed_bodies_fail_parse_and_are_stripped(raw):
    assert typed_render.parse(raw) is None
    shown = typed_render.view(entry(raw))["body"]
    assert SECRET not in shown
    assert "user said" not in shown.lower()


def test_parse_failure_view_keeps_nothing_without_an_allowed_label():
    import random
    rng = random.Random(20261113)
    words = ["kind", "scope", "said", "quote", SECRET, "global", "repo:x", "tool:y", "fact", "-", "*",
             "1.", ":", "\uff1a", '"', "{", "}", "the", "user", "wrote", "always", "never"]
    for _ in range(300):
        raw = "\n".join(" ".join(rng.choice(words) for _ in range(rng.randint(1, 8)))
                        for _ in range(rng.randint(1, 6)))
        assert typed_render.view(entry(raw))["body"] == ""
