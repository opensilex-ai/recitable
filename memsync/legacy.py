"""Move an install made under the project's old name, orca-memory, to the current names.

`memsync setup` calls `migrate` before anything else and `finish` after the setup script succeeded. Every step is
detected from what is on disk, so a rerun after a crash continues where the last run died and a migrated Mac has
nothing pending. Plan: logs/2026-11-26_RENAME_SILEX_MEMORY_PLAN.md.

A legacy LaunchAgent's plist is the record of which setup flags this Mac needs. `migrate` boots the job out and keeps
the plist; `finish` deletes it once setup has installed the replacement.
"""

from __future__ import annotations

import fcntl
import json
import os
import plistlib
import pwd
import re
import shutil
import subprocess
import time
from contextlib import ExitStack
from pathlib import Path
from typing import Callable

from . import EXIT_INVALID, EXIT_LOCKED, MemsyncError, command

OLD, NEW = "orca-memory", "silex-memory"
OLD_STATE, NEW_STATE = "orca", "silex"
OLD_LABEL = f"ai.opensilex.{OLD}."
DB_TAIL = ("current", "memu.sqlite3")
LOCKS = ("setup.lock", "memsync.lock", "capture/run.lock")
INSTRUCTION_FILES = ((".claude", "CLAUDE.md"), (".codex", "AGENTS.md"))
# The flag of `memsync setup` that reinstalls each legacy agent under its new label.
ROLE_FLAG = {"capture": "capture", "review-daily": "review", "review-listener": "review", "evolve": "evolve", "evolve-listener": "lark"}
SECRET_ROLES = ("review-daily", "review-listener", "evolve-listener")
NOT_FOUND = 44
UNLOAD_CHECKS, UNLOAD_PAUSE = 40, 0.5
_ACCOUNT = re.compile(r'^\s*"acct"<blob>="(.*)"\s*$', re.MULTILINE)


def _state(home: Path, name: str) -> Path:
    return home / ".memu" / name


def _is_stub(state: Path) -> bool:
    """memU recreates the directory its MEMU_DB names on any retrieval: nothing but a real `current/` directory."""
    try:
        names = [entry.name for entry in state.iterdir()]
    except OSError:
        return False
    return names == ["current"] and (state / "current").is_dir() and not (state / "current").is_symlink()


def _holds_state(state: Path) -> bool:
    return state.is_dir() and not _is_stub(state) and any(state.iterdir())


def state_pending(home: Path) -> bool:
    return _holds_state(_state(home, OLD_STATE)) and not _holds_state(_state(home, NEW_STATE))


def refuse_unmigrated(home: Path) -> None:
    """Every command but setup stops on an install that still has the old layout, before it creates the new one."""
    if state_pending(home):
        raise MemsyncError(EXIT_INVALID, f"this Mac still has the {OLD} layout ({_state(home, OLD_STATE)}); run: {_setup_command(home, legacy_plists(home))}")


def legacy_plists(home: Path) -> dict[str, Path]:
    agents = home / "Library" / "LaunchAgents"
    return {path.name[len(OLD_LABEL):-len(".plist")]: path for path in sorted(agents.glob(f"{OLD_LABEL}*.plist"))}


def _evolve_role(home: Path, plist: Path) -> str:
    try:
        bundle = str(plistlib.loads(plist.read_bytes())["WorkingDirectory"])
    except (OSError, KeyError, TypeError, ValueError, plistlib.InvalidFileException):
        return "host|scan"
    old, new = str(_state(home, OLD_STATE)), str(_state(home, NEW_STATE))
    for candidate in (bundle, bundle.replace(old, new, 1)):
        try:
            role = json.loads((Path(candidate) / "settings.json").read_text()).get("role")
        except (OSError, ValueError, AttributeError):
            continue
        if role in ("host", "scan"):
            return role
    return "host|scan"


