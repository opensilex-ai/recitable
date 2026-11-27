"""The evolve card listener: a lock-free handler and one queued-press worker."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

from .. import EXIT_LOCKED, StoreMoved
from ..review.lark import LarkChannel, client_for, paired_app
from . import buttons, cardindex

TOAST = "处理中"
RETRY_SECONDS = 30.0
PRUNE_SECONDS = 86400.0


def toast(content: str, kind: str = "info") -> dict:
    return {"toast": {"type": kind, "content": content}}


def log(state: Path, event_id: str, outcome: str) -> None:
    """Append only an event id and a scheduling outcome, never record text."""
    if not buttons.EVENT_ID_RE.fullmatch(event_id):
        event_id = "-"
    try:
        root = cardindex.lark_root(state)
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(root / "listener.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, f"{event_id} {outcome}\n".encode("utf-8"))
        finally:
            os.close(fd)
    except OSError:
        pass


def handle(state: Path, paired: str, data, wake: threading.Event | None = None) -> dict:
    """Validate and queue without taking the store lock or applying a press."""
    press = buttons.parse(data, paired)
    if press is None:
        return toast("这个按钮无法识别或不是配对用户", "error")
    try:
        buttons.enqueue(state, press)
    except OSError:
        return toast("这个按钮现在无法处理，请在终端操作", "error")
    if wake is not None:
        wake.set()
    return toast(TOAST)


def _exit_for_restart() -> None:
    os._exit(EXIT_LOCKED)


def _exit_crashed() -> None:
    os._exit(1)


def work(ctx, channel, *, stop: threading.Event, wake: threading.Event,
         retry: float = RETRY_SECONDS, on_moved=_exit_for_restart, clock=time.time) -> int:
    """Schedule oldest-first presses; retry busy and failed presses after a wait."""
    completed = 0
    next_prune = None
    while not stop.is_set():
        now = clock()
        if next_prune is None or now >= next_prune:
            try:
                cardindex.prune(ctx.state)
            except OSError as error:
                log(ctx.state, "-", f"prune failed: {type(error).__name__}")
            next_prune = now + PRUNE_SECONDS

        for path in buttons.pending(ctx.state):
            if stop.is_set():
                break
            try:
                outcome = buttons.process(ctx, path, channel, clock())
            except StoreMoved:
                log(ctx.state, path.stem, "store-moved")
                on_moved()
                return completed
            log(ctx.state, path.stem, outcome)
            if outcome == "done":
                completed += 1
                continue
            if outcome in ("busy", "retry"):
                break

        if stop.is_set():
            break
        wake.wait(retry)
        wake.clear()
    return completed


def run_worker(ctx, channel, *, stop: threading.Event, wake: threading.Event, on_crash=_exit_crashed) -> None:
    """The worker thread's body: a worker that dies would leave presses answered 处理中 and never applied, so any
    unexpected error ends the process and launchd restarts it."""
    try:
        work(ctx, channel, stop=stop, wake=wake)
    except Exception as error:
        log(ctx.state, "-", f"worker crashed: {type(error).__name__}")
        on_crash()


def dispatcher(state: Path, paired: str, wake: threading.Event):
    import lark_oapi as lark
    from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTriggerResponse

    def on_trigger(data):
        return P2CardActionTriggerResponse(handle(state, paired, data, wake))

    return lark.EventDispatcherHandler.builder("", "").register_p2_card_action_trigger(on_trigger).build()


def serve(ctx, config: dict, secret_reader=None) -> None:
    """Run the worker and the app's long connection until stopped."""
    import lark_oapi as lark

    app_id, paired, secret, domain = paired_app(config, secret_reader)
    stop = threading.Event()
    wake = threading.Event()
    channel = LarkChannel(client_for(app_id, secret, domain), paired)
    worker = threading.Thread(
        target=run_worker,
        args=(ctx, channel),
        kwargs={"stop": stop, "wake": wake},
        name="evolve-worker",
        daemon=True,
    )
    worker.start()
    try:
        lark.ws.Client(
            app_id,
            secret,
            event_handler=dispatcher(ctx.state, paired, wake),
            domain=domain,
            log_level=lark.LogLevel.WARNING,
        ).start()
    finally:
        stop.set()
        wake.set()
        worker.join(timeout=1.0)
