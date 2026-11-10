"""Applying one press: the only code that turns a button press into decisions.

Everything the press says is a lookup key into local state. The press must name the digest the card came from, the
operator must be the paired id, and every cid it touches must still be owned by that digest; only then is one claim
written for the whole press and the items applied in order (plan: Processes > Applying a press).
"""

from __future__ import annotations

import time
from dataclasses import replace

from .. import EXIT_CONFLICT, EXIT_INVALID, EXIT_LOCKED, MemsyncError, StoreMoved
from ..capture import cli as capture_cli
from ..capture import state as capture_state
from . import Layout, read_json
from . import daily
from . import state
from .channel import Channel, ChannelError, merged_view


SAFE_ERRORS = {
    EXIT_CONFLICT: "a record with this name already exists; use memsync inbox in the terminal",
    EXIT_INVALID: "this candidate cannot be accepted from the card; use memsync inbox in the terminal",
    EXIT_LOCKED: "another memsync command is running; try again",
}
DEFAULT_ERROR = "could not be accepted from the card; use memsync inbox in the terminal"


def _sink(_line: str) -> None:
    pass


def safe_error(error: MemsyncError) -> str:
    """A fixed sentence per exit code: an exception message can quote record text, and this is persisted."""
    return SAFE_ERRORS.get(error.code, DEFAULT_ERROR)


def rebuild(lay: Layout, repo: capture_cli.Repo, now: float, own: str | None = None) -> bool:
    """One rebuild after a press; a failure is recorded by class and retried by the daily run and the next press."""
    covered = state.settled_rebuild_pending(lay, own)
    try:
        repo.rebuild()
    except Exception as error:
        state.mark_rebuild_failed(lay, type(error).__name__, now)
        return False
    state.clear_rebuild_failed(lay)
    state.clear_rebuild_pending(lay, covered)
    return True


def _paired_operator(lay: Layout) -> str | None:
    config = read_json(lay.root / "config.json")
    if not isinstance(config, dict):
        return None
    value = config.get("open_id")
    return value if isinstance(value, str) and value else None


def _cids(lay: Layout, press: state.Press) -> tuple[str, ...]:
    digest = state.read_digest(lay, press.digest_id)
    if digest is None:
        return ()
    if press.action == "accept_shown":
        return digest.shown
    return (press.cid,) if press.cid else ()


def _one(lay: Layout, repo: capture_cli.Repo, action: str, cid: str) -> dict:
    capture_lay = capture_state.Layout(root=lay.capture)
    try:
        if capture_state.read_intent(capture_lay, cid) is not None:
            # Replay the accept the user already committed to, then remove the stale intent.
            capture_cli.inbox_accept(capture_lay, repo, cid, None, False, _sink, rebuild=False)
            return {"cid": cid, "outcome": "accepted", "detail": ""}
        if capture_state.read_decision(capture_lay, cid) is not None:
            return {"cid": cid, "outcome": "already-decided", "detail": ""}
        if action == "drop":
            capture_cli.inbox_reject(capture_lay, lay.capture, cid, _sink)
            return {"cid": cid, "outcome": "rejected", "detail": ""}
        capture_cli.inbox_accept(capture_lay, repo, cid, None, False, _sink, rebuild=False)
        return {"cid": cid, "outcome": "accepted", "detail": ""}
    except StoreMoved:
        raise
    except MemsyncError as error:
        return {"cid": cid, "outcome": "needs-terminal", "detail": safe_error(error)}
    except Exception as error:
        # A surprise must not leave the press wedged behind its claim; name the type, never the message.
        return {"cid": cid, "outcome": "needs-terminal", "detail": type(error).__name__}


def _overall(items: list[dict]) -> str:
    outcomes = [item["outcome"] for item in items]
    if "needs-terminal" in outcomes:
        return "needs-terminal"
    if outcomes and all(outcome in ("already-decided", "no-op") for outcome in outcomes):
        return "noop"
    if "accepted" in outcomes and "rejected" in outcomes:
        return "mixed"
    if "accepted" in outcomes:
        return "accepted"
    if "rejected" in outcomes:
        return "rejected"
    return "noop"


def refuse(lay: Layout, press: state.Press, outcome: str, detail: str, stamp: float) -> dict:
    record = {"event_id": press.event_id, "digest_id": press.digest_id, "action": press.action, "at": stamp,
              "outcome": outcome, "detail": detail, "items": [], "rebuild_failed": False, "card_updated": False}
    state.write_done(lay, press.event_id, record)
    return record


