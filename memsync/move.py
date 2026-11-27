"""Moving a record store. `<state>/move.json` exists for the whole move and blocks every ordinary reader of the store.

Progress is derived, never stored: while the pointer names the source the move can still be aborted, and once it names
the target the only way is forward. The pointer write is the single commit point (plan: logs/2026-11-09_MOVE_STORE_PLAN.md).
"""

from __future__ import annotations

import hashlib
import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Iterator

from . import EXIT_OFFLINE, MemsyncError, command, footprint, index, records, store
from .store import Move

CAPTURE_LABEL = "ai.opensilex.silex-memory.capture"
EVOLVE_LABEL = "ai.opensilex.silex-memory.evolve"
EVOLVE_LISTENER_LABEL = "ai.opensilex.silex-memory.evolve-listener"
REVIEW_LABELS = ("ai.opensilex.silex-memory.review-daily", "ai.opensilex.silex-memory.review-listener")
STOP_SECONDS = 10
DEFAULT_LAUNCHCTL = "/bin/launchctl"
TRACKS = ("memory", "skill")
FAILED = 1


@dataclass(frozen=True)
class Context:
    state: Path
    home: Path
    tool: Path
    rebuild: Callable[[Path], None]
    checkpoint: Callable[[str], None]

    @property
    def launch_agents(self) -> Path:
        return self.home / "Library" / "LaunchAgents"

    @property
    def aside(self) -> Path:
        return self.state / "move-plists"

    def plist(self, label: str) -> Path:
        return self.launch_agents / f"{label}.plist"


def _refuse(why: str) -> MemsyncError:
    return store._refuse(why)


def _failed(why: str) -> MemsyncError:
    return MemsyncError(FAILED, f"store move: {why}")


def _same(left: Path | None, right: Path) -> bool:
    return left is not None and left.resolve() == right.resolve()