def _setup_command(home: Path, plists: dict[str, Path]) -> str:
    needed = {ROLE_FLAG[role] for role in plists if role in ROLE_FLAG}
    parts = [f"{command()} setup"]
    parts += ["--capture"] * ("capture" in needed) + ["--review"] * ("review" in needed)
    if "evolve" in needed or "lark" in needed:
        parts.append(f"--evolve {_evolve_role(home, plists['evolve']) if 'evolve' in plists else 'host'}")
    parts += ["--lark"] * ("lark" in needed)
    return " ".join(parts)


def _memu_db(home: Path) -> tuple[Path, str | None]:
    config = home / ".memu" / "config.env"
    try:
        lines = config.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return config, None
    values = [line[len("MEMU_DB="):] for line in lines if line.startswith("MEMU_DB=")]
    return config, values[-1] if values else None


def _db_path(home: Path, name: str) -> str:
    return str(_state(home, name).joinpath(*DB_TAIL))


def _instruction_targets(home: Path, codex_home: Path) -> list[Path]:
    given = [home / ".claude" / "CLAUDE.md", codex_home / "AGENTS.md"]
    return [Path(os.path.realpath(path)) for path in given]


def _markers(name: str) -> tuple[str, str]:
    return f"<!-- {name}:begin -->", f"<!-- {name}:end -->"


def _has_old_markers(target: Path) -> bool:
    try:
        text = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    return any(marker in text for marker in _markers(OLD))


def _backup_renames(home: Path, codex_home: Path) -> list[tuple[Path, Path]]:
    pairs = []
    for target in _instruction_targets(home, codex_home):
        pairs.append((target.with_name(f"{target.name}.{OLD}.bak"), target.with_name(f"{target.name}.{NEW}.bak")))
    for old in sorted(codex_home.glob(f"config.toml.{OLD}.*.bak")):
        pairs.append((old, old.with_name(old.name.replace(f".{OLD}.", f".{NEW}.", 1))))
    return [(old, new) for old, new in pairs if old.exists() and not new.exists()]


def pending(home: Path, codex_home: Path) -> list[str]:
    """What `migrate` would do, one line each, reading only. The keychain is not consulted here."""
    old, new = _state(home, OLD_STATE), _state(home, NEW_STATE)
    plists = legacy_plists(home)
    lines = [f"boot out {OLD_LABEL}{role} and, once setup has reinstalled it, delete {path}" for role, path in plists.items()]
    if state_pending(home):
        lines.append(f"rename {old} to {new}")
    elif _is_stub(old):
        lines.append(f"remove the empty index stub {old}")
    config, value = _memu_db(home)
    if value == _db_path(home, OLD_STATE):
        lines.append(f"point MEMU_DB in {config} at {_db_path(home, NEW_STATE)}")
    lines += [f"rename {a} to {b}" for a, b in _backup_renames(home, codex_home)]
    lines += [f"rename the {OLD} markers in {target}" for target in _instruction_targets(home, codex_home) if _has_old_markers(target)]
    if any(role in plists for role in SECRET_ROLES):
        lines.append(f"move the Lark app secret from keychain service {OLD}.lark to {NEW}.lark")
    return lines


def _stops(home: Path, flags: set[str]) -> None:
    old, new = _state(home, OLD_STATE), _state(home, NEW_STATE)
    if _holds_state(old) and _holds_state(new):
        raise MemsyncError(EXIT_INVALID, f"both {old} and {new} hold state; setup cannot tell which is live. Move one aside by hand, then rerun setup")
    plists = legacy_plists(home)
    missing = sorted({ROLE_FLAG[role] for role in plists if role in ROLE_FLAG} - flags)
    if missing:
        raise MemsyncError(EXIT_INVALID, f"this Mac runs {', '.join(OLD_LABEL + role for role in plists)} under the old name; "
                                         f"setup would not reinstall them without their flags. Run: {_setup_command(home, plists)}")
    config, value = _memu_db(home)
    if _holds_state(old) and value is not None and value not in (_db_path(home, OLD_STATE), _db_path(home, NEW_STATE)):
        raise MemsyncError(EXIT_INVALID, f"{config} has MEMU_DB={value}, which is neither {_db_path(home, OLD_STATE)} nor "
                                         f"{_db_path(home, NEW_STATE)}; setup will not move state it does not index. Fix the file by hand, then rerun setup")


