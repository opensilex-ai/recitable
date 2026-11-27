#!/usr/bin/env python3
"""Install, replace or remove the capture agent: a pinned bundle and its LaunchAgent (plan: Automation).

The bundle is `<state>/capture/agent/v-<digest>/` and holds exactly the code the agent runs: every `memsync/**/*.py` of
the tool (the runner, the extraction child and the server guard among them, under `memsync/bin/`) and
`memsync/capture/prompt.txt` at their relative paths (`state.bundle_files`), plus `settings.json`. The digest is the SHA-256 over the copied
files' relative paths and bytes and every settings field but `files`, `digest` and `root` (`root` names the bundle and is bound by the runner). The bundle is built in a staging directory beside its
final name, renamed into place, and only then tightened: every directory 0500 and every file 0400, so no bytecode can
be written into it.

The plist lives under `Path.home()` (a test points HOME at a temporary directory). `launchctl` goes through
`SILEX_MEMORY_LAUNCHCTL` (default `/bin/launchctl`) so tests record calls instead of touching launchd. An identical
bundle and plist are a no-op; otherwise the job is booted out, the plist written and the job bootstrapped.

CLI: install_capture_agent.py [--remove] [--repo R] [--state S] [--interpreter PY] [--model M].
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import importlib.util
import json
import os
import plistlib
import secrets
import shutil
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from memsync import MemsyncError, footprint, store  # noqa: E402
from memsync.capture import state  # noqa: E402

LABEL = "ai.opensilex.silex-memory.capture"
PLIST = Path("Library") / "LaunchAgents" / f"{LABEL}.plist"
DEFAULT_LAUNCHCTL = "/bin/launchctl"
BUILD_DIR_MODE = 0o700
BUILD_FILE_MODE = 0o600
DIR_MODE = 0o500
FILE_MODE = 0o400
PLIST_MODE = 0o644
INTERVAL = 3600


class InstallError(Exception):
    pass


def _runner():
    """memsync/bin/capture_run.py, whose verification the bundle must pass: one digest recipe for installer, runner and status."""
    spec = importlib.util.spec_from_file_location("capture_run", Path(__file__).resolve().parent / "capture_run.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


bundle_digest = _runner().bundle_digest


def source_files(repo: Path, data: tuple[str, ...] = state.CAPTURE_DATA) -> dict[str, bytes]:
    """Every file the bundle copies from `repo`, keyed by its relative POSIX path."""
    try:
        return state.bundle_files(repo, data)
    except FileNotFoundError as error:
        raise InstallError(f"missing {error.filename}") from None


def settings_of(repo: Path, state_dir: Path, bundle: Path, interpreter: str, model: str,
                files: dict[str, bytes], overrides: dict | None = None, *, tool: Path) -> dict:
    """settings.json's content: the one schema (with any overrides, which are signed like the rest) plus the copied
    files' digests and the bundle digest."""
    settings = state.default_settings(repo, state_dir, bundle, interpreter, model, tool=tool).to_json()
    settings.update(overrides or {})
    settings["files"] = {rel: state.sha256_bytes(data) for rel, data in files.items()}
    settings["digest"] = bundle_digest(files, settings)
    return settings


def settings_bytes(settings: dict) -> bytes:
    return (json.dumps(settings, indent=1, sort_keys=True) + "\n").encode("utf-8")


def _mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


def _tree(root: Path) -> list[str]:
    """Every file under root as a relative POSIX path, sorted; a symlinked directory is an entry, not a way in."""
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        here = Path(dirpath)
        for name in filenames + [name for name in dirnames if (here / name).is_symlink()]:
            found.append((here / name).relative_to(root).as_posix())
    return sorted(found)


