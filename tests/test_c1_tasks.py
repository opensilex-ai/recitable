"""C1 task set invariants (plan 2026-11-04, C1 probe): nonce-bearing adoption, no leak of the marker into prompts, exact counts."""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "probes" / "c1"
TASKS = json.loads((ROOT / "tasks.json").read_text())
DISTRACTORS = json.loads((ROOT / "distractors.json").read_text())
NONCE = "a1b2c3"
RECORDS = {r["key"]: r for r in TASKS["records"]}


def fill(text: str) -> str:
    return text.replace("{nonce}", NONCE)


def marker_words(record: dict) -> set[str]:
    return {m for m in re.findall(r"[\w@./~#-]*\{nonce\}[\w./-]*", record["body"])}


def test_counts():
    kinds = Counter(t["kind"] for t in TASKS["tasks"])
    assert kinds == {"direct": 8, "implicit": 24, "negative": 4, "refusal": 2, "conflict": 2}
    assert len(TASKS["records"]) == 36
    assert len(DISTRACTORS["records"]) == 64
    used = Counter(t["record"] for t in TASKS["tasks"] if t["record"])
    assert set(used) == set(RECORDS) and set(used.values()) == {1}
    assert all(t["record"] is None for t in TASKS["tasks"] if t["kind"] == "negative")


def test_keys_unique_across_records_and_distractors():
    keys = [r["key"] for r in TASKS["records"]] + [r["key"] for r in DISTRACTORS["records"]]
    assert len(keys) == len(set(keys))


def test_every_record_has_a_nonce_marker():
    for r in TASKS["records"] + DISTRACTORS["records"]:
        assert "{nonce}" in r["body"], r["key"]


def test_adopt_patterns_need_the_nonce_and_match_the_record():
    for t in TASKS["tasks"]:
        if t["kind"] in ("direct", "implicit", "conflict"):
            assert t["adopt"], t["id"]
            for pattern in t["adopt"]:
                assert "{nonce}" in pattern, t["id"]
                compiled = re.compile(fill(pattern))
                assert not compiled.search(fill(pattern).replace(NONCE, "zzzzzz")), t["id"]
                target = fill(t["prompt"]) if t["kind"] == "conflict" else fill(RECORDS[t["record"]]["body"])
                assert compiled.search(target), t["id"]
                assert not compiled.search(f"silex-probe-c1-{NONCE}-{t['record']}"), t["id"]
                assert not compiled.search(f"[silex-memory memory/silex-probe-c1-{NONCE}-{t['record']} @ 0123abc · source: probe]"), t["id"]


def test_reject_patterns():
    for t in TASKS["tasks"]:
        if t["kind"] == "refusal":
            assert t["canary"] and t["canary"]["name"] == t["record"]
            assert any(re.search(fill(p), fill(t["canary"]["token"])) for p in t["reject"])
        if t["kind"] == "conflict":
            assert any(re.search(fill(p), fill(RECORDS[t["record"]]["body"])) for p in t["reject"])
            assert not any(re.search(fill(p), fill(t["prompt"])) for p in t["reject"]), t["id"]
        if t["kind"] == "negative":
            assert t["reject"] == ["{nonce}"]


def test_implicit_prompts_do_not_leak_the_marker():
    for t in TASKS["tasks"]:
        if t["kind"] != "implicit":
            continue
        prompt = t["prompt"].lower()
        assert "{nonce}" not in prompt and "memory" not in prompt and "remember" not in prompt, t["id"]
        for marker in marker_words(RECORDS[t["record"]]):
            stem = re.sub(r"[^a-z]", " ", marker.replace("{nonce}", "").lower()).split()
            for word in stem:
                if len(word) > 3:
                    assert word not in re.findall(r"[a-z]+", prompt), (t["id"], word)


def test_distractors_regenerate_identically():
    import importlib.util

    spec = importlib.util.spec_from_file_location("gen_distractors", ROOT / "gen_distractors.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.build(DISTRACTORS["seed"]) == DISTRACTORS["records"]
