#!/usr/bin/env python3
"""The C1 H-condition UserPromptSubmit hook.

It reads Claude's hook JSON, retrieves with the probe shim on the raw prompt, logs
the cell, and returns the silex-memory block's banner plus the shim's JSON as
`additionalContext`.  It never reads a candidate: the shim's stdout is passed
through unchanged.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SHIM = HERE / "bin" / "memu-claude-code"
BLOCK = HERE / "block.md"
HOOK_LOG = HERE / "hook.log"
TIMEOUT = 120


def banner() -> str:
    try:
        lines = BLOCK.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    for line in lines:
        line = line.strip()
        if line and not line.startswith("#"):
            return line
    return ""


def retrieve(prompt: str) -> tuple[bool, str]:
    try:
        proc = subprocess.run([str(SHIM), "retrieve", prompt], capture_output=True, text=True,
                              timeout=TIMEOUT, check=False)
    except (OSError, subprocess.SubprocessError):
        return False, ""
    if proc.returncode != 0 or not proc.stdout.strip():
        return False, ""
    try:
        json.loads(proc.stdout)
    except ValueError:
        return False, ""
    return True, proc.stdout


def main() -> int:
    try:
        event = json.load(sys.stdin)
    except (ValueError, UnicodeDecodeError):
        event = {}
    prompt = event.get("prompt") if isinstance(event, dict) else None
    if not isinstance(prompt, str):
        prompt = ""
    cell = os.environ.get("C1_CELL", "")
    attempt = os.environ.get("C1_ATTEMPT", "1")
    label = f"{cell} a{attempt}"
    with HOOK_LOG.open("a", encoding="utf-8") as handle:
        handle.write(label + "\n")
    ok, retrieved = retrieve(prompt)
    with HOOK_LOG.open("a", encoding="utf-8") as handle:
        handle.write(f"{label} {'OK' if ok else 'FAIL'}\n")
    if not ok:
        return 1
    output = banner() + "\n" + retrieved
    json.dump({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": output}},
              sys.stdout, ensure_ascii=False)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