def _launchctl(*args: str) -> subprocess.CompletedProcess[str]:
    command = os.environ.get("SILEX_MEMORY_LAUNCHCTL") or DEFAULT_LAUNCHCTL
    try:
        return subprocess.run([command, *args], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise _failed(f"{command} {args[0]} failed ({type(error).__name__})") from None


def _target(label: str) -> str:
    return f"gui/{os.getuid()}/{label}"


def _registered(label: str) -> bool:
    proc = _launchctl("print", _target(label))
    if proc.returncode == 0:
        return True
    if proc.returncode == 113 or "could not find" in (proc.stdout + proc.stderr).lower():
        return False
    raise _failed(f"launchctl print {label} exited {proc.returncode}, so its state is unknown")


def _bootstrap(label: str, plist: Path) -> None:
    proc = _launchctl("bootstrap", f"gui/{os.getuid()}", str(plist))
    if proc.returncode != 0:
        raise _failed(f"launchctl bootstrap {label} exited {proc.returncode}: {proc.stderr.strip()}")


def _record_map(path: Path) -> dict[str, str]:
    return {entry.record.relpath: hashlib.sha256(entry.raw).hexdigest() for entry in records.scan(path)}


def _map_digest(mapping: dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(mapping, sort_keys=True).encode()).hexdigest()


def _check_maps(source: dict[str, str], target: dict[str, str], shape: str) -> None:
    if shape == "clone":
        wrong = sorted(key for key, value in source.items() if target.get(key) != value)
        if wrong:
            raise _refuse(f"these local records are missing from or differ in the remote: {', '.join(wrong)}. "
                          "Make both Macs' records byte-equal first")
        return
    wrong = sorted(key for key in source.keys() | target.keys() if source.get(key) != target.get(key))
    if wrong:
        raise _refuse(f"the copy does not match the source for: {', '.join(wrong)}")


def _standalone(source: Path) -> None:
    """A `copy` must share nothing with the store it came from, or a later write to one would reach the other."""
    git = source / ".git"
    if git.is_symlink() or not git.is_dir():
        raise _refuse(f"{git} is not a directory inside the store, so a copy would depend on another repository")
    if (git / "commondir").exists() or (git / "objects" / "info" / "alternates").exists():
        raise _refuse(f"{source} shares its Git objects with another repository, so a copy would depend on it")
    for key in ("core.worktree", "extensions.worktreeConfig"):
        if store._git(source, "config", "--get", key).stdout.strip():
            raise _refuse(f"{source} sets {key}, so a copy could keep using that working tree")
    for where, directories, files in os.walk(source):
        for name in [*directories, *files]:
            if (Path(where) / name).is_symlink():
                raise _refuse(f"{Path(where) / name} is a symlink, so a copy would depend on what it points at")


def _check_source(source: Path, shape: str) -> None:
    problem = records.interrupted_git(source)
    if problem:
        raise _refuse(f"{source}: {problem}")
    branch = store._git(source, "symbolic-ref", "-q", "--short", "HEAD").stdout.strip()
    if branch != store.BRANCH:
        raise _refuse(f"{source} is on {branch or 'a detached HEAD'}, not {store.BRANCH}")
    dirty = store._git(source, "status", "--porcelain=v1", "--untracked-files=all", "--", *TRACKS).stdout.strip()
    if dirty:
        remedy = ""
        if shape == "fresh":
            remedy = (f". Commit them locally with: git -C {source} add memory skill && git -C {source} commit. "
                      "Do not use publish, which would push to this tool's own remote")
        raise _refuse(f"{source} has uncommitted record changes{remedy}")
    if shape == "copy":
        _standalone(source)


def _check_remote(state: Path, source: Path, remote: str) -> None:
    """Runs before anything changes, so a Mac whose records differ is refused with its agents still running."""
    refs = store._git(source, "ls-remote", remote)
    if refs.returncode != 0:
        raise MemsyncError(EXIT_OFFLINE, f"OFFLINE: cannot read {remote}: {refs.stderr.strip()}")
    if not refs.stdout.strip():
        raise _refuse(f"{remote} is empty. Publish your records from your first Mac, then move this one")
    probe = Path(tempfile.mkdtemp(prefix="move-check-", dir=state))
    try:
        clone = probe / "clone"
        store._stage_clone(clone, remote)
        _check_maps(_record_map(source), _record_map(clone), "clone")
    finally:
        shutil.rmtree(probe)


def _check_target(state: Path, source: Path, target: Path) -> None:
    if target == source.resolve() or source.resolve() in target.parents or target in source.resolve().parents:
        raise _refuse(f"{target} and the current store {source} must not contain each other")
    store._check_placement(state, target)
    if store._inside_other_repo(target):
        raise _refuse(f"{target} is inside another Git repository")
    if target.exists() and (not target.is_dir() or any(target.iterdir())):
        raise _refuse(f"{target} already exists and is not empty")


@contextmanager
def _writers_locked(state: Path) -> Iterator[None]:
    """Refuses at once on a held lock, so nothing here waits and no lock order can deadlock."""
    from .capture import state as capture_state
    from .review import layout as review_layout
    from .review import state as review_state

    capture = capture_state.Layout(root=state / "capture")
    review = review_layout(state)

    @contextmanager
    def capture_lock() -> Iterator[None]:
        if (state / "capture").is_dir():
            with capture_state.run_lock(capture):
                yield
        else:
            yield

    with capture_lock():
        if (state / "review").is_dir():
            with review_state.locked_daily(review):
                yield
        else:
            yield


def _check_agents(ctx: Context, move: Move) -> None:
    """Every plist a move may stop, restore or keep, live or set aside, must be ours, and a label with neither must not
    be loaded: between a crash and the rerun or --abort either can change."""
    for label in move.agents:
        plists = [path for path in (ctx.plist(label), ctx.aside / f"{label}.plist") if os.path.lexists(path)]
        for plist in plists:
            problem = footprint.launchd_problem(ctx.state, plist)
            if problem:
                raise _refuse(f"{plist} is not ours ({problem}); nothing was stopped, moved or restored. Remove it, "
                              "then rerun")
        if not plists and _registered(label):
            raise _refuse(f"launchd has {label} loaded but no plist of ours proves what it runs; check it with launchctl "
                          f"print {_target(label)}, boot it out by hand if it is ours, then rerun")


def _begin(ctx: Context, target: Path, remote: str | None, source: Path) -> Move:
    shape = "clone" if remote else "fresh" if (source / "memsync").is_dir() else "copy"
    _check_source(source, shape)
    _check_target(ctx.state, source, target)
    if remote:
        _check_remote(ctx.state, source, remote)
    labels = tuple(sorted(path.stem for path in ctx.launch_agents.glob(store.AGENT_PLISTS)))
    unknown = [label for label in labels
               if label not in (CAPTURE_LABEL, EVOLVE_LABEL, EVOLVE_LISTENER_LABEL) and label not in REVIEW_LABELS]
    if unknown:
        raise _refuse(f"unrecognised agents would be left behind: {', '.join(unknown)}. Remove their plists first")
    if EVOLVE_LISTENER_LABEL in labels and EVOLVE_LABEL not in labels:
        raise _refuse("the evolve Lark listener is installed without the evolve agent, and reinstalling would add the "
                      f"agent. Install both with {command()} setup --evolve host --lark, or remove the listener, then move")
    if len([label for label in labels if label in REVIEW_LABELS]) == 1:
        raise _refuse("only one of the two review agents is installed, and reinstalling would add the other. "
                      f"Install both with {command()} setup --review, or remove both, then move")
    move = Move(source=source, target=target, remote=remote, shape=shape, agents=labels)
    _check_agents(ctx, move)
    store.write_move(ctx.state, move)
    ctx.checkpoint("move-after-journal")
    return move


def _stop(ctx: Context, move: Move) -> None:
    ctx.aside.mkdir(mode=0o700, exist_ok=True)
    for label in move.agents:
        live = ctx.plist(label)
        if live.exists():
            shutil.move(str(live), str(ctx.aside / live.name))
        ctx.checkpoint("move-after-aside")
        _launchctl("bootout", _target(label))
        deadline = time.monotonic() + STOP_SECONDS
        while _registered(label):
            if time.monotonic() >= deadline:
                raise _failed(f"{label} would not stop")
            time.sleep(0.2)


def _populate_fresh(staging: Path, source: Path) -> None:
    store._stage_new(staging)
    entries = records.scan(source)
    for entry in entries:
        path = staging / entry.record.relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(entry.raw)
    if entries:
        store._must(store._git(staging, "add", *TRACKS), "cannot stage the records")
        store._must(store._git(staging, "commit", "-q", "-m", "silex-memory: records moved from the tool checkout"),
                    "cannot commit the records")


def _build(ctx: Context, move: Move) -> None:
    if (move.target / ".git").exists():
        _check_maps(_record_map(move.source), _record_map(move.target), move.shape)
        return
    if move.target.exists() and any(move.target.iterdir()):
        raise _refuse(f"{move.target} is not empty and is not the store this move built. Move it aside and rerun")
    move.target.parent.mkdir(parents=True, exist_ok=True)
    staging: Path | None = Path(tempfile.mkdtemp(prefix=f"{move.target.name}.tmp-", dir=move.target.parent))
    try:
        if move.shape == "copy":
            shutil.copytree(move.source, staging, symlinks=True, dirs_exist_ok=True)
            top = store._git(staging, "rev-parse", "--show-toplevel").stdout.strip()
            if not top or Path(top).resolve() != staging.resolve():
                raise _refuse(f"a copy of {move.source} would use the working tree {top or 'unknown'}, not its own")
        elif move.shape == "fresh":
            _populate_fresh(staging, move.source)
        else:
            store._stage_clone(staging, str(move.remote))
        _check_maps(_record_map(move.source), _record_map(staging), move.shape)
        if move.target.exists():
            move.target.rmdir()
        os.rename(staging, move.target)
        staging = None
    finally:
        if staging is not None and staging.exists():
            shutil.rmtree(staging)


def _reverify(ctx: Context, move: Move) -> Move:
    source = _record_map(move.source)
    target = _record_map(move.target)
    _check_maps(source, target, move.shape)
    verified = replace(move, verified=_map_digest(target))
    store.write_move(ctx.state, verified)
    return verified


def _rewrite_config(ctx: Context, move: Move) -> None:
    path = ctx.state / "review" / "config.json"
    if path.is_file():
        data = json.loads(path.read_text())
        if isinstance(data, dict) and data.get("repo") != str(move.target):
            data["repo"] = str(move.target)
            store.write_private_json(path, data)
    (ctx.state / "last-pull.json").unlink(missing_ok=True)


def _plist_bundle(plist: Path) -> Path | None:
    try:
        return Path(plistlib.loads(plist.read_bytes())["WorkingDirectory"])
    except (OSError, KeyError, TypeError, ValueError, plistlib.InvalidFileException):
        return None


def _bundle_settings(plist: Path) -> dict | None:
    bundle = _plist_bundle(plist)
    if bundle is None:
        return None
    try:
        data = json.loads((bundle / "settings.json").read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _names_target(plist: Path, target: Path) -> bool:
    settings = _bundle_settings(plist) if plist.is_file() else None
    return settings is not None and isinstance(settings.get("repo"), str) and _same(Path(settings["repo"]), target)


def _old_settings(ctx: Context, label: str) -> dict:
    for plist in (ctx.aside / f"{label}.plist", ctx.plist(label)):
        settings = _bundle_settings(plist) if plist.is_file() else None
        if settings is not None:
            return settings
    raise _failed(f"{label} has no readable plist or bundle settings, so it cannot be reinstalled")


def _run_installer(ctx: Context, script: str, arguments: list[str]) -> None:
    # move-store already holds memsync.lock, the lock the installer would take; tell it so, or it waits on us.
    proc = subprocess.run([sys.executable, str(ctx.tool / "memsync" / "bin" / script), "--repo", str(ctx.tool),
                           "--state", str(ctx.state), *arguments], capture_output=True, text=True,
                          env={**os.environ, "MEMSYNC_LOCK_HELD": "memsync.lock"})
    if proc.returncode != 0:
        raise _failed(f"{script} exited {proc.returncode}: {proc.stderr.strip()}")


def _capture_arguments(settings: dict) -> list[str]:
    arguments = ["--interpreter", str(settings["interpreter"]), "--model", str(settings["model"])]
    for flag, key in (("--port", "port"), ("--ollama", "ollama"), ("--models-dir", "models_dir"),
                      ("--ollama-home", "ollama_home")):
        if settings.get(key) is not None:
            arguments += [flag, str(settings[key])]
    return arguments


def _reinstall(ctx: Context, move: Move) -> None:
    pending = [label for label in move.agents if not _names_target(ctx.plist(label), move.target)]
    if CAPTURE_LABEL in pending:
        _run_installer(ctx, "install_capture_agent.py", _capture_arguments(_old_settings(ctx, CAPTURE_LABEL)))
    if EVOLVE_LABEL in pending or EVOLVE_LISTENER_LABEL in pending:
        settings = _old_settings(ctx, EVOLVE_LABEL)
        _run_installer(ctx, "install_evolve_agent.py",
                       ["--role", str(settings["role"]), "--interpreter", str(settings["interpreter"])]
                       + (["--lark"] if EVOLVE_LISTENER_LABEL in move.agents else []))
    review = [label for label in REVIEW_LABELS if label in pending]
    if review:
        settings = _old_settings(ctx, review[0])
        _run_installer(ctx, "install_review_agents.py",
                       ["--interpreter", str(settings["interpreter"]), "--model", str(settings["model"])])
    for label in move.agents:
        plist = ctx.plist(label)
        if not plist.is_file():
            raise _failed(f"{label} was not reinstalled: {plist} is missing")
        if not _registered(label):
            _bootstrap(label, plist)
    if ctx.aside.exists():
        shutil.rmtree(ctx.aside)


def _complete(ctx: Context, move: Move) -> None:
    if not _same(store.recorded(ctx.state), move.target):
        raise _failed(f"the pointer does not name {move.target}")
    mapping = _record_map(move.target)
    if _map_digest(mapping) != move.verified:
        raise _failed(f"the records in {move.target} changed after they were verified")
    config = ctx.state / "review" / "config.json"
    if config.is_file():
        data = json.loads(config.read_text())
        named = data.get("repo") if isinstance(data, dict) else None
        if named is not None and not _same(Path(named), move.target):
            raise _failed(f"{config} names {named}")
    manifest = index.current_manifest(ctx.state)
    if manifest is None or manifest.digest != records.digest(records.scan(move.target)):
        raise _failed("the live index does not match the moved records")
    for label in move.agents:
        if not _names_target(ctx.plist(label), move.target) or not _registered(label):
            raise _failed(f"{label} is not installed against {move.target}")


def _finish(ctx: Context, move: Move) -> None:
    _rewrite_config(ctx, move)
    ctx.checkpoint("move-after-config")
    ctx.rebuild(move.target)
    ctx.checkpoint("move-after-rebuild")
    _reinstall(ctx, move)
    ctx.checkpoint("move-after-reinstall")
    _complete(ctx, move)
    ctx.checkpoint("move-after-complete")
    store.clear_move(ctx.state)


def _report_leftovers(state: Path, target: Path) -> None:
    for path in [*sorted(target.parent.glob(f"{target.name}.tmp-*")), *sorted(state.glob("move-check-*"))]:
        print(f"memsync: {path} is left from an earlier attempt and holds a copy of your records; inspect and remove it "
              "yourself", file=sys.stderr)


def run(ctx: Context, target: Path, remote: str | None) -> Move:
    """Move this machine's store to `target`, or finish a move that was interrupted."""
    os.environ["GIT_OPTIONAL_LOCKS"] = "0"
    to = target.expanduser().resolve()
    pointer = store.recorded(ctx.state)
    if pointer is None:
        raise _refuse(f"this machine has no record store; {store.remedy()}")
    _report_leftovers(ctx.state, to)
    with _writers_locked(ctx.state):
        move = store.read_move(ctx.state)
        if move is None:
            move = _begin(ctx, to, remote, pointer.resolve())
        elif move.target != to or move.remote != remote:
            raise _refuse(f"an unfinished move goes to {move.target}; finish it with --to {move.target} or use --abort")
        else:
            _check_agents(ctx, move)
        if not _same(pointer, move.target):
            if not _same(pointer, move.source):
                raise _refuse(f"{store.pointer_path(ctx.state)} names {pointer}, not this move's {move.source} or "
                              f"{move.target}. Abort is not possible. Set it to {move.target}, restoring that store if "
                              "it is missing, and rerun")
            _check_source(move.source, move.shape)
            _stop(ctx, move)
            ctx.checkpoint("move-after-stop")
            _build(ctx, move)
            ctx.checkpoint("move-after-build")
            move = _reverify(ctx, move)
            ctx.checkpoint("move-after-reverify")
            store._write_pointer(ctx.state, move.target)
            ctx.checkpoint("move-after-pointer")
        elif not (move.target / ".git").exists():
            raise _refuse(f"the moved store {move.target} is missing or is not a Git repository. There is no rollback "
                          "after the commit: restore it at that path, removing anything else there, and rerun")
        elif move.verified is None:
            # A pointer repaired by hand after a crash before the commit: this move never verified that target.
            move = _reverify(ctx, move)
        _finish(ctx, move)
    return move


def abort(ctx: Context) -> str:
    """Undo a move that has not reached its commit point. Never deletes the target or the source."""
    move = store.read_move(ctx.state)
    if move is None:
        raise _refuse("no store move is unfinished")
    if not _same(store.recorded(ctx.state), move.source):
        raise _refuse("this move has passed its commit point, or the pointer was changed by something else, so it cannot "
                      f"be aborted. Finish it with --to {move.target}")
    with _writers_locked(ctx.state):
        _check_agents(ctx, move)
        for label in move.agents:
            live = ctx.plist(label)
            moved = ctx.aside / live.name
            if not moved.exists() and not live.exists():
                continue
            _launchctl("bootout", _target(label))
            if moved.exists():
                ctx.launch_agents.mkdir(parents=True, exist_ok=True)
                shutil.move(str(moved), str(live))
            _bootstrap(label, live)
        if ctx.aside.exists():
            shutil.rmtree(ctx.aside)
    leftovers = [str(path) for path in sorted(move.target.parent.glob(f"{move.target.name}.tmp-*"))]
    if move.target.exists():
        leftovers.append(str(move.target))
    store.clear_move(ctx.state)
    return f"store move aborted; left in place: {', '.join(leftovers)}" if leftovers else "store move aborted"
