"""The record store: the user's own Git repository holding memory/ and skill/, apart from this tool.

`<state>/store.json` names it and is written once, last, by `init`. Moving a store is a migration, not a setting: the
same path is copied into the review config and into the signed capture and review bundles.
"""

from __future__ import annotations

import json
import os
import plistlib
import shutil
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable

from . import EXIT_INVALID, EXIT_NO_STORE, EXIT_OFFLINE, MemsyncError, StoreMoved, command, index, records

FILENAME = "store.json"
MOVE_FILENAME = "move.json"
BRANCH = "main"
FALLBACK_IDENTITY = (("user.name", "silex-memory"), ("user.email", "silex-memory@localhost"))
AGENT_PLISTS = "ai.opensilex.silex-memory.*.plist"


def remedy() -> str:
    """What to run when this Mac has no usable pointer. A function, so it names the install that asks."""
    return f"run: {command()} init"


def move_note() -> str:
    """What to run to move this Mac's store. A function, for the same reason as `remedy`."""
    return f"to move this machine's store use: {command()} move-store --to <path>"


@dataclass(frozen=True)
class Move:
    source: Path
    target: Path
    remote: str | None
    shape: str
    agents: tuple[str, ...]
    verified: str | None = None


def default_path() -> Path:
    return Path("~/.silex-memory").expanduser()


def recorded(state: Path) -> Path | None:
    """The path the pointer names, or None when this machine has no pointer."""
    try:
        data = json.loads((state / FILENAME).read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        raise MemsyncError(EXIT_NO_STORE, f"{state / FILENAME} is unreadable ({error}); move it aside, then {remedy()}") from None
    path = data.get("path") if isinstance(data, dict) else None
    if not isinstance(path, str) or not os.path.isabs(path):
        raise MemsyncError(EXIT_NO_STORE, f"{state / FILENAME} does not name an absolute path; move it aside, then {remedy()}")
    return Path(path)


def pointer_path(state: Path) -> Path:
    return state / FILENAME


def read_move(state: Path) -> Move | None:
    """The unfinished move, or None. A journal that cannot be read must never be mistaken for no move."""
    path = state / MOVE_FILENAME
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        raise MemsyncError(EXIT_INVALID, f"{path} is unreadable ({error}). Restore or recreate it from the old and new "
                                         "store paths; do not delete it") from None
    try:
        return Move(Path(data["from"]), Path(data["to"]), data["remote"], data["shape"], tuple(data["agents"]),
                    data.get("verified"))
    except (KeyError, TypeError):
        raise MemsyncError(EXIT_INVALID, f"{path} is not a store move journal. Restore or recreate it from the old and "
                                         "new store paths; do not delete it") from None


def write_private_json(path: Path, data: dict) -> None:
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump(data, handle)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def write_move(state: Path, move: Move) -> None:
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    data = {**asdict(move), "from": str(move.source), "to": str(move.target), "agents": list(move.agents)}
    del data["source"], data["target"]
    write_private_json(state / MOVE_FILENAME, data)


def clear_move(state: Path) -> None:
    (state / MOVE_FILENAME).unlink()


def _barrier(state: Path, move: Move) -> StoreMoved:
    ways = f"finish it with: {command()} move-store --to {move.target}"
    if recorded(state) == move.source:
        ways += f", or undo it with: {command()} move-store --abort"
    return StoreMoved(f"a store move is unfinished; {ways}")


def read(state: Path) -> Path:
    """The configured store, or a refusal that says how to make one. An unfinished move refuses every ordinary reader."""
    move = read_move(state)
    if move is not None:
        raise _barrier(state, move)
    path = recorded(state)
    if path is None:
        raise MemsyncError(EXIT_NO_STORE, f"no record store on this machine; {remedy()}")
    if not (path / ".git").exists():
        raise MemsyncError(EXIT_NO_STORE, f"the record store {path} is not a Git repository; {remedy()} --store <path>")
    return path


def read_installing(state: Path) -> Path:
    """For the agent installers only: past the barrier once a move has committed, so that it can reinstall them."""
    move = read_move(state)
    if move is not None and recorded(state) == move.target and (move.target / ".git").exists():
        return move.target
    return read(state)


def read_matching(state: Path, named: str | Path | None, source: str, reader: Callable[[Path], Path] = read) -> Path:
    """The pointer's store. A copy of its path never selects a store: when it names another one, this refuses."""
    path = reader(state)
    if named is not None and Path(named).resolve() != path.resolve():
        raise _refuse(f"{source} names {named} but this machine's store is {path}; {move_note()}")
    return path


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True)


