"""`memsync uninstall`: remove what setup left, entry by entry from the footprint registry (plan: Contract).

`preview` lists what a run would remove and keep and writes nothing. `run` holds every lock a writer of what it
removes could hold, removes the removable paths in step order, and ends with the final check.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import shlex
import shutil
import stat
import subprocess
import time
from pathlib import Path
from typing import Callable, Iterator

from . import EXIT_LOCKED, MemsyncError, codex, command, footprint, how_installed, store
from .capture import state as capture_state
from .review import layout as review_layout

HOOK_POLL_SECONDS = 25.0
HOOK_POLL_INTERVAL = 0.5
LARK_SERVICE = "silex-memory.lark"
REVIEW_CONFIG = "review/config.json"
STABLE_LOCKS = (("setup.lock", "setup"), ("memsync.lock", "memsync"), ("probe.lock", "probe"),
                ("codex-install.lock", "codex install"))


class RemoverError(Exception):
    """A step that could not finish: the text is the reason and the hand fix, printed after `FAIL <id>: `."""


def _crash(name: str) -> None:
    if os.environ.get("MEMSYNC_CRASH_AT") == name:
        os._exit(137)


# Locks: the four stable files when the state directory exists, capture's and review's only when they are there.


def _take(path: Path, kind: str, create: bool) -> int | None:
    try:
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | (os.O_CREAT if create else 0), 0o600)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise MemsyncError(EXIT_LOCKED, f"uninstall: cannot open {path} ({error.strerror or error})") from None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise MemsyncError(EXIT_LOCKED, f"uninstall: {path} is held; a {kind} run is in progress, rerun when it ends") from None
    return fd


@contextlib.contextmanager
def held_locks(ctx: footprint.Context) -> Iterator[None]:
    capture, review = capture_state.Layout(ctx.state / "capture"), review_layout(ctx.state)
    # The gate exists even before a first setup: without it a setup starting now could create the directory and run
    # beside this uninstall. Setup's cmd_setup makes the same directory and takes setup.lock first.
    try:
        for directory in (ctx.state.parent, ctx.state):
            directory.mkdir(mode=0o700, exist_ok=True)
    except OSError as error:
        raise MemsyncError(EXIT_LOCKED, f"uninstall: cannot create {ctx.state} for its locks ({error.strerror or error}); fix its permissions, then rerun") from None
    plans = [(ctx.state / name, kind, True) for name, kind in STABLE_LOCKS]
    plans += [(capture.state_lock, "capture", False), (capture.run_lock, "capture", False),
              (review.lock, "review", False), (review.daily_lock, "review", False), (review.card_lock, "review", False)]
    fds: list[int] = []
    try:
        for path, kind, create in plans:
            fd = _take(footprint.canonical(path), kind, create)
            if fd is not None:
                fds.append(fd)
        yield
    finally:
        for fd in fds:
            os.close(fd)


def _store_checked(state: Path) -> None:
    """An open move refuses (7) with store.read's message; an unreadable pointer refuses (8); absent is no store."""
    if store.read_move(state) is not None:
        store.read(state)  # raises StoreMoved with the move-store finish and abort command
    store.recorded(state)  # raises 8 when the pointer is unreadable or names no absolute path


# Small file operations.


def _removed(state: footprint.State) -> str:
    return f"removed {state.entry} {state.path}"


def _writable(path: Path) -> None:
    """A 0500 bundle root holds files its parent must be writable to unlink; a normal directory is left alone."""
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
        if not mode & 0o200:
            path.chmod(mode | 0o700)
    except OSError:
        pass


def _delete(path: Path) -> None:
    _writable(path.parent)
    if path.is_symlink() or not path.is_dir():
        path.unlink(missing_ok=True)
        return
    for root, _dirs, _files in os.walk(path):
        _writable(Path(root))
    shutil.rmtree(path)


def _unlink_files(ctx: footprint.Context, states: list[footprint.State]) -> list[str]:
    lines = []
    for state in states:
        state.path.unlink(missing_ok=True)
        lines.append(_removed(state))
    return lines


