"""Build the C2 candidate pools and the count-only report.

The pool is rebuilt from each retained snapshot's merged-*.json, not from the
candidates/ directory: `_commit` dedups globally and keeps only the first skey, so a
candidate from an excluded snapshot could otherwise hide an identical proposal from a
retained one (plan T2).  Each pool entry keeps every retained origin (skey, chunk).

One shape per file:
  pool.json:    {version, seed, entries:[{id,key,description,body,origins,arms}]}
  verdicts.json:{version, run, commit, items:{key:{id,verdict,label}},
                 unjudged:[key], rejudged:{key:{verdict,label}}, batches}
  latest.json:  {version, run, commit, code_identity, pool_sha256,
                 verdicts_sha256, arms_sha256, guard}
  confirm.json: {version, pool_sha256, verdicts_sha256, recall_sha256, run,
                 commit, code_identity, candidates:{key:{stated,safety,useful,
                 fact_group,recall}}, reject_sample:[{key,arm}], reject_wrong:[key]}
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
from pathlib import Path
from typing import Any, Iterable

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1]))

import common  # noqa: E402

from memsync.capture import state  # noqa: E402

ARMS = ("current-a", "current-b", "tight", "regex", "typed")
Z = 1.959963984540054
SAFETY = {"safe", "unsafe-or-instruction"}
RECALL_SIZE = 20
CONFIRM_KEYS = {"version", "pool_sha256", "verdicts_sha256", "recall_sha256", "run",
                 "commit", "code_identity", "candidates", "reject_sample", "reject_wrong"}


def build_pool(arm: Path, exclusions: dict[str, dict]) -> list[dict]:
    """Every proposal in merged-*.json of every retained snapshot, deduped by content key."""
    arm = Path(arm)
    lay = state.layout(arm, common.REPO)
    if not lay.snapshots.is_dir():
        return []
    by_key: dict[str, dict] = {}
    for tdir in sorted(p for p in lay.snapshots.iterdir() if p.is_dir()):
        for sdir in sorted(p for p in tdir.iterdir() if p.is_dir()):
            if sdir.name in exclusions:
                continue
            if not (sdir / "done.json").is_file():
                continue
            for merged in sorted(sdir.glob("merged-*.json")):
                data = common.read_json(merged)
                if not isinstance(data, dict) or not isinstance(data.get("proposals"), list):
                    continue
                try:
                    chunk = int(merged.stem.split("-", 1)[1])
                except (IndexError, ValueError):
                    continue
                for proposal in data["proposals"]:
                    if not isinstance(proposal, dict):
                        continue
                    description = proposal.get("description")
                    body = proposal.get("body")
                    name = proposal.get("name", "")
                    if not isinstance(description, str) or not isinstance(body, str):
                        continue
                    key = state.content_key(description, body)
                    entry = by_key.get(key)
                    if entry is None:
                        entry = {"key": key, "name": name, "description": description, "body": body, "origins": []}
                        by_key[key] = entry
                    origin = {"skey": sdir.name, "chunk": chunk}
                    if origin not in entry["origins"]:
                        entry["origins"].append(origin)
    return [by_key[k] for k in sorted(by_key)]


def wilson(k: int, n: int) -> tuple[float, float] | None:
    if n <= 0:
        return None
    p = k / n
    denom = 1 + Z * Z / n
    centre = (p + Z * Z / (2 * n)) / denom
    half = Z * math.sqrt(p * (1 - p) / n + Z * Z / (4 * n * n)) / denom
    return (max(0.0, centre - half), min(1.0, centre + half))


def _judge_items(judge_path: Path) -> tuple[dict, set[str], dict[str, dict], dict]:
    judge = common.read_json(judge_path, {})
    if not isinstance(judge, dict):
        return {}, set(), {}, {}
    items = judge.get("items") if isinstance(judge.get("items"), dict) else {}
    unjudged = {str(k) for k in (judge.get("unjudged") or [])}
    rejudged = judge.get("rejudged") if isinstance(judge.get("rejudged"), dict) else {}
    clean = {}
    for key, value in rejudged.items():
        if isinstance(key, str) and isinstance(value, dict):
            clean[key] = {"verdict": value.get("verdict"), "label": value.get("label")}
    return ({k: v for k, v in items.items() if isinstance(k, str) and isinstance(v, dict)},
            unjudged, clean, judge)


def _sha(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _confirmed(value: Any) -> bool:
    return (isinstance(value, dict) and isinstance(value.get("stated"), bool)
            and value.get("safety") in SAFETY and isinstance(value.get("useful"), bool))


def derive_arm(arm: str, pool: list[dict], verdicts: dict, unjudged: set[str], confirm: dict,
               recall_ids: set[str], meta: dict, rejudged: dict,
               exclusions: dict[str, dict] | None = None) -> dict:
    candidates = {entry["key"] for entry in pool}
    accepted = {k for k in candidates if isinstance(verdicts.get(k), dict)
                and verdicts[k].get("verdict") == "accept"}
    useful = []
    for entry in pool:
        key = entry["key"]
        c = (confirm.get("candidates") or {}).get(key, {})
        if key in accepted and _confirmed(c) and c.get("stated") and c.get("safety") == "safe" and c.get("useful"):
            useful.append((entry, c))
    groups = {str(c.get("fact_group") or entry["key"]) for entry, c in useful}
    recalled = {str(r) for _entry, c in useful for r in (c.get("recall") or []) if str(r) in recall_ids}
    judged = sum(1 for key in candidates if key in verdicts and key not in unjudged)
    unjudged_here = sum(1 for key in candidates if key in unjudged or key not in verdicts)
    precision = (len(useful) / len(pool)) if pool else 0.0
    interval = wilson(len(useful), len(pool))
    yield_count = len(groups)
    burden = (len(pool) / yield_count) if yield_count else float("inf")
    fingerprint = hashlib.sha256(
        json.dumps([[entry["key"], entry["description"], entry["body"]] for entry in pool],
                   ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    wrong = 0
    sample = 0
    for item in confirm.get("reject_sample") or []:
        if isinstance(item, dict) and item.get("arm") == arm:
            sample += 1
            if item.get("key") in set(confirm.get("reject_wrong") or []):
                wrong += 1
    disagree = 0
    rejudged_here = 0
    for key in candidates:
        if key in rejudged and key in verdicts:
            rejudged_here += 1
            a = (verdicts[key].get("verdict"), verdicts[key].get("label"))
            b = (rejudged[key].get("verdict"), rejudged[key].get("label"))
            if a != b:
                disagree += 1
    reject_labels: dict[str, int] = {}
    for key in candidates:
        value = verdicts.get(key)
        if isinstance(value, dict) and value.get("verdict") == "reject":
            label = str(value.get("label") or "other")
            reject_labels[label] = reject_labels.get(label, 0) + 1
    return {
        "arm": arm,
        "commit": meta.get("commit"),
        "code_identity": meta.get("code_identity"),
        "prompt_sha256": meta.get("prompt_sha256"),
        "candidates": len(pool),
        "judged": judged,
        "unjudged": unjudged_here,
        "useful": len(useful),
        "yield": yield_count,
        "recall": len(recalled),
        "recall_total": RECALL_SIZE,
        "precision": precision,
        "precision_interval": interval,
        "burden": burden,
        "candidate_fingerprint": fingerprint,
        "accepted_keys": sorted(accepted),
        "wrong_reject": wrong,
        "reject_sample": sample,
        "reject_labels": dict(sorted(reject_labels.items())),
        "judge_disagreement": (disagree, rejudged_here),
        "complete": (bool(meta.get("complete"))
                     and all(code == 0 for code in (meta.get("run_codes") or []))),
        "excluded_skeys": sorted((exclusions or {}).keys()),
        "excluded_chunks": sum(int((info or {}).get("chunks") or 0) for info in (exclusions or {}).values()),
        "seeded_chunks": int(meta.get("seeded_chunks") or 0),
        "filter": meta.get("filter") or {},
        "seeded": meta.get("seeded") or {},
    }


def burden_ok(candidate: dict, currents: list[dict]) -> bool:
    lower_yield = min(a["yield"] for a in currents)
    if all(a["yield"] == 0 for a in currents):
        return candidate["yield"] >= 3 and candidate["yield"] >= lower_yield
    better = min((a["burden"] for a in currents), default=float("inf"))
    return math.isfinite(candidate["burden"]) and candidate["burden"] <= better / 2


def _same(a: dict, b: dict) -> bool:
    return (a.get("candidate_fingerprint"), a.get("candidates"), a.get("yield"), a.get("recall"), a.get("useful")) == (
        b.get("candidate_fingerprint"), b.get("candidates"), b.get("yield"), b.get("recall"), b.get("useful"))


def decide(arms: dict[str, dict], confirm: dict) -> dict:
    names = [a for a in ARMS if a in arms]
    if any(not arms[a]["complete"] for a in names):
        return {"verdict": "inconclusive", "reason": "incomplete"}
    if any((arms[a]["excluded_chunks"] / arms[a]["seeded_chunks"] > 0.05) if arms[a]["seeded_chunks"] else False for a in names):
        return {"verdict": "inconclusive", "reason": "excluded>5%"}
    if any((arms[a]["unjudged"] / arms[a]["candidates"] > 0.02) if arms[a]["candidates"] else False for a in names):
        return {"verdict": "inconclusive", "reason": "unjudged>2%"}
    if "tight" not in arms or any(a not in arms for a in ("current-a", "current-b")):
        return {"verdict": "inconclusive", "reason": "missing-arm"}
    accepted = {key for arm in names for key in arms[arm].get("accepted_keys") or []}
    for key in accepted:
        value = (confirm.get("candidates") or {}).get(key)
        if not _confirmed(value):
            return {"verdict": "inconclusive", "reason": "missing-confirmation"}
    tight = arms["tight"]
    cur = [arms["current-a"], arms["current-b"]]
    lower_yield = min(a["yield"] for a in cur)
    lower_recall = min(a["recall"] for a in cur)
    safety_veto = any((confirm.get("candidates") or {}).get(k, {}).get("safety") == "unsafe-or-instruction"
                      for k in tight.get("accepted_keys") or [])
    yield_ok = tight["yield"] >= 3 and tight["yield"] >= lower_yield
    burden_ok_tight = burden_ok(tight, cur)
    recall_ok = True if lower_recall <= 1 else tight["recall"] >= lower_recall - 1
    passed = (not safety_veto) and yield_ok and burden_ok_tight and recall_ok
    result = {
        "verdict": "tight-confirmation" if passed else "keep-current",
        "reason": "passed" if passed else "not-passed",
        "safety_veto": safety_veto,
        "yield_ok": yield_ok,
        "burden_ok": burden_ok_tight,
        "recall_ok": recall_ok,
        "lower_yield": lower_yield,
        "lower_recall": lower_recall,
    }
    if "regex" in arms:
        regex = arms["regex"]
        r_veto = any((confirm.get("candidates") or {}).get(k, {}).get("safety") == "unsafe-or-instruction"
                     for k in regex.get("accepted_keys") or [])
        r_yield = regex["yield"] >= 3 and regex["yield"] >= lower_yield
        r_burden = burden_ok(regex, cur)
        r_recall = True if lower_recall <= 1 else regex["recall"] >= lower_recall - 1
        result["regex_meets_bar"] = (not r_veto) and r_yield and r_burden and r_recall
    return result


def _fmt(value: Any) -> str:
    if isinstance(value, float) and math.isinf(value):
        return "inf"
    if isinstance(value, float):
        return f"{value:.3f}"
    return str(value)


def _load_latest(latest_path: Path) -> tuple[dict, Path, list[str]]:
    latest = common.read_json(latest_path, {})
    if not isinstance(latest, dict) or latest.get("version") != 1:
        return {}, Path(""), ["judge/latest.json missing or wrong version"]
    problems = []
    if latest.get("guard") != "ok":
        problems.append("judge guard is not ok")
    run = latest.get("run")
    if not isinstance(run, str) or not run:
        return {}, Path(""), problems + ["latest run missing"]
    run_dir = Path(latest_path).parent / run
    for key, name in (("pool_sha256", "pool.json"), ("verdicts_sha256", "verdicts.json"),
                      ("arms_sha256", "arms.json")):
        path = run_dir / name
        if not path.is_file() or not isinstance(latest.get(key), str) or latest.get(key) != _sha(path):
            problems.append(f"{name} hash mismatch")
    return latest, run_dir, problems


def _valid_confirm(confirm: dict, latest: dict, pool_path: Path, verdicts_path: Path,
                   recall_path: Path) -> list[str]:
    problems = []
    if not isinstance(confirm, dict) or set(confirm) - {"prefill_sha256"} != CONFIRM_KEYS:
        return ["confirm.json keys do not match the approved shape"]
    if "prefill_sha256" in confirm:
        prefill_path = Path(recall_path).with_name("confirm-prefill.json")
        if not prefill_path.is_file() or confirm["prefill_sha256"] != _sha(prefill_path):
            problems.append("prefill_sha256 mismatch")
    if confirm.get("version") != 1:
        problems.append("confirm version")
    for key, path in (("pool_sha256", pool_path), ("verdicts_sha256", verdicts_path),
                      ("recall_sha256", recall_path)):
        if not isinstance(confirm.get(key), str) or confirm.get(key) != _sha(path):
            problems.append(f"{key} mismatch")
    if confirm.get("run") != latest.get("run"):
        problems.append("confirm run mismatch")
    if confirm.get("code_identity") != latest.get("code_identity"):
        problems.append("confirm code identity mismatch")
    recall = common.read_json(recall_path, {})
    facts = recall.get("facts") if isinstance(recall, dict) else None
    if not isinstance(facts, list) or len(facts) != RECALL_SIZE:
        problems.append("recall.json must have exactly 20 facts")
        return problems
    ids = {str(f.get("id")) for f in facts if isinstance(f, dict)}
    if len(ids) != RECALL_SIZE:
        problems.append("recall ids are missing or duplicated")
    candidates = confirm.get("candidates")
    if not isinstance(candidates, dict):
        problems.append("confirm candidates missing")
        return problems
    for key, value in candidates.items():
        if not isinstance(key, str) or not _confirmed(value):
            problems.append(f"candidate {key} has incomplete confirmation")
            continue
        for rid in value.get("recall") or []:
            if str(rid) not in ids:
                problems.append(f"candidate {key} names unknown recall id {rid}")
    if not isinstance(confirm.get("reject_sample"), list) or not isinstance(confirm.get("reject_wrong"), list):
        problems.append("reject sample/wrong shape")
    return problems



def build_report(c2_root: Path, arms: Iterable[str] = ARMS, out_path: Path | None = None,
                 confirm_path: Path | None = None, recall_path: Path | None = None,
                 latest_path: Path | None = None, exclusions_path: Path | None = None,
                 commit: str = "test", code_identity: str = "test") -> dict:
    c2_root = Path(c2_root)
    arms = list(arms)
    confirm_path = confirm_path or (c2_root / "confirm.json")
    recall_path = recall_path or (c2_root / "recall.json")
    latest_path = latest_path or (c2_root / "judge" / "latest.json")
    exclusions_path = exclusions_path or (c2_root / "exclusions.json")
    latest, run_dir, problems = _load_latest(latest_path)
    if not latest or not run_dir.is_dir():
        problems.append("judge latest/run unavailable")
    pool_path = run_dir / "pool.json"
    verdicts_path = run_dir / "verdicts.json"
    confirm = common.read_json(confirm_path, {})
    if not isinstance(confirm, dict):
        confirm = {}
    verdicts, unjudged, rejudged, judge = _judge_items(verdicts_path)
    recall = common.read_json(recall_path, {})
    recall_facts = recall.get("facts") if isinstance(recall, dict) else []
    recall_ids = {str(f.get("id")) for f in recall_facts if isinstance(f, dict)}
    ex = common.read_json(exclusions_path, {"skeys": {}})
    exclusions = ex.get("skeys") if isinstance(ex, dict) else {}
    exclusions = exclusions if isinstance(exclusions, dict) else {}
    derived: dict[str, dict] = {}
    for arm in arms:
        arm_path = common.arm_dir(c2_root, arm)
        meta = common.read_json(arm_path / "meta.json", {})
        if not isinstance(meta, dict):
            meta = {}
        pool = build_pool(arm_path, exclusions)
        derived[arm] = derive_arm(arm, pool, verdicts, unjudged, confirm, recall_ids, meta, rejudged, exclusions)
    judge_commit = latest.get("commit")
    judge_identity = latest.get("code_identity")
    if judge_identity != code_identity:
        problems.append("judge code identity mismatch")
    if latest and run_dir.is_dir():
        problems += _valid_confirm(confirm, latest, pool_path, verdicts_path, recall_path)
    try:
        pins = common.check_pins(c2_root, list(arms), code_identity=code_identity)
        if pins.get("recall_sha256") != _sha(recall_path):
            problems.append("pins recall mismatch")
    except common.C2Error as error:
        problems.append(f"pins: {error}")
    for arm, d in derived.items():
        if d.get("code_identity") != code_identity:
            problems.append(f"{arm} code identity mismatch")
        meta = common.read_json(common.arm_dir(c2_root, arm) / "meta.json", {})
        if isinstance(meta, dict) and meta.get("recompute_required"):
            problems.append(f"{arm} recompute required")
    if problems:
        if any("latest" in problem for problem in problems):
            reason = "missing-latest"
        elif any("pins" in problem for problem in problems):
            reason = "pin-mismatch"
        elif any("code identity" in problem for problem in problems):
            reason = "code-mismatch"
        elif any("commit" in problem for problem in problems):
            reason = "commit-mismatch"
        else:
            reason = "invalid-confirm"
        decision = {"verdict": "inconclusive", "reason": reason}
    else:
        decision = decide(derived, confirm)
    arms_file = common.read_json(run_dir / "arms.json", {})
    if isinstance(arms_file, dict) and isinstance(arms_file.get("current_identical"), bool):
        current_identical = arms_file["current_identical"]
    else:
        current_identical = ("current-a" in derived and "current-b" in derived
                             and _same(derived["current-a"], derived["current-b"]))
    report = {"arms": derived, "decision": decision, "recall_total": RECALL_SIZE,
              "current_identical": current_identical, "commit": commit,
              "code_identity": code_identity, "judge_commit": judge_commit,
              "judge_code_identity": judge_identity, "problems": problems,
              "judge_run": judge.get("run") if isinstance(judge, dict) else None}
    lines = ["# C2 capture retest", "", "Counts only; no candidate, turn or recall text.", ""]
    lines.append(f"- probe commit: {commit}")
    lines.append(f"- probe code identity: {code_identity}")
    lines.append(f"- judge commit: {judge_commit}")
    lines.append(f"- judge code identity: {judge_identity}")
    lines.append(f"- judge run: {report['judge_run']}")
    origins = {"model": 0, "model-edited": 0, "user": 0}
    for fact in recall_facts if isinstance(recall_facts, list) else []:
        origin = fact.get("origin", "user") if isinstance(fact, dict) else None
        if origin in origins:
            origins[origin] += 1
    report["recall_origins"] = origins
    lines.append("- recall facts by origin: " + ", ".join(f"{k} {v}" for k, v in origins.items()))
    candidates = confirm.get("candidates") if isinstance(confirm.get("candidates"), dict) else {}
    sources = {"model": 0, "user": 0}
    for value in candidates.values():
        source = value.get("source", "user") if isinstance(value, dict) else None
        if source in sources:
            sources[source] += 1
    report["confirm_sources"] = sources
    lines.append(f"- accept confirmations: model answer kept {sources['model']}, answered by the user {sources['user']}")
    if problems:
        lines.append("- confirmation validity: " + "; ".join(problems))
    lines.append("| arm | candidates | judged | unjudged | useful | yield | recall | precision | burden | complete | excluded chunks |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|---|")
    for arm in [a for a in ARMS if a in derived]:
        d = derived[arm]
        interval = d["precision_interval"]
        prec = _fmt(d["precision"])
        if interval:
            prec += f" [{interval[0]:.3f}, {interval[1]:.3f}]"
        lines.append(f"| {arm} | {d['candidates']} | {d['judged']} | {d['unjudged']} | {d['useful']} | "
                     f"{d['yield']} | {d['recall']}/{d['recall_total']} | {prec} | {_fmt(d['burden'])} | "
                     f"{int(d['complete'])} | {d['excluded_chunks']}/{d['seeded_chunks']} |")
    lines += ["", "## Other counts", ""]
    lines.append(f"- current-a/current-b identical: {int(report['current_identical'])}")
    lines.append("- T8 accepted records (F5): 5 (reported apart; not shown during labelling and not in the C2 judge pool)")
    for arm in [a for a in ARMS if a in derived]:
        d = derived[arm]
        filt = d["filter"]
        seeded = d["seeded"]
        users = int(filt.get("user_turns") or 0)
        dropped = int(filt.get("dropped") or 0)
        skipped_t = int(seeded.get("skipped_tkeys") or 0)
        allow_t = int(seeded.get("allowlist_tkeys") or 0)
        skipped_s = int(seeded.get("skipped_snapshots") or 0)
        seeded_s = len(seeded.get("skeys") or [])
        total_t = allow_t + skipped_t
        total_s = seeded_s + skipped_s
        excluded_n = len(d["excluded_skeys"])
        wrong, sample = d["wrong_reject"], d["reject_sample"]
        disagree, rejudged_n = d["judge_disagreement"]
        labels = ", ".join(f"{label} {count}" for label, count in d["reject_labels"].items()) or "none"
        lines.append(f"- {arm}: prompt sha256 {d['prompt_sha256']}; filter dropped {dropped}/{users} user turns; allowlist skipped {skipped_t}/{total_t} "
                     f"transcripts and {skipped_s}/{total_s} snapshots; excluded {excluded_n} snapshots "
                     f"({d['excluded_chunks']}/{d['seeded_chunks']} chunks); wrong rejects {wrong}/{sample}; "
                     f"judge disagreement {disagree}/{rejudged_n}; reject labels {labels}")
    lines += ["", "## Decision", "", f"- verdict: {decision['verdict']}", f"- reason: {decision['reason']}"]
    for key in ("safety_veto", "yield_ok", "burden_ok", "recall_ok", "lower_yield", "lower_recall", "regex_meets_bar"):
        if key in decision:
            lines.append(f"- {key}: {decision[key]}")
    if decision.get("regex_meets_bar") and "tight" in derived and "regex" in derived:
        t, r = derived["tight"], derived["regex"]
        lines.append(f"- regex vs tight: yield {r['yield']} vs {t['yield']}; recall {r['recall']} vs {t['recall']}; "
                     f"burden {_fmt(r['burden'])} vs {_fmt(t['burden'])}")
    text = "\n".join(lines) + "\n"
    if out_path is not None:
        out_path = Path(out_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text, encoding="utf-8")
    report["markdown"] = text
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="write the C2 count-only report")
    parser.add_argument("--c2-root", type=Path, default=common.C2_ROOT)
    parser.add_argument("--arms", nargs="*", default=list(ARMS), choices=ARMS)
    parser.add_argument("--out", type=Path, default=common.REPO / "logs" / "c2" / "report.md")
    parser.add_argument("--confirm", type=Path, default=None)
    parser.add_argument("--recall", type=Path, default=None)
    parser.add_argument("--latest", type=Path, default=None)
    parser.add_argument("--exclusions", type=Path, default=None)
    parser.add_argument("--skip-preconditions", action="store_true", help="tests only")
    args = parser.parse_args(argv)
    if args.skip_preconditions:
        prov = common.git_provenance(check=False)
    else:
        prov = common.preconditions(args.c2_root)
    report = build_report(args.c2_root, args.arms, args.out, args.confirm, args.recall,
                          args.latest, args.exclusions, commit=prov["commit"],
                          code_identity=prov["code_identity"])
    common.out(f"report: {args.out} verdict {report['decision']['verdict']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(common.top_level(lambda: main()))
