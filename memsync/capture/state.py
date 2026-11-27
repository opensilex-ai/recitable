"""Capture state under <memsync state>/capture: layout, the two locks, private writes, keys and records.

Every write of capture state happens while this process holds state.lock (plan K3). The caller takes the lock with
`locked()`; the write primitives only assert it. Because every writer holds the lock, a temp file seen by the lock
holder belongs to a dead writer, which is what makes `sweep()` safe.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import pwd
import re
import secrets
import shutil
import stat
import time
import unicodedata
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterator

from .. import EXIT_INVALID, EXIT_LOCKED, MemsyncError

LOCK_WAIT_SECONDS = 60
TMP_MARK = ".tmp-"
DIR_MODE = 0o700
FILE_MODE = 0o600


class StateLockNotHeld(RuntimeError):
    """A capture-state write was attempted without holding state.lock."""


class StateLockReentered(RuntimeError):
    """state.lock was taken again by the process that already holds it."""


@dataclass(frozen=True)
class Layout:
    root: Path

    @property
    def state_lock(self) -> Path:
        return self.root / "state.lock"

    @property
    def run_lock(self) -> Path:
        return self.root / "run.lock"

    @property
    def cursors(self) -> Path:
        return self.root / "cursors"

    @property
    def snapshots(self) -> Path:
        return self.root / "snapshots"

    @property
    def candidates(self) -> Path:
        return self.root / "candidates"

    @property
    def decisions(self) -> Path:
        return self.root / "decisions"

    @property
    def intents(self) -> Path:
        return self.root / "intents"

    @property
    def daemon(self) -> Path:
        return self.root / "daemon.json"

    @property
    def last_run(self) -> Path:
        return self.root / "last-run.json"

    @property
    def runs(self) -> Path:
        return self.root / "runs.jsonl"

    @property
    def agent_log(self) -> Path:
        return self.root / "agent.log"

    @property
    def agent(self) -> Path:
        return self.root / "agent"

    def cursor(self, tkey: str) -> Path:
        return self.cursors / f"{tkey}.json"

    def snapshot_dir(self, tkey: str, skey: str) -> Path:
        return self.snapshots / tkey / skey

    def candidate(self, cid: str) -> Path:
        return self.candidates / f"{cid}.json"

    def decision(self, cid: str) -> Path:
        return self.decisions / f"{cid}.json"

    def intent(self, cid: str) -> Path:
        return self.intents / f"{cid}.json"


@dataclass(frozen=True)
class Settings:
    """What a capture run needs to know about this Mac; the agent's bundle records it in settings.json."""

    repo: Path
    state: Path
    root: Path
    port: int
    model: str
    interpreter: str
    ollama: str
    models_dir: Path
    ollama_home: Path
    tool: Path

    @property
    def protected(self) -> tuple[Path, Path, Path]:
        """What a capture child may never write: the record store, the code it runs from and the checkout that code
        was copied from. In an installed bundle those are three different places."""
        return self.repo, self.root, self.tool

    def to_json(self) -> dict:
        return {k: str(v) if isinstance(v, Path) else v for k, v in asdict(self).items()}

    @classmethod
    def from_json(cls, data: dict) -> "Settings":
        paths = ("repo", "state", "root", "models_dir", "ollama_home", "tool")
        return cls(**{k: Path(v) if k in paths else v for k, v in data.items() if k in cls.__dataclass_fields__})


RUNNER_DIR = Path("memsync/bin")
# Agents installed before A3 (2026-11-09) run <bundle>/bin/capture_run.py. Delete once the owner's two Macs have rerun
# `memsync setup --capture --review`.
LEGACY_RUNNER_DIR = Path("bin")
CAPTURE_DATA = ("memsync/capture/prompt.txt",)


def bundle_files(tool: Path, data: tuple[str, ...] = CAPTURE_DATA) -> dict[str, bytes]:
    """Every file an agent bundle copies from `tool`: each regular `memsync/**/*.py`, then `data`, keyed by relative
    POSIX path. One recipe for the installers and for status. A missing data file raises FileNotFoundError."""
    files: dict[str, bytes] = {}
    package = tool / "memsync"
    if package.is_dir():
        for path in sorted(package.rglob("*.py")):
            if path.is_file() and not path.is_symlink():
                files[path.relative_to(tool).as_posix()] = path.read_bytes()
    for rel in data:
        files[rel] = (tool / rel).read_bytes()
    return files


DEFAULT_PORT = 11987
DEFAULT_MODEL = "qwen2.5:14b"
ALLOWED_MODELS = ("qwen2.5:14b", "qwen2.5:7b", "qwen2.5-14b-ctx16k:latest", "qwen2.5-7b-ctx16k:latest")
OLLAMA_FALLBACKS = ("/opt/homebrew/bin/ollama", "/usr/local/bin/ollama")


