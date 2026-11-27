"""One-time setup: `memsync review pair` binds the user's Lark open_id, `memsync review login` the judge's Codex home.

Pairing runs its own short-lived long connection, so it refuses while the listener agent is loaded: two connections
would split presses at random (F2). It prints a 6-digit code and accepts the first direct message `pair <code>` within
10 minutes, compares in constant time, stops after 3 wrong codes, and stores the sender's open_id in config.json
(0600, no secret) (plan: Processes > Pairing, Judge).
"""

from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any, Callable

from .. import EXIT_INVALID, EXIT_LOCKED, MemsyncError, footprint
from .. import command as memsync_command
from . import FILE_MODE, Layout, ensure_private_dir, read_json, write_json
from .lark import LARK_DOMAIN, LarkChannel, client_for
from .listener import LISTENER_LABEL

PAIR_SECONDS = 10 * 60
WRONG_LIMIT = 3
DEFAULT_HOUR = 9
DEFAULT_LAUNCHCTL = "/bin/launchctl"
PAIR_RE = re.compile(r"^\s*pair\s+(\S+)\s*$", re.IGNORECASE)


def config_path(lay: Layout) -> Path:
    return lay.root / "config.json"


def read_config(lay: Layout) -> dict:
    data = read_json(config_path(lay))
    return data if isinstance(data, dict) else {}


def update_config(lay: Layout, **values: Any) -> dict:
    config = {**read_config(lay), **values}
    write_json(config_path(lay), config)
    return config


def launchctl() -> str:
    return os.environ.get("SILEX_MEMORY_LAUNCHCTL") or DEFAULT_LAUNCHCTL


def listener_loaded(command: str | None = None, label: str = LISTENER_LABEL) -> bool:
    proc = subprocess.run([command or launchctl(), "print", f"gui/{os.getuid()}/{label}"],
                          capture_output=True, text=True, timeout=30)
    return proc.returncode == 0


class Pairing:
    """The state of one pairing attempt; `on_message` runs on the SDK's thread."""

    def __init__(self, code: str) -> None:
        self.code = code
        self.wrong = 0
        self.open_id: str | None = None
        self.finished = threading.Event()
        self._lock = threading.Lock()

    def on_message(self, data: Any) -> None:
        event = getattr(data, "event", None)
        message = getattr(event, "message", None)
        sender = getattr(getattr(event, "sender", None), "sender_id", None)
        open_id = getattr(sender, "open_id", None)
        if getattr(message, "chat_type", None) != "p2p" or getattr(message, "message_type", None) != "text":
            return
        try:
            text = json.loads(getattr(message, "content", None) or "{}").get("text", "")
        except (ValueError, AttributeError):
            return
        match = PAIR_RE.match(text if isinstance(text, str) else "")
        if match is None or not isinstance(open_id, str) or not open_id:
            return
        with self._lock:
            if self.finished.is_set():
                return
            if hmac.compare_digest(match.group(1).encode(), self.code.encode()):
                self.open_id = open_id
                self.finished.set()
                return
            self.wrong += 1
            if self.wrong >= WRONG_LIMIT:
                self.finished.set()


def connect(app_id: str, secret: str, domain: str, on_message: Callable[[Any], None]) -> None:
    """Start a long connection on a daemon thread; it ends with the process."""
    import lark_oapi as lark

    handler = lark.EventDispatcherHandler.builder("", "").register_p2_im_message_receive_v1(on_message).build()
    client = lark.ws.Client(app_id, secret, event_handler=handler, domain=domain, log_level=lark.LogLevel.WARNING)
    threading.Thread(target=client.start, name="review-pair", daemon=True).start()


def pair(lay: Layout, *, app_id: str, repo: Path, host: str | None = None, domain: str = LARK_DOMAIN,
         secret_reader=None, connect_fn=connect, command: str | None = None, code: str | None = None,
         seconds: float = PAIR_SECONDS, out: Callable[[str], None] = print, confirm: bool = True,
         home: Path | None = None) -> str:
    """Bind the sender of `pair <code>` and write config.json; returns the paired open_id."""
    from .secret import app_secret

    if listener_loaded(command):
        raise MemsyncError(EXIT_LOCKED, f"the review listener is loaded and would take the pairing message; stop it "
                                        f"first: launchctl bootout gui/{os.getuid()}/{LISTENER_LABEL}")
    evolve = footprint.EVOLVE_LISTENER_LABEL
    if ((home or Path.home()) / "Library" / "LaunchAgents" / f"{evolve}.plist").exists() or listener_loaded(command, evolve):
        raise MemsyncError(EXIT_LOCKED, f"the evolve Lark listener ({evolve}) is installed on this Mac, and one Lark app "
                                        f"pairs with one listener; run {memsync_command()} setup --evolve host without "
                                        f"--lark to remove it first, or, when it has no plist, launchctl bootout "
                                        f"gui/{os.getuid()}/{evolve}")
    secret = (secret_reader or app_secret)(app_id)
    attempt = Pairing(code or f"{secrets.randbelow(10 ** 6):06d}")
    connect_fn(app_id, secret, domain, attempt.on_message)
    out(f"Send this direct message to the silex-memory bot in Lark within {int(seconds // 60)} minutes:  "
        f"pair {attempt.code}")
    if not attempt.finished.wait(seconds):
        raise MemsyncError(EXIT_INVALID, f"no pairing message arrived in time; run {memsync_command()} review pair again")
    if attempt.open_id is None:
        raise MemsyncError(EXIT_INVALID, f"pairing stopped after {WRONG_LIMIT} wrong codes; run {memsync_command()} review pair "
                                         f"again")
    config = read_config(lay)
    update_config(lay, app_id=app_id, domain=domain, open_id=attempt.open_id, channel="lark",
                  repo=str(Path(repo).resolve()),
                  host=host or config.get("host") or "Mac", hour=config.get("hour", DEFAULT_HOUR))
    out(f"paired: {attempt.open_id} (config {config_path(lay)})")
    if confirm:
        try:
            LarkChannel(client_for(app_id, secret, domain), attempt.open_id).notice("silex-memory：已与这台 Mac 配对")
        except Exception as error:
            out(f"paired, but the confirmation message failed: {type(error).__name__}")
    return attempt.open_id


def login(lay: Layout, codex: str | None = None) -> int:
    """Run `codex login` against the judge's own CODEX_HOME; ~/.codex is never read or copied."""
    binary = codex or shutil.which("codex")
    if binary is None:
        raise MemsyncError(EXIT_INVALID, "codex is not on PATH; install the Codex CLI first")
    home = ensure_private_dir(lay.codex_home)
    env = {**os.environ, "CODEX_HOME": str(home)}
    code = subprocess.run([binary, "login"], env=env).returncode
    auth = home / "auth.json"
    if auth.is_file():
        auth.chmod(FILE_MODE)
    return code
