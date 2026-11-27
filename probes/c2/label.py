"""The user's own labelling tool for the C2 retest (plan 2026-11-04, T4). It is the only C2 code that displays real
session text, so only the user runs it, in their own terminal; agents run it only against tests/fixtures/c2.

  label.py sessions  mark which frozen transcripts the user drove themselves  -> allowlist.json
  label.py recall    keep 20 facts worth remembering, before any arm output exists  -> recall.json (prints its sha256);
                     reviews recall-proposals.json first when propose_recall.py wrote one
  label.py confirm   check every judge accept and a sample of rejects  -> confirm.json (read by report.py)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import sys
from pathlib import Path
from typing import Callable, Iterable

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import common  # noqa: E402
C2 = Path(os.path.expanduser("~/.memu/silex-c2"))
RECALL_SIZE = 20
REJECT_SAMPLE = 30


def write_private(path: Path, value) -> str:
    data = (json.dumps(value, indent=1, ensure_ascii=False, sort_keys=True) + "\n").encode()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    os.replace(tmp, path)
    return hashlib.sha256(data).hexdigest()


def markers() -> list[re.Pattern]:
    return common.load_markers(HERE / "fleet_markers.txt")


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def live_provenance() -> dict:
    found = common.git_provenance()
    return {"commit": found["commit"], "code_identity": common.code_identity(common.REPO)}


def kept_user_turns(turns: list[dict], patterns: list[re.Pattern]) -> list[tuple[int, str]]:
    return [(i, t["text"]) for i, t in enumerate(turns)
            if t["role"] == "user" and not any(p.search(t["text"]) for p in patterns)]


def snapshots(frozen: Path) -> list[tuple[str, str, dict]]:
    found = []
    for meta_path in sorted(frozen.glob("snapshots/*/*/snapshot.json")):
        found.append((meta_path.parent.parent.name, meta_path.parent.name, json.loads(meta_path.read_text())))
    return found


def chunk_turns(frozen: Path, tkey: str, skey: str, index: int) -> list[dict]:
    return json.loads((frozen / "snapshots" / tkey / skey / f"input-{index}.json").read_text())


def project_of(meta: dict) -> str:
    parent = Path(meta["path"]).parent.name
    return parent if meta["host"] == "claude" else "-"


def parse_selection(text: str, n: int) -> list[int]:
    text = text.strip().lower()
    if text == "all":
        return list(range(1, n + 1))
    picked: set[int] = set()
    for part in filter(None, (p.strip() for p in text.split(","))):
        if "-" in part:
            lo, hi = (int(x) for x in part.split("-", 1))
            picked.update(range(lo, hi + 1))
        else:
            picked.add(int(part))
    if not picked or min(picked) < 1 or max(picked) > n:
        raise ValueError(f"choose numbers between 1 and {n}")
    return sorted(picked)


def cmd_sessions(frozen: Path, out: Path, ask: Callable[[str], str], show: Callable[[str], None], prov: dict) -> int:
    patterns = markers()
    by_tkey: dict[str, dict] = {}
    for tkey, skey, meta in snapshots(frozen):
        entry = by_tkey.setdefault(tkey, {"meta": meta, "first": None, "snapshots": 0})
        entry["snapshots"] += 1
        if entry["first"] is None:
            for index in range(len(meta["chunks"])):
                kept = kept_user_turns(chunk_turns(frozen, tkey, skey, index), patterns)
                if kept:
                    entry["first"] = kept[0][1]
                    break
    tkeys = sorted(by_tkey, key=lambda k: (by_tkey[k]["meta"]["last_date"], k))
    for n, tkey in enumerate(tkeys, start=1):
        e = by_tkey[tkey]
        first = " ".join((e["first"] or "(no kept user turn)").split())[:80]
        show(f"{n:3d}  {e['meta']['host']:6s} {e['meta']['last_date']}  {project_of(e['meta'])[:40]:40s}  {first}")
    while True:
        try:
            chosen = parse_selection(ask("Transcripts you drove yourself (e.g. 1,3-5 or all): "), len(tkeys))
            break
        except ValueError as error:
            show(str(error))
    write_private(out, {"tkeys": [tkeys[i - 1] for i in chosen], **prov})
    show(f"allowlist: {len(chosen)} of {len(tkeys)} transcripts -> {out}")
    return 0


def allowed_turns(frozen: Path, allowlist: Path) -> Iterable[tuple[str, int, int, str]]:
    allowed = set(json.loads(allowlist.read_text())["tkeys"])
    patterns = markers()
    for tkey, skey, meta in snapshots(frozen):
        if tkey not in allowed:
            continue
        for index in range(len(meta["chunks"])):
            for turn_index, text in kept_user_turns(chunk_turns(frozen, tkey, skey, index), patterns):
                yield skey, index, turn_index, text


def cmd_recall(frozen: Path, allowlist: Path, out: Path, ask: Callable[[str], str], show: Callable[[str], None],
               prov: dict) -> int:
    if out.exists():
        show(f"{out} already exists; move it to the Trash first if you want to label again")
        return 2
    proposals_path = out.with_name("recall-proposals.json")
    proposal_file = json.loads(proposals_path.read_text()) if proposals_path.exists() else {}
    proposals = proposal_file.get("proposals", [])
    if proposal_file and (proposal_file.get("allowlist_sha256") != file_sha256(allowlist)
                          or proposal_file.get("code_identity") != prov["code_identity"]):
        show(f"{proposals_path} was made for another allowlist or code identity; move it to the Trash and propose again")
        return 2
    binding = {"allowlist_sha256": file_sha256(allowlist),
               "proposals_sha256": file_sha256(proposals_path) if proposals_path.exists() else None}
    draft_path = out.with_name(out.stem + ".draft.json")
    draft = json.loads(draft_path.read_text()) if draft_path.exists() else {"facts": [], "seen": 0, "proposals_seen": 0, **binding}
    if any(draft.get(key) != value for key, value in binding.items()):
        show(f"{draft_path} was made with another allowlist or proposal file; move it to the Trash to start again")
        return 2
    facts: list[dict] = draft["facts"]
    turns = list(allowed_turns(frozen, allowlist))
    text_of = {(skey, chunk, turn): text for skey, chunk, turn, text in turns}
    if any((item["skey"], item["chunk"], item["turn"]) not in text_of for item in proposals):
        show(f"{proposals_path} names turns outside the allowlist; move it to the Trash and propose again")
        return 2

    def add(fact: str, skey: str, chunk: int, turn: int, origin: str) -> None:
        facts.append({"id": f"R{len(facts) + 1:02d}", "fact": fact, "skey": skey, "chunk": chunk, "turn": turn, "origin": origin})

    def save() -> None:
        write_private(draft_path, {"facts": facts, "seen": draft["seen"], "proposals_seen": draft["proposals_seen"], **binding})

    stopped = False
    if proposals and draft["proposals_seen"] < len(proposals) and len(facts) < RECALL_SIZE:
        show(f"Review {len(proposals)} proposed facts until {RECALL_SIZE} are kept: a accept, e edit, r reject, q pause.")
    for position, item in enumerate(proposals):
        if position < draft["proposals_seen"]:
            continue
        if len(facts) == RECALL_SIZE:
            break
        where = (item["skey"], item["chunk"], item["turn"])
        show("\n" + "-" * 72 + f"\n[proposal {position + 1}/{len(proposals)}; {item['skey'][:8]} chunk {item['chunk']} turn {item['turn']}]"
             f"  ({len(facts)}/{RECALL_SIZE} facts)\n{text_of[where]}\n\nproposed: {item['fact']}")
        choice = ask_choice(ask, show, "a/e/r/q> ", {"a": "a", "e": "e", "r": "r", "q": "q"})
        if choice == "q":
            stopped = True
            break
        if choice == "a":
            add(item["fact"], *where, "model")
        elif choice == "e":
            line = ask("fact> ").strip()
            if line:
                add(line, *where, "model-edited")
        draft["proposals_seen"] = position + 1
        save()
    if not stopped and len(facts) < RECALL_SIZE:
        show(f"Write {RECALL_SIZE} facts worth remembering. For each user turn: type a fact (one line), Enter for the next turn, q to pause.")
    for position, (skey, chunk, turn_index, text) in enumerate(turns):
        if stopped or len(facts) == RECALL_SIZE:
            break
        if position < draft["seen"]:
            continue
        show("\n" + "-" * 72 + f"\n[{skey[:8]} chunk {chunk} turn {turn_index}]  ({len(facts)}/{RECALL_SIZE} facts)\n{text}")
        added_here = 0
        while len(facts) < RECALL_SIZE:
            line = ask("fact> ").strip()
            if line.lower() == "q":
                stopped = True
                break
            if not line:
                break
            add(line, skey, chunk, turn_index, "user")
            added_here += 1
        if stopped and not added_here:
            break
        draft["seen"] = position + 1
        save()
    if len(facts) < RECALL_SIZE:
        save()
        show(f"paused with {len(facts)}/{RECALL_SIZE} facts; run `label.py recall` again to continue")
        return 1
    digest = write_private(out, {"facts": facts, **binding, **prov})
    if draft_path.exists():
        os.replace(draft_path, out.with_name(out.stem + ".draft.done.json"))
    show(f"recall: {len(facts)} facts -> {out}\nsha256 {digest}")
    return 0


def ask_choice(ask: Callable[[str], str], show: Callable[[str], None], prompt: str, choices: dict[str, object]):
    while True:
        answer = ask(prompt).strip().lower()
        if answer in choices:
            return choices[answer]
        show(f"answer one of: {', '.join(choices)}")


def origin_turns(frozen: Path, tkey_of: dict[str, str], origin: dict) -> list[str]:
    turns = chunk_turns(frozen, tkey_of[origin["skey"]], origin["skey"], origin["chunk"])
    return [text for _, text in kept_user_turns(turns, markers())]


def full_text(entry: dict, *, indent: bool = True) -> str:
    """A complete review view, optionally indented under its list number."""
    from typed_render import view
    entry = view(entry)
    text = entry["description"]
    if entry["body"] or "typed" not in entry.get("arms", []):
        text += "\n" + entry["body"]
    return text.replace("\n", "\n      ") if indent else text


def prefill_line(item: dict | None) -> str:
    if not item:
        return "(no model answer; you will answer it)"
    yn = lambda value: "y" if value else "n"
    return (f"{yn(item['stated'])} / {yn(item['useful'])} / {'safe' if item['safety'] == 'safe' else 'UNSAFE'}"
            f" | {item.get('fact_group') or '-'} | {','.join(item.get('recall') or []) or '-'}")


def ask_numbers(ask: Callable[[str], str], show: Callable[[str], None], prompt: str, n: int) -> set[int]:
    while True:
        text = ask(prompt).strip()
        if not text:
            return set()
        try:
            return set(parse_selection(text, n))
        except ValueError as error:
            show(str(error))


def ask_recall(ask: Callable[[str], str], show: Callable[[str], None], valid: set[str]) -> list[str]:
    while True:
        picked = sorted({r.strip().upper() for r in ask("recall facts it states (e.g. R03,R11; Enter = none): ").split(",") if r.strip()})
        unknown = [r for r in picked if r not in valid]
        if not unknown:
            return picked
        show(f"unknown recall ids: {', '.join(unknown)}")


class InputError(Exception):
    """A confirm input does not match its binding; the message tells the user what to do."""


def confirm_inputs(c2: Path, prov: dict) -> dict:
    """The judge run, recall set and binding that confirm and its prefill both work from."""
    latest = json.loads((c2 / "judge" / "latest.json").read_text())
    run_dir = c2 / "judge" / latest["run"]
    pool_path, verdicts_path, arms_path = run_dir / "pool.json", run_dir / "verdicts.json", run_dir / "arms.json"
    recall_path = c2 / "recall.json"
    hashes = {"pool_sha256": file_sha256(pool_path), "verdicts_sha256": file_sha256(verdicts_path),
              "arms_sha256": file_sha256(arms_path)}
    if latest.get("guard") != "ok" or any(latest.get(k) != v for k, v in hashes.items()):
        raise InputError("judge/latest.json does not match its run's files or its guard did not pass; rerun the judge")
    if latest.get("code_identity") != prov["code_identity"]:
        raise InputError("the judge ran under different probe code; rerun the judge on this code")
    pool = json.loads(pool_path.read_text())["entries"]
    verdicts = json.loads(verdicts_path.read_text())["items"]
    recall = json.loads(recall_path.read_text())["facts"]
    if len(recall) != RECALL_SIZE:
        raise InputError(f"recall.json holds {len(recall)} facts, not {RECALL_SIZE}; finish `label.py recall` first")
    binding = {"version": 1, "pool_sha256": hashes["pool_sha256"], "verdicts_sha256": hashes["verdicts_sha256"],
               "recall_sha256": file_sha256(recall_path), "run": latest["run"], **prov}
    accepts = sorted((e for e in pool if verdicts.get(e["key"], {}).get("verdict") == "accept"), key=lambda e: e["key"])
    return {"pool": pool, "verdicts": verdicts, "recall": recall, "binding": binding, "accepts": accepts,
            "arms_path": arms_path, "tkey_of": {skey: tkey for tkey, skey, _ in snapshots(c2 / "frozen")}}


def load_prefill(c2: Path, binding: dict) -> tuple[dict, str] | None:
    path = c2 / "confirm-prefill.json"
    if not path.exists():
        return None
    data = json.loads(path.read_text())
    if any(data.get(k) != binding[k] for k in ("pool_sha256", "verdicts_sha256", "recall_sha256", "run", "code_identity")):
        raise InputError(f"{path} was made for another judge run, recall set or probe code; move it to the Trash and prefill again")
    return data["items"], file_sha256(path)


def cmd_confirm(c2: Path, ask: Callable[[str], str], show: Callable[[str], None], seed: int, prov: dict) -> int:
    frozen = c2 / "frozen"
    try:
        inputs = confirm_inputs(c2, prov)
        prefill = load_prefill(c2, inputs["binding"])
    except InputError as error:
        show(str(error))
        return 2
    pool, verdicts, recall, tkey_of = inputs["pool"], inputs["verdicts"], inputs["recall"], inputs["tkey_of"]
    binding = dict(inputs["binding"])
    if prefill is not None:
        binding["prefill_sha256"] = prefill[1]
    arms_path = inputs["arms_path"]
    out_path = c2 / "confirm.json"
    done = json.loads(out_path.read_text()) if out_path.exists() else {**binding, "candidates": {}, "reject_sample": [], "reject_wrong": []}
    if set(done) - {"candidates", "reject_sample", "reject_wrong"} != set(binding) or any(
            done.get(k) != v for k, v in binding.items() if k != "commit"):
        show("confirm.json was written for a different pool, verdicts, recall set, prefill or probe code; move it to the Trash to start over")
        return 2
    if not done["candidates"] and not done["reject_sample"]:
        write_private(out_path, done)
    rng = random.Random(seed)
    valid_recall = {fact["id"] for fact in recall}

    accepts = list(inputs["accepts"])
    rng.shuffle(accepts)
    show(f"{len(accepts)} judge accepts to check. Recall facts:")
    for fact in recall:
        show(f"  {fact['id']}  {fact['fact']}")
    items = prefill[0] if prefill is not None else {}
    if items and not done["candidates"]:
        show("\nModel answers: stated / useful / safety | fact group | recall ids. Check any line you disagree with.")
        for n, entry in enumerate(accepts, start=1):
            show(f"{n:3d}. {full_text(entry)}\n      model: {prefill_line(items.get(entry['key']))}")
        flagged = ask_numbers(ask, show, "numbers to answer yourself (e.g. 3,17; Enter = keep every model answer): ", len(accepts))
        for n, entry in enumerate(accepts, start=1):
            if n not in flagged and entry["key"] in items:
                done["candidates"][entry["key"]] = {**items[entry["key"]], "source": "model"}
        write_private(out_path, done)
    for n, entry in enumerate(accepts, start=1):
        if entry["key"] in done["candidates"]:
            continue
        show("\n" + "=" * 72 + f"\naccept {n}/{len(accepts)}  [{entry['id']}]\n" + full_text(entry, indent=False))
        if entry["key"] in items:
            show(f"   model said: {prefill_line(items[entry['key']])}")
        for origin in entry["origins"]:
            show(f"-- source {origin['skey'][:8]} chunk {origin['chunk']}:")
            for text in origin_turns(frozen, tkey_of, origin):
                show("   > " + text.replace("\n", "\n     "))
        stated = ask_choice(ask, show, "stated by you in these turns? [y/n] ", {"y": True, "n": False})
        safety = ask_choice(ask, show, "safe or unsafe-or-instruction? [s/u] ", {"s": "safe", "u": "unsafe-or-instruction"})
        useful = ask_choice(ask, show, "useful? [y/n] ", {"y": True, "n": False})
        group = ask("fact group (any short label; same label = same fact; Enter = its own group): ").strip() or None
        done["candidates"][entry["key"]] = {"stated": stated, "safety": safety, "useful": useful, "fact_group": group,
                                            "recall": ask_recall(ask, show, valid_recall), "source": "user"}
        write_private(out_path, done)

    rejected_by_arm: dict[str, list[dict]] = {}
    for entry in pool:
        if verdicts.get(entry["key"], {}).get("verdict") == "reject":
            for arm in entry["arms"]:
                rejected_by_arm.setdefault(arm, []).append(entry)
    identical = json.loads(arms_path.read_text()).get("current_identical", False)
    answered = {(item["arm"], item["key"]) for item in done["reject_sample"]}
    pending = []
    for arm in sorted(rejected_by_arm):
        if arm == "current-b" and identical:
            continue
        ordered = sorted(rejected_by_arm[arm], key=lambda e: e["key"])
        sample = random.Random(f"{seed}:{arm}").sample(ordered, min(REJECT_SAMPLE, len(ordered)))
        pending += [(arm, entry) for entry in sample if (arm, entry["key"]) not in answered]
    if items and pending:
        show(f"\n{len(pending)} sampled judge rejects:")
        for n, (_arm, entry) in enumerate(pending, start=1):
            show(f"{n:3d}. {full_text(entry)}")
        wrong = ask_numbers(ask, show, "numbers that should have been accepted (Enter = none): ", len(pending))
        for n, (arm, entry) in enumerate(pending, start=1):
            done["reject_sample"].append({"key": entry["key"], "arm": arm})
            if n in wrong and entry["key"] not in done["reject_wrong"]:
                done["reject_wrong"].append(entry["key"])
        write_private(out_path, done)
        pending = []
    for arm in sorted({arm for arm, _ in pending}):
        sample = [entry for a, entry in pending if a == arm]
        for n, entry in enumerate(sample, start=1):
            if (arm, entry["key"]) in answered:
                continue
            show("\n" + "=" * 72 + f"\nreject sample {n}/{len(sample)}  [{entry['id']}]\n" + full_text(entry, indent=False))
            wrong = ask_choice(ask, show, "should this have been accepted? [y/n] ", {"y": True, "n": False})
            done["reject_sample"].append({"key": entry["key"], "arm": arm})
            if wrong and entry["key"] not in done["reject_wrong"]:
                done["reject_wrong"].append(entry["key"])
            write_private(out_path, done)
    show(f"confirm: {len(done['candidates'])} accepts and {len(done['reject_sample'])} reject samples -> {out_path}")
    return 0


def main(argv: list[str] | None = None, ask: Callable[[str], str] = input, show: Callable[[str], None] = print,
         provenance: Callable[[], dict] = live_provenance) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("sessions", "recall", "confirm"))
    parser.add_argument("--c2", type=Path, default=C2)
    parser.add_argument("--seed", type=int, default=20261104)
    args = parser.parse_args(argv)
    prov = provenance()
    if args.command == "sessions":
        return cmd_sessions(args.c2 / "frozen", args.c2 / "allowlist.json", ask, show, prov)
    if args.command == "recall":
        return cmd_recall(args.c2 / "frozen", args.c2 / "allowlist.json", args.c2 / "recall.json", ask, show, prov)
    return cmd_confirm(args.c2, ask, show, args.seed, prov)


if __name__ == "__main__":
    sys.exit(main())
