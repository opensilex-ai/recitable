"""The review listener: the Lark long connection, the press handler and the one worker thread that applies presses.

The handler runs on the SDK's thread and has 3 s: it checks only the paired open_id, writes the press to the queue
(complete or absent) and answers "处理中". It takes no lock and never applies anything. The worker applies queued
presses one at a time, oldest first, through `apply.apply`; on start it removes stale claims and replays every queue
file without an outcome. A press whose apply keeps raising is retried RETRY_LIMIT times, then closed as needs-terminal
and recorded in listener-poison.json for status, so it cannot hold up the presses behind it (plan: Processes >
Listener, Applying a press, D7).
"""

from __future__ import annotations

import os
import threading
import time
from typing import Any, Callable

from .. import EXIT_LOCKED, StoreMoved
from ..capture import cli as capture_cli
from . import Layout, read_json, write_json
from . import apply
from . import state
from .lark import LarkChannel, client_for, paired_app, press_of

LISTENER_LABEL = "ai.opensilex.silex-memory.review-listener"
TOAST = "处理中"
RETRY_SECONDS = 30.0
RETRY_LIMIT = 3
POISON_DETAIL = "internal error"


def toast(content: str, kind: str = "info") -> dict:
    return {"toast": {"type": kind, "content": content}}


def log(lay: Layout, line: str) -> None:
    """listener.log holds event ids and outcomes, never candidate text."""
    try:
        lay.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(lay.root / "listener.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, f"{time.strftime('%Y-%m-%d %H:%M:%S')} {line}\n".encode())
        finally:
            os.close(fd)
    except OSError:
        pass


def handle(lay: Layout, paired: str, data: Any, wake: threading.Event | None = None) -> dict:
    """The card.action.trigger handler: queue the press, then answer. No lock, no apply."""
    press = press_of(data)
    if press is None:
        return toast("这个按钮无法识别", "error")
    if press.operator != paired:
        return toast("只有配对的用户可以操作这张卡片", "error")
    state.enqueue(lay, press)
    if wake is not None:
        wake.set()
    return toast(TOAST)


def unknown_marker(lay: Layout):
    return lay.root / "unknown-digest.json"


def note_unknown(lay: Layout, press: state.Press, now: float | None = None) -> bool:
    """A press for a digest this Mac never built suggests a second Mac on the same app (D7); status shows it."""
    if state.read_digest(lay, press.digest_id) is not None:
        return False
    previous = read_json(unknown_marker(lay))
    count = previous.get("count", 0) if isinstance(previous, dict) else 0
    write_json(unknown_marker(lay), {"event_id": press.event_id, "digest_id": press.digest_id,
                                     "at": time.time() if now is None else now, "count": count + 1})
    log(lay, f"unknown digest {press.digest_id} in press {press.event_id}")
    return True


def poison_marker(lay: Layout):
    return lay.root / "listener-poison.json"


def give_up(lay: Layout, press: state.Press, errors: list[str], now: float | None = None) -> bool:
    """Close a press that kept raising: a needs-terminal outcome without the error text, its claim released, and the
    marker status reads. False when even that failed, so the next attempt tries again."""
    stamp = time.time() if now is None else now
    try:
        with state.locked(lay):
            apply.refuse(lay, press, "needs-terminal", POISON_DETAIL, stamp)
            state.remove_claim(lay, press.event_id)
        previous = read_json(poison_marker(lay))
        count = previous.get("count", 0) if isinstance(previous, dict) else 0
        write_json(poison_marker(lay), {"event_id": press.event_id, "digest_id": press.digest_id,
                                        "error": errors[-1], "attempts": len(errors), "at": stamp,
                                        "count": count + 1})
    except Exception as error:
        log(lay, f"press {press.event_id} could not be closed: {type(error).__name__}")
        return False
    log(lay, f"press {press.event_id} closed as needs-terminal after {len(errors)} failures: {errors[-1]}")
    return True


def _exit_for_restart() -> None:
    os._exit(EXIT_LOCKED)


def work(lay: Layout, channel: LarkChannel, *, repo: capture_cli.Repo, host: str = "Mac",
         stop: threading.Event | None = None, retry: float = RETRY_SECONDS,
         on_moved: Callable[[], None] = _exit_for_restart) -> int:
    """Apply queued presses until the channel's press stream ends or `stop` is set; returns the number applied."""
    stop = stop or threading.Event()
    removed = state.clear_stale_claims(lay)
    if removed:
        log(lay, f"removed {removed} stale claim(s)")
    applied = 0
    failures: dict[str, list[str]] = {}
    for press in channel.presses():
        if stop.is_set():
            break
        note_unknown(lay, press)
        try:
            record = apply.apply(lay, press, repo=repo, channel=channel, host=host)
        except StoreMoved:
            log(lay, f"press {press.event_id} waits: the record store moved or a move is unfinished")
            on_moved()
            return applied
        except Exception as error:
            errors = failures.setdefault(press.event_id, [])
            errors.append(type(error).__name__)
            log(lay, f"press {press.event_id} failed: {errors[-1]} (attempt {len(errors)})")
            if len(errors) > RETRY_LIMIT and give_up(lay, press, errors):
                continue
            if channel.wake is None or stop.wait(retry):
                break
            continue
        applied += 1
        log(lay, f"press {press.event_id} {press.action}: {record.get('outcome')}")
    return applied


def dispatcher(lay: Layout, paired: str, wake: threading.Event):
    import lark_oapi as lark
    from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTriggerResponse

    def on_trigger(data):
        return P2CardActionTriggerResponse(handle(lay, paired, data, wake))

    return lark.EventDispatcherHandler.builder("", "").register_p2_card_action_trigger(on_trigger).build()


def serve(lay: Layout, config: dict, *, repo: capture_cli.Repo, secret_reader=None) -> None:
    """Run until killed: the worker thread, then the long connection on this thread (KeepAlive restarts it)."""
    import lark_oapi as lark

    app_id, paired, secret, domain = paired_app(config, secret_reader)
    wake = threading.Event()
    channel = LarkChannel(client_for(app_id, secret, domain), paired, lay=lay, wake=wake)
    worker = threading.Thread(target=work, args=(lay, channel), kwargs={"repo": repo, "host": config.get("host", "Mac")},
                              name="review-worker", daemon=True)
    worker.start()
    log(lay, "listener started")
    lark.ws.Client(app_id, secret, event_handler=dispatcher(lay, paired, wake), domain=domain,
                   log_level=lark.LogLevel.WARNING).start()
