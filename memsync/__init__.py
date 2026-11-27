"""Long-term memory for coding agents, kept in the user's own Git store and indexed on each machine."""

import os
import shlex
import sys
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent
TOOL = PACKAGE.parent

EXIT_OK = 0
EXIT_INVALID = 2
EXIT_CONFLICT = 3
EXIT_OFFLINE = 4
EXIT_INDEX = 5
EXIT_DIRTY = 6
EXIT_LOCKED = 7
EXIT_NO_STORE = 8


class MemsyncError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


class StoreBusy(MemsyncError):
    """memsync.lock is held right now and the caller asked not to wait. Safe to retry later."""

    def __init__(self, message: str):
        super().__init__(EXIT_LOCKED, message)


class StoreMoved(MemsyncError):
    """The store this caller captured is no longer this machine's store, or a move is unfinished. Safe to retry."""

    def __init__(self, message: str):
        super().__init__(EXIT_LOCKED, message)


def how_installed(prefix: str | None = None, base_prefix: str | None = None, executable: str | None = None) -> str:
    """`entry` for a `uv tool install` (its venv holds uv's receipt), `other` for any other environment that has a
    `memsync` entry point (uvx, `uv run --with`, pipx, a hand-made venv), `source` for a source tree run as a module."""
    prefix = sys.prefix if prefix is None else prefix
    base_prefix = sys.base_prefix if base_prefix is None else base_prefix
    entry = Path(sys.executable if executable is None else executable).parent / "memsync"
    if prefix == base_prefix or not (entry.is_file() and os.access(entry, os.X_OK)):
        return "source"
    return "entry" if (Path(prefix) / "uv-receipt.toml").is_file() else "other"


def command() -> str:
    """How a person or agent runs this install from any directory: the tool's entry point, bare `memsync` in an
    environment that may not last, or the running interpreter over the source tree. A function, so a reminder never
    describes an install other than the one computing it."""
    case = how_installed()
    if case == "entry":
        return shlex.quote(str(Path(sys.executable).parent / "memsync"))
    if case == "other":
        return "memsync"
    return f"cd {shlex.quote(str(TOOL))} && {shlex.quote(sys.executable)} -m memsync"