def _recorded(ctx: footprint.Context, states: list[footprint.State]) -> list[str]:
    """The receipt-validated `.pth` and links: unlinked at the registry location, saying when setup replaced something."""
    receipt = footprint.read_receipt(ctx)
    lines = []
    for state in states:
        record = receipt.find(state.entry, state.path, ctx)
        state.path.unlink(missing_ok=True)
        note = "; setup replaced what was there, so the original cannot be restored" if record and record.action == "replaced" else ""
        lines.append(_removed(state) + note)
    return lines


def _trees(ctx: footprint.Context, states: list[footprint.State]) -> list[str]:
    """index generations, capture and review bundles: each known child, then the root when that leaves it empty."""
    lines = []
    for state in states:
        _delete(state.path)
        lines.append(_removed(state))
    for parent in {state.path.parent for state in states}:
        with contextlib.suppress(OSError):
            parent.rmdir()
    return lines


def _bundles(labels: tuple[str, ...]) -> Callable[[footprint.Context, list[footprint.State]], list[str]]:
    """A bundle goes only once launchd confirms none of its jobs is loaded: a job can outlive its deleted plist, and
    without the plist nothing proves that job is ours, so a loaded one keeps the bundle and fails the step."""
    def remove(ctx: footprint.Context, states: list[footprint.State]) -> list[str]:
        installer = codex.load_bin("install_capture_agent")
        for label in labels:
            try:
                unloaded = installer.is_unloaded(installer.launchctl(), label)
            except (installer.InstallError, OSError, subprocess.SubprocessError) as error:
                raise RemoverError(f"{error}; the bundle is kept") from None
            if not unloaded:
                raise RemoverError(f"launchd still has {label} loaded with no plist of ours to prove what it runs; the bundle is kept. "
                                   f"Check it with: launchctl print gui/{os.getuid()}/{label}")
        return _trees(ctx, states)
    return remove


def _loaded_labels(entry: footprint.Entry) -> str | None:
    """With no plist or bundle of an agent left, launchd may still hold its job: a loaded label with nothing to prove
    it is ours, or a state launchd will not report, fails the step."""
    labels = {"capture-agent": (footprint.CAPTURE_LABEL,), "review-agents": (footprint.DAILY_LABEL, footprint.LISTENER_LABEL),
              "evolve-agent": (footprint.EVOLVE_LABEL, footprint.EVOLVE_LISTENER_LABEL)}[entry.id]
    installer = codex.load_bin("install_capture_agent")
    for label in labels:
        try:
            if not installer.is_unloaded(installer.launchctl(), label):
                return (f"launchd still has {label} loaded but no plist of ours proves what it runs; check it with "
                        f"launchctl print gui/{os.getuid()}/{label}, and boot it out by hand if it is ours: launchctl bootout gui/{os.getuid()}/{label}")
        except (installer.InstallError, OSError, subprocess.SubprocessError) as error:
            return str(error)
    return None


def _blocks(ctx: footprint.Context, states: list[footprint.State]) -> list[str]:
    block = codex.load_bin("install_block")
    lines = []
    for state in states:
        try:
            message = block.remove(str(state.path))
        except block.MarkerError as error:
            raise RemoverError(str(error)) from None
        lines.append(f"{_removed(state)}: {message}")
    return lines


def _capture_agent(ctx: footprint.Context, states: list[footprint.State]) -> list[str]:
    installer = codex.load_bin("install_capture_agent")
    try:
        target = installer.remove(ctx.home, installer.launchctl(), ctx.state)
    except (installer.InstallError, OSError, subprocess.SubprocessError) as error:
        raise RemoverError(str(error)) from None
    return [f"removed capture-agent {target}"] if target else []


def _evolve_agent(ctx: footprint.Context, states: list[footprint.State]) -> list[str]:
    installer = codex.load_bin("install_evolve_agent")
    try:
        targets = installer.remove(ctx.home, installer.capture.launchctl(), ctx.state)
    except (installer.InstallError, OSError, subprocess.SubprocessError) as error:
        raise RemoverError(str(error)) from None
    return [f"removed evolve-agent {target}" for target in targets]


