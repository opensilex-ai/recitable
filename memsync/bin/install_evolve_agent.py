#!/usr/bin/env python3
"""Install or remove the pinned, daily evolve LaunchAgent."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(
        name, Path(__file__).resolve().parent / filename
    )
    if spec is None or spec.loader is None:
        raise ImportError(filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Share the capture installer's bundle construction, modes, locking and launchctl
# helpers. Evolve has its own settings, scheduling and removal policy.
capture = _load("evolve_capture_installer", "install_capture_agent.py")
runner = _load("evolve_runner_digest", "evolve_run.py")

from memsync import MemsyncError, footprint, store  # noqa: E402

InstallError = capture.InstallError
LABEL = "ai.opensilex.silex-memory.evolve"
PLIST = Path("Library") / "LaunchAgents" / f"{LABEL}.plist"
LISTENER_LABEL = footprint.EVOLVE_LISTENER_LABEL
REVIEW_LABELS = (footprint.DAILY_LABEL, footprint.LISTENER_LABEL)
NO_BUTTONS = "evolve listener: removed; the next weekly card has no buttons"
# Every non-Python file the agent's code reads at run time (index.SCHEMA_PATH for each rebuild, the prompts).
DATA = (
    "memsync/config/memu_schema.json",
    "memsync/capture/prompt.txt",
    "memsync/evolve/prompt-detect.txt",
    "memsync/evolve/prompt-lesson.txt",
    "memsync/evolve/prompt-same.txt",
)
CHECK_FAILURE = (
    "evolve host role needs a working capture check; agent not installed"
)
bundle_digest = runner.bundle_digest


def plist_path(home: Path) -> Path:
    return home / PLIST


def listener_plist_path(home: Path) -> Path:
    return home / "Library" / "LaunchAgents" / f"{LISTENER_LABEL}.plist"


def _review_installer():
    return _load("evolve_review_installer", "install_review_agents.py")


def settings_of(
    repo: Path,
    state_dir: Path,
    bundle: Path,
    interpreter: str,
    role: str,
    files: dict[str, bytes],
    *,
    tool: Path,
) -> dict:
    settings = {
        "role": role,
        "repo": str(repo),
        "state": str(state_dir),
        "root": str(bundle),
        "interpreter": interpreter,
        "tool": str(tool),
        "files": {
            rel: capture.state.sha256_bytes(data)
            for rel, data in files.items()
        },
    }
    settings["digest"] = bundle_digest(files, settings)
    return settings


def plist_for(bundle: Path, interpreter: str) -> dict:
    return {
        "Label": LABEL,
        "ProgramArguments": [
            interpreter,
            "-I",
            "-B",
            str(bundle / "memsync/bin/evolve_run.py"),
            str(bundle),
        ],
        "WorkingDirectory": str(bundle),
        "EnvironmentVariables": {"PATH": path_env()},
        "StartCalendarInterval": {"Hour": 9, "Minute": 0},
        "ProcessType": "Background",
        "LowPriorityIO": True,
        "StandardOutPath": "/dev/null",
        "StandardErrorPath": "/dev/null",
        "RunAtLoad": False,
    }


def listener_plist_for(bundle: Path, python: Path) -> dict:
    """The Lark listener: the same verified bundle, run by the review venv's Python (the only one with lark-oapi)."""
    return {
        "Label": LISTENER_LABEL,
        "ProgramArguments": [
            str(python),
            "-I",
            "-B",
            str(bundle / "memsync/bin/evolve_run.py"),
            str(bundle),
            "listen",
        ],
        "WorkingDirectory": str(bundle),
        "EnvironmentVariables": {"PATH": path_env()},
        "KeepAlive": True,
        "RunAtLoad": True,
        "ThrottleInterval": 30,
        "ProcessType": "Background",
        "StandardOutPath": "/dev/null",
        "StandardErrorPath": "/dev/null",
    }


SYSTEM_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"


def path_env() -> str:
    """launchd's PATH plus the folder of the memu binary this install found, so the index rebuild finds memU."""
    found = shutil.which("memu")
    return f"{Path(found).resolve().parent}:{SYSTEM_PATH}" if found else SYSTEM_PATH


def needs_capture_check(role: str, state_dir: Path) -> bool:
    """The host role needs the capture check, except while move-store reinstalls it: the check reads the store, which
    refuses every ordinary reader until the move ends, and this Mac passed the check when the agent was installed."""
    return role == "host" and store.read_move(state_dir) is None


