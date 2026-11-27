"""The Codex-related guards of `memsync setup`, run before any mutation, and the import-copy step after the Claude steps.

Usage: codex_setup_guard.py guard           exits 1 with the reason when setup must stop
       codex_setup_guard.py import-copies   trashes a recognised Desktop import copy of memu-retrieve, reports the switch
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Literal

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from memsync import MemsyncError, embedding  # noqa: E402
from memsync import codex as cx  # noqa: E402

IMPORT_KEY = "external-agent-import-sync-enabled"


def stop(message: str) -> int:
    print(f"setup: {message}", file=sys.stderr)
    return 1


CopyState = Literal["pending", "recognised", "foreign", "unreadable"]


def import_copy(home: Path) -> tuple[Path, CopyState] | None:
    """The Desktop import copy of memu-retrieve and what it is: "pending" while memU's Claude skill is not installed
    yet to compare it with, "recognised" when it is that skill with claude-code replaced by Codex, else "foreign", or
    "unreadable" when the copy cannot be read."""
    copy = home / ".agents" / "skills" / "memu-retrieve"
    if not (copy.exists() or copy.is_symlink()):
        return None
    try:
        entries = list(copy.iterdir())
        text: str | None = (copy / "SKILL.md").read_text(encoding="utf-8")
    except (FileNotFoundError, NotADirectoryError, ValueError):
        entries, text = [], None
    except OSError:
        return copy, "unreadable"
    claude_skill = home / ".claude" / "skills" / "memu-retrieve" / "SKILL.md"
    if not claude_skill.is_file():
        return copy, "pending"
    try:
        expected = claude_skill.read_text(encoding="utf-8").replace("claude-code", "Codex")
    except (OSError, ValueError):
        return copy, "foreign"
    return copy, "recognised" if text == expected and len(entries) == 1 else "foreign"


def no_trash(copy: Path) -> int:
    return stop(f"{copy} is a Desktop import copy that setup moves to the Trash, but the `trash` command is not on PATH; install trash or remove the directory by hand, then rerun setup")


def unrecognised(copy: Path) -> int:
    return stop(f"{copy} exists and is not a recognised Desktop import copy of memU's Claude skill (or cannot be read); inspect and remove it by hand")


def guard(home: Path) -> int:
    for name in ("CODEX_HOME", "MEMSYNC_STATE"):
        if os.environ.get(name) is not None:
            return stop(f"{name} is set; setup assumes the default locations (~/.codex and ~/.memu/silex), unset it first")
    codex_home = home / ".codex"
    config_env = home / ".memu" / "config.env"
    try:
        values = embedding.check_ambient(config_env, missing_ok=True)
    except MemsyncError as error:
        return stop(str(error))
    if values:
        problem = embedding.local_only_problem(values)
        if problem:
            return stop(f"{config_env}: {problem}; silex-memory supports only a local Ollama endpoint. Fix the file (or give up that store) before rerunning setup")
        for key in ("MEMU_EMBED_PROVIDER", "MEMU_EMBED_MODEL"):
            if values.get(key) != embedding.SUPPORTED[key]:
                return stop(
                    f"{config_env} has {key}={values.get(key)!r}; the supported embedding configuration is provider "
                    f"{embedding.SUPPORTED['MEMU_EMBED_PROVIDER']} with model {embedding.SUPPORTED['MEMU_EMBED_MODEL']} at a loopback Ollama, "
                    "because setup pins it through memU's config command and memU refuses to change an existing model without --force. "
                    "Changing to another embedding model is not supported; edit the file by hand only if you accept rebuilding every index"
                )
    found = import_copy(home)
    if found and found[1] == "unreadable":
        return unrecognised(found[0])
    if found and found[1] != "foreign" and shutil.which("trash") is None:
        return no_trash(found[0])
    skill = codex_home / "skills" / "memu-retrieve"
    if skill.exists() or skill.is_symlink():
        return stop(f"{skill} exists; remove it first (memory reaches Codex through the silex-memory hook, never through a memu-retrieve skill)")
    residue, unreadable = cx.residue(codex_home)
    if unreadable:
        return stop("; ".join(f"cannot read {path} ({reason})" for path, reason in unreadable) + " to check for memU's own Codex integration; fix its permissions before rerunning setup")
    if residue:
        return stop("memU's own Codex integration is installed, which silex-memory never uses: " + "; ".join(residue) + ". Remove it (memu-codex remove-instruction / its hooks) before rerunning setup")
    return 0


def import_copies(home: Path) -> int:
    codex_home = home / ".codex"
    found = import_copy(home)
    if found:
        copy, state = found
        if state == "recognised":
            try:
                proc = subprocess.run(["trash", str(copy)], capture_output=True, text=True)
            except OSError:
                return no_trash(copy)
            if proc.returncode != 0:
                return stop(f"could not move {copy} to the Trash: {proc.stderr.strip()}")
            print(f"setup: moved the Desktop import copy {copy} to the Trash (it was memU's Claude skill with claude-code replaced by Codex)")
        else:
            return unrecognised(copy)
    switch = None
    config = codex_home / "config.toml"
    if config.is_file():
        try:
            switch = (tomllib.loads(config.read_text(encoding="utf-8")).get("desktop") or {}).get(IMPORT_KEY)
        except (OSError, ValueError):
            switch = "unreadable"
    wording = {"None": "is unset (default behaviour: on)", "True": "is true (on)", "False": "is false (off)", "'unreadable'": f"cannot be read from {config}"}
    print(
        f"setup: Codex Desktop's external-agent import ([desktop] {IMPORT_KEY}) {wording.get(repr(switch), f'is {switch!r}')}; while it is on it copies every "
        f"~/.claude/skills entry, memu-retrieve included, into ~/.agents/skills (the hook warns and status FAILs when that copy "
        f"returns). To turn it off, set `{IMPORT_KEY} = false` under [desktop] in {config} (it governs every imported item type; "
        "whether false stops the copy is unverified)"
    )
    return 0


def main(argv: list[str]) -> int:
    home = Path(os.path.expanduser("~"))
    if argv == ["guard"]:
        return guard(home)
    if argv == ["import-copies"]:
        return import_copies(home)
    print(__doc__.strip(), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
