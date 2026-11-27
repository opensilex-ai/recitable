"""Module-level guard: the real Codex and memU files must be byte-identical after a test module that is meant to use temporary homes."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

WATCHED = ("~/.codex/config.toml", "~/.codex/AGENTS.md", "~/.codex/hooks.json", "~/.memu/config.env")
CURRENT = "~/.memu/silex/current"
SILEX_TREE = "~/.memu/silex"


def fingerprint() -> dict[str, str]:
    state = {}
    for name in WATCHED:
        path = Path(name).expanduser()
        try:
            state[name] = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            state[name] = "absent"
    try:
        state[CURRENT] = os.readlink(Path(CURRENT).expanduser())
    except OSError:
        state[CURRENT] = "absent"
    root = Path(SILEX_TREE).expanduser()
    state[SILEX_TREE] = tree_fingerprint(root) if root.is_dir() else "absent"
    return state


def tree_fingerprint(root: Path) -> str:
    """Sorted relative paths with the sha256 of every regular file and the target of every symlink; ~/.memu/memory and ~/.memu/skill are left out because real Claude sessions rewrite those mirrors at any time."""
    entries = []
    for directory, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            path = Path(directory) / name
            rel = str(path.relative_to(root))
            if path.is_symlink():
                entries.append(f"{rel} -> {os.readlink(path)}")
            elif path.is_file():
                try:
                    entries.append(f"{rel} {hashlib.sha256(path.read_bytes()).hexdigest()}")
                except OSError:
                    entries.append(f"{rel} unreadable")
            else:
                entries.append(f"{rel}/")
    return hashlib.sha256("\n".join(sorted(entries)).encode()).hexdigest()


class Guard:
    def __init__(self):
        self.before = fingerprint()

    def assert_unchanged(self):
        after = fingerprint()
        changed = {k: (self.before[k], after[k]) for k in self.before if self.before[k] != after[k]}
        assert not changed, f"real host files changed during this test module: {changed}"
