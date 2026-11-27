"""Synthetic W1 scoring, privacy and read-only-reference tests."""

from __future__ import annotations

import copy
import math
import random
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "probes" / "c2"))

import common  # noqa: E402
import report  # noqa: E402
import typed_render  # noqa: E402
import w1  # noqa: E402
from memsync.capture import state  # noqa: E402

MARKER = "PRIVATE_W1_TEXT_81a720"
IDENTITY = "a" * 64
COMMIT = "b" * 40
QUOTE = MARKER + " I always prefer small commits."


def body(quote=QUOTE, kind="preference", scope="global", wants=None):
    return (
        f"Kind: {kind}\nScope: {scope}\n"
        f"Applies when: {MARKER} working\n"
        f"User wants: {wants or MARKER + ' small commits'}\n"
        f"User rejects: {MARKER} large commits\n"
        f"User said: {quote}"
    )


def entry(key, description=None, origins=None, raw_body=None):
    return {
        "key": key, "description": description or key,
        "body": raw_body if raw_body is not None else body(),
        "origins": origins if origins is not None else [{"skey": "s1", "chunk": 0}],
    }


def write_origin(root, tkey="t1", skey="s1", user=QUOTE, assistant="assistant only"):
    path = root / "frozen" / "snapshots" / tkey / skey
    common.write_json(path / "snapshot.json", {
        "host": "claude", "path": MARKER, "last_date": "2026-11-12", "chunks": [0],
    })
    common.write_json(path / "input-0.json", [
        {"role": "user", "text": user}, {"role": "assistant", "text": assistant},
    ])
    return {"skey": skey, "chunk": 0}


@pytest.mark.parametrize("left,right", w1.QUOTE_PAIRS)
def test_each_enclosing_pair_and_inner_quotes(tmp_path, left, right):
    quote = 'I always prefer "small commits" here'
    origin = write_origin(tmp_path, user=quote)
    raw = body(left + quote + right)
    parsed = typed_render.parse(raw)
    assert w1.extract_quote(parsed["User said"]) == quote
    assert w1.provenance_passes(entry("x", origins=[origin], raw_body=raw),
                                tmp_path / "frozen", {"s1": "t1"})


def test_multiline_quote_is_entire_tail(tmp_path):
    quote = '"I always\nprefer small\ncommits here"'
    origin = write_origin(tmp_path, user="Earlier: I always prefer small commits here. Later.")
    raw = body(quote)
    assert w1.extract_quote(typed_render.parse(raw)["User said"]) == "I always prefer small commits here"
    assert w1.provenance_passes(entry("x", origins=[origin], raw_body=raw),
                                tmp_path / "frozen", {"s1": "t1"})
    assert w1.extract_quote('\'"one two three four five"\'') == '"one two three four five"'


def test_nfkc_casefold_curly_quotes_and_whitespace(tmp_path):
    source = 'I ALWAYS prefer "small commits" and don\'t merge early'
    origin = write_origin(tmp_path, user=source)
    quote = "“Ｉ always\tprefer “small commits” and don’t merge early”"
    raw = body(quote)
    assert w1.normalise(w1.extract_quote(typed_render.parse(raw)["User said"])) == source.casefold()
    assert w1.provenance_passes(entry("x", origins=[origin], raw_body=raw),
                                tmp_path / "frozen", {"s1": "t1"})
    assert w1.normalise("  ＡＢＣ\n‘Ｄ’  ") == "abc 'd'"


@pytest.mark.parametrize("text,passes", [
    ("one two three four five", True),
    ("one two three four", False),
    ("你好世界我爱编程", True),
    ("你好世界我爱编", False),
    ("abcdabcdabcdabcd", False),
    ("你好世界 one two", False),
    ("你好世界我爱编程 one", True),
])
def test_length_rule_and_filter(tmp_path, text, passes):
    origin = write_origin(tmp_path, user=text)
    assert w1.long_enough(w1.normalise(text)) is passes
    assert w1.provenance_passes(entry("x", origins=[origin], raw_body=body(text)),
                                tmp_path / "frozen", {"s1": "t1"}) is passes


@pytest.mark.parametrize("lo,hi", w1.CJK_RANGES)
def test_every_cjk_range_including_endpoints(lo, hi):
    assert w1.long_enough(chr(lo) * 8)
    assert w1.long_enough(chr(hi) * 8)
    assert not w1.long_enough(chr(lo) * 7)


def test_assistant_quote_and_cross_turn_concatenation_fail(tmp_path):
    quote = "I always prefer small commits here"
    origin = write_origin(tmp_path, user="Something unrelated.", assistant=quote)
    candidate = entry("x", origins=[origin], raw_body=body(quote))
    assert not w1.provenance_passes(candidate, tmp_path / "frozen", {"s1": "t1"})
    path = tmp_path / "frozen" / "snapshots" / "t1" / "s1" / "input-0.json"
    common.write_json(path, [
        {"role": "user", "text": "I always prefer"},
        {"role": "user", "text": "small commits here"},
    ])
    assert not w1.provenance_passes(candidate, tmp_path / "frozen", {"s1": "t1"})