def _lock(stack: ExitStack, path: Path) -> None:
    try:
        fd = os.open(path, os.O_WRONLY)
    except FileNotFoundError:
        return
    stack.callback(os.close, fd)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise MemsyncError(EXIT_LOCKED, f"{path} is held; another memsync command or agent run is in progress, rerun setup when it ends") from None


def _boot_out(launchctl: str, role: str) -> None:
    label = OLD_LABEL + role
    target = f"gui/{os.getuid()}/{label}"
    subprocess.run([launchctl, "bootout", target], capture_output=True, text=True, timeout=60)
    # A running job stays listed while it exits (measured on the listener, 2026-11-26), so the check waits for it.
    for attempt in range(UNLOAD_CHECKS):
        proc = subprocess.run([launchctl, "print", target], capture_output=True, text=True, timeout=60)
        if proc.returncode == 113 and f'Could not find service "{label}"' in proc.stdout + proc.stderr:
            break
        time.sleep(UNLOAD_PAUSE if attempt < UNLOAD_CHECKS - 1 else 0)
    else:
        raise MemsyncError(EXIT_INVALID, f"launchctl print {label} exited {proc.returncode} after bootout, so the job may still be "
                                         "loaded; nothing was moved. Rerun setup from your desktop session (not over SSH)")


