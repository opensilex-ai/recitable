"""Confinement for capture: the loopback URL rule, the opener, the sandbox profiles and a capped child.

The child pattern (its own session, `alarm` before exec, `killpg` before reaping) is capture's copy of
`memsync/bin/codex_prompt_hook.py`'s `run_confined` with the output cap as a parameter (plan F6); that file is not edited.
"""

from __future__ import annotations

import errno
import http.client
import json
import os
import select
import selectors
import signal
import socket
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

LOOPBACK_HOSTS = ("localhost", "127.0.0.1")
# C15: no outbound connection beyond loopback (plan K2).
NETWORK_CLAUSE = '(version 1)(allow default)(deny network-outbound)(allow network-outbound (remote ip "localhost:*"))'


class TransportError(Exception):
    """No response at all: the address refused, timed out or reset before a status line."""

    def __init__(self, reason: str = "connect"):
        super().__init__(reason)
        self.reason = reason


def loopback_url(url: str) -> str:
    """url when it is plain http to a loopback host, else ValueError ([::1] is refused, plan K2)."""
    if not isinstance(url, str):
        raise ValueError("url must be a string")
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "http":
        raise ValueError(f"refusing {parts.scheme or 'no'} scheme in {url!r}; only http is allowed")
    if parts.hostname not in LOOPBACK_HOSTS:
        raise ValueError(f"refusing host {parts.hostname!r}; only {LOOPBACK_HOSTS} are allowed")
    return url


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect instead of following it, so a loopback request cannot be bounced elsewhere."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401 - urllib's signature
        raise urllib.error.HTTPError(req.full_url, code, f"redirect refused: {newurl}", headers, fp)


def opener() -> urllib.request.OpenerDirector:
    """An opener with no proxy handler and redirects refused (plan K2)."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def _parse(data: bytes):
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None


def _reason(error: BaseException) -> str:
    inner = getattr(error, "reason", error)
    text = str(inner).lower()
    if isinstance(inner, (socket.timeout, TimeoutError)) or "timed out" in text or "timeout" in text:
        return "timeout"
    return "connect"


def _fetch(request: urllib.request.Request, timeout: float) -> tuple[int, object]:
    try:
        with opener().open(request, timeout=timeout) as response:
            return response.status, _parse(response.read())
    except urllib.error.HTTPError as error:
        try:
            data = error.read()
        except (OSError, http.client.HTTPException):
            data = b""
        return error.code, _parse(data)
    except urllib.error.URLError as error:
        raise TransportError(_reason(error)) from None
    except (OSError, http.client.HTTPException, ValueError) as error:
        raise TransportError(_reason(error)) from None


def get_json(url: str, timeout: float) -> tuple[int, object]:
    """GET a loopback url: (status, parsed JSON or None); TransportError when there is no response."""
    loopback_url(url)
    return _fetch(urllib.request.Request(url, method="GET"), timeout)


def post_json(url: str, body: dict, timeout: float) -> tuple[int, object]:
    """POST a JSON body to a loopback url: (status, parsed JSON or None); TransportError on no response."""
    loopback_url(url)
    data = json.dumps(body).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    return _fetch(request, timeout)


def _escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"')


def _deny_write(path: Path | str) -> str:
    return f'(deny file-write* (subpath "{_escape(os.path.realpath(path))}"))'


def _deny_writes(paths: Iterable[Path | str]) -> str:
    return "".join(_deny_write(path) for path in paths)


def client_profile(state_root: Path, protected: Iterable[Path]) -> str:
    """The extraction child: loopback only, and no write into capture state or any protected path."""
    return NETWORK_CLAUSE + _deny_write(state_root) + _deny_writes(protected)


def server_profile(ollama_home: Path, state_root: Path, protected: Iterable[Path],
                   models_dir: Path | None = None) -> str:
    """The private model server: loopback only; it writes neither the Ollama home, the model store (which may lie
    outside that home), capture state nor any protected path."""
    extra = _deny_write(models_dir) if models_dir is not None else ""
    return NETWORK_CLAUSE + _deny_write(ollama_home) + extra + _deny_write(state_root) + _deny_writes(protected)


@dataclass(frozen=True)
class ChildResult:
    ok: bool
    stdout: bytes
    reason: str  # "", "deadline", "output-cap", "exit:<n>", "signal:<n>", "spawn:<errno>"


def exits_within(pid: int, timeout: float) -> bool:
    """Whether the child exits within timeout, left unreaped so its pid, the group id, cannot be reused yet.
    kqueue, as in the hook: os.waitid is missing from Python on macOS and waitpid rejects WNOWAIT there."""
    queue = select.kqueue()
    try:
        event = select.kevent(pid, select.KQ_FILTER_PROC, select.KQ_EV_ADD | select.KQ_EV_ONESHOT, select.KQ_NOTE_EXIT)
        return bool(queue.control([event], 1, max(0.0, timeout)))
    finally:
        queue.close()


def run_child(argv: list[str], stdin: bytes, env: dict[str, str], cap: int, alarm_s: int, kill_s: float) -> ChildResult:
    """Run argv in its own session with alarm(alarm_s) armed before exec; output up to cap; killpg before reaping."""

    def arm() -> None:
        signal.signal(signal.SIGALRM, signal.SIG_DFL)
        signal.alarm(alarm_s)

    try:
        proc = subprocess.Popen(
            argv,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            preexec_fn=arm,
        )
    except OSError as error:
        name = errno.errorcode.get(error.errno or 0, str(error.errno or 0))
        return ChildResult(False, b"", f"spawn:{name}")
    try:
        proc.stdin.write(stdin)
        proc.stdin.close()
    except OSError:
        pass

    chunks: list[bytes] = []
    size = 0
    eof = False
    over = False
    deadline = time.monotonic() + kill_s
    with selectors.DefaultSelector() as selector:
        selector.register(proc.stdout, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if not selector.select(remaining):
                continue
            data = os.read(proc.stdout.fileno(), 65536)
            if not data:
                eof = True
                break
            if size + len(data) > cap:
                over = True
                break
            chunks.append(data)
            size += len(data)
    exited = eof and not over and exits_within(proc.pid, deadline - time.monotonic())
    _killpg(proc.pid, signal.SIGKILL)
    proc.stdout.close()
    returncode = proc.wait()
    if over:
        return ChildResult(False, b"", "output-cap")
    if returncode == -signal.SIGALRM or not exited:
        return ChildResult(False, b"".join(chunks), "deadline")
    if returncode < 0:
        return ChildResult(False, b"".join(chunks), f"signal:{-returncode}")
    if returncode != 0:
        return ChildResult(False, b"".join(chunks), f"exit:{returncode}")
    return ChildResult(True, b"".join(chunks), "")


def _killpg(pgid: int, sig: int) -> None:
    try:
        os.killpg(pgid, sig)
    except OSError:
        pass