def _must(proc: subprocess.CompletedProcess[str], what: str) -> None:
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip() or f"git exited {proc.returncode}"
        raise MemsyncError(EXIT_INVALID, f"{what}: {detail}")


def _refuse(why: str) -> MemsyncError:
    return MemsyncError(EXIT_INVALID, f"cannot use this record store: {why}")


def _ensure_identity(repo: Path) -> None:
    for key, fallback in FALLBACK_IDENTITY:
        if not _git(repo, "config", key).stdout.strip():
            _must(_git(repo, "config", "--local", key, fallback), f"cannot set {key}")


def _first_commit(repo: Path) -> None:
    (repo / ".gitignore").write_text(".DS_Store\n")
    (repo / "memory").mkdir(exist_ok=True)
    (repo / "skill").mkdir(exist_ok=True)
    _must(_git(repo, "add", ".gitignore"), "cannot stage the store's first file")
    _must(_git(repo, "commit", "-q", "-m", "silex-memory: create the record store"), "cannot make the store's first commit")


def _stage_new(staging: Path) -> None:
    _must(_git(staging.parent, "init", "-q", "-b", BRANCH, staging.name), "cannot create the store")
    _ensure_identity(staging)
    _first_commit(staging)


def _stage_clone(staging: Path, remote: str) -> None:
    clone = _git(staging.parent, "clone", "-q", remote, staging.name)
    if clone.returncode != 0:
        raise MemsyncError(EXIT_OFFLINE, f"OFFLINE: cannot clone {remote}: {clone.stderr.strip()}")
    _ensure_identity(staging)
    refs = _git(staging, "ls-remote", "origin")
    if refs.returncode != 0:
        raise MemsyncError(EXIT_OFFLINE, f"OFFLINE: cannot read {remote}: {refs.stderr.strip()}")
    if not refs.stdout.strip():
        _must(_git(staging, "symbolic-ref", "HEAD", f"refs/heads/{BRANCH}"), "cannot point the new store at main")
        _first_commit(staging)
        return
    if _git(staging, "rev-parse", "-q", "--verify", f"refs/remotes/origin/{BRANCH}").returncode != 0:
        raise _refuse(f"{remote} has refs but no {BRANCH}")
    _must(_git(staging, "checkout", "-q", "-B", BRANCH, f"origin/{BRANCH}"), f"cannot check out {BRANCH}")


def _nearest_existing(path: Path) -> Path:
    while not path.exists():
        path = path.parent
    return path


def _inside_other_repo(path: Path) -> bool:
    where = _nearest_existing(path)
    top = _git(where, "rev-parse", "--show-toplevel")
    return top.returncode == 0 and Path(top.stdout.strip()).resolve() != path


def _check_adoptable(path: Path) -> None:
    if _git(path, "rev-parse", "--is-bare-repository").stdout.strip() == "true":
        raise _refuse(f"{path} is a bare repository")
    if _git(path, "rev-parse", "--show-toplevel").returncode != 0:
        raise _refuse(f"{path} is not empty and is not a Git repository")
    if _git(path, "rev-parse", "-q", "--verify", "HEAD").returncode != 0:
        raise _refuse(f"{path} has no commit yet")
    branch = _git(path, "symbolic-ref", "-q", "--short", "HEAD").stdout.strip()
    if branch != BRANCH:
        raise _refuse(f"{path} is on {branch or 'a detached HEAD'}; check out {BRANCH} and rerun")


def _check_origin(path: Path, remote: str) -> None:
    origin = _git(path, "remote", "get-url", "origin")
    if origin.returncode == 0 and origin.stdout.strip() != remote:
        raise _refuse(f"{path} already has origin {origin.stdout.strip()}, not {remote}")