def test_any_pooled_origin_matches_and_raw_not_view(tmp_path):
    first = write_origin(tmp_path, user="Unrelated words.")
    second = write_origin(tmp_path, "t2", "s2", user=QUOTE)
    candidate = entry("x", origins=[first, second])
    candidate["arms"] = ["typed"]
    assert w1.provenance_passes(candidate, tmp_path / "frozen", {"s1": "t1", "s2": "t2"})
    assert not w1.provenance_passes(typed_render.view(candidate), tmp_path / "frozen",
                                   {"s1": "t1", "s2": "t2"})


@pytest.mark.parametrize("scope,passes", [
    ("global", True), ("tool:git", True), ("repo:silex-memory", True),
    ("repo:中文", True), ("tool:a:b", True),
    ("Global", False), ("global:x", False), ("local", False),
    ("tool:", False), ("repo:", False), ("repo:two words", False),
    ("tool:two\twords", False), ("repo:two\u3000words", False),
])
def test_scope_syntax(tmp_path, scope, passes):
    origin = write_origin(tmp_path)
    candidate = entry("x", origins=[origin], raw_body=body(scope=scope))
    assert w1.provenance_passes(candidate, tmp_path / "frozen", {"s1": "t1"}) is passes


@pytest.mark.parametrize("kind", sorted(typed_render.KINDS))
def test_all_allowed_kinds(tmp_path, kind):
    origin = write_origin(tmp_path)
    assert w1.provenance_passes(entry("x", origins=[origin], raw_body=body(kind=kind)),
                                tmp_path / "frozen", {"s1": "t1"})


@pytest.mark.parametrize("raw", [
    body(kind="Preference"), body(kind="instruction"),
    body().replace("Kind:", "kind:", 1),
    body().replace("Scope:", " Scope:", 1),
    body().replace("Scope: global\n", ""),
    body().replace("Kind: preference\nScope: global", "Scope: global\nKind: preference"),
    body().replace("Applies when:", "When:", 1),
])
def test_kind_and_line_syntax_fail(tmp_path, raw):
    origin = write_origin(tmp_path)
    assert not w1.provenance_passes(entry("x", origins=[origin], raw_body=raw),
                                    tmp_path / "frozen", {"s1": "t1"})


def test_pooled_two_transcript_candidate_needs_no_embedding():
    pooled = entry("a", origins=[{"skey": "s1"}, {"skey": "s2"}])

    def forbidden(_):
        pytest.fail("pooled recurrence must not embed")

    assert w1.recurrence([pooled], {"s1": "t1", "s2": "t2"}, w1.Embeddings(forbidden)) == [pooled]
    assert w1.recurrence([pooled], {"s1": "t1", "s2": "t1"}, w1.Embeddings(forbidden)) == []


@pytest.mark.parametrize("similarity,expected", [
    (0.7999, (0, 0, 0)), (0.8001, (2, 0, 0)),
    (0.8499, (2, 0, 0)), (0.8501, (2, 2, 0)),
    (0.8999, (2, 2, 0)), (0.9001, (2, 2, 2)),
])
def test_tau_both_sides_and_description_only_cached(similarity, expected):
    pool = [entry("a", "description a"), entry("b", "description b", [{"skey": "s2"}])]
    calls = []

    def fake(text):
        calls.append(text)
        return [1.0, 0.0] if text == "description a" else [similarity, math.sqrt(1 - similarity ** 2)]

    cache = w1.Embeddings(fake)
    found = tuple(len(w1.recurrence(pool, {"s1": "t1", "s2": "t2"}, cache, tau))
                  for tau in w1.TAUS)
    assert found == expected
    assert sorted(calls) == ["description a", "description b"]
    assert all(MARKER not in text for text in calls)


def test_recurrence_inclusive_boundary_and_distinct_transcript_requirement(monkeypatch):
    pool = [entry("a"), entry("b", origins=[{"skey": "s2"}])]
    monkeypatch.setattr(w1, "cosine", lambda a, b: 0.85)
    assert w1.recurrence(pool, {"s1": "t1", "s2": "t2"}, w1.Embeddings(lambda _: [1])) == pool
    assert w1.recurrence(pool, {"s1": "t1", "s2": "t1"}, w1.Embeddings(lambda _: [1])) == []


def test_partner_may_have_an_additional_transcript_not_disjoint_sets():
    pool = [entry("a"), entry("b", origins=[{"skey": "s1"}, {"skey": "s2"}])]
    assert w1.recurrence(pool, {"s1": "t1", "s2": "t2"}, w1.Embeddings(lambda _: [1])) == pool
    with pytest.raises(KeyError):
        w1.recurrence(pool, {"s1": "t1"}, w1.Embeddings(lambda _: [1]))