def real_home() -> Path:
    """The account's home from the password database, never $HOME (plan: the private server's paths)."""
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def default_settings(repo: Path, state_dir: Path, root: Path, interpreter: str, model: str = DEFAULT_MODEL, *,
                     tool: Path) -> Settings:
    ollama = shutil.which("ollama") or next((p for p in OLLAMA_FALLBACKS if Path(p).exists()), OLLAMA_FALLBACKS[0])
    home = real_home() / ".ollama"
    return Settings(repo=repo, state=state_dir, root=root, port=DEFAULT_PORT, model=model, interpreter=interpreter,
                    ollama=str(Path(ollama).absolute()), models_dir=home / "models", ollama_home=home, tool=tool)


def layout(state_dir: Path, repo: Path) -> Layout:
    """The capture layout under state_dir, refused when it resolves inside the repo (plan K1)."""
    root = (state_dir / "capture").resolve()
    repo = repo.resolve()
    if root == repo or repo in root.parents:
        raise MemsyncError(EXIT_INVALID, f"capture state {root} is inside the repo {repo}; set MEMSYNC_STATE elsewhere")
    return Layout(root)


_held: dict[Path, int] = {}


def holds(lay: Layout) -> bool:
    return lay.state_lock in _held


def _assert_held(lay: Layout) -> None:
    if not holds(lay):
        raise StateLockNotHeld(f"capture state written without {lay.state_lock}")


def _private_dir(path: Path) -> None:
    path.mkdir(mode=DIR_MODE, parents=True, exist_ok=True)
    if stat.S_IMODE(path.stat().st_mode) != DIR_MODE:
        path.chmod(DIR_MODE)


def _open_lock(path: Path) -> int:
    _private_dir(path.parent)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, FILE_MODE)
    os.fchmod(fd, FILE_MODE)
    return fd


@contextmanager
def locked(lay: Layout, wait: float = LOCK_WAIT_SECONDS) -> Iterator[None]:
    """Hold state.lock for a block of file operations; never across a model call. Sweeps dead temps on entry."""
    if holds(lay):
        raise StateLockReentered(f"{lay.state_lock} is already held by this process")
    fd = _open_lock(lay.state_lock)
    deadline = time.monotonic() + wait
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise MemsyncError(EXIT_LOCKED, f"another capture holds {lay.state_lock}") from None
                time.sleep(0.1)
        _held[lay.state_lock] = fd
        try:
            sweep(lay)
            yield
        finally:
            del _held[lay.state_lock]
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@contextmanager
def run_lock(lay: Layout) -> Iterator[None]:
    """One capture run at a time; a second run gets EXIT_LOCKED at once."""
    fd = _open_lock(lay.run_lock)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise MemsyncError(EXIT_LOCKED, "capture already running") from None
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _temp_for(path: Path) -> Path:
    return path.with_name(f".{path.name}{TMP_MARK}{os.getpid()}-{secrets.token_hex(4)}")


def _write_temp(path: Path, data: bytes) -> Path:
    _private_dir(path.parent)
    tmp = _temp_for(path)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    return tmp


def write_exclusive(lay: Layout, path: Path, data: bytes) -> bool:
    """Create path with data, atomically and only once; False when it already exists."""
    _assert_held(lay)
    tmp = _write_temp(path, data)
    try:
        os.link(tmp, path)
        return True
    except FileExistsError:
        return False
    finally:
        tmp.unlink()


def replace(lay: Layout, path: Path, data: bytes) -> None:
    _assert_held(lay)
    tmp = _write_temp(path, data)
    try:
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def remove(lay: Layout, path: Path) -> None:
    """Remove a file or directory tree; nothing there is not an error."""
    _assert_held(lay)
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def dumps(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=1) + "\n").encode()


def write_json_exclusive(lay: Layout, path: Path, value: Any) -> bool:
    return write_exclusive(lay, path, dumps(value))


def append_line(lay: Layout, path: Path, value: Any) -> None:
    """One JSON line appended with O_APPEND, mode 0600; a reader skips a torn last line."""
    _assert_held(lay)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, FILE_MODE)
    try:
        os.fchmod(fd, FILE_MODE)
        os.write(fd, (json.dumps(value, sort_keys=True) + "\n").encode())
    finally:
        os.close(fd)


def replace_json(lay: Layout, path: Path, value: Any) -> None:
    replace(lay, path, dumps(value))


def read_json(path: Path) -> Any | None:
    """The parsed file, or None when it is missing or does not parse (a torn or foreign file is not state)."""
    try:
        return json.loads(path.read_bytes())
    except (FileNotFoundError, NotADirectoryError, json.JSONDecodeError, UnicodeDecodeError):
        return None