def _check_placement(state: Path, path: Path) -> None:
    state = state.resolve()
    if path == state or path in state.parents or state in path.parents:
        raise _refuse(f"{path} and the state directory {state} must not contain each other")


def _persisted_copies(state: Path, home: Path) -> list[tuple[str, Path]]:
    """Where else this machine records a store: the review config and each bundle an installed LaunchAgent runs.
    Unreadable files are skipped: a bundle that cannot be read cannot run, and `status` reports it."""
    copies: list[tuple[str, Path]] = []
    sources = [state / "review" / "config.json"]
    for plist in sorted((home / "Library" / "LaunchAgents").glob(AGENT_PLISTS)):
        try:
            sources.append(Path(plistlib.loads(plist.read_bytes())["WorkingDirectory"]) / "settings.json")
        except (OSError, KeyError, TypeError, plistlib.InvalidFileException, ValueError):
            continue
    for source in sources:
        try:
            value = json.loads(source.read_text()).get("repo")
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(value, str) and value:
            copies.append((str(source), Path(value)))
    return copies


def _check_copies(state: Path, home: Path, path: Path) -> None:
    for source, other in _persisted_copies(state, home):
        if other.resolve() != path:
            raise _refuse(f"{source} already names the store {other}; {move_note()}")


def _check_index(state: Path, path: Path, tool: Path) -> None:
    """A rebuild swaps the live index before the pointer exists, so it must never replace another store's records."""
    live = index.current_manifest(state)
    if live is None or path == tool.resolve() or live.digest == records.digest(records.scan(path)):
        return
    raise _refuse(
        f"this machine already has an index of other records. If it is left from a failed install, move {state / 'gen'} "
        f"and {state / 'current'} aside and rerun; otherwise {move_note()}"
    )


def _write_pointer(state: Path, path: Path) -> None:
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_private_json(state / FILENAME, {"path": str(path)})


def init(
    state: Path,
    target: Path,
    remote: str | None,
    home: Path,
    tool: Path,
    rebuild: Callable[[Path], None],
    checkpoint: Callable[[str], None] = lambda name: None,
) -> str:
    """Make `target` the store, or refuse and change nothing. Rerunning after a crash at any step converges."""
    path = target.expanduser().resolve()
    move = read_move(state)
    if move is not None:
        raise _barrier(state, move)
    existing = recorded(state)
    if existing is not None and existing != path:
        raise _refuse(f"this machine's store is {existing}; {move_note()}")
    _check_placement(state, path)
    _check_copies(state, home, path)
    if _inside_other_repo(path):
        raise _refuse(f"{path} is inside another Git repository")

    fresh = not path.exists() or (path.is_dir() and not any(path.iterdir()))
    if path.exists() and not path.is_dir():
        raise _refuse(f"{path} is not a directory")
    leftovers = sorted(p.name for p in path.parent.glob(f"{path.name}.tmp-*")) if path.parent.is_dir() else []
    staging = path.with_name(f"{path.name}.tmp-{os.getpid()}") if fresh else None
    try:
        if staging is not None:
            staging.parent.mkdir(parents=True, exist_ok=True)
            if remote is None:
                _stage_new(staging)
            else:
                _stage_clone(staging, remote)
            checkpoint("init-after-stage")
        elif existing is None or not (path / ".git").exists():
            _check_adoptable(path)
        if staging is None and remote is not None:
            _check_origin(path, remote)
        if existing is None:
            _check_index(state, staging or path, tool)
        if staging is not None:
            os.rename(staging, path)
            staging = None
            checkpoint("init-after-rename")
    finally:
        if staging is not None and staging.exists():
            shutil.rmtree(staging)

    _ensure_identity(path)
    if remote is not None and _git(path, "remote", "get-url", "origin").returncode != 0:
        _must(_git(path, "remote", "add", "origin", remote), "cannot add the remote")
    checkpoint("init-after-origin")
    rebuild(path)
    checkpoint("init-after-rebuild")
    if existing is None:
        _write_pointer(state, path)
    note = f" (ignored leftover {', '.join(leftovers)})" if leftovers else ""
    return f"record store: {path}{note}"