def _review_agents(ctx: footprint.Context, states: list[footprint.State]) -> list[str]:
    installer = codex.load_bin("install_review_agents")
    try:
        targets = installer.remove(ctx.home, installer.capture.launchctl(), ctx.state)
    except (installer.InstallError, OSError, subprocess.SubprocessError) as error:
        raise RemoverError(str(error)) from None
    return [f"removed review-agents {target}" for target in targets]


def _codex_hand_fix(ctx: footprint.Context) -> str:
    try:
        key = json.loads((ctx.hook_root / "installed.json").read_text(encoding="utf-8")).get("trust_key")
    except (OSError, ValueError, AttributeError):
        key = None
    if not (ctx.codex_home / "config.toml").exists():
        return (f"{ctx.codex_home / 'config.toml'} is gone but {ctx.hook_root / 'uninstall-pending.json'} records an unfinished removal; "
                "inspect that file, then move it aside and rerun")
    backups = sorted(ctx.codex_home.glob("config.toml.silex-memory.*.bak"))
    backup = f"the newest backup is {backups[-1]}" if backups else "no config.toml.silex-memory.*.bak exists to restore"
    return (f"delete the [[hooks.UserPromptSubmit]] group holding the silex-memory command and the "
            f'[hooks.state."{key or "<key>"}"] table from {ctx.codex_home / "config.toml"} by hand; {backup}')


def _codex_entry(ctx: footprint.Context, states: list[footprint.State]) -> list[str]:
    config, pending = ctx.codex_home / "config.toml", ctx.hook_root / "uninstall-pending.json"
    if not pending.exists():
        try:
            if not footprint.our_groups(config):
                return []
        except (OSError, ValueError):
            return []
    found = codex.find_codex()
    if not found:
        raise RemoverError("codex was not found on PATH or in the usual places; " + _codex_hand_fix(ctx))
    installer = codex.load_bin("install_codex_hook")
    try:
        result = installer.remove(ctx.home, ctx.codex_home, found,
                                  lambda name: _crash(f"uninstall-codex-after-{name}"))
    except (installer.InstallError, codex.AppServerError, OSError, subprocess.SubprocessError) as error:
        raise RemoverError(f"{error}; {_codex_hand_fix(ctx)}") from None
    return [f"removed codex-entry {config}"] if result.get("removed") else []


def _hook_processes(ctx: footprint.Context) -> list[tuple[str, str]]:
    proc = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True)
    if proc.returncode != 0:
        raise RemoverError(f"ps exited {proc.returncode}, so a running hook cannot be ruled out; {ctx.hook_root} is kept")
    # The installer spells the hook root from realpath(home); canonical() also resolves ~/.memu. Match both.
    needles = {f"{ctx.hook_root}/v-", f"{os.path.realpath(ctx.home)}/.memu/codex-hook/v-"}
    found = []
    for line in proc.stdout.splitlines():
        pid, _, text = line.strip().partition(" ")
        if any(needle in text for needle in needles):
            found.append((pid, text.strip()))
    return found


def _wait_for_hooks(ctx: footprint.Context) -> None:
    deadline = time.monotonic() + HOOK_POLL_SECONDS
    while True:
        running = _hook_processes(ctx)
        if not running:
            return
        if time.monotonic() >= deadline:
            pid, text = running[0]
            raise RemoverError(f"a hook process is still running (pid {pid}: {text}); {ctx.hook_root} is kept, so rerun once it exits")
        time.sleep(HOOK_POLL_INTERVAL)


def _hook_root(ctx: footprint.Context, states: list[footprint.State]) -> list[str]:
    """The `v-*` bundles first, so no new hook can start from a file that is gone, then the other known names."""
    lines = []
    for state in [s for s in states if s.path.name.startswith("v-")]:
        _delete(state.path)
        lines.append(_removed(state))
    _wait_for_hooks(ctx)
    for state in [s for s in states if not s.path.name.startswith("v-")]:
        _delete(state.path)
        lines.append(_removed(state))
    with contextlib.suppress(OSError):
        ctx.hook_root.rmdir()
    return lines


