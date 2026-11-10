"""Review state: digests, the owner index, claims, the press queue, done outcomes, pruning and the review lock.

`open.json` is the only owner of a live cid and is replaced by one atomic rename; a digest is sent only after
`open.json` points its cids at it. Claims are one file per press listing every cid it will touch, so a build never
moves a cid while a press is applying (plan: Data shape, Locks).
"""

from __future__ import annotations

import fcntl
import os
import secrets
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Iterator

from .. import EXIT_LOCKED, MemsyncError
from . import Layout, dumps, ensure_private_dir, read_json, write_all, write_json

LOCK_WAIT_SECONDS = 60
QUEUE_RETENTION_DAYS = 30
DAY = 86400
ACTIONS = ("accept_shown", "drop", "keep_audit")
_held: set[Path] = set()


class ReviewLockReentered(RuntimeError):
    """review.lock was taken again by the process that already holds it."""


@dataclass(frozen=True)
class Press:
    event_id: str
    operator: str
    ref: str | None
    digest_id: str
    action: str
    cid: str | None = None

    def to_json(self) -> dict:
        return asdict(self)

    @classmethod
    def from_json(cls, data: Any) -> "Press | None":
        if not isinstance(data, dict):
            return None
        try:
            return cls(**{name: data[name] for name in cls.__dataclass_fields__})
        except (KeyError, TypeError):
            return None


@dataclass(frozen=True)
class Digest:
    id: str
    date: str
    send_uuid: str
    shown: tuple[str, ...]
    audit_cid: str | None = None
    ref: str | None = None
    sent_at: float | None = None
    merged_at: float | None = None

    def to_json(self) -> dict:
        return {**asdict(self), "shown": list(self.shown)}

    @classmethod
    def from_json(cls, data: Any) -> "Digest | None":
        if not isinstance(data, dict):
            return None
        try:
            shown = tuple(str(cid) for cid in data["shown"])
            return cls(id=str(data["id"]), date=str(data["date"]), send_uuid=str(data["send_uuid"]), shown=shown,
                       audit_cid=data.get("audit_cid"), ref=data.get("ref"),
                       sent_at=data.get("sent_at"), merged_at=data.get("merged_at"))
        except (KeyError, TypeError):
            return None


@dataclass(frozen=True)
class Claim:
    event_id: str
    cids: tuple[str, ...]


