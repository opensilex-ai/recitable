"""The private model server of one capture run (plan: The private model server, steps 0-6).

`start` recovers from an earlier run, writes daemon.json, spawns the guard with its stdin the read end of a pipe only
this process writes, proves cloud models are refused, and gates the model by tag, digest, `gguf` format and a
modelfile whose single FROM names a blob under the models directory. `check` runs before every chat request; `stop`
closes the pipe, waits for the guard, and checks that the process group is empty.
"""

from __future__ import annotations

import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

from .. import EXIT_OFFLINE, MemsyncError
from . import confine, state

CLOUD_MODEL = "gpt-oss:20b-cloud"
GUARD = state.RUNNER_DIR / "capture_server_guard.py"
TMP_PREFIX = "silex-capture-"
VERSION_WAIT = 30.0
GUARD_WAIT = 15.0
KILL_WAIT = 5.0
GROUP_EMPTY_WAIT = 2.0
RECOVER_TERM_WAIT = 10.0
RECOVER_KILL_WAIT = 5.0
BLOB_RE = re.compile(r"sha256-[0-9a-f]{64}")
# Ollama's warning when a prompt exceeds the window; it then keeps 4 tokens and the tail (capture-gate/probe/ctx_window.out).
TRUNCATION_MARK = b"truncating input prompt"


class ServerError(MemsyncError):
    """A failure of the private model server; its message is the FAIL reason (plan: exit 4)."""

    def __init__(self, reason: str):
        super().__init__(EXIT_OFFLINE, reason)
        self.reason = reason


@dataclass
class Server:
    settings: state.Settings
    port: int
    pgid: int
    token: str
    tmpdir: Path
    model: str
    model_digest: str
    proc: subprocess.Popen | None = field(default=None, repr=False, compare=False)
    pipe_fd: int | None = field(default=None, repr=False, compare=False)

    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


# process helpers


def _run(argv: list[str], timeout: float = 10.0) -> str | None:
    """stdout of a lookup; "" when it found nothing; None when it could not tell. lsof and ps -g report "nothing
    found" as exit 1 with stdout and stderr both empty (measured); exit 1 with a diagnostic is not that."""
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode == 0 or (proc.returncode == 1 and not proc.stdout.strip() and not proc.stderr.strip()):
        return proc.stdout
    return None


def _lsof() -> str:
    return shutil.which("lsof") or "/usr/sbin/lsof"


def _listener(port: int) -> int | None:
    """The pid listening on the TCP port, from lsof -Fp; None when nothing listens. FAIL port when lsof cannot say."""
    output = _run([_lsof(), "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fp"])
    if output is None:
        raise ServerError("port")
    for line in output.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            return int(line[1:])
    return None


def _environment_of(pid: int) -> str:
    """`ps -E` for that one pid only; the record holds the server's environment."""
    return _run(["ps", "-Eww", "-p", str(pid)]) or ""


def _group_stats(pgid: int) -> list[str] | None:
    """The state of every process in the group; None when ps could not tell."""
    output = _run(["ps", "-g", str(pgid), "-o", "stat="])
    if output is None:
        return None
    return [line.strip() for line in output.splitlines() if line.strip()]


def _group_empty(pgid: int) -> bool:
    """True only when ps confirmed that nothing but zombies remains; an inspection failure is not proof."""
    stats = _group_stats(pgid)
    return stats is not None and all(line.startswith("Z") for line in stats)


