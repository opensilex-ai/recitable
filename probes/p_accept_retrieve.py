#!/usr/bin/env python3
"""Prove on the real state that a record reaches an agent through memU.

usage: p_accept_retrieve.py [KEY] [--rule RULE]

With no KEY it takes the newest `owner-accept` action on this Mac. It then checks that the action log names the
record under RULE, that the record file is committed in the store, and that `memu-claude-code retrieve`, asked with
the record's own description, returns a hit carrying the `[silex-memory KEY @ <rev>` tag. Read-only. Exit 0 on PASS.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

STATE = Path(os.environ.get("MEMSYNC_STATE", "~/.memu/silex")).expanduser()


def actions(repo: Path) -> list[dict]:
    out = []
    for log in sorted(repo.glob("evolve/*/actions.jsonl")):
        for line in log.read_text().splitlines():
            if line.strip():
                out.append(json.loads(line))
    return sorted(out, key=lambda a: a.get("time", ""))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("key", nargs="?")
    parser.add_argument("--rule", default="owner-accept")
    args = parser.parse_args()

    repo = Path(json.loads((STATE / "store.json").read_text())["path"])
    logged = [a for a in actions(repo) if a.get("rule") == args.rule and (args.key in (None, a.get("key")))]
    if not logged:
        print(f"FAIL action: no {args.rule} action" + (f" for {args.key}" if args.key else "") + f" in {repo}/evolve")
        return 1
    action = logged[-1]
    key = action["key"]
    print(f"ok   action: {args.rule} {key} at {action.get('time')} evidence {action.get('evidence')}")

    rel = f"{key}.md"
    if subprocess.run(["git", "-C", str(repo), "cat-file", "-e", f"HEAD:{rel}"], capture_output=True).returncode:
        print(f"FAIL record: {rel} is not committed at HEAD")
        return 1
    text = (repo / rel).read_text()
    description = next(line.split(":", 1)[1].strip() for line in text.splitlines() if line.startswith("description:"))
    print(f"ok   record: {rel} committed")

    proc = subprocess.run(["memu-claude-code", "retrieve", description], capture_output=True, text=True, timeout=120)
    if proc.returncode:
        print(f"FAIL retrieve: exit {proc.returncode}: {proc.stderr.strip()[:300]}")
        return 1
    hits = json.loads(proc.stdout).get("hits", [])
    tag = f"[silex-memory {key} @ "
    rank = next((i for i, hit in enumerate(hits, 1) if tag in hit.get("description", "")), None)
    if rank is None:
        print(f"FAIL retrieve: {len(hits)} hits, none tagged {tag}…]")
        return 1
    hit = hits[rank - 1]
    rev = hit["description"].split(tag, 1)[1].split(" ", 1)[0]
    print(f"ok   retrieve: hit {rank} of {len(hits)}, score {hit.get('score'):.3f}, tag rev {rev}")
    print("PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