def _matches(final: Path, files: dict[str, bytes], settings: dict) -> bool:
    """Whether the existing bundle holds exactly these files with these bytes and modes, and this settings."""
    if not final.is_dir() or final.is_symlink():
        return False
    if set(_tree(final)) - {"settings.json"} != set(files):
        return False
    for rel, data in files.items():
        path = final / rel
        try:
            if path.is_symlink() or path.read_bytes() != data or _mode(path) != FILE_MODE:
                return False
        except OSError:
            return False
    try:
        if state.read_json(final / "settings.json") != settings or _mode(final / "settings.json") != FILE_MODE:
            return False
    except OSError:
        return False
    for dirpath, _dirnames, _filenames in os.walk(final):
        if _mode(Path(dirpath)) != DIR_MODE:
            return False
    return True


def tighten(root: Path) -> None:
    """Every directory in the tree 0500, every file 0400, deepest first."""
    for dirpath, _dirnames, filenames in os.walk(root, topdown=False):
        for name in filenames:
            (Path(dirpath) / name).chmod(FILE_MODE)
        Path(dirpath).chmod(DIR_MODE)


STAGING_STALE_SECONDS = 3600


def _sweep_staging(agent_root: Path) -> None:
    """Remove staging directories an install killed between its rename and its cleanup left behind (an hour old)."""
    for entry in agent_root.glob(".tmp-*"):
        try:
            if entry.is_dir() and not entry.is_symlink() and time.time() - entry.lstat().st_mtime > STAGING_STALE_SECONDS:
                for path in [entry, *entry.rglob("*")]:
                    if not path.is_symlink():
                        path.chmod(0o700 if path.is_dir() else 0o600)
                shutil.rmtree(entry)
        except OSError:
            pass


def build_bundle(files: dict[str, bytes], settings: dict, agent_root: Path) -> tuple[Path, bool]:
    """Build v-<digest> beside its final name, rename it, tighten it; or reuse an identical one. (bundle, reused)."""
    final = agent_root / f"v-{settings['digest']}"
    if final.exists():
        if not _matches(final, files, settings):
            raise InstallError(f"{final} exists with other files, settings or modes; move it aside and rerun")
        return final, True
    agent_root.parent.mkdir(mode=state.DIR_MODE, parents=True, exist_ok=True)
    if _mode(agent_root.parent) != state.DIR_MODE:
        agent_root.parent.chmod(state.DIR_MODE)
    agent_root.mkdir(mode=state.DIR_MODE, exist_ok=True)
    if _mode(agent_root) != state.DIR_MODE:
        agent_root.chmod(state.DIR_MODE)
    _sweep_staging(agent_root)
    staging = agent_root / f".tmp-{os.getpid()}-{secrets.token_hex(4)}"
    leaf = staging / final.name
    try:
        leaf.mkdir(parents=True)
        for rel, data in files.items():
            path = leaf / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            path.chmod(BUILD_FILE_MODE)
        path = leaf / "settings.json"
        path.write_bytes(settings_bytes(settings))
        path.chmod(BUILD_FILE_MODE)
        for dirpath, _dirnames, _filenames in os.walk(leaf):
            Path(dirpath).chmod(BUILD_DIR_MODE)
        os.rename(leaf, final)
        staging.rmdir()
    except BaseException:
        if staging.exists():
            for dirpath, _dirnames, filenames in os.walk(staging):
                Path(dirpath).chmod(0o700)
                for name in filenames:
                    (Path(dirpath) / name).chmod(0o600)
            shutil.rmtree(staging, ignore_errors=True)
        raise
    tighten(final)
    return final, False


def plist_for(bundle: Path, interpreter: str) -> dict:
    """The LaunchAgent that runs the bundle: hourly, background, no environment, output to /dev/null."""
    return {
        "Label": LABEL,
        "ProgramArguments": [interpreter, "-I", "-B", str(bundle / state.RUNNER_DIR / "capture_run.py"), "--quiet"],
        "WorkingDirectory": str(bundle),
        "StartInterval": INTERVAL,
        "ProcessType": "Background",
        "LowPriorityIO": True,
        "StandardOutPath": "/dev/null",
        "StandardErrorPath": "/dev/null",
        "RunAtLoad": False,
    }