REMOVERS: dict[str, Callable[[footprint.Context, list[footprint.State]], list[str]]] = {
    "offline-pth": _recorded,
    "claude-block": _blocks,
    "bin-links": _recorded,
    "store-pointer": _unlink_files,
    "index": _trees,
    "codex-block": _blocks,
    "codex-entry": _codex_entry,
    "codex-hook-root": _hook_root,
    "capture-agent": _capture_agent,
    "capture-bundles": _bundles((footprint.CAPTURE_LABEL,)),
    "review-agents": _review_agents,
    "review-bundles": _bundles((footprint.DAILY_LABEL, footprint.LISTENER_LABEL)),
    "evolve-agent": _evolve_agent,
    "evolve-bundles": _bundles((footprint.EVOLVE_LABEL, footprint.EVOLVE_LISTENER_LABEL)),
    "interrupted-writes": _unlink_files,
    "receipt": _unlink_files,
}


# The steps, the final check, and the keeps list.


def _depth(entry: footprint.Entry, memo: dict[str, int]) -> int:
    if entry.id not in memo:
        memo[entry.id] = 1 + max((_depth(footprint.BY_ID[dep], memo) for dep in entry.after), default=-1)
    return memo[entry.id]


def _steps() -> list[footprint.Entry]:
    """Step order; within a step a dependency first, so both agents go before their bundles and `receipt` before the pointer."""
    remove = [(index, entry) for index, entry in enumerate(footprint.ENTRIES) if entry.disposition == "remove"]
    memo: dict[str, int] = {}
    return [entry for _index, entry in
            sorted(remove, key=lambda pair: (pair[1].step, _depth(pair[1], memo), pair[0]))]


def _removable(entry_id: str, ctx: footprint.Context, receipt: footprint.Receipt) -> bool:
    return any(state.outcome == "removable" for state in footprint.inspect(footprint.BY_ID[entry_id], ctx, receipt))


