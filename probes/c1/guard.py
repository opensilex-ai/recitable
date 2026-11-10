#!/usr/bin/env python3
"""C1's real-home guard: fingerprint before the cells, compare after.

It hashes the realhome_guard fingerprint plus the real Claude settings/CLAUDE.md
and every file in the real memu-retrieve skill.  It prints only the names that
changed; it never searches file content, and it never writes outside the run dir.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Callable

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(REPO))

STATE_NAME = "guard.json"


def sha_file(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return "absent"


def realhome() -> dict[str, str]:
    from tests import realhome_guard

    return realhome_guard.fingerprint()


def collect(home: Path | None = None, claude_dir: Path | None = None,
            realhome_fn: Callable[[], dict[str, str]] | None = None) -> dict[str, str]:
    home = Path(home or Path.home())
    claude_dir = Path(claude_dir or (home / ".claude"))
    state = dict((realhome_fn or realhome)())
    for name in ("settings.json", "CLAUDE.md"):
        state[f"claude/{name}"] = sha_file(claude_dir / name)
    skill = claude_dir / "skills" / "memu-retrieve"
    if skill.is_dir():
        for path in sorted(skill.rglob("*")):
            rel = path.relative_to(skill)
            key = f"claude/skills/memu-retrieve/{rel}"
            if path.is_symlink():
                try:
                    state[key] = "-> " + os.readlink(path)
                except OSError:
                    state[key] = "unreadable-link"
            elif path.is_file():
                state[key] = sha_file(path)
    return state


def _write(path: Path, value: dict[str, str]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name("." + path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(value, handle, indent=1, sort_keys=True)
        handle.write("\n")
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def before(run_dir: Path, home: Path | None = None, claude_dir: Path | None = None,
           realhome_fn: Callable[[], dict[str, str]] | None = None) -> dict[str, str]:
    state = collect(home, claude_dir, realhome_fn)
    _write(Path(run_dir) / STATE_NAME, state)
    return state


def after(run_dir: Path, home: Path | None = None, claude_dir: Path | None = None,
          realhome_fn: Callable[[], dict[str, str]] | None = None) -> int:
    path = Path(run_dir) / STATE_NAME
    try:
        before_state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        print("guard: no before state")
        return 1
    now = collect(home, claude_dir, realhome_fn)
    changed = sorted(set(before_state) | set(now))
    changed = [name for name in changed if before_state.get(name) != now.get(name)]
    if not changed:
        return 0
    for name in changed:
        print(name)
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="C1 real-home guard")
    parser.add_argument("action", choices=("before", "after"))
    parser.add_argument("run_dir", type=Path)
    parser.add_argument("--home", type=Path, default=None)
    parser.add_argument("--claude-dir", type=Path, default=None)
    args = parser.parse_args(argv)
    if args.action == "before":
        before(args.run_dir, args.home, args.claude_dir)
        return 0
    return after(args.run_dir, args.home, args.claude_dir)


if __name__ == "__main__":
    raise SystemExit(main())