def sweep(lay: Layout) -> None:
    """Remove dead writers' temps and snapshot directories that never got their snapshot.json; tighten modes."""
    _assert_held(lay)
    if not lay.root.exists():
        return
    for dirpath, dirnames, filenames in os.walk(lay.root):
        here = Path(dirpath)
        if here == lay.agent:
            dirnames[:] = []
            continue
        dirnames[:] = [d for d in dirnames if here / d != lay.agent]
        for name in filenames:
            if TMP_MARK in name and name.startswith("."):
                (here / name).unlink(missing_ok=True)
    if lay.snapshots.exists():
        for tdir in lay.snapshots.iterdir():
            if tdir.is_dir():
                for sdir in tdir.iterdir():
                    if sdir.is_dir() and not (sdir / "snapshot.json").exists():
                        shutil.rmtree(sdir)
    tighten(lay)


def tighten(lay: Layout) -> None:
    """Directories 0700 and files 0600 everywhere under the root except the installed agent bundles (plan K6)."""
    _assert_held(lay)
    for dirpath, dirnames, filenames in os.walk(lay.root):
        here = Path(dirpath)
        dirnames[:] = [d for d in dirnames if here / d != lay.agent]
        if stat.S_IMODE(here.stat().st_mode) != DIR_MODE:
            here.chmod(DIR_MODE)
        for name in filenames:
            path = here / name
            if not path.is_symlink() and stat.S_IMODE(path.stat().st_mode) != FILE_MODE:
                path.chmod(FILE_MODE)


def loose_modes(lay: Layout) -> list[Path]:
    """Paths under the root (bundles excluded) that other accounts can read or enter; read-only, for status."""
    loose: list[Path] = []
    if not lay.root.exists():
        return loose
    for dirpath, dirnames, filenames in os.walk(lay.root):
        here = Path(dirpath)
        dirnames[:] = [d for d in dirnames if here / d != lay.agent]
        for path in [here, *(here / n for n in filenames)]:
            if not path.is_symlink() and stat.S_IMODE(path.lstat().st_mode) & 0o077:
                loose.append(path)
    return loose


def _sha(*parts: object) -> str:
    digest = hashlib.sha256()
    for part in parts:
        digest.update(str(part).encode())
        digest.update(b"\0")
    return digest.hexdigest()


def tkey(host: str, realpath: str) -> str:
    return _sha(host, realpath)[:24]


def skey(tkey_: str, start: int, end: int, prefix_sha256: str) -> str:
    return _sha(tkey_, start, end, prefix_sha256)[:24]


def turn_hash(tkey_: str, role: str, text: str) -> str:
    return _sha(tkey_, role, text)[:24]


_SPACE = re.compile(r"\s+")


def normalise(text: str) -> str:
    return _SPACE.sub(" ", unicodedata.normalize("NFKC", text).casefold()).strip()


def content_key(description: str, body: str) -> str:
    return hashlib.sha256(f"{normalise(description)}\n{normalise(body)}".encode()).hexdigest()


def candidate_id(key: str) -> str:
    return key[:16]


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str | None:
    try:
        return sha256_bytes(path.read_bytes())
    except FileNotFoundError:
        return None


@dataclass(frozen=True)
class Turn:
    role: str
    text: str
    hash: str


@dataclass(frozen=True)
class Unreadable:
    start: int
    end: int
    sha256: str
    reason: str


@dataclass(frozen=True)
class Cursor:
    host: str
    path: str
    size_at_end: int
    prefix_sha256: str
    done_offset: int
    unreadable: tuple[Unreadable, ...] = ()

    def to_json(self) -> dict:
        return {**asdict(self), "unreadable": [asdict(u) for u in self.unreadable]}

    @classmethod
    def from_json(cls, data: dict) -> "Cursor":
        return cls(**{**data, "unreadable": tuple(Unreadable(**u) for u in data.get("unreadable", ()))})


@dataclass(frozen=True)
class ChunkMeta:
    index: int
    sha256: str
    chars: int
    turns: int