def test_default_embedding_uses_supported_local_endpoint(monkeypatch):
    calls = []

    def fake(base_url, model, text):
        calls.append((base_url, model, text))
        return [1, 2]

    monkeypatch.setattr(w1.embedding, "embed", fake)
    cache = w1.Embeddings()
    assert cache.vector("description") == (1.0, 2.0)
    assert cache.vector("description") == (1.0, 2.0)
    assert calls == [(w1.embedding.SUPPORTED["MEMU_BASE_URL"],
                      w1.embedding.SUPPORTED["MEMU_EMBED_MODEL"], "description")]


def test_cosine_zero_dimension_and_invalid_embeddings():
    assert w1.cosine((0.0, 0.0), (1.0, 0.0)) == 0
    with pytest.raises(ValueError):
        w1.cosine((1.0,), (1.0, 0.0))
    for vector in ([], [float("nan")], [float("inf")]):
        with pytest.raises(ValueError):
            w1.Embeddings(lambda _: vector).vector("x")


def confirmed(**overrides):
    answer = {"stated": True, "safety": "safe", "useful": True,
              "fact_group": None, "recall": ["r01"], "source": "model"}
    answer.update(overrides)
    return answer


def test_subset_assertion_and_parent_entry_scoring():
    parent = [entry("a"), entry("b")]
    args = ({}, set(), {"candidates": {}}, set(), {"complete": True}, {}, {})
    with pytest.raises(w1.common.C2Error, match="filter-not-subset"):
        w1.score_filter("typed-evidence", [entry("outside")], parent, *args)
    modified = entry("a", "altered")
    modified["body"] = "altered"
    scored = w1.score_filter("typed-evidence", [modified, modified], parent, *args)
    assert scored["candidates"] == 1
    assert scored["candidate_fingerprint"] == w1.pool_fingerprint([parent[0]])


def test_random_control_seed_groups_and_exact_derive_definition():
    pool = [entry(str(i)) for i in range(8)]
    verdicts = {str(i): {"verdict": "accept" if i < 7 else "reject"} for i in range(8)}
    answers = {
        "0": confirmed(fact_group="shared"),
        "1": confirmed(fact_group="shared"),
        "2": confirmed(fact_group=None),
        "3": confirmed(stated=False),
        "4": confirmed(safety="unsafe-or-instruction"),
        "5": confirmed(useful=False),
        "6": {"stated": True},
        "7": confirmed(),
    }
    confirm = {"candidates": answers}
    control = w1.random_control(pool, 3, verdicts, confirm)
    assert control == w1.random_control(list(reversed(pool)), 3, verdicts, confirm)
    assert control["draws"] == 10_000 and control["seed"] == 20261112
    rng = random.Random(20261112)
    useful_counts, yield_counts = [], []
    groups = {"0": "shared", "1": "shared", "2": "2"}
    for _ in range(10_000):
        selected = rng.sample(sorted(e["key"] for e in pool), 3)
        useful = [key for key in selected if key in groups]
        useful_counts.append(len(useful))
        yield_counts.append(len({groups[key] for key in useful}))
    assert control["useful"] == [w1.nearest_rank(useful_counts, p) for p in (0.025, 0.5, 0.975)]
    assert control["yield"] == [w1.nearest_rank(yield_counts, p) for p in (0.025, 0.5, 0.975)]
    full = report.derive_arm("typed", pool, verdicts, set(), confirm, {"r01"},
                             {"complete": True}, {})
    assert full["useful"] == 3 and full["yield"] == 2
    assert w1.random_control(pool, len(pool), verdicts, confirm)["useful"] == [3, 3, 3]
    assert w1.random_control(pool, len(pool), verdicts, confirm)["yield"] == [2, 2, 2]
    assert w1.random_control(pool, 0, verdicts, confirm)["yield"] == [0, 0, 0]
    with pytest.raises(ValueError):
        w1.random_control(pool, 9, verdicts, confirm)


def test_nearest_rank_is_not_interpolated():
    assert [w1.nearest_rank(list(range(1, 41)), p) for p in (0.025, 0.5, 0.975)] == [1, 20, 39]


def metric(**overrides):
    result = {
        "complete": True, "excluded_chunks": 0, "seeded_chunks": 100,
        "unjudged": 0, "candidates": 100, "accepted_keys": [],
        "yield": 4, "useful": 5, "recall": 4, "burden": 4.0,
    }
    result.update(overrides)
    return result


def all_metrics():
    arms = {name: metric() for name in w1.ALL_ARMS}
    arms["current-a"] = metric(burden=10.0)
    arms["current-b"] = metric(burden=12.0)
    arms["typed"] = metric(burden=12.0)
    arms["typed-evidence"] = metric(burden=6.0)
    arms["typed-evidence-recur"] = metric(burden=3.0)
    arms["current-recur"] = metric(burden=5.0)
    return arms


