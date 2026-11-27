"""The weekly card's 撤回 and 恢复 buttons: parse a press, queue it, apply it, and reply.

A press is checked at the boundary (operator, event id, value shape) and queued without a lock. The worker applies it:
the card's index must exist and name the press's message, the key must be on that card, and, under memsync.lock taken
without waiting, the key's record text must still be the text the card showed. Then the press's action runs only if
it still fits the key's current state, through the same retire.retract or retire.restore the terminal uses. The outcome
is written before any reply, so a failed reply never repeats or reopens a press
(plan logs/2026-11-15_EVOLVE_LARK_BUTTONS_PLAN.md, The press)."""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol

import hashlib

from .. import MemsyncError, StoreBusy, StoreMoved, command, ontology, records
from . import card, cardindex, retire

EVENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
VALUE_KEYS = {"kind", "week", "key", "action"}
ACTIONS = ("retract", "restore")
RETRY_LIMIT = 3
BUSY_NOTICE_SECONDS = 30 * 60
RULES = {"retract": "lark-retract", "restore": "lark-restore"}
FITS = {"retract": ("active", "archived"), "restore": ("archived", "retracted")}


@dataclass(frozen=True)
class Press:
    event_id: str
    operator: str
    ref: str
    week: str
    key: str
    action: str


def parse(data: Any, open_id: str) -> Press | None:
    """A Press from a card.action.trigger event, or None when it is not a well-formed evolve press from the paired user."""
    event = getattr(data, "event", None)
    event_id = getattr(getattr(data, "header", None), "event_id", None)
    operator = getattr(getattr(event, "operator", None), "open_id", None)
    ref = getattr(getattr(event, "context", None), "open_message_id", None)
    value = getattr(getattr(event, "action", None), "value", None)
    if not isinstance(event_id, str) or not EVENT_ID_RE.match(event_id) or operator != open_id or not open_id:
        return None
    if not isinstance(ref, str) or not ref or not isinstance(value, dict) or set(value) != VALUE_KEYS:
        return None
    week, key, action = value["week"], value["key"], value["action"]
    if value["kind"] != "evolve" or action not in ACTIONS or not isinstance(week, str) or not cardindex.WEEK_RE.match(week):
        return None
    try:
        records.parse_key(key)
    except Exception:
        return None
    return Press(event_id, operator, ref, week, key, action)


def _queue(state: Path) -> Path:
    return cardindex.lark_root(state) / "queue"


def _done(state: Path, event_id: str) -> Path:
    return cardindex.lark_root(state) / "done" / f"{event_id}.json"


def _closed(state: Path, event_id: str) -> bool:
    """Whether the press has an outcome. Only a missing done file means open: Path.exists reads any error, such as an
    unreadable done folder, as missing, and a press closed as skipped would be applied again."""
    try:
        _done(state, event_id).stat()
    except FileNotFoundError:
        return False
    return True