def apply(lay: Layout, press: state.Press, *, repo: capture_cli.Repo, channel: Channel, host: str = "Mac",
          operator: str | None = None, now: float | None = None) -> dict:
    stamp = time.time() if now is None else now
    paired = operator if operator is not None else _paired_operator(lay)
    if paired is None or press.operator != paired:
        with state.locked(lay):
            return refuse(lay, press, "foreign", "not the paired operator", stamp)
    with state.locked(lay):
        digest = state.read_digest(lay, press.digest_id)
        if digest is None:
            return refuse(lay, press, "expired", "no such digest", stamp)
        if press.action not in state.ACTIONS:
            return refuse(lay, press, "refused", "unknown action", stamp)
        cids = _cids(lay, press)
        if press.action == "accept_shown" and not digest.shown:
            return refuse(lay, press, "refused", "no shown item", stamp)
        if press.action in ("drop", "keep_audit") and not press.cid:
            return refuse(lay, press, "refused", "no cid", stamp)
        # A press proves delivery: fill a missing ref, then compare against the stored one.
        digest = state.adopt_ref(lay, digest, press.ref, stamp)
        if not press.ref or press.ref != digest.ref:
            return refuse(lay, press, "expired", "the card ref does not match", stamp)
        if press.action == "drop" and press.cid not in digest.shown:
            return refuse(lay, press, "refused", "the cid is not shown on this card", stamp)
        if press.action == "keep_audit" and press.cid != digest.audit_cid:
            return refuse(lay, press, "refused", "the cid is not this card's audit item", stamp)
        index = state.read_open(lay)
        if any(index.get(cid) != digest.id for cid in cids):
            return refuse(lay, press, "merged", f"the card was retired into {index.get(cids[0]) or 'another card'}",
                           stamp)
        held = state.claimed(lay)
        if any(held.get(cid, press.event_id) != press.event_id for cid in cids):
            return refuse(lay, press, "busy", "another press holds one of these cids", stamp)
        state.write_claim(lay, press.event_id, cids)
        capture_lay = capture_state.Layout(root=lay.capture)
        if press.action != "drop" and any(capture_state.read_decision(capture_lay, cid) is None for cid in cids):
            # Written before any accept, so a crash between the accepts and the rebuild leaves a mark the replay sees.
            state.mark_rebuild_pending(lay, press.event_id)
    items = [_one(lay, repo, press.action, cid) for cid in cids]
    rebuild_failed = False
    # A replay of a crash after the decisions has no accepted item left, so the press's own mark is the signal to retry.
    if (any(item["outcome"] == "accepted" for item in items) or press.event_id in state.rebuild_pending(lay)
            or state.read_rebuild_failed(lay) is not None):
        rebuild_failed = not rebuild(lay, repo, stamp, own=press.event_id)
    record = {"event_id": press.event_id, "digest_id": press.digest_id, "action": press.action, "at": stamp,
              "outcome": _overall(items), "detail": "", "items": items, "rebuild_failed": rebuild_failed,
              "card_updated": False}
    with state.locked(lay):
        state.write_done(lay, press.event_id, record)
        state.remove_claim(lay, press.event_id)
    states = {item["cid"]: ("needs-terminal" if item["outcome"] == "needs-terminal" else item["outcome"],
                            item["detail"]) for item in items}
    # card.lock serialises this update with the daily merged patch, so neither can overwrite the other.
    with state.card_locked(lay):
        # Binding note 1: re-read the owner index, so a late update cannot overwrite a retired card's "已合并".
        if state.open_cids(lay, digest):
            try:
                channel.update(digest.ref, daily.post_press_view(lay, digest, states, host=host))
                record["card_updated"] = True
            except ChannelError:
                record["card_updated"] = False
            # The PATCH is remote, so a build can retire the card after the check above; reconcile rather than leave the
            # retired card showing live buttons.
            if not state.open_cids(lay, digest):
                live = state.live_digest(lay)
                try:
                    channel.update(digest.ref, merged_view(host, digest.date, into=live.date if live else "another card"))
                except ChannelError:
                    with state.locked(lay):
                        current = state.read_digest(lay, digest.id)
                        if current is not None and current.merged_at is not None:
                            # The next daily run patches cards without merged_at, so the repair is retried there.
                            state.write_digest(lay, replace(current, merged_at=None))
            with state.locked(lay):
                state.write_done(lay, press.event_id, record)
    return record