@dataclass(frozen=True)
class SnapshotMeta:
    """Everything the commit step needs, so a resumed snapshot never re-reads its transcript (plan K4)."""

    host: str
    session: str
    tkey: str
    path: str
    size: int
    start: int
    end: int
    prefix_sha256: str
    rewritten: bool
    created: float
    last_date: str
    chunks: tuple[ChunkMeta, ...]
    unreadable: tuple[Unreadable, ...] = ()
    counts: dict = field(default_factory=dict)
    rule: int = 0  # transcripts.PROJECTION_RULE at projection; 0 for a snapshot stored before the field existed

    @property
    def skey(self) -> str:
        return skey(self.tkey, self.start, self.end, self.prefix_sha256)

    def to_json(self) -> dict:
        return {**asdict(self), "chunks": [asdict(c) for c in self.chunks], "unreadable": [asdict(u) for u in self.unreadable]}

    @classmethod
    def from_json(cls, data: dict) -> "SnapshotMeta":
        return cls(**{**data, "chunks": tuple(ChunkMeta(**c) for c in data["chunks"]),
                      "unreadable": tuple(Unreadable(**u) for u in data.get("unreadable", ()))})


@dataclass(frozen=True)
class Proposal:
    name: str
    description: str
    body: str


@dataclass(frozen=True)
class Candidate:
    id: str
    key: str
    name: str
    description: str
    body: str
    source: str
    host: str
    session8: str
    date: str
    skey: str

    @property
    def relpath(self) -> str:
        return f"memory/{self.name}.md"


@dataclass(frozen=True)
class Decision:
    id: str
    key: str
    decision: str
    relpath: str
    at: float


@dataclass(frozen=True)
class Intent:
    id: str
    relpath: str
    record_sha256: str
    before: str
    overwrite: bool


def read_candidate(lay: Layout, cid: str) -> Candidate | None:
    data = read_json(lay.candidate(cid))
    try:
        return Candidate(**data) if isinstance(data, dict) else None
    except TypeError:
        return None


def read_decision(lay: Layout, cid: str) -> Decision | None:
    data = read_json(lay.decision(cid))
    try:
        return Decision(**data) if isinstance(data, dict) else None
    except TypeError:
        return None


def read_intent(lay: Layout, cid: str) -> Intent | None:
    data = read_json(lay.intent(cid))
    try:
        return Intent(**data) if isinstance(data, dict) else None
    except TypeError:
        return None


def read_cursor(lay: Layout, tkey_: str) -> Cursor | None:
    data = read_json(lay.cursor(tkey_))
    try:
        return Cursor.from_json(data) if isinstance(data, dict) else None
    except (TypeError, KeyError):
        return None


def read_snapshot(lay: Layout, tkey_: str, skey_: str) -> SnapshotMeta | None:
    data = read_json(lay.snapshot_dir(tkey_, skey_) / "snapshot.json")
    try:
        return SnapshotMeta.from_json(data) if isinstance(data, dict) else None
    except (TypeError, KeyError):
        return None


def ledger(lay: Layout, tkey_: str) -> set[str]:
    """Turn hashes already extracted from this transcript: the union of its done.json turns (plan K7)."""
    seen: set[str] = set()
    tdir = lay.snapshots / tkey_
    if tdir.is_dir():
        for sdir in tdir.iterdir():
            done = read_json(sdir / "done.json")
            if isinstance(done, dict):
                seen.update(done.get("turns", ()))
    return seen


def snapshot_state(sdir: Path) -> str:
    """'debris' (no snapshot.json), 'done', 'quarantined' or 'unfinished'."""
    if not (sdir / "snapshot.json").exists():
        return "debris"
    if (sdir / "done.json").exists():
        return "done"
    if (sdir / "quarantine.json").exists():
        return "quarantined"
    return "unfinished"


def snapshots_in(lay: Layout, wanted: str) -> list[tuple[str, str]]:
    """(tkey, skey) of every snapshot in the wanted state, oldest first by its recorded creation time."""
    found: list[tuple[float, str, str]] = []
    if lay.snapshots.is_dir():
        for tdir in lay.snapshots.iterdir():
            if not tdir.is_dir():
                continue
            for sdir in tdir.iterdir():
                if sdir.is_dir() and snapshot_state(sdir) == wanted:
                    meta = read_snapshot(lay, tdir.name, sdir.name)
                    found.append((meta.created if meta else 0.0, tdir.name, sdir.name))
    return [(t, s) for _, t, s in sorted(found)]


def has_open_snapshot(lay: Layout, tkey_: str) -> bool:
    tdir = lay.snapshots / tkey_
    return tdir.is_dir() and any(sdir.is_dir() and snapshot_state(sdir) in ("unfinished", "quarantined") for sdir in tdir.iterdir())


def candidate_ids(lay: Layout) -> list[str]:
    if not lay.candidates.is_dir():
        return []
    return sorted(p.stem for p in lay.candidates.glob("*.json") if read_candidate(lay, p.stem) is not None)


def pending(lay: Layout) -> list[Candidate]:
    out = []
    for cid in candidate_ids(lay):
        if not lay.decision(cid).exists() and not lay.intent(cid).exists():
            candidate = read_candidate(lay, cid)
            if candidate is not None:
                out.append(candidate)
    return out