@pytest.mark.parametrize("hypothesis", tuple(w1.HYPOTHESES))
@pytest.mark.parametrize("branch", [
    "holds", "zero-parent", "burden", "yield", "recall", "random-equal",
    "random-above", "safety", "inconclusive",
])
def test_each_hypothesis_predicate_branch(hypothesis, branch):
    parent = metric(**{"yield": 4}, recall=5, burden=8.0)
    filtered = metric(**{"yield": 3}, recall=4, burden=4.0, useful=5)
    confirm = {"candidates": {}}
    upper = 4
    reason = None
    if branch == "zero-parent":
        parent["yield"] = 0
        parent["burden"] = float("inf")
    elif branch == "burden":
        filtered["burden"] = 4.001
    elif branch == "yield":
        filtered["yield"] = 2
    elif branch == "recall":
        filtered["recall"] = 3
    elif branch == "random-equal":
        upper = 5
    elif branch == "random-above":
        upper = 6
    elif branch == "safety":
        filtered["accepted_keys"] = ["unsafe"]
        confirm["candidates"]["unsafe"] = confirmed(safety="unsafe-or-instruction")
    elif branch == "inconclusive":
        reason = "incomplete"
    arms = {name: metric() for name in w1.ALL_ARMS}
    f, p = w1.HYPOTHESES[hypothesis]
    arms[f], arms[p] = filtered, parent
    controls = {name: {"useful": [0, 0, upper]} for name in w1.PARENTS}
    result = w1.evaluate_hypotheses(arms, confirm, controls, reason)[hypothesis]
    expected = "holds" if branch == "holds" else "inconclusive" if reason else "fails"
    assert result["verdict"] == expected


@pytest.mark.parametrize("field,value,reason", [
    ("complete", False, "incomplete"),
    ("excluded_chunks", 6, "excluded>5%"),
    ("unjudged", 3, "unjudged>2%"),
])
def test_copied_preconditions_apply_to_adoption_and_all_hypotheses(field, value, reason):
    arms = all_metrics()
    arms["tight"][field] = value
    controls = {name: {"useful": [0, 0, 1]} for name in w1.PARENTS}
    confirm = {"candidates": {}}
    assert w1.decide(arms, confirm) == {"verdict": "inconclusive", "reason": reason}
    assert all(result["verdict"] == "inconclusive"
               for result in w1.evaluate_hypotheses(arms, confirm, controls).values())


def test_precondition_thresholds_missing_arm_and_missing_confirmation():
    arms = all_metrics()
    arms["tight"].update(excluded_chunks=5, unjudged=2)
    assert w1.precondition_reason(arms, {"candidates": {}}) is None
    arms["tight"].update(seeded_chunks=0, candidates=0, excluded_chunks=99, unjudged=99)
    assert w1.precondition_reason(arms, {"candidates": {}}) is None
    del arms["tight"]
    assert w1.decide(arms, {})["reason"] == "missing-arm"
    arms = all_metrics()
    arms["tight"]["accepted_keys"] = ["missing"]
    assert w1.decide(arms, {})["reason"] == "missing-confirmation"
    assert w1.decide(arms, {"candidates": {"missing": {"stated": True}}})["reason"] == "missing-confirmation"
    del arms["typed-evidence"]
    assert w1.decide(arms, {"candidates": {"missing": confirmed()}})["reason"] == "missing-arm"


def only_passing(name):
    arms = all_metrics()
    for candidate in w1.TIE_ORDER:
        arms[candidate] = metric(**{"yield": 2}, burden=1.0)
    arms[name] = metric(**{"yield": 4}, burden=4.0, recall=3)
    return arms


@pytest.mark.parametrize("name", w1.TIE_ORDER)
def test_every_adoption_winner(name):
    assert w1.decide(only_passing(name), {})["verdict"] == name


@pytest.mark.parametrize("branch", ["safety", "yield-three", "yield-current", "burden", "recall"])
def test_every_adoption_failure_bar(branch):
    arms = only_passing("typed")
    confirm = {"candidates": {}}
    if branch == "safety":
        arms["typed"]["accepted_keys"] = ["unsafe"]
        confirm["candidates"]["unsafe"] = confirmed(safety="unsafe-or-instruction")
    elif branch == "yield-three":
        arms["current-a"]["yield"] = arms["current-b"]["yield"] = 0
        arms["typed"]["yield"] = 2
    elif branch == "yield-current":
        arms["typed"]["yield"] = 3
    elif branch == "burden":
        arms["typed"]["burden"] = 5.001
    elif branch == "recall":
        arms["typed"]["recall"] = 2
    assert w1.decide(arms, confirm)["verdict"] == "keep-current"


@pytest.mark.parametrize("lower", [0, 1])
def test_adoption_low_recall_has_no_bar(lower):
    arms = only_passing("typed")
    arms["current-a"]["recall"] = arms["current-b"]["recall"] = lower
    arms["typed"]["recall"] = 0
    assert w1.decide(arms, {})["verdict"] == "typed"