def _write_private(path: Path, data: dict) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(json.dumps(data, sort_keys=True, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def enqueue(state: Path, press: Press) -> bool:
    """Queue a press once: a redelivered event id is a no-op (link without replace)."""
    folder = _queue(state)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = folder / f".{press.event_id}.tmp-{os.getpid()}"
    _write_private(tmp, {"press": asdict(press), "failures": 0, "queued": time.time_ns()})
    try:
        os.link(tmp, folder / f"{press.event_id}.json")
        return True
    except FileExistsError:
        return False
    finally:
        tmp.unlink(missing_ok=True)


def _queued_at(path: Path) -> int:
    """When the press was queued. A retry rewrites its file, so the order comes from the file's content, not its mtime;
    an unreadable file, which only closes, falls back to its mtime."""
    try:
        return int(json.loads(path.read_text())["queued"])
    except (OSError, ValueError, KeyError, TypeError):
        return path.stat().st_mtime_ns


def pending(state: Path) -> list[Path]:
    """Queued presses without an outcome, in the order they were queued. A queue folder that cannot be listed raises:
    glob would read it as empty, and every press already answered 处理中 would be silently dropped."""
    try:
        entries = list(_queue(state).iterdir())
    except FileNotFoundError:
        return []
    open_ = [p for p in entries if p.suffix == ".json" and not p.name.startswith(".") and not _closed(state, p.stem)]
    return sorted(open_, key=lambda p: (_queued_at(p), p.name))


@dataclass(frozen=True)
class Result:
    outcome: str                 # applied, already, skipped, refused
    detail: str                  # local only (the done file); may hold an error's text
    states: dict                 # key -> lifecycle state of every key on the card, read under the lock
    reply: str                   # what Lark gets: a fixed sentence with the key and a command, nothing else


def marker(event_id: str) -> str:
    """The press's identity in the action log, so a replay after a crash finds its own transition (REF_RE-safe)."""
    return "ev" + hashlib.sha256(event_id.encode()).hexdigest()[:16]


class Undecided(StoreBusy):
    """An action log cannot be read, so whether the press already landed is unknown: wait, uncounted."""


def _logged(ctx, mark: str) -> bool:
    try:
        logs = ontology.read_action_logs(ctx.repo, ontology.local_for(ctx.state))
    except OSError as error:
        raise Undecided(f"cannot read an action log: {error}") from error
    return any(mark.encode() in raw for _, raw in logs)


def target_text(store: ontology.Store, view: ontology.View, key: str) -> str | None:
    """The one text a press would act on, from the key's current state: the live file, the archived file, or the
    tombstone `restore` would choose. None when there is none (or the choice is ambiguous)."""
    state = ontology.state_of(view, key)
    rel = {"active": ontology.record_path(key), "archived": ontology.archive_path(key)}.get(state)
    if rel is not None:
        raw = view.files.get(rel)
        return raw.decode() if raw is not None else None
    if state == "retracted":
        try:
            return retire._choose_stone(store, view, key)[1].record
        except Exception:
            return None
    return None


def _note_unknown(state: Path, press: Press) -> None:
    path = cardindex.lark_root(state) / "unknown.json"
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        data = {"count": 0}
    _write_private(path, {"count": data["count"] + 1, "last": time.time(), "week": press.week})


def _unsettled(ctx) -> bool:
    """A transition wrote its journal and has not finished (a failed commit, a recovery that failed again). Any error
    then is not this press's verdict: the press waits, uncounted, until a pass recovers the journal and the event
    marker says whether it landed."""
    return ontology.local_for(ctx.state).journal.exists()


def apply_press(ctx, press: Press) -> Result:
    """Apply one press. Raises StoreBusy when memsync.lock is held, and re-raises any error while a transition's
    journal remains; the caller keeps the press queued."""
    from . import cli

    index = cardindex.read_index(ctx.state, press.week)
    mark = marker(press.event_id)
    done_text = f"{press.key}: {press.action} done; not published until you run publish"
    card_ok = index is not None and index.ref == press.ref
    with ctx.lock_nowait():
        store = ctx.store()
        store.recover()
        if _logged(ctx, mark):
            # This press's transition landed before its outcome was written (a crash, a recovered journal), maybe
            # while its card's index still existed: never apply it twice, and never let a store that cannot be read
            # now turn it into a failure.
            try:
                view = store.view()
                states = {k: ontology.state_of(view, k) for k in index.keys} if card_ok else {}
            except Exception:
                states = {}
            return Result("applied", "replayed; the transition was already logged", states, done_text)
        if not card_ok:
            _note_unknown(ctx.state, press)
            text = "this card was not sent by this Mac, or it is older than 30 days; use the terminal"
            return Result("refused", text, {}, text)
        if press.key not in index.keys:
            text = f"{press.key} is not on this card; use the terminal"
            return Result("refused", text, {}, text)
        terminal = f"`{command()} {press.action} {press.key}`"
        cli.prepare(ctx, store)
        view = store.view()
        states = {k: ontology.state_of(view, k) for k in index.keys}
        text = target_text(store, view, press.key)
        if text is None or cardindex.text_hash(text) != index.hashes.get(press.key):
            reply = f"{press.key} changed since the card was sent; run {terminal} in the terminal if you still want it"
            return Result("refused", reply, states, reply)
        before = ontology.state_of(view, press.key)
        if before not in FITS[press.action]:
            outcome, reply = "already", f"{press.key} is already {before}"
            detail = reply
        else:
            run = retire.retract if press.action == "retract" else retire.restore
            index_errors: list[str] = []

            def reindex() -> None:
                # A rebuild that fails after the commit (StoreMoved and StoreBusy included) does not undo the change;
                # it is reported, not refused.
                try:
                    ctx.reindex()
                except Exception as error:
                    index_errors.append(f"{type(error).__name__}: {error}")

            try:
                done = run(store, press.key, reindex, rule=RULES[press.action], marker=mark)
            except MemsyncError as error:
                if _unsettled(ctx):
                    raise
                # A refusal the store states before writing anything (no longer the evolve host, the name taken).
                return Result("refused", f"{type(error).__name__}: {error}", states,
                              f"{press.key} could not be changed here; run {terminal} in the terminal to see why")
            outcome = "applied" if done.applied else "skipped"
            if done.applied:
                reply = done_text
                if index_errors:
                    reply += f"; the index rebuild failed, run `{command()} rebuild`"
                detail = reply + ("; " + "; ".join(index_errors) if index_errors else "")
            else:
                reply = f"{press.key} has uncommitted changes; resolve them, then run {terminal}"
                detail = reply
        after = store.view()
        return Result(outcome, detail, {k: ontology.state_of(after, k) for k in index.keys}, reply)


class Channel(Protocol):
    def update_card(self, ref: str, card_json: str) -> None: ...
    def notice(self, text: str) -> None: ...


def _say(channel: Channel, text: str) -> bool:
    try:
        channel.notice(f"silex-memory: {text}")
        return True
    except Exception:  # a reply that cannot be sent changes nothing; the outcome is already written
        return False


def status_lines(state: Path, home: Path) -> list[str]:
    """What `status` says about the card's buttons: whether the listener can answer, each press still queued and why,
    presses that need the terminal, and presses on cards this Mac never sent. Nothing when there is none of it."""
    root = cardindex.lark_root(state)
    lines = []
    if cardindex.listener_plist(home).exists():
        lines.append("lark buttons: listener loaded" if cardindex.listener_ready(home)
                     else "lark buttons: WARN listener installed but not loaded; presses get no answer")
    try:
        queued = pending(state)
    except OSError as error:
        queued = []
        lines.append(f"lark presses: FAIL the press queue cannot be read ({error.strerror}); presses wait until it can")
    for path in queued:
        try:
            data = json.loads(path.read_text())
            press = data["press"]
            why = data.get("waiting") or (f"{data['failures']} failure(s) so far" if data.get("failures") else "queued")
            lines.append(f"lark press:  {press['action']} {press['key']} waits ({why})")
        except (OSError, ValueError, KeyError, TypeError):
            lines.append(f"lark press:  {path.name} cannot be read; it closes once any change it started settles")
    needs = 0
    try:
        outcomes = cardindex.listing(root / "done")
    except OSError as error:
        outcomes = []
        lines.append(f"lark presses: FAIL the press outcomes cannot be read ({error.strerror}); the listener stops at "
                     "the next press until they can")
    for done in sorted(outcomes):
        try:
            needs += json.loads(done.read_text()).get("outcome") == "needs-terminal"
        except (OSError, ValueError, AttributeError):
            continue
    if needs:
        lines.append(f"lark presses: {needs} in the last 30 days could not be done from Lark; use retract or restore in the terminal")
    try:
        unknown = json.loads((root / "unknown.json").read_text())
        if unknown.get("count"):
            lines.append(f"lark presses: {unknown['count']} on cards this Mac did not send or older than 30 days "
                         f"(last for {unknown.get('week')}); a review listener on another Mac may share the Lark app")
    except (OSError, ValueError, AttributeError):
        pass
    return lines


def _close_unreadable(ctx, path: Path, error: Exception, now: float) -> str:
    """A queue file that cannot be read would stop the worker on every pass: close it under its own name (the event
    id), but only once its transition, if it started one, has settled, and as applied when its marker is logged."""
    done = _done(ctx.state, path.stem)
    if _closed(ctx.state, path.stem):
        return "done"
    try:
        if _unsettled(ctx):
            with ctx.lock_nowait():
                ctx.store().recover()
        landed = _logged(ctx, marker(path.stem))
    except StoreMoved:
        raise
    except Exception:
        return "busy"
    if landed:
        outcome = {"outcome": "applied", "detail": f"unreadable press ({error}); its transition was already logged"}
    else:
        outcome = {"outcome": "needs-terminal", "detail": f"unreadable press: {error}"}
    _write_private(done, {**outcome, "time": now})
    return "done"


def process(ctx, path: Path, channel: Channel, now: float | None = None) -> str:
    """Handle one queued press: "done" (an outcome is written), "busy" (the store is locked or a transition waits to be
    finished; retry later, uncounted, the reason kept in the queue file as "waiting")
    or "retry" (an unexpected failure, counted; the third closes the press as needs-terminal)."""
    now = time.time() if now is None else now
    try:
        data = json.loads(path.read_text())
        press = Press(**data["press"])
    except (OSError, ValueError, TypeError, KeyError) as error:
        return _close_unreadable(ctx, path, error, now)
    done = _done(ctx.state, press.event_id)
    if _closed(ctx.state, press.event_id):
        return "done"
    try:
        result = apply_press(ctx, press)
    except StoreMoved:
        raise  # the listener exits and launchd restarts it on the moved store
    except Exception as error:
        if isinstance(error, StoreBusy) or _unsettled(ctx):
            data.setdefault("busy_since", now)
            data["waiting"] = f"{type(error).__name__}: {error}"
            if now - data["busy_since"] >= BUSY_NOTICE_SECONDS and not data.get("busy_told"):
                data["busy_told"] = _say(channel, f"the store is busy (an evolve run, a terminal command, a change waiting to be finished, or an action log it cannot read); {press.key} will be done when it is free")
            _write_private(path, data)
            return "busy"
        data["failures"] = data.get("failures", 0) + 1
        if data["failures"] < RETRY_LIMIT:
            _write_private(path, data)
            return "retry"
        _write_private(done, {"outcome": "needs-terminal", "detail": f"{type(error).__name__}: {error}", "time": now})
        _say(channel, f"{press.key} could not be done from Lark; run `{command()} {press.action} {press.key}` in the terminal")
        return "done"
    _write_private(done, {"outcome": result.outcome, "detail": result.detail, "time": now})
    index = cardindex.read_index(ctx.state, press.week)
    # The index is read again after the lock: the week's card may have been sent again since.
    if result.outcome in ("applied", "already") and result.states and index is not None and index.ref == press.ref \
            and index.payload:
        try:
            # The card was fitted for the largest states at send time, so the same item set always fits.
            channel.update_card(press.ref, card.card_json(index.payload, {"week": press.week, "states": result.states}))
            return "done"
        except Exception:
            pass
    _say(channel, result.reply)
    return "done"