def capture_check(tool: Path, state_dir: Path, interpreter: str) -> bool:
    env = dict(os.environ, MEMSYNC_STATE=str(state_dir))
    proc = subprocess.run(
        [interpreter, "-m", "memsync", "capture", "--check"],
        cwd=tool,
        env=env,
        capture_output=True,
        text=True,
    )
    if proc.returncode == 0:
        return True
    for text, stream in ((proc.stdout, sys.stdout), (proc.stderr, sys.stderr)):
        if text:
            print(text, end="" if text.endswith("\n") else "\n", file=stream)
    print(CHECK_FAILURE, file=sys.stderr)
    return False


def _outside(root: Path, protected: Path) -> None:
    if root == protected or protected in root.parents:
        raise InstallError(
            f"evolve state {root} is inside {protected}; set MEMSYNC_STATE elsewhere"
        )


def listener_python(repo: Path, state_dir: Path, interpreter: str, home: Path, command: str, review=None) -> Path:
    """Refuse --lark unless this Mac has no review agent, Lark is paired and the review venv imports lark-oapi; the
    venv's python otherwise. One app delivers each press to one client, so a review listener here would take presses."""
    review = review or _review_installer()
    for label in REVIEW_LABELS:
        if os.path.lexists(home / "Library" / "LaunchAgents" / f"{label}.plist") or not capture.is_unloaded(command, label):
            raise InstallError(f"the review agent {label} is installed, and the evolve listener would share its Lark "
                               f"presses; remove the review agents first: {sys.executable} "
                               f"{Path(__file__).resolve().parent / 'install_review_agents.py'} --remove")
    try:
        review.paired_config(state_dir)
        python = review.venv_python(repo, state_dir, interpreter)
    except review.InstallError as error:
        raise InstallError(f"--lark: {error}") from None
    proc = subprocess.run([str(python), "-I", "-c", "import lark_oapi"], capture_output=True, text=True)
    if proc.returncode:
        raise InstallError(f"--lark: lark-oapi does not import in the review venv {python}")
    return python


def _write_plist(command: str, label: str, target: Path, data: bytes, loaded: bool = False) -> bool:
    """Write and (re)load one job when its plist bytes differ, or, with `loaded`, when launchd does not have it (a
    bootstrap that failed after the write); False when it was already current."""
    if target.is_file() and not target.is_symlink() and target.read_bytes() == data \
            and capture._mode(target) == capture.PLIST_MODE and not (loaded and capture.is_unloaded(command, label)):
        return False
    capture._call(command, "bootout", f"gui/{os.getuid()}/{label}")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.tmp-{os.getpid()}")
    try:
        tmp.write_bytes(data)
        tmp.chmod(capture.PLIST_MODE)
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    proc = capture._call(command, "bootstrap", f"gui/{os.getuid()}", str(target))
    if proc.returncode:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise InstallError(f"launchctl bootstrap of {label} failed (exit {proc.returncode}): {detail}")
    return True


def remove_listener(home: Path, command: str, state_dir: Path) -> Path | None:
    """Unload and delete the listener's plist when it is ours; None when there is none."""
    return capture.remove_job(command, LISTENER_LABEL, listener_plist_path(home),
                              footprint.canonical(state_dir.resolve() / "evolve" / "agent"))