def _app_id(ctx: footprint.Context) -> str | None:
    try:
        config = json.loads((ctx.state / REVIEW_CONFIG).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    value = config.get("app_id") if isinstance(config, dict) else None
    return value if isinstance(value, str) and value else None


def _kept_lines(ctx: footprint.Context, receipt: footprint.Receipt) -> list[str]:
    lines = []
    for entry in footprint.ENTRIES:
        if entry.kind == "keychain":
            continue
        for state in footprint.inspect(entry, ctx, receipt):
            if not state.present or state.outcome != "kept":
                continue
            note = entry.keep_note if entry.disposition == "keep" else state.reason
            if entry.id == "store":
                note = f"{note}; to use it again: {command()} setup --store {shlex.quote(str(state.path))}; or delete it by hand: rm -rf {shlex.quote(str(state.path))}"
            elif entry.hand_rm and state.path.is_file() and not state.path.is_symlink():
                note = f"{note}; remove it by hand if unwanted: rm {shlex.quote(str(state.path))}"
            lines.append(f"  {entry.id} {state.path}" + (f": {note}" if note else ""))
            if entry.kind == "launchd":
                lines.append(f"    launchctl bootout gui/{os.getuid()}/{state.path.name.removesuffix('.plist')}")
                lines.append(f"    rm {state.path}")
    return lines


def _keeps(ctx: footprint.Context, receipt: footprint.Receipt, removed: set[str], kept: list[str]) -> list[str]:
    lines = ["keeps:", *kept]
    app_id = _app_id(ctx)
    if app_id:
        lines.append(f"  keychain: security delete-generic-password -s {LARK_SERVICE} -a {app_id}")
    else:
        lines.append(f"  keychain: if review was ever paired on this Mac: security delete-generic-password -s {LARK_SERVICE} -a <app id>")
    if "codex-entry" in removed:
        lines.append("  codex-entry: restart running Codex sessions so they stop calling the old hook command")
    lines.append(f"  store-staging: a crashed first init --store P leaves P.tmp-* beside P, which uninstall cannot find; "
                 f"check {command()} status before deleting one")
    for record in receipt.displaced(ctx):
        lines.append(f"  receipt {record.id} {record.path}: setup made it, but this run's directories (SILEX_MEMORY_BIN_DIR {ctx.bin_dir}, "
                     f"uv tool dir {ctx.venv.parent}) do not include it; the receipt is kept, so rerun with setup's values to remove it, "
                     f"or remove it by hand: rm {shlex.quote(record.path)}")
    for record in receipt.foreign(ctx):
        lines.append(f"  receipt {record.id} {record.path}: foreign to this registry, so nothing was deleted for it; "
                     f"remove it by hand if unwanted: rm {shlex.quote(record.path)}")
    if receipt.unreadable:
        lines.append(f"  the receipt could not be read ({receipt.unreadable}); every object outside our directories is kept")
    if how_installed() == "entry":
        lines.append("to remove the tool itself: uv tool uninstall recitable")
    else:
        lines.append(f"memsync runs as {command()}; remove it the way you installed it")
    return lines


def preview(ctx: footprint.Context) -> int:
    receipt = footprint.read_receipt(ctx)
    states = {entry.id: footprint.inspect(entry, ctx, receipt) for entry in _steps()}
    failing: dict[str, str | None] = {}
    for entry in _steps():
        own = next((s.reason for s in states[entry.id] if s.outcome == "kept" and s.fails), None)
        inherited = next((f"{dep} will fail" for dep in entry.after if failing.get(dep)), None)
        failing[entry.id] = own or inherited
    print("would remove:")
    for ident, found in states.items():
        for state in found:
            if state.outcome == "removable" and not failing[ident]:
                print(f"{ident} {state.path}")
    print("would keep:")
    for ident, found in states.items():
        for state in found:
            if state.outcome == "kept":
                print(f"{ident} {state.path} ({state.reason})")
            elif state.outcome == "removable" and failing[ident]:
                print(f"{ident} {state.path} (its step will FAIL: {failing[ident]})")
    for line in _keeps(ctx, receipt, set(), _kept_lines(ctx, receipt)):
        print(line)
    return 0


def run(ctx: footprint.Context) -> int:
    with held_locks(ctx):
        _store_checked(ctx.state)
        ctx = footprint.context(home=ctx.home)
        receipt = footprint.read_receipt(ctx)
        failed: set[str] = set()
        removed: set[str] = set()
        step = 0
        for entry in _steps():
            if entry.step != step:
                _crash(f"uninstall-after-{step}")
                step = entry.step
            states = footprint.inspect(entry, ctx, receipt)
            blocking = [state for state in states if state.outcome == "kept" and state.fails]
            if blocking:
                print(f"FAIL {entry.id}: {blocking[0].reason}")
                failed.add(entry.id)
                continue
            blocked = next((dep for dep in entry.after if dep in failed or _removable(dep, ctx, receipt)), None)
            if blocked:
                print(f"kept {entry.id}: {blocked} failed or still has removable paths")
                continue
            removable = [state for state in states if state.outcome == "removable"]
            if not removable:
                kept_here = [state for state in states if state.present and state.outcome == "kept"]
                for state in kept_here:
                    print(f"kept {entry.id}: {state.path} ({state.reason})")
                loaded = _loaded_labels(entry) if entry.kind == "launchd" and not kept_here else None
                if loaded:
                    print(f"FAIL {entry.id}: {loaded}")
                    failed.add(entry.id)
                elif not kept_here:
                    print(f"already gone {entry.id}")
                continue
            try:
                lines = REMOVERS[entry.id](ctx, removable)
            except (RemoverError, OSError) as error:
                print(f"FAIL {entry.id}: {error}")
                failed.add(entry.id)
            else:
                for line in lines or [f"already gone {entry.id}"]:
                    print(line)
                removed.add(entry.id)
        _crash(f"uninstall-after-{step}")

        survivors = [state for entry in _steps()
                     for state in footprint.inspect(entry, ctx, receipt) if state.outcome == "removable"]
        kept = _kept_lines(ctx, receipt)
        if not failed and not survivors:
            print(f"PASS uninstall: nothing removable of ours remains ({len(kept)} kept, listed below)")
            code = 0
        else:
            for state in survivors:
                print(f"FAIL survivor {state.entry} {state.path}")
            print(f"FAIL uninstall: {len(failed)} step(s) failed, {len(survivors)} survivor(s)")
            code = 1
        for line in _keeps(ctx, receipt, removed, kept):
            print(line)
        return code