@contextmanager
def locked(lay: Layout, wait: float = LOCK_WAIT_SECONDS) -> Iterator[None]:
    """Hold review.lock; never across a model call, a Lark request or an accept."""
    if lay.lock in _held:
        raise ReviewLockReentered(f"{lay.lock} is already held by this process")
    ensure_private_dir(lay.root)
    fd = os.open(lay.lock, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    deadline = time.monotonic() + wait
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise MemsyncError(EXIT_LOCKED, f"another review holds {lay.lock}") from None
                time.sleep(0.1)
        _held.add(lay.lock)
        try:
            yield
        finally:
            _held.discard(lay.lock)
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def new_digest(date: str, shown: tuple[str, ...], audit_cid: str | None) -> Digest:
    """A fresh digest: a uuid4 send key (36 characters, under the 50 of the send API) and an id that never collides."""
    return Digest(id=f"{date}-{uuid.uuid4().hex[:8]}", date=date, send_uuid=str(uuid.uuid4()),
                  shown=tuple(shown), audit_cid=audit_cid)


def read_digest(lay: Layout, identifier: str) -> Digest | None:
    return Digest.from_json(read_json(lay.digest(identifier)))


def write_digest(lay: Layout, digest: Digest) -> None:
    write_json(lay.digest(digest.id), digest.to_json())


def digests(lay: Layout) -> list[Digest]:
    if not lay.digests.is_dir():
        return []
    found = [read_digest(lay, path.stem) for path in lay.digests.glob("*.json")]
    return sorted((digest for digest in found if digest is not None), key=lambda digest: (digest.date, digest.id))


def read_open(lay: Layout) -> dict[str, str]:
    data = read_json(lay.open_index)
    if not isinstance(data, dict):
        return {}
    return {str(cid): str(identifier) for cid, identifier in data.items() if isinstance(identifier, str)}


def write_open(lay: Layout, index: dict[str, str]) -> None:
    write_json(lay.open_index, index)


def owner(lay: Layout, cid: str) -> str | None:
    return read_open(lay).get(cid)


def live_digest(lay: Layout) -> Digest | None:
    ids = set(read_open(lay).values())
    if len(ids) != 1:
        return None
    return read_digest(lay, ids.pop())


def shown_ever(lay: Layout) -> set[str]:
    seen: set[str] = set()
    for digest in digests(lay):
        seen.update(digest.shown)
    return seen


# claims


def read_claim(lay: Layout, event_id: str) -> Claim | None:
    data = read_json(lay.claim(event_id))
    if not isinstance(data, dict) or not isinstance(data.get("cids"), list):
        return None
    return Claim(event_id=str(data.get("event_id", event_id)), cids=tuple(str(cid) for cid in data["cids"]))


def claims(lay: Layout) -> list[Claim]:
    if not lay.claims.is_dir():
        return []
    found = [read_claim(lay, path.stem) for path in sorted(lay.claims.glob("*.json"))]
    return [claim for claim in found if claim is not None]


def claimed(lay: Layout) -> dict[str, str]:
    """cid → the event_id whose press will touch it."""
    held: dict[str, str] = {}
    for claim in claims(lay):
        for cid in claim.cids:
            held[cid] = claim.event_id
    return held


def write_claim(lay: Layout, event_id: str, cids: tuple[str, ...]) -> None:
    write_json(lay.claim(event_id), {"event_id": event_id, "cids": list(cids)})


def remove_claim(lay: Layout, event_id: str) -> None:
    lay.claim(event_id).unlink(missing_ok=True)


def claim_stale(lay: Layout, claim: Claim) -> bool:
    return lay.done_file(claim.event_id).exists() or not lay.queue_file(claim.event_id).exists()


def clear_stale_claims(lay: Layout) -> int:
    removed = 0
    for claim in claims(lay):
        if claim_stale(lay, claim):
            remove_claim(lay, claim.event_id)
            removed += 1
    return removed


def wait_for_claims(lay: Layout, *, seconds: float, interval: float, sleep=time.sleep,
                    clock=time.monotonic) -> bool:
    """Wait until no press holds a claim; the caller re-checks under review.lock afterwards."""
    deadline = clock() + seconds
    while claims(lay):
        if clock() >= deadline:
            return False
        sleep(max(0.05, min(interval, max(0.0, deadline - clock()))))
    return True


@contextmanager
def locked_daily(lay: Layout) -> Iterator[None]:
    """One daily run at a time: a second run gets EXIT_LOCKED at once rather than racing the build and the send."""
    ensure_private_dir(lay.root)
    fd = os.open(lay.daily_lock, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise MemsyncError(EXIT_LOCKED, "another review day is running") from None
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


# the press queue and the outcomes


def enqueue(lay: Layout, press: Press) -> bool:
    """Complete or absent: temp file, fsync, link without replacement, fsync the directory; False if it exists."""
    final = lay.queue_file(press.event_id)
    ensure_private_dir(final.parent)
    temp = final.with_name(f".{final.name}.tmp-{os.getpid()}-{secrets.token_hex(4)}")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        write_all(fd, dumps(press.to_json()))
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        os.link(temp, final)
    except FileExistsError:
        return False
    finally:
        temp.unlink(missing_ok=True)
    directory = os.open(final.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
    return True


def read_press(lay: Layout, event_id: str) -> Press | None:
    return Press.from_json(read_json(lay.queue_file(event_id)))


def pending_presses(lay: Layout) -> list[Press]:
    """Every queued press that has no outcome yet, oldest file first."""
    if not lay.queue.is_dir():
        return []
    rows = []
    for path in lay.queue.glob("*.json"):
        if lay.done_file(path.stem).exists():
            continue
        press = read_press(lay, path.stem)
        if press is not None:
            rows.append((path.stat().st_mtime, path.stem, press))
    return [press for _, _, press in sorted(rows)]


def read_done(lay: Layout, event_id: str) -> dict | None:
    data = read_json(lay.done_file(event_id))
    return data if isinstance(data, dict) else None


def write_done(lay: Layout, event_id: str, outcome: dict) -> None:
    write_json(lay.done_file(event_id), outcome)


# maintenance


def prune(lay: Layout, now: float | None = None, days: int = QUEUE_RETENTION_DAYS) -> int:
    """Remove queue and done entries older than the retention window; returns the count removed."""
    stamp = time.time() if now is None else now
    removed = 0
    for folder in (lay.queue, lay.done):
        if not folder.is_dir():
            continue
        for path in folder.iterdir():
            if not path.is_file():
                continue
            try:
                age = stamp - path.stat().st_mtime
            except OSError:
                continue
            if age > days * DAY:
                path.unlink(missing_ok=True)
                removed += 1
    return removed


def mark_rebuild_failed(lay: Layout, error: str, now: float) -> None:
    """The class name only: a message can carry record text, and this file is a log."""
    write_json(lay.rebuild_failed, {"at": now, "error": error})


def mark_rebuild_pending(lay: Layout, event_id: str) -> None:
    """One mark per press, written before its accepts; a rebuild clears only the marks that existed when it began."""
    ensure_private_dir(lay.rebuild_pending)
    write_json(lay.rebuild_pending / event_id, {"event_id": event_id})


def rebuild_pending(lay: Layout) -> list[str]:
    if not lay.rebuild_pending.is_dir():
        return []
    return sorted(path.name for path in lay.rebuild_pending.iterdir() if not path.name.startswith("."))


def settled_rebuild_pending(lay: Layout, own: str | None = None) -> list[str]:
    """The marks a rebuild starting now may clear: a press that still holds its claim may not have written its
    records yet, so only its own rebuild (own) clears its mark."""
    # Marks are read before claims: a press writes its claim, then its mark, so any mark seen here already has its
    # claim on disk when claims are read next.
    marks = rebuild_pending(lay)
    live = {claim.event_id for claim in claims(lay)}
    return [name for name in marks if name == own or name not in live]


def clear_rebuild_pending(lay: Layout, names: list[str]) -> None:
    for name in names:
        (lay.rebuild_pending / name).unlink(missing_ok=True)


@contextmanager
def card_locked(lay: Layout, wait: float = 120.0) -> Iterator[None]:
    """Serialises card PATCHes, so a press update and a merged patch can never interleave. Held across one Lark
    request, unlike review.lock; order is card.lock then review.lock."""
    ensure_private_dir(lay.root)
    fd = os.open(lay.card_lock, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    deadline = time.monotonic() + wait
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise MemsyncError(EXIT_LOCKED, f"another card update holds {lay.card_lock}") from None
                time.sleep(0.1)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def read_rebuild_failed(lay: Layout) -> dict | None:
    data = read_json(lay.rebuild_failed)
    return data if isinstance(data, dict) else None


def clear_rebuild_failed(lay: Layout) -> None:
    lay.rebuild_failed.unlink(missing_ok=True)


def digest_finished(lay: Layout, digest: Digest) -> bool:
    """Derived at read time: every shown cid has a decision, so a terminal accept is seen at once."""
    from ..capture import state as capture_state

    lay_capture = capture_state.Layout(root=lay.capture)
    return all(capture_state.read_decision(lay_capture, cid) is not None for cid in digest.shown)


def open_cids(lay: Layout, digest: Digest) -> list[str]:
    index = read_open(lay)
    wanted = list(digest.shown) + ([digest.audit_cid] if digest.audit_cid else [])
    return [cid for cid in wanted if index.get(cid) == digest.id]


def adopt_ref(lay: Layout, digest: Digest, ref: str | None, now: float) -> Digest:
    """A press proves delivery: fill a missing ref; a stored ref always wins."""
    if digest.ref is not None or not ref:
        return digest
    updated = replace(digest, ref=ref, sent_at=now)
    write_digest(lay, updated)
    return updated


def with_ref(digest: Digest, ref: str, now: float) -> Digest:
    return replace(digest, ref=ref, sent_at=now)


def mark_merged(digest: Digest, now: float) -> Digest:
    return replace(digest, merged_at=now)
