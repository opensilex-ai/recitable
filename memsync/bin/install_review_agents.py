#!/usr/bin/env python3
"""Install, replace or remove the two review agents: a pinned bundle, a hashed venv and two LaunchAgents.

The bundle is `<state>/review/agent/v-<digest>/`, built by the capture agent's recipe (`install_capture_agent`): the
same digest, the same read-only modes and the same `settings.json` (so the daily run's in-process capture uses
capture's pinned port, model and digest). It also lists the review files in `files`, so the capture runner's
verification covers them: `memsync/review/judge.sb`, `memsync/review/requirements-lark.txt`, `memsync/bin/review_run.py` and
`memsync/config/memu_schema.json` (the index rebuild after an accept reads it beside the code).

The venv is `<state>/review/venv/v-<key>/`, keyed by the requirements file and the base interpreter, built in a
staging directory with `pip install --require-hashes --no-deps --only-binary :all:` and renamed into place. The
checkout's requirements file and the bundle's copy have the same bytes, so `--venv-only` (setup's first step, before
`memsync review --check` runs in that venv) builds the venv the install then reuses, and prints its python. The
agents' identity (bundle digest and the venv's file digest) is written to `<state>/review/agent/identity.json`.

Records go to the checkout named in `<state>/review/config.json` (written by `memsync review pair`), never to the
path this code runs from; the installer refuses until pairing has written app_id, open_id and repo.

LaunchAgents: `ai.opensilex.silex-memory.review-daily` (StartCalendarInterval at config's `hour`, default 9) and
`ai.opensilex.silex-memory.review-listener` (KeepAlive). Plists live under `Path.home()` and `launchctl` goes through
`SILEX_MEMORY_LAUNCHCTL`, as with the capture agent, so tests use a temporary HOME and a recorder.

CLI: install_review_agents.py [--remove | --venv-only] [--repo R] [--state S] [--interpreter PY] [--model M].
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import os
import plistlib
import secrets
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from memsync import MemsyncError, command, footprint, store  # noqa: E402
from memsync import command as memsync_command  # noqa: E402
from memsync.capture import state as capture_state  # noqa: E402
from memsync.review import layout as review_layout  # noqa: E402
from memsync.review import read_json, write_json  # noqa: E402
from memsync.review.listener import LISTENER_LABEL  # noqa: E402

DAILY_LABEL = "ai.opensilex.silex-memory.review-daily"
REQUIREMENTS = "memsync/review/requirements-lark.txt"
REVIEW_DATA = ("memsync/review/judge.sb", REQUIREMENTS, "memsync/config/memu_schema.json")
PLIST_DIR = Path("Library") / "LaunchAgents"
DEFAULT_HOUR = 9
PIP_FLAGS = ("--disable-pip-version-check", "--no-input", "--no-cache-dir", "--require-hashes", "--no-deps", "--only-binary", ":all:")
SYSTEM_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"


def _capture_installer():
    spec = importlib.util.spec_from_file_location("install_capture_agent",
                                                  Path(__file__).resolve().parent / "install_capture_agent.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


capture = _capture_installer()
InstallError = capture.InstallError


def source_files(repo: Path) -> dict[str, bytes]:
    return capture.source_files(repo, (*capture_state.CAPTURE_DATA, *REVIEW_DATA))


def paired_config(state_dir: Path) -> dict:
    config = read_json(review_layout(state_dir).root / "config.json")
    config = config if isinstance(config, dict) else {}
    missing = [key for key in ("app_id", "open_id", "repo") if not config.get(key)]
    if missing:
        raise InstallError(f"config.json lacks {', '.join(missing)}; run {command()} review pair first")
    return config


def _tree_digest(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file() and not p.is_symlink()):
        if "__pycache__" in path.parts:
            continue
        digest.update(path.relative_to(root).as_posix().encode() + b"\0")
        digest.update(path.read_bytes())
    return digest.hexdigest()


def build_venv(interpreter: str, requirements: Path, venv_root: Path,
               run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> tuple[Path, str]:
    """Build or reuse v-<key>: a venv with exactly the hashed requirements. (venv, digest of its lib/ tree)."""
    key = hashlib.sha256(requirements.read_bytes() + b"\0" + os.path.realpath(interpreter).encode()).hexdigest()[:16]
    final = venv_root / f"v-{key}"
    if (final / "bin" / "python").exists() and (final / "lib").is_dir():
        return final, _tree_digest(final / "lib")
    venv_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    staging = venv_root / f".tmp-{os.getpid()}-{secrets.token_hex(4)}"
    try:
        for argv in ([interpreter, "-m", "venv", str(staging)],
                     [str(staging / "bin" / "python"), "-m", "pip", "install", *PIP_FLAGS, "-r", str(requirements)]):
            proc = run(argv, capture_output=True, text=True, timeout=900)
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or "").strip().splitlines()[-1:] or [""]
                raise InstallError(f"{' '.join(argv[:4])} failed (exit {proc.returncode}): {detail[0]}")
        os.rename(staging, final)
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
    return final, _tree_digest(final / "lib")


def venv_python(repo: Path, state_dir: Path, interpreter: str,
                run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> Path:
    """The review venv's python, built from the checkout's requirements; needs no pairing."""
    venv, _digest = build_venv(interpreter, repo / REQUIREMENTS, review_layout(state_dir).root / "venv", run=run)
    return venv / "bin" / "python"


def _path_env() -> str:
    codex = shutil.which("codex")
    return f"{Path(codex).resolve().parent}:{SYSTEM_PATH}" if codex else SYSTEM_PATH


def plists(bundle: Path, python: Path, hour: int, path_env: str) -> dict[str, dict]:
    runner = str(bundle / capture_state.RUNNER_DIR / "review_run.py")
    common = {"WorkingDirectory": str(bundle), "EnvironmentVariables": {"PATH": path_env},
              "StandardOutPath": "/dev/null", "StandardErrorPath": "/dev/null"}
    return {
        DAILY_LABEL: {"Label": DAILY_LABEL, "ProgramArguments": [str(python), "-I", "-B", runner, "daily"],
                      "StartCalendarInterval": {"Hour": hour, "Minute": 0}, "ProcessType": "Background",
                      "LowPriorityIO": True, "RunAtLoad": False, **common},
        LISTENER_LABEL: {"Label": LISTENER_LABEL, "ProgramArguments": [str(python), "-I", "-B", runner, "listen"],
                         "KeepAlive": True, "RunAtLoad": True, "ThrottleInterval": 30, **common},
    }


def plist_path(home: Path, label: str) -> Path:
    return home / PLIST_DIR / f"{label}.plist"


def _bootout(command: str, label: str) -> None:
    capture._call(command, "bootout", f"gui/{os.getuid()}/{label}")


def _replace_plist(command: str, home: Path, label: str, data: bytes) -> bool:
    target = plist_path(home, label)
    if target.is_file() and target.read_bytes() == data:
        return False
    _bootout(command, label)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.tmp-{os.getpid()}")
    tmp.write_bytes(data)
    tmp.chmod(capture.PLIST_MODE)
    os.replace(tmp, target)
    proc = capture._call(command, "bootstrap", f"gui/{os.getuid()}", str(target))
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise InstallError(f"launchctl bootstrap {label} failed (exit {proc.returncode}): {detail}")
    return True


def install(repo: Path, state_dir: Path, interpreter: str, model: str, home: Path, command: str, *,
            run: Callable[..., subprocess.CompletedProcess] = subprocess.run, overrides: dict | None = None,
            path_env: str | None = None) -> dict:
    evolve_listener = footprint.EVOLVE_LISTENER_LABEL
    if os.path.lexists(plist_path(home, evolve_listener)) or not capture.is_unloaded(command, evolve_listener):
        raise InstallError(f"the evolve Lark listener ({evolve_listener}) is installed on this Mac and would share its "
                           f"Lark presses; run {memsync_command()} setup --evolve host without --lark to remove it first, or, "
                           f"when it has no plist, launchctl bootout gui/{os.getuid()}/{evolve_listener}")
    lay = review_layout(state_dir)
    for label in (DAILY_LABEL, LISTENER_LABEL):
        capture.refuse_foreign(command, label, plist_path(home, label), lay.root / "agent")
    config = paired_config(state_dir)
    checkout = store.read_matching(state_dir, config["repo"], "review/config.json", store.read_installing)
    files = source_files(repo)
    agent_root = lay.root / "agent"
    unsigned = capture.settings_of(checkout, state_dir, agent_root, interpreter, model, files, overrides, tool=repo)
    settings = capture.settings_of(checkout, state_dir, agent_root / f"v-{unsigned['digest']}", interpreter, model,
                                   files, overrides, tool=repo)
    assert settings["digest"] == unsigned["digest"], "root must not be part of the digest"
    bundle, _reused = capture.build_bundle(files, settings, agent_root)
    venv, venv_digest = build_venv(interpreter, bundle / REQUIREMENTS, lay.root / "venv", run=run)
    write_json(agent_root / "identity.json", {"bundle": settings["digest"], "venv": venv.name,
                                              "venv_digest": venv_digest})
    hour = int(config.get("hour", DEFAULT_HOUR))
    changed = [label for label, plist in plists(bundle, venv / "bin" / "python", hour,
                                                path_env or _path_env()).items()
               if _replace_plist(command, home, label, plistlib.dumps(plist))]
    return {"bundle": bundle, "venv": venv, "venv_digest": venv_digest, "changed": changed, "checkout": checkout}


def remove(home: Path, command: str, state_dir: Path | None = None) -> list[Path]:
    """Unload both jobs and delete their plists; bundles and venvs are kept. A job not proved unloaded stops it."""
    root = review_layout(Path(os.path.realpath(state_dir or capture.default_state()))).root / "agent"
    removed = [capture.remove_job(command, label, plist_path(home, label), root) for label in (DAILY_LABEL, LISTENER_LABEL)]
    return [target for target in removed if target]


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--remove", action="store_true", help="boot both jobs out and delete their plists")
    mode.add_argument("--venv-only", action="store_true",
                      help="build or reuse the review venv and print its python; install nothing")
    parser.add_argument("--repo", type=Path, default=REPO, help="tool root whose code the bundle copies")
    parser.add_argument("--state", type=Path,
                        default=Path(os.environ.get("MEMSYNC_STATE", "~/.memu/silex")).expanduser(),
                        help="memsync state directory (default MEMSYNC_STATE or ~/.memu/silex)")
    parser.add_argument("--interpreter", default=sys.executable,
                        help="Python for capture's model runs and the base of the review venv")
    parser.add_argument("--model", choices=capture_state.ALLOWED_MODELS, default=capture_state.DEFAULT_MODEL)
    args = parser.parse_args(argv)
    home = Path.home()
    command = capture.launchctl()
    try:
        held = capture.installer_lock(Path(os.path.realpath(args.state)))
    except OSError as error:
        print(f"setup: review agents: cannot take memsync.lock: {error}", file=sys.stderr)
        return 1
    try:
        if args.remove:
            targets = remove(home, command, args.state)
            for target in targets:
                print(f"review agents: removed {target}; bundles and venvs are kept")
            if not targets:
                print("review agents: no plists, nothing to remove")
            return 0
        if args.venv_only:
            print(venv_python(Path(os.path.realpath(args.repo)), Path(os.path.realpath(args.state)), args.interpreter))
            return 0
        result = install(Path(os.path.realpath(args.repo)), Path(os.path.realpath(args.state)), args.interpreter,
                         args.model, home, command)
    except (InstallError, MemsyncError, OSError, subprocess.SubprocessError) as error:
        print(f"setup: review agents install failed: {error}", file=sys.stderr)
        return 1
    print(f"review agents: bundle {result['bundle'].name}, venv {result['venv'].name}")
    print(f"review agents: records go to {result['checkout']}")
    print("review agents: up to date" if not result["changed"] else f"review agents: installed {', '.join(result['changed'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