def _write(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    try:
        tmp.write_text(text, encoding="utf-8")
        shutil.copymode(path, tmp)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _move_state(home: Path, launchctl: str, plists: dict[str, Path], say: Callable[[str], None]) -> None:
    old, new = _state(home, OLD_STATE), _state(home, NEW_STATE)
    with ExitStack() as stack:
        if _holds_state(old):
            for name in LOCKS:
                _lock(stack, old / name)
        for role in plists:
            _boot_out(launchctl, role)
            say(f"booted out {OLD_LABEL}{role}")
        if _holds_state(old):
            if _holds_state(new):
                raise MemsyncError(EXIT_INVALID, f"{new} came to hold state while setup was starting; nothing was moved. Rerun setup")
            if new.exists():
                shutil.rmtree(new)
            os.rename(old, new)
            say(f"renamed {old} to {new}")
    if _is_stub(old):
        shutil.rmtree(old)
        say(f"removed the empty index stub {old}")


def _repoint_memu(home: Path, say: Callable[[str], None]) -> None:
    config, value = _memu_db(home)
    if value != _db_path(home, OLD_STATE):
        return
    old_line, new_line = f"MEMU_DB={value}", f"MEMU_DB={_db_path(home, NEW_STATE)}"
    text = config.read_text(encoding="utf-8")
    _write(config, "\n".join(new_line if line == old_line else line for line in text.split("\n")))
    say(f"pointed MEMU_DB in {config} at {_db_path(home, NEW_STATE)}")


def _rename_markers(home: Path, codex_home: Path, say: Callable[[str], None]) -> None:
    for old, new in _backup_renames(home, codex_home):
        os.rename(old, new)
        say(f"renamed {old} to {new}")
    for target in _instruction_targets(home, codex_home):
        if not _has_old_markers(target):
            continue
        text = target.read_text(encoding="utf-8")
        for old, new in zip(_markers(OLD), _markers(NEW)):
            text = text.replace(old, new)
        _write(target, text)
        say(f"renamed the {OLD} markers in {target}")


def _quoted(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _move_secret(security: str, say: Callable[[str], None]) -> None:
    """Copy each item of the old keychain service to the new one, read it back, then delete the old item.

    The secret goes to `security -i` on stdin, never into an argument vector. `-U` makes a rerun after a crash
    between the add and the delete succeed.
    """
    old, new = f"{OLD}.lark", f"{NEW}.lark"

    def run(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess:
        return subprocess.run([security, *args], input=stdin, capture_output=True, text=True, timeout=30)

    for _ in range(8):
        found = run("find-generic-password", "-s", old)
        if found.returncode == NOT_FOUND:
            return
        account = _ACCOUNT.search(found.stdout)
        if found.returncode != 0 or not account:
            raise MemsyncError(EXIT_INVALID, f"cannot read the keychain item of service {old} (security exit {found.returncode}); "
                                             f"store the secret again with: security add-generic-password -s {new} -a <app id> -w, "
                                             f"then delete the old item with: security delete-generic-password -s {old}")
        app_id = account.group(1)
        secret = run("find-generic-password", "-s", old, "-a", app_id, "-w")
        value = secret.stdout.rstrip("\n")
        if secret.returncode != 0 or not value or "\n" in value:
            raise MemsyncError(EXIT_INVALID, f"cannot read the secret of keychain item {old}/{app_id} (security exit {secret.returncode}); "
                                             f"store it again with: security add-generic-password -s {new} -a {app_id} -w, "
                                             f"then delete the old item with: security delete-generic-password -s {old} -a {app_id}")
        added = run("-i", stdin=f"add-generic-password -U -s {_quoted(new)} -a {_quoted(app_id)} -w {_quoted(value)}\n")
        back = run("find-generic-password", "-s", new, "-a", app_id, "-w")
        if added.returncode != 0 or back.returncode != 0 or back.stdout.rstrip("\n") != value:
            raise MemsyncError(EXIT_INVALID, f"could not copy keychain item {old}/{app_id} to service {new}; the old item is untouched. "
                                             f"Store it with: security add-generic-password -s {new} -a {app_id} -w")
        deleted = run("delete-generic-password", "-s", old, "-a", app_id)
        if deleted.returncode != 0:
            raise MemsyncError(EXIT_INVALID, f"copied keychain item {old}/{app_id} to {new} but could not delete the old one "
                                             f"(security exit {deleted.returncode}); delete it with: security delete-generic-password -s {old} -a {app_id}")
        say(f"moved the Lark app secret for {app_id} from keychain service {old} to {new}")
    raise MemsyncError(EXIT_INVALID, f"keychain service {old} still has items after 8 moves; inspect it in Keychain Access")


def migrate(home: Path, codex_home: Path, flags: set[str], say: Callable[[str], None] = print) -> None:
    """Bring a legacy install to the current names. `flags` are the agent flags of this setup run."""
    _stops(home, flags)
    plists = legacy_plists(home)
    launchctl, security = (os.environ.get(f"SILEX_MEMORY_{name}") for name in ("LAUNCHCTL", "SECURITY"))
    # launchd and the keychain belong to the login user, not to HOME: another home must bring its own stand-ins.
    if plists and home != Path(pwd.getpwuid(os.getuid()).pw_dir) and not (launchctl and security):
        raise MemsyncError(EXIT_INVALID, f"{home} is not this user's home; set SILEX_MEMORY_LAUNCHCTL and SILEX_MEMORY_SECURITY to migrate it")
    launchctl, security = launchctl or "/bin/launchctl", security or "/usr/bin/security"
    _move_state(home, launchctl, plists, say)
    _repoint_memu(home, say)
    _rename_markers(home, codex_home, say)
    # The keychain is not under HOME, so it is touched only when this home has an agent that reads the secret.
    if any(role in plists for role in SECRET_ROLES):
        _move_secret(security, say)


def finish(home: Path, say: Callable[[str], None] = print) -> None:
    """A legacy plist has served as the record once its replacement exists. One without a replacement stays, so the
    next setup still asks for its flag (setup exits 0 when capture is busy and installs nothing)."""
    for role, path in legacy_plists(home).items():
        if path.with_name(f"ai.opensilex.{NEW}.{role}.plist").exists():
            path.unlink(missing_ok=True)
            say(f"deleted {path}")
        else:
            say(f"kept {path}: its replacement is not installed yet, rerun setup with the same flags")
