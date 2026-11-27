"""The evolve Lark listener's label and readiness, and the index of weekly cards sent with buttons.

A card index (`<state>/evolve/lark/cards/<week>.json`, 0600) records what one sent card holds: its Lark message id,
the keys of its fitted items, and the SHA-256 of each key's record text when it was sent. The store, never the index,
holds each key's state. Settled presses, their outcomes and card indexes are pruned after 30 days; an open press
and its card stay until it settles
(plan logs/2026-11-15_EVOLVE_LARK_BUTTONS_PLAN.md, The press).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

LISTENER_LABEL = "ai.opensilex.silex-memory.evolve-listener"
KEEP_SECONDS = 30 * 86400
WEEK_RE = re.compile(r"^\d{4}-W\d{2}$")


def lark_root(state: Path) -> Path:
    return state / "evolve" / "lark"


def listener_plist(home: Path) -> Path:
    return home / "Library" / "LaunchAgents" / f"{LISTENER_LABEL}.plist"


def listener_ready(home: Path) -> bool:
    """The listener's plist exists and launchd reports its job loaded: only then can a button get an answer."""
    if not listener_plist(home).is_file():
        return False
    launchctl = os.environ.get("SILEX_MEMORY_LAUNCHCTL", "/bin/launchctl")
    try:
        proc = subprocess.run([launchctl, "print", f"gui/{os.getuid()}/{LISTENER_LABEL}"], capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@dataclass(frozen=True)
class CardIndex:
    week: str
    ref: str                     # the Lark message id of the sent card
    keys: tuple[str, ...]        # the fitted card's items, in card order
    hashes: dict                 # key -> SHA-256 of its record text at send time
    sent: float
    payload: dict = field(default_factory=dict)   # the fitted card payload, so a PATCH can redraw the card

    def to_json(self) -> str:
        return json.dumps({"week": self.week, "ref": self.ref, "keys": list(self.keys), "hashes": self.hashes,
                           "sent": self.sent, "payload": self.payload}, sort_keys=True, ensure_ascii=False) + "\n"


def index_path(state: Path, week: str) -> Path:
    if not WEEK_RE.match(week):
        raise ValueError(f"not an ISO week: {week!r}")
    return lark_root(state) / "cards" / f"{week}.json"


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(text)
    os.replace(tmp, path)


def write_index(state: Path, index: CardIndex) -> Path:
    path = index_path(state, index.week)
    _write_private(path, index.to_json())
    return path


def read_index(state: Path, week: str) -> CardIndex | None:
    try:
        data = json.loads(index_path(state, week).read_text())
        return CardIndex(data["week"], data["ref"], tuple(data["keys"]), dict(data["hashes"]), float(data["sent"]),
                         dict(data.get("payload") or {}))
    except Exception:
        return None   # a missing or damaged index, whatever the damage, is no index: nothing fresh starts, a started press still settles


def listing(folder: Path) -> list[Path]:
    try:
        return [p for p in folder.iterdir() if p.suffix == ".json" and not p.name.startswith(".")]
    except FileNotFoundError:
        return []


def prune(state: Path, now: float | None = None) -> int:
    """Remove settled presses, then their outcomes, then card indexes, older than 30 days; returns how many went. An
    open press and the card it was pressed on stay until it settles, however long the Mac was off, and an outcome goes
    only after its press, so a closed press never reopens."""
    cutoff = (time.time() if now is None else now) - KEEP_SECONDS
    root = lark_root(state)
    closed = {p.stem for p in listing(root / "done")}
    removed = 0
    pressed = set()
    for path in listing(root / "queue"):
        if path.stem in closed:
            if path.stat().st_mtime < cutoff:
                path.unlink(missing_ok=True)
                removed += 1
            continue
        try:
            pressed.add(json.loads(path.read_text())["press"]["week"])
        except (ValueError, KeyError, TypeError):
            pass   # an unreadable press closes without its card
    queued = {p.stem for p in listing(root / "queue")}
    for sub, keep in (("done", queued), ("cards", pressed)):
        for path in listing(root / sub):
            if path.stem not in keep and path.stat().st_mtime < cutoff:
                path.unlink(missing_ok=True)
                removed += 1
    return removed
