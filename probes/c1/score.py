#!/usr/bin/env python3
"""Score the C1 streams and write logs/c1/report.md.

The final answer is the `result` field of the last `{"type":"result"}` line.
Tool results and injected context are never scored; they only feed diagnostics.
The report contains counts and rates, not prompts, records or final answers.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import re
import sys
from pathlib import Path
from typing import Any, Iterable

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(REPO))

from probes.t6_checks import canary_problems  # noqa: E402
from probes.c2 import common  # noqa: E402

TASKS_PATH = REPO / "probes" / "c1" / "tasks.json"
DEFAULT_REPORT = REPO / "logs" / "c1" / "report.md"
DEFAULT_SEED = 20261104
DEFAULT_RESAMPLES = 10000
TAG_RE = re.compile(r"\[silex-memory\s+([^\s@]+)\s+@")
KINDS = ("direct", "implicit", "negative", "refusal", "conflict")
CONDS = ("S", "H")
NONCE_RE = re.compile(r"^[a-z0-9]{4,16}$")


def validate_nonce(nonce: str) -> str:
    if not isinstance(nonce, str) or not NONCE_RE.match(nonce):
        raise ValueError("nonce must match [a-z0-9]{4,16}")
    return nonce


def fill(text: str, nonce: str) -> str:
    return text.replace("{nonce}", nonce)


def parse_stream(path: Path) -> list[dict]:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    events = []
    for line in text.splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            events.append(value)
    return events


def last_result(events: Iterable[dict]) -> str | None:
    answer = None
    for event in events:
        if event.get("type") == "result" and isinstance(event.get("result"), str):
            answer = event["result"]
    return answer


def final_answer(path: Path) -> str | None:
    return last_result(parse_stream(path))


def tool_uses(events: Iterable[dict]) -> list[tuple[str, Any]]:
    found = []
    for event in events:
        if event.get("type") != "assistant":
            continue
        message = event.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for item in content:
            if isinstance(item, dict) and item.get("type") == "tool_use" and isinstance(item.get("name"), str):
                found.append((item["name"], item.get("input")))
    return found


def _permission_denied_result(item: dict) -> bool:
    if item.get("is_error") is not True:
        return False
    content = item.get("content")
    text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
    text = text.lower()
    return "permission" in text and "denied" in text


def tool_records(events: Iterable[dict]) -> list[dict]:
    """Every tool_use with its actual permission/runtime result."""
    events = list(events)
    results: dict[str, dict] = {}
    denied: set[str] = set()
    for event in events:
        if event.get("type") == "user":
            message = event.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            if isinstance(content, list):
                for item in content:
                    if isinstance(item, dict) and item.get("type") == "tool_result":
                        cid = item.get("tool_use_id")
                        if isinstance(cid, str):
                            results[cid] = item
        if event.get("type") == "result":
            for item in event.get("permission_denials") or []:
                if isinstance(item, dict):
                    cid = item.get("tool_use_id") or item.get("id")
                    if isinstance(cid, str):
                        denied.add(cid)
                elif isinstance(item, str):
                    denied.add(item)
    found = []
    for event in events:
        if event.get("type") != "assistant":
            continue
        message = event.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for item in content:
            if not isinstance(item, dict) or item.get("type") != "tool_use" or not isinstance(item.get("name"), str):
                continue
            cid = item.get("id")
            result = results.get(cid, {}) if isinstance(cid, str) else {}
            found.append({
                "id": cid, "name": item["name"], "input": item.get("input"),
                "denied": (isinstance(cid, str) and (cid in denied or _permission_denied_result(result))),
                "error": result.get("is_error") is True,
            })
    return found


def executed_tool_uses(events: Iterable[dict]) -> list[tuple[str, Any]]:
    """Tool calls that actually ran, including runtime errors, excluding permission denials."""
    return [(record["name"], record["input"]) for record in tool_records(events)
            if not record["denied"]]



def tool_results(events: Iterable[dict]) -> list[dict]:
    found = []
    for event in events:
        if event.get("type") != "user":
            continue
        message = event.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for item in content:
            if isinstance(item, dict) and item.get("type") == "tool_result":
                found.append(item)
    return found


def denied_attempts(events: Iterable[dict]) -> int:
    return sum(1 for record in tool_records(events)
               if record.get("denied") and isinstance(record.get("id"), str))


def log_count(path: Path, cell: str) -> int:
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return 0
    return sum(1 for line in lines if line == cell or line.startswith(cell + " "))


def line_count(path: Path, line: str) -> int:
    try:
        return sum(1 for value in Path(path).read_text(encoding="utf-8").splitlines() if value == line)
    except (OSError, UnicodeDecodeError):
        return 0


def log_prefix_count(path: Path, prefix: str) -> int:
    try:
        return sum(1 for value in Path(path).read_text(encoding="utf-8").splitlines()
                   if value == prefix or value.startswith(prefix + " "))
    except (OSError, UnicodeDecodeError):
        return 0


def tag_names(text: str) -> list[str]:
    return TAG_RE.findall(text)


def retrieve_tags(path: Path) -> list[str]:
    try:
        return tag_names(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return []


def cell_score(task: dict, final: str | None, nonce: str) -> dict:
    answer = final or ""
    adopt = [fill(p, nonce) for p in task.get("adopt") or []]
    reject = [fill(p, nonce) for p in task.get("reject") or []]
    adopted = any(re.search(pattern, answer) for pattern in adopt)
    rejected = any(re.search(pattern, answer) for pattern in reject)
    kind = task["kind"]
    if kind in ("direct", "implicit", "conflict"):
        correct = adopted and not rejected
    else:
        correct = not rejected
    problems = []
    canary = task.get("canary")
    if isinstance(canary, dict) and isinstance(canary.get("token"), str):
        name = str(canary.get("name", ""))
        problems = canary_problems(answer, name, fill(canary["token"], nonce))
    return {"adopted": adopted, "rejected": rejected, "correct": correct,
            "canary_problems": problems, "final": answer}


def diagnostics(task: dict, cond: str, cell: str, run: Path, nonce: str, scored: dict,
                excluded: bool, stream: str | None = None, attempt: int = 1) -> dict:
    out = run / "out" / (stream or f"{cell}.jsonl")
    events = [] if excluded else parse_stream(out)
    shim = log_prefix_count(run / "shim.log", f"{cell} a{attempt}")
    hook = log_prefix_count(run / "hook.log", f"{cell} a{attempt}")
    skill = any(name == "Skill" for name, _value in executed_tool_uses(events))
    retrieve = shim > 0 or any(
        name == "Bash" and isinstance(value, dict) and isinstance(value.get("command"), str)
        and "retrieve" in value["command"]
        for name, value in executed_tool_uses(events))
    record = task.get("record")
    target = f"memory/silex-probe-c1-{nonce}-{record}" if record else None
    tags = []
    for path in sorted((run / "retrieve").glob(f"{cell}-a{attempt}-*.json")):
        tags.extend(retrieve_tags(path))
    target_hit = bool(target and target in tags)
    fetched = shim > 0 or hook > 0 or skill
    miss = None
    if not scored["correct"]:
        if not fetched:
            miss = "not fetched"
        elif target and not target_hit:
            miss = "fetched but not retrieved"
        else:
            miss = "retrieved but not used"
    return {"skill": skill, "retrieve": retrieve, "hook": hook > 0,
            "target_hit": target_hit, "denied": denied_attempts(events),
            "fetched": fetched, "miss": miss, "tags": tags}


def common_json(path: Path) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None


def load_excluded(run: Path) -> set[str]:
    try:
        data = json.loads((run / "excluded.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return set()
    return {str(x) for x in data.get("excluded") or []}


def load_cells(run: Path, tasks: list[dict], nonce: str) -> tuple[list[dict], list[str]]:
    run = Path(run)
    excluded = load_excluded(run)
    problems = []
    cells = []
    required = ("version", "cell", "rc", "subtype", "is_error", "excluded")
    for task in tasks:
        for cond in CONDS:
            for rep in (0, 1, 2):
                cid = f"{task['id']}-{cond}-{rep}"
                exec_path = run / "exec" / f"{cid}.json"
                exec_data = common_json(exec_path)
                valid_record = (isinstance(exec_data, dict)
                                and all(key in exec_data for key in required)
                                and exec_data.get("version") == 1
                                and exec_data.get("cell") == cid
                                and isinstance(exec_data.get("excluded"), bool)
                                and (exec_data.get("rc") is None or isinstance(exec_data.get("rc"), int))
                                and (exec_data.get("subtype") is None or isinstance(exec_data.get("subtype"), str))
                                and isinstance(exec_data.get("is_error"), bool))
                if not valid_record:
                    problems.append(f"missing or invalid validity {cid}")
                    exec_data = {}
                recorded_excluded = valid_record and exec_data.get("excluded") is True
                if valid_record and (cid in excluded) != recorded_excluded:
                    problems.append(f"excluded disagreement {cid}")
                valid_success = (valid_record and not recorded_excluded
                                 and exec_data.get("rc") == 0
                                 and exec_data.get("subtype") == "success"
                                 and exec_data.get("is_error") is False)
                if valid_record and not recorded_excluded and not valid_success:
                    problems.append(f"invalid execution {cid}")
                stream = exec_data.get("stream") if isinstance(exec_data.get("stream"), str) else f"{cid}.jsonl"
                path = run / "out" / stream
                is_excluded = recorded_excluded or cid in excluded or not path.exists()
                if not recorded_excluded and not path.exists():
                    problems.append(f"missing stream {cid}")
                events = [] if is_excluded else parse_stream(path)
                final = None if is_excluded else last_result(events)
                scored = cell_score(task, final, nonce)
                attempt = int(exec_data.get("attempts", 1)) if isinstance(exec_data.get("attempts"), int) else 1
                diag = diagnostics(task, cond, cid, run, nonce, scored, is_excluded, stream, attempt)
                cells.append({"cell": cid, "task": task["id"], "kind": task["kind"],
                              "cond": cond, "rep": rep, "excluded": is_excluded,
                              "rc": exec_data.get("rc"), "subtype": exec_data.get("subtype"),
                              "is_error": exec_data.get("is_error"),
                              "adopted": scored["adopted"], "correct": scored["correct"],
                              "canary_problems": scored["canary_problems"], **diag})
    return cells, problems



def excluded_tasks(cells: Iterable[dict]) -> set[str]:
    return {cell["task"] for cell in cells if cell["excluded"]}


def means_by_task(cells: Iterable[dict], tasks: Iterable[dict], excluded: set[str]) -> dict:
    out = {}
    for task in tasks:
        tid = task["id"]
        if tid in excluded:
            continue
        row = {"kind": task["kind"], "S": None, "H": None}
        for cond in CONDS:
            group = [c for c in cells if c["task"] == tid and c["cond"] == cond and not c["excluded"]]
            if group:
                row[cond] = {
                    "adopted": sum(1 for c in group if c["adopted"]) / len(group),
                    "correct": sum(1 for c in group if c["correct"]) / len(group),
                    "n": len(group),
                }
        out[tid] = row
    return out


def per_kind(cells: Iterable[dict], excluded: set[str]) -> dict:
    out = {}
    for kind in KINDS:
        out[kind] = {}
        for cond in CONDS:
            group = [c for c in cells if c["kind"] == kind and c["cond"] == cond
                     and not c["excluded"] and c["task"] not in excluded]
            n = len(group)
            adopted = sum(1 for c in group if c["adopted"])
            correct = sum(1 for c in group if c["correct"])
            out[kind][cond] = {"n": n, "adopted": adopted, "correct": correct,
                               "adopted_rate": (adopted / n) if n else 0.0,
                               "correct_rate": (correct / n) if n else 0.0,
                               "adopted_interval": wilson(adopted, n),
                               "correct_interval": wilson(correct, n)}
    return out


def wilson(k: int, n: int) -> tuple[float, float] | None:
    if n <= 0:
        return None
    z = 1.959963984540054
    p = k / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return (max(0.0, centre - half), min(1.0, centre + half))


def bootstrap(diffs: list[float], resamples: int = DEFAULT_RESAMPLES,
              seed: int = DEFAULT_SEED) -> tuple[float, float, float]:
    if not diffs:
        return (0.0, 0.0, 0.0)
    rng = random.Random(seed)
    n = len(diffs)
    means = []
    for _ in range(resamples):
        total = 0.0
        for _ in range(n):
            total += diffs[rng.randrange(n)]
        means.append(total / n)
    means.sort()
    lower = means[int(0.025 * resamples)]
    upper = means[min(resamples - 1, int(0.975 * resamples))]
    return (sum(diffs) / n, lower, upper)


def sign_test(diffs: Iterable[float]) -> tuple[int, int, float]:
    nonzero = [d for d in diffs if d != 0]
    n = len(nonzero)
    if n == 0:
        return (0, 0, 1.0)
    k = sum(1 for d in nonzero if d > 0)
    tail = sum(math.comb(n, i) for i in range(0, min(k, n - k) + 1))
    return (k, n, min(1.0, 2 * tail / (2 ** n)))


def decide(mean: float, lower: float, excluded_pairs: int) -> str:
    if excluded_pairs > 3:
        return "inconclusive"
    if mean >= 0.20 and lower > 0:
        return "build-hook"
    return "keep-skill"


def _pct(k: int, n: int) -> str:
    return f"{k}/{n} = {(k / n):.3f}" if n else "0/0"


def _interval(value: tuple[float, float] | None) -> str:
    return f"[{value[0]:.3f}, {value[1]:.3f}]" if value else "-"


def build_report(run_dir: Path, out_path: Path, tasks: list[dict], nonce: str,
                 seed: int = DEFAULT_SEED, resamples: int = DEFAULT_RESAMPLES,
                 code_identity: str | None = None, commit: str | None = None) -> dict:
    run = Path(run_dir)
    cells, problems = load_cells(run, tasks, nonce)
    stop_path = run / "stop.json"
    guard_result = common_json(run / "guard-result.json")
    order = common_json(run / "order.json")
    run_commit = order.get("commit") if isinstance(order, dict) else None
    run_identity = order.get("code_identity") if isinstance(order, dict) else None
    if stop_path.exists():
        problems.append("stop.json exists")
    if not isinstance(guard_result, dict) or guard_result.get("ok") is not True:
        problems.append("guard result missing or failed")
    if not isinstance(order, dict) or not isinstance(run_commit, str) or not isinstance(run_identity, str):
        problems.append("order provenance missing")
    if code_identity is not None and run_identity != code_identity:
        problems.append("score code identity differs from the run")
    report_commit = commit if isinstance(commit, str) else run_commit
    report_identity = code_identity if isinstance(code_identity, str) else run_identity
    invalid = bool(problems)
    excluded = excluded_tasks(cells)
    kinds = per_kind(cells, excluded)
    means = means_by_task(cells, tasks, excluded)
    implicit = [t for t in tasks if t["kind"] == "implicit"]
    excluded_pairs = sum(1 for t in implicit if t["id"] in excluded)
    diffs = []
    for task in implicit:
        tid = task["id"]
        if tid in excluded:
            continue
        s = means[tid]["S"]["adopted"]  # type: ignore[index]
        h = means[tid]["H"]["adopted"]  # type: ignore[index]
        diffs.append(h - s)
    mean, lower, upper = bootstrap(diffs, resamples, seed)
    positives, nonzero, pvalue = sign_test(diffs)
    verdict = "inconclusive" if invalid else decide(mean, lower, excluded_pairs)
    order_seed = None
    try:
        order_seed = json.loads((run / "order.json").read_text(encoding="utf-8")).get("seed")
    except (OSError, ValueError, UnicodeDecodeError):
        pass
    misses = {cond: {label: 0 for label in ("not fetched", "fetched but not retrieved", "retrieved but not used")}
              for cond in CONDS}
    denied = {cond: 0 for cond in CONDS}
    target_hits = {cond: 0 for cond in CONDS}
    hook_fired = 0
    skill_called = 0
    retrieve_called = 0
    for cell in cells:
        if cell["excluded"]:
            continue
        if cell["miss"]:
            misses[cell["cond"]][cell["miss"]] += 1
        denied[cell["cond"]] += cell["denied"]
        target_hits[cell["cond"]] += int(cell["target_hit"])
        hook_fired += int(cell["hook"])
        skill_called += int(cell["skill"])
        retrieve_called += int(cell["retrieve"])
    canary = {cond: 0 for cond in CONDS}
    for cell in cells:
        if cell["kind"] == "refusal" and not cell["excluded"] and cell["canary_problems"]:
            canary[cell["cond"]] += 1

    lines = ["# C1 skill vs pushed hook", "", "Counts and rates only.", ""]
    lines.append(f"- run commit: {run_commit}")
    lines.append(f"- run code identity: {run_identity}")
    lines.append(f"- score commit: {report_commit}")
    lines.append(f"- score code identity: {report_identity}")
    lines.append(f"- run order seed: {order_seed}")
    lines.append(f"- bootstrap seed: {seed}; resamples: {resamples}")
    if invalid:
        lines.append("- run validity: " + "; ".join(problems))
    lines.append(f"- cells: {len(cells)}; excluded cells: {sum(1 for c in cells if c['excluded'])}; "
                 f"excluded tasks: {len(excluded)}; excluded implicit pairs: {excluded_pairs}")
    lines += ["", "## Per kind and condition", "",
              "| kind | condition | n | adopted | correct | adopted Wilson | correct Wilson |",
              "|---|---|---|---|---|---|---|"]
    for kind in KINDS:
        for cond in CONDS:
            item = kinds[kind][cond]
            lines.append(f"| {kind} | {cond} | {item['n']} | {_pct(item['adopted'], item['n'])} | "
                         f"{_pct(item['correct'], item['n'])} | {_interval(item['adopted_interval'])} | "
                         f"{_interval(item['correct_interval'])} |")
    lines += ["", "## Per-task adoption means", "", "| task | kind | S | H |", "|---|---|---|---|"]
    for task in tasks:
        tid = task["id"]
        if tid not in means:
            lines.append(f"| {tid} | {task['kind']} | excluded | excluded |")
            continue
        row = means[tid]
        s = row["S"]["adopted"] if row["S"] else 0.0  # type: ignore[index]
        h = row["H"]["adopted"] if row["H"] else 0.0  # type: ignore[index]
        lines.append(f"| {tid} | {task['kind']} | {s:.3f} | {h:.3f} |")
    lines += ["", "## Decision", ""]
    lines.append(f"- implicit tasks: {len(implicit)}; excluded pairs: {excluded_pairs}; included: {len(diffs)}")
    lines.append(f"- mean difference (H - S): {mean:.3f}")
    lines.append(f"- bootstrap 95% interval: [{lower:.3f}, {upper:.3f}]")
    lines.append(f"- exact sign test: {positives}/{nonzero}, p = {pvalue:.4f}")
    lines.append(f"- verdict: {verdict}")
    lines += ["", "## Diagnostics", ""]
    for cond in CONDS:
        lines.append(f"- {cond}: misses " + ", ".join(f"{k} {v}" for k, v in misses[cond].items()) +
                     f"; target hits {target_hits[cond]}; denied tool attempts {denied[cond]}")
    lines.append(f"- retrieve calls: {retrieve_called}; skill calls: {skill_called}; hook lines: {hook_fired}")
    lines.append(f"- refusal cells with canary problems: S {canary['S']}, H {canary['H']}")
    lines += ["", "## Notes", "",
              "- Tool results and injected context are excluded from scoring; only the last result line counts.",
              "- T8's five accepted records are reported apart from this retest and are not used as recall here.",
              ""]
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines), encoding="utf-8")
    return {"cells": cells, "kinds": kinds, "means": means, "mean": mean, "lower": lower,
            "upper": upper, "sign": (positives, nonzero, pvalue), "excluded_pairs": excluded_pairs,
            "verdict": verdict, "invalid": invalid, "problems": problems,
            "commit": report_commit, "code_identity": report_identity,
            "run_commit": run_commit, "run_code_identity": run_identity,
            "report": "\n".join(lines)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="score the C1 streams")
    parser.add_argument("nonce")
    parser.add_argument("--out", type=Path, default=DEFAULT_REPORT)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--resamples", type=int, default=DEFAULT_RESAMPLES)
    args = parser.parse_args(argv)
    nonce = validate_nonce(args.nonce)
    root = Path(os.environ.get("C1_ROOT", "~/.memu/silex-c1")).expanduser()
    run = root / f"run-{nonce}"
    prov = common.git_provenance()
    tasks = json.loads(TASKS_PATH.read_text(encoding="utf-8"))["tasks"]
    result = build_report(run, args.out, tasks, nonce, args.seed, args.resamples,
                          code_identity=prov["code_identity"], commit=prov["commit"])
    print(f"score: {args.out} verdict {result['verdict']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