def install(
    repo: Path,
    state_dir: Path,
    interpreter: str,
    role: str,
    home: Path,
    command: str,
    record_store: Path | None = None,
    lark: bool = False,
    review=None,
) -> dict:
    """Copy code from repo; record_store is the separately configured store. With lark, also install the listener;
    without it, remove a listener this Mac has, so a Mac that stops being the host stops taking presses."""
    if role not in ("host", "scan"):
        raise InstallError(f"unknown evolve role: {role}")
    if lark and role != "host":
        raise InstallError("--lark needs --role host: the Lark listener runs on the evolve host only")
    tool = repo.resolve()
    state_dir = state_dir.resolve()
    refuse_foreign_jobs(home, command, state_dir)
    python = listener_python(tool, state_dir, interpreter, home, command, review) if lark else None
    if needs_capture_check(role, state_dir) and not capture_check(tool, state_dir, interpreter):
        raise InstallError(CHECK_FAILURE)

    records = (
        record_store.resolve()
        if record_store is not None
        else store.read_installing(state_dir).resolve()
    )
    root = state_dir / "evolve"
    _outside(root, tool)
    _outside(root, records)
    agent_root = root / "agent"
    files = capture.source_files(tool, DATA)
    unsigned = settings_of(
        records, state_dir, agent_root, interpreter, role, files, tool=tool
    )
    settings = settings_of(
        records,
        state_dir,
        agent_root / f"v-{unsigned['digest']}",
        interpreter,
        role,
        files,
        tool=tool,
    )
    assert settings["digest"] == unsigned["digest"]
    bundle, _reused = capture.build_bundle(files, settings, agent_root)
    target = plist_path(home)
    changed = _write_plist(command, LABEL, target, plistlib.dumps(plist_for(bundle, interpreter)))
    result = {"bundle": bundle, "plist": target, "changed": changed, "listener": None, "listener_removed": None}
    if python is not None:
        listener = listener_plist_path(home)
        result["listener"] = listener
        result["listener_changed"] = _write_plist(command, LISTENER_LABEL, listener,
                                                  plistlib.dumps(listener_plist_for(bundle, python)), loaded=True)
    elif os.path.lexists(listener_plist_path(home)):
        result["listener_removed"] = remove_listener(home, command, state_dir)
    return result


def refuse_foreign_jobs(home: Path, command: str, state_dir: Path) -> None:
    """Both jobs are checked before either is touched, so a foreign one stops the run with nothing changed."""
    for label, plist in ((LABEL, plist_path(home)), (LISTENER_LABEL, listener_plist_path(home))):
        capture.refuse_foreign(command, label, plist, state_dir / "evolve" / "agent")


def remove(home: Path, command: str, state_dir: Path | None = None) -> list[Path]:
    """Unload and delete the listener and the daily agent, then their shared bundles; returns the plists removed."""
    state_dir = (state_dir or capture.default_state()).resolve()
    root = state_dir / "evolve" / "agent"
    refuse_foreign_jobs(home, command, state_dir)
    listener = remove_listener(home, command, state_dir)
    removed = capture.remove_job(command, LABEL, plist_path(home), footprint.canonical(root))

    if root.is_symlink():
        raise InstallError(f"refusing to delete symlinked bundle root {root}")
    if root.exists():
        # Tightened bundles must be writable before recursive deletion.
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            here = Path(dirpath)
            here.chmod(0o700)
            for name in dirnames + filenames:
                path = here / name
                if not path.is_symlink():
                    path.chmod(0o700 if path.is_dir() else 0o600)
        shutil.rmtree(root)
    return [path for path in (listener, removed) if path is not None]


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--role", choices=("host", "scan"), help="required unless --remove")
    parser.add_argument("--remove", action="store_true")
    parser.add_argument("--lark", action="store_true",
                        help="with --role host: also install the Lark listener for the weekly card's buttons")
    parser.add_argument("--repo", type=Path, default=REPO, help="tool checkout")
    parser.add_argument("--state", type=Path, default=capture.default_state())
    parser.add_argument("--interpreter", default=sys.executable)
    args = parser.parse_args(argv)
    if not args.remove and args.role is None:
        parser.error("--role host|scan is required to install")
    held = None
    try:
        state_dir = args.state.resolve()
        held = capture.installer_lock(state_dir)
        if args.remove:
            removed = remove(Path.home(), capture.launchctl(), state_dir)
            print(
                f"evolve agent: removed {', '.join(map(str, removed))} and bundles"
                if removed
                else "evolve agent: no plist; bundles removed"
            )
            return 0
        result = install(
            args.repo, state_dir, args.interpreter, args.role,
            Path.home(), capture.launchctl(), lark=args.lark,
        )
        print(f"evolve agent: bundle {result['bundle'].name}")
        print(
            f"evolve agent: installed {result['plist']}"
            if result["changed"]
            else "evolve agent: up to date"
        )
        if result["listener"] is not None:
            print(f"evolve listener: installed {result['listener']}" if result["listener_changed"]
                  else "evolve listener: up to date")
        elif result["listener_removed"] is not None:
            print(NO_BUTTONS)
        return 0
    except MemsyncError as error:
        print(f"setup: evolve agent install failed: {error}", file=sys.stderr)
        return error.code
    except (InstallError, OSError, subprocess.SubprocessError) as error:
        # capture_check already printed the required failure message and output.
        if str(error) != CHECK_FAILURE:
            print(f"setup: evolve agent install failed: {error}", file=sys.stderr)
        return 1
    finally:
        if held is not None:
            held.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