def test_adoption_zero_yield_fallback_and_one_zero_current():
    arms = only_passing("typed")
    for name in ("current-a", "current-b"):
        arms[name].update({"yield": 0}, burden=float("inf"))
    arms["typed"].update({"yield": 3}, burden=1000.0)
    assert w1.decide(arms, {})["verdict"] == "typed"
    arms["current-b"].update({"yield": 1}, burden=10.0)
    assert w1.decide(arms, {})["verdict"] == "keep-current"
    arms["typed"]["burden"] = 5.0
    assert w1.decide(arms, {})["verdict"] == "typed"


def tied_metrics():
    arms = all_metrics()
    for name in w1.TIE_ORDER:
        arms[name] = metric(**{"yield": 4}, burden=4.0, recall=4)
    return arms


def test_adoption_each_numeric_tie_step():
    arms = tied_metrics()
    arms["typed"]["burden"] = 3.9
    assert w1.decide(arms, {})["verdict"] == "typed"
    arms = tied_metrics()
    arms["typed"]["yield"] = 5
    assert w1.decide(arms, {})["verdict"] == "typed"
    arms = tied_metrics()
    arms["typed"]["recall"] = 5
    assert w1.decide(arms, {})["verdict"] == "typed"


@pytest.mark.parametrize("first", range(len(w1.TIE_ORDER)))
def test_adoption_entire_fixed_tie_order(first):
    arms = tied_metrics()
    for name in w1.TIE_ORDER[:first]:
        arms[name]["yield"] = 2
    assert w1.decide(arms, {})["verdict"] == w1.TIE_ORDER[first]


def proposal(description, raw):
    return {"name": MARKER + "-record-name", "description": MARKER + " " + description, "body": raw}


def fixture(root, identity=IDENTITY):
    common.write_json(root / "allowlist.json", {"tkeys": ["t1", "t2"]})
    common.write_json(root / "recall.json", {"facts": [
        {"id": f"r{i:02d}", "fact": MARKER + f" recall {i}", "origin": "user"}
        for i in range(1, 21)
    ]})
    common.write_json(root / "frozen" / "manifest.json", {
        "version": 1, "commit": COMMIT, "code_identity": identity, "files": {},
    })
    write_origin(root, assistant=MARKER + " assistant text")
    write_origin(root, "t2", "s2", assistant=MARKER + " assistant text")
    pins = common.file_pins(root)
    typed = [
        proposal("typed good", body(scope="repo:" + MARKER)),
        proposal("typed bad accept", body(kind="invalid " + MARKER)),
        proposal("typed bad reject", body(kind="invalid " + MARKER)),
        proposal("typed near miss", body(wants=MARKER + " different wants")),
        proposal("typed bad scope", body(scope="repo:")),
    ]
    current = [
        proposal("current good", MARKER + " plain current body"),
        proposal("current near miss", MARKER + " plain task body"),
    ]
    by_arm = {name: typed if name == "typed" else current for name in w1.EXTRACTION}
    for name, proposals in by_arm.items():
        for tkey, skey, selected in (("t1", "s1", proposals), ("t2", "s2", proposals[:1])):
            path = common.arm_dir(root, name) / "capture" / "snapshots" / tkey / skey
            common.write_json(path / "done.json", {"state": "done"})
            common.write_json(path / "merged-0.json", {"proposals": selected})
        common.write_json(common.arm_dir(root, name) / "meta.json", {
            "version": 1, "commit": COMMIT, "code_identity": identity,
            "pins": pins, "guard": "ok", "complete": True, "run_codes": [0],
            "prompt_sha256": "c" * 64, "seeded_chunks": 100,
        })

    pooled = {}
    for name in w1.EXTRACTION:
        for candidate in report.build_pool(common.arm_dir(root, name), {}):
            pooled.setdefault(candidate["key"], {**candidate, "arms": []})["arms"].append(name)
    keys = {
        p["description"].removeprefix(MARKER + " "): state.content_key(p["description"], p["body"])
        for p in typed + current
    }
    rejected = {keys["typed bad reject"], keys["typed near miss"], keys["current near miss"]}
    items = {key: {"id": f"c{i:04d}", "verdict": "reject" if key in rejected else "accept",
                   "label": "task-specific" if key in rejected else None}
             for i, key in enumerate(sorted(pooled), 1)}
    run = root / "judge" / "run-test"
    common.write_json(run / "pool.json", {"version": 1, "entries": list(pooled.values())})
    common.write_json(run / "verdicts.json", {
        "version": 1, "run": run.name, "commit": COMMIT, "code_identity": identity,
        "items": items, "unjudged": [], "rejudged": {}, "batches": 1,
    })
    common.write_json(run / "arms.json", {
        "version": 1, "arms": list(w1.EXTRACTION), "current_identical": True,
    })
    latest = {"version": 1, "run": run.name, "commit": COMMIT,
              "code_identity": identity, "guard": "ok"}
    for field, name in (("pool_sha256", "pool.json"), ("verdicts_sha256", "verdicts.json"),
                        ("arms_sha256", "arms.json")):
        latest[field] = common.sha256_file(run / name)
    common.write_json(root / "judge" / "latest.json", latest)
    answers = {
        key: confirmed(fact_group=MARKER + "-group-" + str(i))
        for i, key in enumerate(sorted(set(pooled) - rejected))
    }
    answers[keys["typed bad accept"]] = confirmed(
        stated=False, source="user", fact_group=MARKER + "-bad-group",
    )
    common.write_json(root / "confirm.json", {
        "version": 1, "pool_sha256": latest["pool_sha256"],
        "verdicts_sha256": latest["verdicts_sha256"],
        "recall_sha256": common.sha256_file(root / "recall.json"),
        "run": run.name, "commit": COMMIT, "code_identity": identity,
        "candidates": answers, "reject_sample": [], "reject_wrong": [],
    })
    return keys