def plist_path(home: Path) -> Path:
    return home / PLIST


def launchctl() -> str:
    return os.environ.get("SILEX_MEMORY_LAUNCHCTL") or DEFAULT_LAUNCHCTL


def _call(command: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([command, *args], capture_output=True, text=True, timeout=60)


def bootout(command: str) -> None:
    """Boot the job out; a job that is not loaded makes this fail, which is not an error here."""
    _call(command, "bootout", f"gui/{os.getuid()}/{LABEL}")


def install(repo: Path, state_dir: Path, interpreter: str, model: str, home: Path, command: str,
            overrides: dict | None = None, record_store: Path | None = None) -> dict:
    """Build or reuse the bundle, then replace the plist and bootstrap the job when either changed."""
    files = source_files(repo)
    agent_root = state.layout(state_dir, repo).agent
    refuse_foreign(command, LABEL, plist_path(home), agent_root)
    if record_store is not None:
        # The capture root must not live inside the record store; check the store as well as the source checkout.
        state.layout(state_dir, record_store)
    unsigned = settings_of(repo, state_dir, agent_root, interpreter, model, files, overrides, tool=repo)
    settings = settings_of(repo, state_dir, agent_root / f"v-{unsigned['digest']}", interpreter, model, files, overrides,
                           tool=repo)
    assert settings["digest"] == unsigned["digest"], "root must not be part of the digest"
    bundle, reused = build_bundle(files, settings, agent_root)
    data = plistlib.dumps(plist_for(bundle, interpreter))
    target = plist_path(home)
    if reused and target.is_file() and target.read_bytes() == data:
        return {"bundle": bundle, "plist": target, "changed": False}
    bootout(command)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.tmp-{os.getpid()}")
    tmp.write_bytes(data)
    tmp.chmod(PLIST_MODE)
    os.replace(tmp, target)
    proc = _call(command, "bootstrap", f"gui/{os.getuid()}", str(target))
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise InstallError(f"launchctl bootstrap failed (exit {proc.returncode}): {detail}")
    return {"bundle": bundle, "plist": target, "changed": True}


def confirm_unloaded(command: str, label: str) -> None:
    """launchd forgot the job: `print` exits 113 naming it (measured). Anything else may be a live job, so it fails."""
    proc = _call(command, "print", f"gui/{os.getuid()}/{label}")
    if proc.returncode == 113 and f'Could not find service "{label}"' in proc.stdout + proc.stderr:
        return
    raise InstallError(f"launchctl print {label} exited {proc.returncode} after bootout, so the job may still be loaded; "
                       "its plist and bundles are kept. Rerun from your desktop session (not over SSH)")


def refuse_foreign(command: str, label: str, plist: Path, bundle_root: Path) -> bool:
    """Refuse before one of our jobs is booted out, replaced or deleted: a plist whose Label or program is not ours,
    or a label launchd has loaded with no plist, since nothing then proves the job is ours. True when the plist exists."""
    if not os.path.lexists(plist):
        if not is_unloaded(command, label):
            raise InstallError(f"launchd still has {label} loaded but no plist of ours proves what it runs; check it with "
                               f"launchctl print gui/{os.getuid()}/{label}, and boot it out by hand if it is ours")
        return False
    problem = footprint.plist_problem(plist, label, footprint.canonical(bundle_root))
    if problem:
        raise InstallError(f"{plist} is not ours ({problem}); nothing was booted out, replaced or deleted")
    return True


def remove_job(command: str, label: str, plist: Path, bundle_root: Path) -> Path | None:
    """Unload one of our jobs and delete its plist; None when there is no plist and launchd has no such job."""
    if not refuse_foreign(command, label, plist, bundle_root):
        return None
    _call(command, "bootout", f"gui/{os.getuid()}/{label}")
    confirm_unloaded(command, label)
    plist.unlink(missing_ok=True)
    return plist


def is_unloaded(command: str, label: str) -> bool:
    """True when launchd reports the label unknown (exit 113 naming it); False when it is loaded; anything else raises."""
    proc = _call(command, "print", f"gui/{os.getuid()}/{label}")
    if proc.returncode == 113 and f'Could not find service "{label}"' in proc.stdout + proc.stderr:
        return True
    if proc.returncode == 0:
        return False
    raise InstallError(f"launchctl print {label} exited {proc.returncode}, so its state is unknown; run this from your desktop session")


def installer_lock(state_dir: Path):
    """Take memsync.lock for a direct installer run, so it serialises with uninstall, which holds the same lock, and
    return the open file: the lock lasts until the CLI process exits. A caller that already holds it (move-store) says
    so in MEMSYNC_LOCK_HELD, since a second flock from its child would wait forever."""
    if os.environ.get("MEMSYNC_LOCK_HELD") == "memsync.lock":
        return None
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = open(state_dir / "memsync.lock", "a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print(f"waiting for {state_dir / 'memsync.lock'}: an uninstall, a store move or another memsync is running", file=sys.stderr)
        fcntl.flock(lock, fcntl.LOCK_EX)
    return lock


def default_state() -> Path:
    return Path(os.environ.get("MEMSYNC_STATE", "~/.memu/silex")).expanduser()


def remove(home: Path, command: str, state_dir: Path | None = None) -> Path | None:
    """Unload the job and delete the plist; bundle directories are kept, like index generations."""
    root = Path(os.path.realpath(state_dir or default_state())) / "capture" / "agent"
    return remove_job(command, LABEL, plist_path(home), root)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--remove", action="store_true", help="boot the job out and delete the plist; bundles are kept")
    parser.add_argument("--repo", type=Path, default=REPO, help="tool root whose capture code the bundle copies")
    parser.add_argument("--state", type=Path,
                        default=default_state(),
                        help="memsync state directory (default MEMSYNC_STATE or ~/.memu/silex)")
    parser.add_argument("--interpreter", default=sys.executable, help="Python the LaunchAgent runs")
    parser.add_argument("--model", choices=state.ALLOWED_MODELS, default=state.DEFAULT_MODEL)
    parser.add_argument("--port", type=int, help="the private model server's port (default 11987)")
    parser.add_argument("--ollama", help="the ollama executable (default: found on PATH)")
    parser.add_argument("--models-dir", help="the model store the private server reads (default ~/.ollama/models of this account)")
    parser.add_argument("--ollama-home", help="the directory the private server may not write (default ~/.ollama of this account)")
    args = parser.parse_args(argv)
    overrides = {key: value for key, value in (("port", args.port), ("ollama", args.ollama), ("models_dir", args.models_dir),
                                               ("ollama_home", args.ollama_home)) if value is not None}
    home = Path.home()
    command = launchctl()
    try:
        held = installer_lock(Path(os.path.realpath(args.state)))
    except OSError as error:
        print(f"setup: capture agent: cannot take memsync.lock: {error}", file=sys.stderr)
        return 1
    try:
        if args.remove:
            target = remove(home, command, args.state)
            print(f"capture agent: removed {target}; bundle directories are kept" if target else "capture agent: no plist, nothing to remove")
            return 0
        state_dir = Path(os.path.realpath(args.state))
        record_store = store.read_installing(state_dir)
        overrides = {**overrides, "repo": str(record_store)}
        result = install(Path(os.path.realpath(args.repo)), state_dir, args.interpreter,
                         args.model, home, command, overrides, record_store)
    except MemsyncError as error:
        print(f"setup: capture agent install failed: {error}", file=sys.stderr)
        return error.code
    except (InstallError, OSError, subprocess.SubprocessError) as error:
        print(f"setup: capture agent install failed: {error}", file=sys.stderr)
        return 1
    print(f"capture agent: bundle {result['bundle'].name}")
    print("capture agent: up to date" if not result["changed"] else f"capture agent: installed {result['plist']}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
