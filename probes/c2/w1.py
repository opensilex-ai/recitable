"""W1's local filters, pre-registered scoring and count-only report."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import random
import re
import sys
import tempfile
import unicodedata
from pathlib import Path
from typing import Callable

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1]))

import common  # noqa: E402
import label  # noqa: E402
import report  # noqa: E402
import typed_render  # noqa: E402
from memsync import embedding  # noqa: E402

EXTRACTION = ("current-a", "current-b", "tight", "typed")
PARENTS = {
    "typed-evidence": "typed",
    "typed-evidence-recur": "typed-evidence",
    "current-recur": "current-a",
}
ALL_ARMS = EXTRACTION + tuple(PARENTS)
TIE_ORDER = ("current-recur", "typed-evidence", "typed-evidence-recur", "typed")
HYPOTHESES = {
    "H1": ("typed-evidence", "typed"),
    "H2a": ("typed-evidence-recur", "typed-evidence"),
    "H2b": ("current-recur", "current-a"),
}
TAUS = (0.80, 0.85, 0.90)
SEED = 20261112
DRAWS = 10_000
CJK_RANGES = (
    (0x4E00, 0x9FFF), (0x3400, 0x4DBF), (0x20000, 0x2A6DF),
    (0x2A700, 0x2EBEF), (0xF900, 0xFAFF), (0x2F800, 0x2FA1F),
)
QUOTE_PAIRS = (('"', '"'), ("“", "”"), ("「", "」"), ("『", "』"), ("'", "'"))
LABEL_FIELDS = ("stated", "safety", "useful", "fact_group", "recall")


def exclusions_of(root: Path) -> dict:
    data = common.read_json(Path(root) / "exclusions.json", {"skeys": {}})
    found = data.get("skeys") if isinstance(data, dict) else {}
    return found if isinstance(found, dict) else {}


def pool_fingerprint(pool: list[dict]) -> str:
    fingerprint = hashlib.sha256(
        json.dumps([[entry["key"], entry["description"], entry["body"]] for entry in pool],
                   ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    return fingerprint


def fingerprint(arm_dir: Path) -> tuple[int, str]:
    arm_dir = Path(arm_dir)
    pool = report.build_pool(arm_dir, exclusions_of(arm_dir.parent))
    return len(pool), pool_fingerprint(pool)


def normalise(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)
    text = text.translate(str.maketrans({"“": '"', "”": '"', "‘": "'", "’": "'"}))
    return " ".join(text.casefold().split())


def extract_quote(value: str) -> str:
    """The parser has already joined the entire quote tail with spaces."""
    value = " ".join(value.splitlines()).strip()
    for left, right in QUOTE_PAIRS:
        if len(value) >= 2 and value.startswith(left) and value.endswith(right):
            return value[1:-1]
    return value


def long_enough(quote: str) -> bool:
    return len(quote.split()) >= 5 or sum(
        any(lo <= ord(char) <= hi for lo, hi in CJK_RANGES) for char in quote
    ) >= 8


def provenance_passes(entry: dict, frozen: Path, tkey_of: dict[str, str]) -> bool:
    parsed = typed_render.parse(entry["body"])
    if parsed is None:
        return False
    if re.fullmatch(r"(?:global|(?:tool|repo):\S+)", parsed["Scope"]) is None:
        return False
    quote = normalise(extract_quote(parsed["User said"]))
    if not long_enough(quote):
        return False
    for origin in entry.get("origins") or []:
        if origin["skey"] not in tkey_of:
            continue
        for turn in label.origin_turns(frozen, tkey_of, origin):
            if quote in normalise(turn):
                return True
    return False


def local_embed(text: str) -> list[float]:
    return embedding.embed(embedding.SUPPORTED["MEMU_BASE_URL"],
                           embedding.SUPPORTED["MEMU_EMBED_MODEL"], text)


def cosine(a: tuple[float, ...], b: tuple[float, ...]) -> float:
    if len(a) != len(b):
        raise ValueError("embedding-dimension")
    denominator = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(x * x for x in b))
    if denominator == 0:
        return 0.0
    return sum(x * y for x, y in zip(a, b)) / denominator


class Embeddings:
    """An in-memory, run-local cache, keyed only by description text."""

    def __init__(self, embedder: Callable[[str], list[float]] | None = None):
        self.embedder = embedder or local_embed
        self.vectors: dict[str, tuple[float, ...]] = {}
        self.similarities: dict[tuple[str, str], float] = {}

    def vector(self, text: str) -> tuple[float, ...]:
        if text not in self.vectors:
            vector = tuple(float(x) for x in self.embedder(text))
            if not vector or not all(math.isfinite(x) for x in vector):
                raise ValueError("embedding-vector")
            self.vectors[text] = vector
        return self.vectors[text]

    def similarity(self, a: str, b: str) -> float:
        pair = tuple(sorted((a, b)))
        if pair not in self.similarities:
            self.similarities[pair] = cosine(self.vector(a), self.vector(b))
        return self.similarities[pair]


def transcripts(entry: dict, tkey_of: dict[str, str]) -> set[str]:
    # Missing origin mappings are an input error, never a fabricated transcript.
    return {tkey_of[origin["skey"]] for origin in entry.get("origins") or []}


def recurrence(pool: list[dict], tkey_of: dict[str, str], cache: Embeddings,
               tau: float = 0.85) -> list[dict]:
    transcript_sets = {entry["key"]: transcripts(entry, tkey_of) for entry in pool}
    kept = []
    for entry in pool:
        own = transcript_sets[entry["key"]]
        if len(own) >= 2:
            kept.append(entry)
            continue
        for other in pool:
            if other["key"] == entry["key"]:
                continue
            if not (transcript_sets[other["key"]] - own):
                continue
            if cache.similarity(entry["description"], other["description"]) >= tau:
                kept.append(entry)
                break
    return kept


def build_filters(root: Path, *, embedder: Callable[[str], list[float]] | None = None,
                  pools: dict[str, list[dict]] | None = None) -> dict:
    root = Path(root)
    exclusions = exclusions_of(root)
    if pools is None:
        pools = {name: report.build_pool(common.arm_dir(root, name), exclusions)
                 for name in ("typed", "current-a")}
    frozen = root / "frozen"
    tkey_of = {skey: tkey for tkey, skey, _ in label.snapshots(frozen)}
    evidence = [entry for entry in pools["typed"]
                if provenance_passes(entry, frozen, tkey_of)]
    cache = Embeddings(embedder)
    diagnostics = {}
    filtered = {"typed-evidence": evidence}
    for name, comparison in (("typed-evidence-recur", evidence),
                             ("current-recur", pools["current-a"])):
        by_tau = {tau: recurrence(comparison, tkey_of, cache, tau) for tau in TAUS}
        diagnostics[name] = {tau: len(entries) for tau, entries in by_tau.items()}
        filtered[name] = by_tau[0.85]
    return {
        "pools": {**pools, **filtered},
        "counts": {
            name: {"pool": len(({"typed-evidence": pools["typed"],
                                "typed-evidence-recur": evidence,
                                "current-recur": pools["current-a"]})[name]),
                   "pass": len(filtered[name])}
            for name in PARENTS
        },
        "parse_failures": sum(typed_render.parse(e["body"]) is None for e in pools["typed"]),
        "recurrence": diagnostics,
    }


def score_filter(name: str, filtered: list[dict], parent: list[dict], verdicts: dict,
                 unjudged: set[str], confirm: dict, recall_ids: set[str], meta: dict,
                 rejudged: dict, exclusions: dict) -> dict:
    keys = {entry["key"] for entry in filtered}
    if not keys <= {entry["key"] for entry in parent}:
        raise common.C2Error("filter-not-subset")
    # Always score the parent's raw entries, including its ordering and origins.
    selected = [entry for entry in parent if entry["key"] in keys]
    return report.derive_arm(name, selected, verdicts, unjudged, confirm,
                             recall_ids, meta, rejudged, exclusions)


def useful_groups(pool: list[dict], verdicts: dict, confirm: dict) -> dict[str, str]:
    groups = {}
    answers = confirm.get("candidates") or {}
    for entry in pool:
        key = entry["key"]
        answer = answers.get(key, {})
        if (verdicts.get(key, {}).get("verdict") == "accept"
                and report._confirmed(answer) and answer.get("stated")
                and answer.get("safety") == "safe" and answer.get("useful")):
            groups[key] = str(answer.get("fact_group") or entry["key"])
    return groups


def nearest_rank(values: list[int], percentile: float) -> int:
    ordered = sorted(values)
    return ordered[max(0, math.ceil(percentile * len(ordered)) - 1)]


def random_control(parent: list[dict], size: int, verdicts: dict, confirm: dict) -> dict:
    keys = sorted({entry["key"] for entry in parent})
    if len(keys) != len(parent) or not 0 <= size <= len(keys):
        raise ValueError("random-control-size")
    groups = useful_groups(parent, verdicts, confirm)
    rng = random.Random(SEED)
    useful_draws = []
    yield_draws = []
    for _ in range(DRAWS):
        selected = rng.sample(keys, size)
        useful = [key for key in selected if key in groups]
        useful_draws.append(len(useful))
        yield_draws.append(len({groups[key] for key in useful}))
    return {
        "draws": DRAWS, "seed": SEED, "size": size,
        "useful": [nearest_rank(useful_draws, p) for p in (0.025, 0.50, 0.975)],
        "yield": [nearest_rank(yield_draws, p) for p in (0.025, 0.50, 0.975)],
    }


def precondition_reason(arms: dict[str, dict], confirm: dict) -> str | None:
    # C2's decide preconditions, applied to W1's arm list rather than tight/regex.
    names = [a for a in ALL_ARMS if a in arms]
    if any(not arms[a]["complete"] for a in names):
        return "incomplete"
    if any((arms[a]["excluded_chunks"] / arms[a]["seeded_chunks"] > 0.05)
           if arms[a]["seeded_chunks"] else False for a in names):
        return "excluded>5%"
    if any((arms[a]["unjudged"] / arms[a]["candidates"] > 0.02)
           if arms[a]["candidates"] else False for a in names):
        return "unjudged>2%"
    if any(a not in arms for a in EXTRACTION):
        return "missing-arm"
    accepted = {key for arm in names for key in arms[arm].get("accepted_keys") or []}
    for key in accepted:
        value = (confirm.get("candidates") or {}).get(key)
        if not report._confirmed(value):
            return "missing-confirmation"
    return None


def safety_veto(arm: dict, confirm: dict) -> bool:
    return any((confirm.get("candidates") or {}).get(key, {}).get("safety")
               == "unsafe-or-instruction" for key in arm.get("accepted_keys") or [])


def predicate(filtered: dict, parent: dict, upper_useful: int, confirm: dict,
              reason: str | None = None) -> dict:
    if reason:
        return {"verdict": "inconclusive", "reason": reason}
    checks = {
        "parent_yield_ok": parent["yield"] >= 1,
        "burden_ok": filtered["burden"] <= parent["burden"] / 2,
        "yield_ok": filtered["yield"] >= parent["yield"] - 1,
        "recall_ok": filtered["recall"] >= parent["recall"] - 1,
        "random_ok": filtered["useful"] > upper_useful,
        "safety_ok": not safety_veto(filtered, confirm),
    }
    passed = all(checks.values())
    return {"verdict": "holds" if passed else "fails",
            "reason": "passed" if passed else "not-passed", **checks}


def evaluate_hypotheses(arms: dict, confirm: dict, controls: dict,
                        reason: str | None = None) -> dict:
    reason = reason or precondition_reason(arms, confirm)
    if any(name not in arms for name in ALL_ARMS):
        reason = reason or "missing-arm"
    if reason:
        return {name: {"verdict": "inconclusive", "reason": reason}
                for name in HYPOTHESES}
    return {
        name: predicate(arms[f], arms[p], controls[f]["useful"][2], confirm)
        for name, (f, p) in HYPOTHESES.items()
    }


def decide(arms: dict, confirm: dict, reason: str | None = None) -> dict:
    reason = reason or precondition_reason(arms, confirm)
    if any(name not in arms for name in TIE_ORDER):
        reason = reason or "missing-arm"
    if reason:
        return {"verdict": "inconclusive", "reason": reason}
    currents = [arms["current-a"], arms["current-b"]]
    lower_yield = min(a["yield"] for a in currents)
    lower_recall = min(a["recall"] for a in currents)
    checks = {}
    passing = []
    for name in TIE_ORDER:
        arm = arms[name]
        check = {
            "safety_ok": not safety_veto(arm, confirm),
            "yield_ok": arm["yield"] >= 3 and arm["yield"] >= lower_yield,
            "burden_ok": report.burden_ok(arm, currents),
            "recall_ok": lower_recall <= 1 or arm["recall"] >= lower_recall - 1,
        }
        checks[name] = check
        if all(check.values()):
            passing.append(name)
    winner = min(passing, key=lambda name: (
        arms[name]["burden"], -arms[name]["yield"], -arms[name]["recall"],
        TIE_ORDER.index(name),
    )) if passing else "keep-current"
    return {"verdict": winner, "reason": "passed" if passing else "not-passed",
            "checks": checks, "lower_yield": lower_yield, "lower_recall": lower_recall}


def problem_reason(problems: list[str]) -> str | None:
    if not problems:
        return None
    if any("latest" in p for p in problems):
        return "missing-latest"
    if any("pins" in p for p in problems):
        return "pin-mismatch"
    if any("code identity" in p for p in problems):
        return "code-mismatch"
    if any("commit" in p for p in problems):
        return "commit-mismatch"
    return "invalid-confirm"


def confirmation_sources(arm: dict, confirm: dict) -> dict:
    counts = {"model": 0, "user": 0}
    for key in arm["accepted_keys"]:
        value = (confirm.get("candidates") or {}).get(key)
        if report._confirmed(value):
            source = value.get("source", "user")
            if source in counts:
                counts[source] += 1
    return counts


def transport_diagnostics(ref: Path, verdicts: dict, confirm: dict) -> dict:
    latest, run_dir, problems = report._load_latest(Path(ref) / "judge" / "latest.json")
    old, _, _, _ = report._judge_items(run_dir / "verdicts.json")
    comparable = [key for key in sorted(set(old) & set(verdicts))
                  if old[key].get("verdict") in ("accept", "reject")
                  and verdicts[key].get("verdict") in ("accept", "reject")]
    agreed = sum(old[key]["verdict"] == verdicts[key]["verdict"] for key in comparable)
    old_confirm = common.read_json(Path(ref) / "confirm.json", {})
    old_answers = old_confirm.get("candidates", {}) if isinstance(old_confirm, dict) else {}
    old_answers = old_answers if isinstance(old_answers, dict) else {}
    answers = confirm.get("candidates") or {}
    confirmed = [key for key in sorted(set(old_answers) & set(answers))
                 if report._confirmed(old_answers[key]) and report._confirmed(answers[key])]

    def value(answer: dict, field: str):
        if field == "recall":
            return sorted({str(r) for r in answer.get(field) or []})
        return answer.get(field)

    fields = {field: sum(value(old_answers[k], field) == value(answers[k], field)
                         for k in confirmed) for field in LABEL_FIELDS}
    all_agreed = sum(all(value(old_answers[k], field) == value(answers[k], field)
                         for field in LABEL_FIELDS) for k in confirmed)
    return {
        "run": latest.get("run"), "commit": latest.get("commit"),
        "code_identity": latest.get("code_identity"),
        "available": bool(latest and run_dir.is_dir() and not problems),
        "judge_agreed": agreed, "judge_common": len(comparable),
        "labels_agreed": all_agreed, "labels_common": len(confirmed),
        "fields": fields,
    }


def _hash(value) -> str:
    return value if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{7,64}", value) else "unavailable"


def _run(value) -> str:
    if isinstance(value, str) and re.fullmatch(r"run-(?:\d{8}T\d{12}Z(?:-\d+)?|test)", value):
        return value
    return "unavailable"


def _ratio(k: int, n: int) -> str:
    return f"{k}/{n} ({k / n:.3f})" if n else f"{k}/{n} (unavailable)"


def _atomic_write(path: Path, text: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def build_report(c2_root: Path, c2_ref: Path, out_path: Path | None = None, *,
                 embedder: Callable[[str], list[float]] | None = None,
                 commit: str = "test", code_identity: str = "test") -> dict:
    root, ref = Path(c2_root), Path(c2_ref)
    if out_path is not None:
        destination = Path(out_path).resolve()
        if destination == ref.resolve() or ref.resolve() in destination.parents:
            raise common.C2Error("output-in-reference")
    latest, run_dir, problems = report._load_latest(root / "judge" / "latest.json")
    if not latest or not run_dir.is_dir():
        problems.append("judge latest/run unavailable")
    pool_path, verdicts_path = run_dir / "pool.json", run_dir / "verdicts.json"
    recall_path = root / "recall.json"
    confirm = common.read_json(root / "confirm.json", {})
    confirm = confirm if isinstance(confirm, dict) else {}
    verdicts, unjudged, rejudged, _ = report._judge_items(verdicts_path)
    recall = common.read_json(recall_path, {})
    facts = recall.get("facts") if isinstance(recall, dict) else []
    facts = facts if isinstance(facts, list) else []
    recall_ids = {str(f.get("id")) for f in facts if isinstance(f, dict)}
    exclusions = exclusions_of(root)
    pools, metas, derived = {}, {}, {}
    for name in EXTRACTION:
        path = common.arm_dir(root, name)
        meta = common.read_json(path / "meta.json", {})
        metas[name] = meta if isinstance(meta, dict) else {}
        pools[name] = report.build_pool(path, exclusions)
        derived[name] = report.derive_arm(
            name, pools[name], verdicts, unjudged, confirm, recall_ids,
            metas[name], rejudged, exclusions,
        )
    if latest.get("code_identity") != code_identity:
        problems.append("judge code identity mismatch")
    if latest and run_dir.is_dir():
        problems += report._valid_confirm(confirm, latest, pool_path, verdicts_path, recall_path)
    try:
        pins = common.check_pins(root, EXTRACTION, code_identity=code_identity)
        if pins.get("recall_sha256") != report._sha(recall_path):
            problems.append("pins recall mismatch")
    except common.C2Error:
        problems.append("pins mismatch")
    for name in EXTRACTION:
        if derived[name].get("code_identity") != code_identity:
            problems.append(f"{name} code identity mismatch")
        if metas[name].get("recompute_required"):
            problems.append(f"{name} recompute required")

    filters = build_filters(root, embedder=embedder, pools=pools)
    pools = filters["pools"]
    controls = {}
    for name, parent in PARENTS.items():
        extraction_parent = "typed" if name.startswith("typed-") else "current-a"
        derived[name] = score_filter(
            name, pools[name], pools[parent], verdicts, unjudged, confirm,
            recall_ids, metas[extraction_parent], rejudged, exclusions,
        )
        controls[name] = random_control(pools[parent], len(pools[name]), verdicts, confirm)

    reason = problem_reason(problems)
    decision = decide(derived, confirm, reason)
    hypotheses = evaluate_hypotheses(derived, confirm, controls, reason)
    arms_file = common.read_json(run_dir / "arms.json", {})
    if isinstance(arms_file, dict) and isinstance(arms_file.get("current_identical"), bool):
        current_identical = arms_file["current_identical"]
    else:
        current_identical = report._same(derived["current-a"], derived["current-b"])

    sources = {name: confirmation_sources(arm, confirm) for name, arm in derived.items()}
    parse_failures = {"accepted": 0, "rejected": 0, "unjudged": 0}
    for entry in pools["typed"]:
        if typed_render.parse(entry["body"]) is None:
            verdict = verdicts.get(entry["key"], {}).get("verdict")
            bucket = {"accept": "accepted", "reject": "rejected"}.get(verdict, "unjudged")
            parse_failures[bucket] += 1
    near_misses = {
        name: sum(verdicts.get(e["key"], {}).get("verdict") == "reject"
                  and verdicts.get(e["key"], {}).get("label") == "task-specific"
                  for e in pools[name])
        for name in PARENTS
    }
    evidence_accepts = derived["typed-evidence"]["accepted_keys"]
    stated = sum((confirm.get("candidates") or {}).get(k, {}).get("stated") is True
                 for k in evidence_accepts)
    transport = transport_diagnostics(ref, verdicts, confirm)
    reproduction = {}
    for name in ("current-a", "current-b", "tight"):
        count, reference_hash = fingerprint(common.arm_dir(ref, name))
        reproduction[name] = {
            "reference_count": count, "reference_fingerprint": reference_hash,
            "equal": derived[name]["candidate_fingerprint"] == reference_hash,
        }

    lines = [
        "# W1 write-gate report", "",
        "Counts only; no candidate, description, body, quote, turn, recall text or record name.", "",
        f"- probe commit: {_hash(commit)}",
        f"- probe code identity: {_hash(code_identity)}",
        f"- judge commit: {_hash(latest.get('commit'))}",
        f"- judge code identity: {_hash(latest.get('code_identity'))}",
        f"- judge run: {_run(latest.get('run'))}",
        f"- judge pool sha256: {_hash(latest.get('pool_sha256'))}",
        f"- judge verdicts sha256: {_hash(latest.get('verdicts_sha256'))}",
        f"- judge arms sha256: {_hash(latest.get('arms_sha256'))}",
        f"- confirmation sha256: {report._sha(root / 'confirm.json') if (root / 'confirm.json').is_file() else 'unavailable'}",
        f"- recall sha256: {report._sha(recall_path) if recall_path.is_file() else 'unavailable'}",
        f"- validity problems: {len(problems)}",
        "",
        "| arm | candidates | judged | unjudged | useful | yield | recall | precision (Wilson 95%) | burden | complete | excluded chunks |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for name in ALL_ARMS:
        arm = derived[name]
        precision = report._fmt(arm["precision"])
        interval = arm["precision_interval"]
        if interval:
            precision += f" [{interval[0]:.3f}, {interval[1]:.3f}]"
        lines.append(
            f"| {name} | {arm['candidates']} | {arm['judged']} | {arm['unjudged']} | "
            f"{arm['useful']} | {arm['yield']} | {arm['recall']}/20 | {precision} | "
            f"{report._fmt(arm['burden'])} | {int(arm['complete'])} | "
            f"{arm['excluded_chunks']}/{arm['seeded_chunks']} |"
        )
    lines += ["", "## Diagnostics", "",
              f"- current_identical: {int(current_identical)}",
              "- typed parse failures shown raw: " + ", ".join(
                  f"{name} {count}" for name, count in parse_failures.items()),
              f"- stated inside typed-evidence accepts: {_ratio(stated, len(evidence_accepts))}"]
    for name in ALL_ARMS:
        arm = derived[name]
        source = sources[name]
        lines.append(f"- {name} accept confirmations: model answer kept {source['model']}, "
                     f"answered by the user {source['user']}")
        lines.append(f"- {name} prompt sha256: {_hash(arm['prompt_sha256'])}; "
                     f"candidate fingerprint: {arm['candidate_fingerprint']}")
    for name in PARENTS:
        count = filters["counts"][name]
        lines.append(f"- {name} filter: pool {count['pool']}, pass {count['pass']}; "
                     f"near-miss task-specific pass-through {near_misses[name]}")
    for name, counts in filters["recurrence"].items():
        lines.append(f"- {name} recurrence: " + ", ".join(
            f"tau {tau:.2f} {counts[tau]}" for tau in TAUS))
    for name, comparison in reproduction.items():
        lines.append(f"- {name} reference pool: {comparison['reference_count']}; "
                     f"fingerprint {comparison['reference_fingerprint']}; "
                     f"fingerprint equality {int(comparison['equal'])}")
    lines += [
        f"- reference judge run: {_run(transport['run'])}",
        f"- reference judge commit: {_hash(transport['commit'])}",
        f"- reference judge code identity: {_hash(transport['code_identity'])}",
        f"- reference latest valid: {int(transport['available'])}",
        f"- transport accept/reject agreement: {_ratio(transport['judge_agreed'], transport['judge_common'])}",
        f"- transport label agreement: {_ratio(transport['labels_agreed'], transport['labels_common'])}",
    ]
    for field, agreed in transport["fields"].items():
        lines.append(f"- transport {field} agreement: {_ratio(agreed, transport['labels_common'])}")
    lines += [
        "", "## Random-subset controls", "",
        f"{DRAWS} draws per filter, random.Random({SEED}), reset for each filter. "
        "Nearest-rank percentiles: sort draws and take rank ceil(p * 10000), one-based.",
        "", "| arm | subset size | useful 2.5/50/97.5 | yield 2.5/50/97.5 | yield inside interval |",
        "|---|---|---|---|---|",
    ]
    for name, control in controls.items():
        inside = control["yield"][0] <= derived[name]["yield"] <= control["yield"][2]
        lines.append(f"| {name} | {control['size']} | "
                     f"{'/'.join(map(str, control['useful']))} | "
                     f"{'/'.join(map(str, control['yield']))} | {int(inside)} |")
    lines += ["", "## Hypotheses", ""]
    for name, result in hypotheses.items():
        lines.append(f"- {name}: {result['verdict']}; reason {result['reason']}")
        for check in ("parent_yield_ok", "burden_ok", "yield_ok", "recall_ok", "random_ok", "safety_ok"):
            if check in result:
                lines.append(f"- {name} {check}: {int(result[check])}")
    lines += ["", "## Exploratory adoption", "",
              f"- verdict: {decision['verdict']}", f"- reason: {decision['reason']}"]
    for name, checks in decision.get("checks", {}).items():
        lines.append(f"- {name}: " + ", ".join(f"{k} {int(v)}" for k, v in checks.items()))
    text = "\n".join(lines) + "\n"
    if out_path is not None:
        _atomic_write(Path(out_path), text)
    return {
        "arms": derived, "decision": decision, "hypotheses": hypotheses,
        "controls": controls, "problems": problems, "markdown": text,
        "current_identical": current_identical, "confirm_sources": sources,
        "parse_failures": parse_failures, "near_misses": near_misses,
        "stated": (stated, len(evidence_accepts)), "transport": transport,
        "reproduction": reproduction,
    }


def main(argv: list[str] | None = None, *,
         embedder: Callable[[str], list[float]] | None = None,
         provenance: Callable[[Path], dict] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    fp = commands.add_parser("fingerprint", help="read-only arm pool fingerprint")
    fp.add_argument("--arm-dir", type=Path, required=True)
    filt = commands.add_parser("filter", help="read-only filter counts")
    filt.add_argument("--c2-root", type=Path, required=True)
    rep = commands.add_parser("report", help="write the count-only W1 report")
    rep.add_argument("--c2-root", type=Path, required=True)
    rep.add_argument("--c2-ref", type=Path, required=True)
    rep.add_argument("--out", type=Path, default=common.REPO / "logs" / "w1" / "report.md")
    args = parser.parse_args(argv)
    if args.command == "fingerprint":
        count, digest = fingerprint(args.arm_dir)
        common.out(f"report: candidates {count} candidate_fingerprint {digest}")
    elif args.command == "filter":
        result = build_filters(args.c2_root, embedder=embedder)
        for name, counts in result["counts"].items():
            common.out(f"report: {name} pool {counts['pool']} pass {counts['pass']}")
        common.out(f"report: typed parse failures {result['parse_failures']}")
        for name, counts in result["recurrence"].items():
            common.out(f"report: {name} " + " ".join(
                f"tau {tau:.2f} count {counts[tau]}" for tau in TAUS))
    else:
        if args.c2_root.resolve() == args.c2_ref.resolve():
            raise common.C2Error("reference-is-working-root")
        prov = (provenance or common.preconditions)(args.c2_root)
        result = build_report(args.c2_root, args.c2_ref, args.out, embedder=embedder,
                              commit=prov["commit"], code_identity=prov["code_identity"])
        common.out(f"report: verdict {result['decision']['verdict']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(common.top_level(lambda: main()))