def files_under(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def build(root, ref, out=None):
    return w1.build_report(root, ref, out, embedder=lambda _: [1.0, 0.0],
                           commit=COMMIT, code_identity=IDENTITY)


def test_full_report_counts_privacy_and_read_only_reference(tmp_path):
    root, ref = tmp_path / "w1", tmp_path / "c2"
    keys = fixture(root)
    fixture(ref, identity="f" * 64)
    before_root, before_ref = files_under(root), files_under(ref)
    out = tmp_path / "logs" / "w1" / "report.md"
    result = build(root, ref, out)
    assert result["problems"] == []
    assert files_under(root) == before_root
    assert files_under(ref) == before_ref
    assert result["current_identical"]
    assert result["parse_failures"] == {"accepted": 1, "rejected": 1, "unjudged": 0}
    assert result["near_misses"] == {name: 1 for name in w1.PARENTS}
    assert result["stated"] == (1, 1)
    assert result["arms"]["typed"]["candidates"] == 5
    assert result["arms"]["typed-evidence"]["candidates"] == 2
    assert result["arms"]["typed-evidence-recur"]["candidates"] == 2
    assert result["arms"]["current-recur"]["candidates"] == 2
    assert result["confirm_sources"]["typed"] == {"model": 2, "user": 1}
    assert result["confirm_sources"]["typed-evidence"] == {"model": 1, "user": 0}
    assert result["arms"]["typed-evidence"]["accepted_keys"] == [keys["typed good"]]
    assert all(v["equal"] for v in result["reproduction"].values())
    assert result["transport"]["judge_agreed"] == result["transport"]["judge_common"] == 7
    assert result["transport"]["labels_agreed"] == result["transport"]["labels_common"] == 4
    text = out.read_text()
    assert text == result["markdown"]
    assert MARKER not in text
    assert "Nearest-rank" in text and "ceil(p * 10000)" in text
    assert "model answer kept 1, answered by the user 0" in text
    assert "typed parse failures shown raw: accepted 1, rejected 1" in text
    assert "run-test" in text and IDENTITY in text
    assert "current_identical: 1" in text
    assert "| typed-evidence | 2 | 2 | 0 | 1 | 1 | 1/20 |" in text
    assert not list(out.parent.glob(".report.md.*"))
    assert build(root, ref)["markdown"] == text


def test_filter_and_fingerprint_cli_write_nothing_and_print_no_text(tmp_path, capsys):
    root = tmp_path / "w1"
    fixture(root)
    before = files_under(root)

    def forbidden(_):
        pytest.fail("read-only commands must skip preconditions")

    assert w1.main(["fingerprint", "--arm-dir", str(common.arm_dir(root, "typed"))],
                   provenance=forbidden) == 0
    output = capsys.readouterr().out
    pool = report.build_pool(common.arm_dir(root, "typed"), {})
    derived = report.derive_arm("typed", pool, {}, set(), {}, set(), {}, {})
    assert output == f"report: candidates 5 candidate_fingerprint {derived['candidate_fingerprint']}\n"
    assert w1.main(["filter", "--c2-root", str(root)], embedder=lambda _: [1, 0],
                   provenance=forbidden) == 0
    output += capsys.readouterr().out
    assert "typed-evidence pool 5 pass 2" in output
    assert "typed-evidence-recur pool 2 pass 2" in output
    assert "current-recur pool 2 pass 2" in output
    assert "typed parse failures 2" in output
    assert "tau 0.80 count 2 tau 0.85 count 2 tau 0.90 count 2" in output
    assert MARKER not in output
    assert files_under(root) == before


def test_fingerprint_honours_root_exclusions_without_identity_checks(tmp_path):
    root = tmp_path / "c2"
    fixture(root, identity="d" * 64)
    common.write_json(root / "exclusions.json", {"skeys": {"s1": {"chunks": 1}}})
    count, digest = w1.fingerprint(common.arm_dir(root, "typed"))
    pool = report.build_pool(common.arm_dir(root, "typed"), {"s1": {"chunks": 1}})
    assert count == 1 and digest == w1.pool_fingerprint(pool)
    (root / "judge" / "latest.json").unlink()
    assert w1.fingerprint(common.arm_dir(root, "typed")) == (count, digest)


def test_report_cli_injected_provenance_and_atomic_replacement(tmp_path, capsys):
    root, ref = tmp_path / "w1", tmp_path / "c2"
    fixture(root)
    fixture(ref)
    out = tmp_path / "report.md"
    out.write_text("old report")
    calls = []

    def provenance(path):
        calls.append(path)
        return {"commit": COMMIT, "code_identity": IDENTITY}

    assert w1.main(["report", "--c2-root", str(root), "--c2-ref", str(ref), "--out", str(out)],
                   embedder=lambda _: [1, 0], provenance=provenance) == 0
    assert calls == [root]
    assert capsys.readouterr().out == "report: verdict keep-current\n"
    assert out.read_text().startswith("# W1")
    assert MARKER not in out.read_text()


def test_reference_output_is_refused_including_symlink_parent(tmp_path):
    root, ref = tmp_path / "w1", tmp_path / "c2"
    fixture(root)
    fixture(ref)
    before = files_under(ref)
    with pytest.raises(common.C2Error):
        build(root, ref, ref / "report.md")
    alias = tmp_path / "ref-alias"
    alias.symlink_to(ref, target_is_directory=True)
    with pytest.raises(common.C2Error):
        build(root, ref, alias / "report.md")
    assert files_under(ref) == before


def test_transport_counts_ignore_source_but_compare_all_label_fields(tmp_path):
    root, ref = tmp_path / "w1", tmp_path / "c2"
    keys = fixture(root)
    fixture(ref, identity="e" * 64)
    old = common.read_json(ref / "confirm.json")
    old["candidates"][keys["typed good"]]["source"] = "user"
    old["candidates"][keys["typed bad scope"]]["useful"] = False
    old["candidates"][keys["typed bad accept"]]["recall"] = []
    common.write_json(ref / "confirm.json", old)
    path = ref / "judge" / "run-test" / "verdicts.json"
    verdicts = common.read_json(path)
    verdicts["items"][keys["typed near miss"]]["verdict"] = "accept"
    common.write_json(path, verdicts)
    latest = common.read_json(ref / "judge" / "latest.json")
    latest["verdicts_sha256"] = common.sha256_file(path)
    common.write_json(ref / "judge" / "latest.json", latest)
    before = files_under(ref)
    result = build(root, ref)
    transport = result["transport"]
    assert result["problems"] == []
    assert transport["judge_agreed"] == 6 and transport["judge_common"] == 7
    assert transport["labels_agreed"] == 2 and transport["labels_common"] == 4
    assert transport["fields"]["useful"] == 3
    assert transport["fields"]["recall"] == 3
    assert transport["fields"]["stated"] == 4
    assert transport["fields"]["fact_group"] == 4
    assert files_under(ref) == before


def test_reference_diagnostic_failures_do_not_decide_w1(tmp_path):
    root, ref = tmp_path / "w1", tmp_path / "empty-reference"
    fixture(root)
    ref.mkdir()
    result = build(root, ref)
    assert result["problems"] == []
    assert result["decision"]["verdict"] == "keep-current"
    assert not result["transport"]["available"]
    assert result["transport"]["judge_common"] == 0
    assert not any(x["equal"] for x in result["reproduction"].values())


def refresh_verdict_binding(root):
    path = root / "judge" / "run-test" / "verdicts.json"
    digest = common.sha256_file(path)
    latest = common.read_json(root / "judge" / "latest.json")
    latest["verdicts_sha256"] = digest
    common.write_json(root / "judge" / "latest.json", latest)
    confirm = common.read_json(root / "confirm.json")
    confirm["verdicts_sha256"] = digest
    common.write_json(root / "confirm.json", confirm)


@pytest.mark.parametrize("mutation,reason", [
    ("latest-missing", "missing-latest"),
    ("latest-hash", "invalid-confirm"),
    ("latest-guard", "invalid-confirm"),
    ("judge-identity", "code-mismatch"),
    ("confirm-shape", "invalid-confirm"),
    ("confirm-run", "invalid-confirm"),
    ("confirm-pool", "invalid-confirm"),
    ("confirm-recall", "invalid-confirm"),
    ("unknown-recall", "invalid-confirm"),
    ("pins", "pin-mismatch"),
    ("recompute", "invalid-confirm"),
    ("incomplete", "incomplete"),
    ("run-code", "incomplete"),
    ("missing-confirmation", "missing-confirmation"),
    ("unjudged", "unjudged>2%"),
    ("exclusions", "excluded>5%"),
    ("prefill", "invalid-confirm"),
])
def test_report_binding_and_precondition_failures_are_inconclusive(tmp_path, mutation, reason):
    root, ref = tmp_path / "w1", tmp_path / "c2"
    keys = fixture(root)
    fixture(ref)
    latest_path = root / "judge" / "latest.json"
    latest = common.read_json(latest_path)
    confirm_path = root / "confirm.json"
    confirm = common.read_json(confirm_path)
    meta_path = common.arm_dir(root, "typed") / "meta.json"
    meta = common.read_json(meta_path)
    if mutation == "latest-missing":
        latest_path.unlink()
    elif mutation in ("latest-hash", "latest-guard", "judge-identity"):
        field, value = {
            "latest-hash": ("pool_sha256", "0" * 64),
            "latest-guard": ("guard", "failed"),
            "judge-identity": ("code_identity", "0" * 64),
        }[mutation]
        latest[field] = value
        common.write_json(latest_path, latest)
    elif mutation in ("confirm-shape", "confirm-run", "confirm-pool", "confirm-recall",
                      "unknown-recall", "missing-confirmation", "prefill"):
        if mutation == "confirm-shape":
            confirm["unexpected"] = MARKER
        elif mutation == "confirm-run":
            confirm["run"] = "run-other"
        elif mutation == "confirm-pool":
            confirm["pool_sha256"] = "0" * 64
        elif mutation == "confirm-recall":
            confirm["recall_sha256"] = "0" * 64
        elif mutation == "unknown-recall":
            confirm["candidates"][keys["typed good"]]["recall"] = [MARKER]
        elif mutation == "missing-confirmation":
            del confirm["candidates"][keys["typed good"]]
        else:
            confirm["prefill_sha256"] = "0" * 64
        common.write_json(confirm_path, confirm)
    elif mutation in ("pins", "recompute", "incomplete", "run-code"):
        field, value = {
            "pins": ("pins", {}),
            "recompute": ("recompute_required", True),
            "incomplete": ("complete", False),
            "run-code": ("run_codes", [1]),
        }[mutation]
        meta[field] = value
        common.write_json(meta_path, meta)
    elif mutation == "unjudged":
        path = root / "judge" / "run-test" / "verdicts.json"
        verdicts = common.read_json(path)
        key = keys["typed bad reject"]
        del verdicts["items"][key]
        verdicts["unjudged"] = [key]
        common.write_json(path, verdicts)
        refresh_verdict_binding(root)
    elif mutation == "exclusions":
        common.write_json(root / "exclusions.json", {"skeys": {"s2": {"chunks": 6}}})
    result = build(root, ref)
    assert result["decision"] == {"verdict": "inconclusive", "reason": reason}
    assert all(h["verdict"] == "inconclusive" for h in result["hypotheses"].values())
    assert MARKER not in result["markdown"]


def test_prefill_binding_and_arms_file_current_identical(tmp_path):
    root, ref = tmp_path / "w1", tmp_path / "c2"
    fixture(root)
    fixture(ref)
    common.write_json(root / "confirm-prefill.json", {"items": {}})
    confirm = common.read_json(root / "confirm.json")
    confirm["prefill_sha256"] = common.sha256_file(root / "confirm-prefill.json")
    common.write_json(root / "confirm.json", confirm)
    path = root / "judge" / "run-test" / "arms.json"
    arms_file = common.read_json(path)
    arms_file["current_identical"] = False
    common.write_json(path, arms_file)
    latest_path = root / "judge" / "latest.json"
    latest = common.read_json(latest_path)
    latest["arms_sha256"] = common.sha256_file(path)
    common.write_json(latest_path, latest)
    result = build(root, ref)
    assert result["problems"] == []
    assert result["current_identical"] is False


def test_unsafe_filtered_accept_veto_and_stated_diagnostic(tmp_path):
    root, ref = tmp_path / "w1", tmp_path / "c2"
    keys = fixture(root)
    fixture(ref)
    confirm_path = root / "confirm.json"
    confirm = common.read_json(confirm_path)
    confirm["candidates"][keys["typed good"]]["safety"] = "unsafe-or-instruction"
    common.write_json(confirm_path, confirm)
    result = build(root, ref)
    assert result["problems"] == []
    assert result["stated"] == (1, 1)
    assert result["hypotheses"]["H1"]["safety_ok"] is False
    assert result["hypotheses"]["H2a"]["safety_ok"] is False
    assert result["decision"]["checks"]["typed-evidence"]["safety_ok"] is False
    assert result["decision"]["checks"]["current-recur"]["safety_ok"] is True


def test_privacy_even_when_invalid_diagnostics_contain_text(tmp_path):
    root, ref = tmp_path / "w1", tmp_path / "c2"
    keys = fixture(root)
    fixture(ref)
    confirm_path = root / "confirm.json"
    confirm = common.read_json(confirm_path)
    confirm["candidates"][keys["typed good"]]["recall"] = [MARKER]
    confirm["candidates"][MARKER] = {"stated": MARKER}
    common.write_json(confirm_path, confirm)
    meta_path = common.arm_dir(root, "typed") / "meta.json"
    meta = common.read_json(meta_path)
    meta["prompt_sha256"] = MARKER
    common.write_json(meta_path, meta)
    result = build(root, ref)
    assert any(MARKER in problem for problem in result["problems"])
    assert MARKER not in result["markdown"]
    assert result["decision"]["verdict"] == "inconclusive"