def _wait_group_empty(pgid: int, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while True:
        if _group_empty(pgid):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def _killpg(pgid: int, sig: int) -> None:
    try:
        os.killpg(pgid, sig)
    except OSError:
        pass


def _refuses(port: int) -> bool:
    connection = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    connection.settimeout(0.5)
    try:
        connection.connect(("127.0.0.1", port))
        return False
    except OSError:
        return True
    finally:
        connection.close()


def _rmtree(path: str | None) -> None:
    """Remove a temporary directory this module names, and nothing else."""
    if not isinstance(path, str) or not path:
        return
    real = os.path.realpath(path)
    base = os.path.realpath(tempfile.gettempdir())
    if os.path.dirname(real) != base or not os.path.basename(real).startswith(TMP_PREFIX):
        return
    shutil.rmtree(real, ignore_errors=True)


def _sweep_tmpdirs(lay: state.Layout) -> None:
    """Remove leftover silex-capture-* directories older than an hour, except the one daemon.json names."""
    record = state.read_json(lay.daemon)
    keep = os.path.realpath(record.get("tmpdir") or "") if isinstance(record, dict) else ""
    now = time.time()
    try:
        entries = list(Path(tempfile.gettempdir()).glob(f"{TMP_PREFIX}*"))
    except OSError:
        return
    for entry in entries:
        try:
            info = entry.lstat()
        except OSError:
            continue
        if not entry.is_dir() or info.st_uid != os.getuid() or now - info.st_mtime < 3600:
            continue
        if keep and os.path.realpath(entry) == keep:
            continue
        shutil.rmtree(entry, ignore_errors=True)


def _server_env(settings: state.Settings, token: str, tmpdir: Path) -> dict[str, str]:
    return {
        "HOME": str(tmpdir),
        "TMPDIR": str(tmpdir),
        "PATH": "/usr/bin:/bin",
        "LANG": "en_US.UTF-8",
        "OLLAMA_HOST": f"127.0.0.1:{settings.port}",
        "OLLAMA_NO_CLOUD": "1",
        "OLLAMA_NOPRUNE": "1",
        "OLLAMA_MODELS": str(settings.models_dir),
        "OLLAMA_KEEP_ALIVE": "5m",
        "OLLAMA_FLASH_ATTENTION": "1",
        "OLLAMA_KV_CACHE_TYPE": "q8_0",
        "SILEX_CAPTURE_SERVER": token,
    }


# recovery, step 1


def _recover(lay: state.Layout, settings: state.Settings) -> None:
    record = state.read_json(lay.daemon)
    if not isinstance(record, dict):
        if lay.daemon.exists():
            with state.locked(lay):
                state.remove(lay, lay.daemon)
        record = None
    if record is not None:
        port = record.get("port")
        token = record.get("token")
        recorded = record.get("pgid")
        listener = _listener(port) if isinstance(port, int) else None
        if listener is None:
            with state.locked(lay):
                state.remove(lay, lay.daemon)
            _rmtree(record.get("tmpdir"))
        else:
            if not isinstance(token, str) or f"SILEX_CAPTURE_SERVER={token}" not in _environment_of(listener):
                raise ServerError("port")
            try:
                group = os.getpgid(listener)
            except OSError:
                raise ServerError("port") from None
            if recorded is not None and group != recorded:
                raise ServerError("port")
            _killpg(group, signal.SIGTERM)
            stopped = _wait_group_empty(group, RECOVER_TERM_WAIT)
            if not stopped:
                _killpg(group, signal.SIGKILL)
                stopped = _wait_group_empty(group, RECOVER_KILL_WAIT)
            if not stopped:
                raise ServerError("port")
            with state.locked(lay):
                state.remove(lay, lay.daemon)
            _rmtree(record.get("tmpdir"))
    if not _refuses(settings.port):
        raise ServerError("port")


# the gate, steps 3 and 4


def _wait_version(server: Server) -> None:
    deadline = time.monotonic() + VERSION_WAIT
    while time.monotonic() < deadline:
        try:
            status, _body = confine.get_json(f"{server.url()}/api/version", 1.0)
        except confine.TransportError:
            status = None
        if status == 200:
            return
        if server.proc is not None and server.proc.poll() is not None:
            raise ServerError("start")
        time.sleep(0.2)
    raise ServerError("start")


def _cloud_proof(server: Server) -> None:
    """`/api/show` for a cloud model must answer 403 `cloud is disabled` before any transcript is read."""
    try:
        status, body = confine.post_json(f"{server.url()}/api/show", {"model": CLOUD_MODEL}, 10.0)
    except confine.TransportError:
        raise ServerError("cloud") from None
    message = body.get("error") if isinstance(body, dict) else None
    if status != 403 or not isinstance(message, str) or "cloud is disabled" not in message:
        raise ServerError("cloud")


def _name_of(entry: dict) -> str:
    for key in ("name", "model"):
        value = entry.get(key)
        if isinstance(value, str):
            return value
    return ""


def _same_model(name: str, model: str) -> bool:
    return name == model or name == model + ":latest" or model == name + ":latest"


def _check_modelfile(modelfile: object, models_dir: Path) -> None:
    if not isinstance(modelfile, str):
        raise ServerError("model")
    lines = [line.strip() for line in modelfile.splitlines() if line.strip()]
    froms = [line[4:].strip() for line in lines if line[:5].upper() == "FROM "]
    if len(froms) != 1 or not froms[0]:
        raise ServerError("model")
    named = Path(froms[0].strip("\"'"))
    if not named.is_absolute():
        named = Path(models_dir) / named
    real = os.path.realpath(named)
    blobs = os.path.realpath(Path(models_dir) / "blobs")
    if os.path.dirname(real) != blobs or not BLOB_RE.fullmatch(os.path.basename(real)) or not os.path.isfile(real):
        raise ServerError("model")


def _gate(server: Server, settings: state.Settings) -> tuple[str, str]:
    try:
        status, body = confine.get_json(f"{server.url()}/api/tags", 10.0)
    except confine.TransportError:
        raise ServerError("model") from None
    if status != 200 or not isinstance(body, dict) or not isinstance(body.get("models"), list):
        raise ServerError("model")
    entry = next((item for item in body["models"]
                  if isinstance(item, dict) and _same_model(_name_of(item), server.model)), None)
    if entry is None:
        raise ServerError("model")
    digest = entry.get("digest")
    if not isinstance(digest, str) or not digest:
        raise ServerError("model")
    try:
        status, show = confine.post_json(f"{server.url()}/api/show", {"model": server.model}, 10.0)
    except confine.TransportError:
        raise ServerError("model") from None
    if status != 200 or not isinstance(show, dict):
        raise ServerError("model")
    details = show.get("details")
    if not isinstance(details, dict) or details.get("format") != "gguf":
        raise ServerError("model")
    _check_modelfile(show.get("modelfile"), settings.models_dir)
    return server.model, digest


# the public interface


def start(lay: state.Layout, settings: state.Settings) -> Server:
    """Steps 0-4: recover, spawn the guard, wait for /api/version, prove cloud is off, gate the model."""
    if settings.model not in state.ALLOWED_MODELS:
        raise ServerError("model")
    _sweep_tmpdirs(lay)
    _recover(lay, settings)
    port = settings.port
    token = secrets.token_hex(16)
    started = time.time()
    tmpdir = Path(tempfile.mkdtemp(prefix=TMP_PREFIX))
    try:
        os.chmod(tmpdir, 0o700)
    except OSError:
        pass
    argv = [
        "/usr/bin/sandbox-exec", "-p",
        confine.server_profile(settings.ollama_home, lay.root, settings.protected, settings.models_dir),
        settings.interpreter, "-I", "-B", str(Path(settings.root) / GUARD),
        settings.ollama, "serve",
    ]
    with state.locked(lay):
        state.replace_json(lay, lay.daemon, {"token": token, "port": port, "started": started})
    read_fd, write_fd = os.pipe()
    log = open(tmpdir / "server.log", "wb")
    try:
        proc = subprocess.Popen(
            argv,
            env=_server_env(settings, token, tmpdir),
            stdin=read_fd,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            cwd=str(tmpdir),
        )
    except OSError:
        os.close(read_fd)
        os.close(write_fd)
        log.close()
        with state.locked(lay):
            state.remove(lay, lay.daemon)
        _rmtree(str(tmpdir))
        raise ServerError("start") from None
    os.close(read_fd)
    log.close()
    if os.environ.get("MEMSYNC_CRASH_AT") == "after-guard-spawn":
        os._exit(137)
    try:
        pgid = os.getpgid(proc.pid)
    except OSError:
        pgid = proc.pid
    server = Server(settings=settings, port=port, pgid=pgid, token=token, tmpdir=tmpdir, model=settings.model,
                    model_digest="", proc=proc, pipe_fd=write_fd)
    with state.locked(lay):
        state.replace_json(lay, lay.daemon,
                           {"token": token, "pgid": pgid, "port": port, "started": started, "tmpdir": str(tmpdir)})
    try:
        _wait_version(server)
        _cloud_proof(server)
        server.model, server.model_digest = _gate(server, settings)
    except BaseException:
        _shutdown(server, lay, report=False)
        raise
    return server


def check(server: Server) -> None:
    """Step 5, before every chat request: the guard is alive and /api/tags still holds the run's digest."""
    if server.proc is None or server.proc.poll() is not None:
        raise ServerError("dead")
    try:
        if os.getpgid(server.pgid) != server.pgid:
            raise ServerError("dead")
    except OSError:
        raise ServerError("dead") from None
    try:
        status, body = confine.get_json(f"{server.url()}/api/tags", 5.0)
    except confine.TransportError:
        raise ServerError("dead") from None
    if status != 200 or not isinstance(body, dict) or not isinstance(body.get("models"), list):
        raise ServerError("dead")
    entry = next((item for item in body["models"]
                  if isinstance(item, dict) and _same_model(_name_of(item), server.model)), None)
    if entry is None or entry.get("digest") != server.model_digest:
        raise ServerError("digest")


def log_size(server: Server) -> int:
    """The private server's log length now; pass it to truncated_since after a request."""
    try:
        return (server.tmpdir / "server.log").stat().st_size
    except OSError:
        return 0


def truncated_since(server: Server, offset: int) -> bool:
    """Whether the server logged a prompt truncation after offset; an unreadable log counts as truncated (fail closed)."""
    try:
        with open(server.tmpdir / "server.log", "rb") as handle:
            handle.seek(offset)
            return TRUNCATION_MARK in handle.read()
    except OSError:
        return True


def peak_rss_mb(server: Server) -> int | None:
    """The summed resident size of the run's process group in MB (the guard included; plan T8); None when ps failed."""
    output = _run(["ps", "-g", str(server.pgid), "-o", "rss="])
    if output is None:
        return None
    return sum(int(value) for value in output.split() if value.isdigit()) // 1024


def _shutdown(server: Server, lay: state.Layout, report: bool) -> None:
    if server.pipe_fd is not None:
        try:
            os.close(server.pipe_fd)
        except OSError:
            pass
        server.pipe_fd = None
    proc = server.proc
    if proc is not None:
        try:
            proc.wait(timeout=GUARD_WAIT)
        except subprocess.TimeoutExpired:
            _killpg(server.pgid, signal.SIGKILL)
            try:
                proc.wait(timeout=KILL_WAIT)
            except subprocess.TimeoutExpired:
                if report:
                    raise ServerError("server-stop") from None
                return
    if _wait_group_empty(server.pgid, GROUP_EMPTY_WAIT):
        with state.locked(lay):
            state.remove(lay, lay.daemon)
        _rmtree(str(server.tmpdir))
    elif report:
        raise ServerError("server-stop")


def stop(lay: state.Layout, server: Server) -> None:
    """Step 6: close the pipe, wait for the guard, and require the group to be empty (FAIL server-stop keeps daemon.json)."""
    _shutdown(server, lay, report=True)


@contextmanager
def running(lay: state.Layout, settings: state.Settings) -> Iterator[Server]:
    server = start(lay, settings)
    try:
        yield server
    finally:
        stop(lay, server)
