"""Install silex-memory's Codex hook: build the immutable version directory, define and trust the entry in the user
config.toml through the Codex app-server, verify nothing else changed, and record installed.json.

CLI (what setup runs): install_codex_hook.py [--codex PATH] [--venv DIR]; refuses a set CODEX_HOME or MEMSYNC_STATE.
    install_codex_hook.py --find-codex   prints the codex executable setup should use, or exits 1.
Function: install(home, codex_home, repo, codex, venv, checkpoint=None), which tests call with temporary paths.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from memsync import MemsyncError  # noqa: E402
from memsync import codex as cx  # noqa: E402
from memsync import embedding  # noqa: E402

hook = cx.hook_module()

SAFE_PATH_RE = re.compile(r"^[A-Za-z0-9/._-]+$")
HOOK_TIMEOUT = 10
STATUS_MESSAGE = "Retrieving silex-memory"
SANDBOX_EXEC = "/usr/bin/sandbox-exec"
CHILD_PATH = "/usr/bin:/bin"
DEADLINES = {"prompt": {"alarm": 5, "kill": 5.5}, "self-check": {"alarm": 20, "kill": 20.5}}
PROMPT_BUDGET = 6000
SESSION_CAP = 24000
RETRIES = 3
Checkpoint = Callable[[str], None]


class InstallError(Exception):
    pass


class BuildError(InstallError):
    pass


def memu_env_text(db: str, provider: str, model: str, base_url: str) -> str:
    values = {
        "MEMU_MEMORY_MODE": "local",
        "MEMU_DB": db,
        "MEMU_EMBED_PROVIDER": provider,
        "MEMU_EMBED_MODEL": model,
        "MEMU_BASE_URL": base_url,
        "MEMU_API_KEY": "local",
        "MEMU_TELEMETRY": "0",
        "MEMU_TEMPLATE_BASE_URL": "",
        "MEMU_DOCS_BASE_URL": "",
        "MEMU_EVENTS_BASE_URL": "",
        "DO_NOT_TRACK": "1",
    }
    return "".join(f"{key}={value}\n" for key, value in values.items())


def build_version_dir(root: Path, script: bytes, memu_env: str, settings: dict, python: str) -> Path:
    """The plan's build: temp tree whose leaf already carries its final name, compile, two runs, modes, rename."""
    files = [("codex_prompt_hook.py", script), ("memu.env", memu_env.encode("utf-8")), ("settings.json", json.dumps(settings, indent=2).encode("utf-8"))]
    digest = hook.digest_bytes(files)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    final = root / f"v-{digest}"
    if final.exists():
        if not hook.files_match(final) or any((final / name).stat().st_mode & 0o777 != 0o400 for name, _ in files) or final.stat().st_mode & 0o777 != 0o500:
            raise BuildError(f"{final} exists with a different digest or modes; move it aside")
        return final
    staging = root / f".tmp-{os.getpid()}"
    leaf = staging / final.name
    try:
        leaf.mkdir(parents=True)
        for name, data in files:
            (leaf / name).write_bytes(data)
        compile(script, str(leaf / "codex_prompt_hook.py"), "exec")
        argv = [python, "-I", str(leaf / "codex_prompt_hook.py")]
        env = {"HOME": str(root), "PATH": CHILD_PATH}
        probe = subprocess.run([*argv, "silex-memory-hook=1"], input=b'{"hook_event_name": "SessionStart"}', env=env, capture_output=True, timeout=30)
        if probe.returncode != 0 or probe.stdout:
            raise BuildError(f"non-matching event run: exit {probe.returncode}, stdout {probe.stdout!r}, stderr {probe.stderr!r}")
        check = subprocess.run([*argv, "silex-memory-digest-check"], env=env, capture_output=True, text=True, timeout=30)
        if check.returncode != 0 or check.stdout.strip() != "match":
            raise BuildError(f"digest check: exit {check.returncode}, stdout {check.stdout!r}")
        for name, _ in files:
            (leaf / name).chmod(0o400)
        leaf.chmod(0o700)
        root.chmod(0o700)
        os.rename(leaf, final)
        staging.rmdir()
        final.chmod(0o500)
    except BaseException:
        if staging.exists():
            for path in staging.rglob("*"):
                path.chmod(0o700 if path.is_dir() else 0o600)
            shutil.rmtree(staging)
        raise
    return final


@dataclass(frozen=True)
class Layout:
    """Every path the installer derives from <home>, <codex home>, the checkout, codex and memU's venv."""

    home: Path
    codex_home: Path
    repo: Path
    codex: str
    venv: Path

    @property
    def python(self) -> str:
        return str(self.venv / "bin" / "python")

    @property
    def memu_codex(self) -> str:
        return str(self.venv / "bin" / "memu-codex")

    @property
    def state_dir(self) -> str:
        return os.path.realpath(self.home / ".memu" / "silex")

    @property
    def hook_root(self) -> Path:
        return self.home / ".memu" / "codex-hook"

    @property
    def config_env(self) -> Path:
        return self.home / ".memu" / "config.env"

    @property
    def config_toml(self) -> Path:
        return self.codex_home / "config.toml"

    @property
    def installed_json(self) -> Path:
        return self.hook_root / "installed.json"

    @property
    def exposure_paths(self) -> list[str]:
        return [str(self.home / ".agents" / "skills" / "memu-retrieve"), str(self.codex_home / "skills" / "memu-retrieve")]

    def settings(self, direct_url: Path, commit: str) -> dict:
        return {
            "memu_commit": commit,
            "direct_url": str(direct_url),
            "state_dir": self.state_dir,
            "current": os.path.join(self.state_dir, "current"),
            "tmpdir": str(self.hook_root / "tmp"),
            "deadlines": DEADLINES,
            "python": self.python,
            "sandbox_exec": SANDBOX_EXEC,
            "memu_codex": self.memu_codex,
            "sessions_dir": str(self.hook_root / "sessions"),
            "child_home": str(self.home),
            "child_path": CHILD_PATH,
            "exposure_paths": self.exposure_paths,
            "prompt_budget": PROMPT_BUDGET,
            "session_cap": SESSION_CAP,
        }


def unsafe_paths(settings: dict, *extra: str) -> list[str]:
    """Every path settings.json records, and the command's, must be one the hook can interpolate unquoted."""
    candidates = list(extra)
    for key, value in settings.items():
        if key == "child_path":
            candidates += value.split(":")
        elif isinstance(value, str) and value.startswith("/"):
            candidates.append(value)
        elif isinstance(value, list):
            candidates += [item for item in value if isinstance(item, str)]
    return [path for path in candidates if not SAFE_PATH_RE.match(path)]


def hook_command(python: str, version: Path) -> str:
    return f"{python} -I {version / 'codex_prompt_hook.py'} {cx.MARKER}"


def hook_entry(command: str) -> dict:
    return {"type": "command", "command": command, "timeout": HOOK_TIMEOUT, "statusMessage": STATUS_MESSAGE, "additionalContextLimit": cx.context_limit(PROMPT_BUDGET, hook.warning_allowance())}


def layer_decision(read: dict) -> tuple[str, list]:
    """The user layer's version and its UserPromptSubmit groups, or an InstallError naming a foreign layer."""
    foreign = cx.foreign_hook_layers(read)
    if foreign:
        raise InstallError(f"a hooks.UserPromptSubmit group is defined outside the user config.toml, in the {', '.join(foreign)} layer; silex-memory only writes the user layer")
    layer = cx.user_layer(read)
    groups = ((layer.get("config") or {}).get("hooks") or {}).get("UserPromptSubmit") or []
    if not isinstance(groups, list) or any(not isinstance(group, dict) for group in groups):
        raise InstallError("hooks.UserPromptSubmit in config.toml is not a list of groups")
    return layer["version"], groups


def with_our_group(groups: list, entry: dict) -> list:
    """Our group last, replacing any group of ours; a group holding our entry beside another hook is refused, since
    replacing it would drop that hook and rewriting it would edit another tool's configuration."""
    def is_our_hook(hook: object) -> bool:
        return isinstance(hook, dict) and cx.is_ours(hook.get("command"))

    kept = []
    for index, group in enumerate(groups):
        hooks = group.get("hooks") or []
        if not any(map(is_our_hook, hooks)):
            kept.append(group)
            continue
        others = [h.get("command") if isinstance(h, dict) else h for h in hooks if not is_our_hook(h)]
        if others:
            raise InstallError(f"hooks.UserPromptSubmit group {index} in config.toml holds the silex-memory entry beside other hooks ({others}); move them to a group of their own and rerun setup")
    return kept + [{"hooks": [entry]}]


def trust_key_path(key: str) -> str:
    return f"hooks.state.{json.dumps(key)}.trusted_hash"


def snapshot_of(read: dict) -> dict[str, object]:
    return cx.flatten(cx.user_layer(read).get("config") or {})


def start_app_server(layout: Layout) -> cx.AppServer:
    try:
        return cx.AppServer(layout.codex, layout.codex_home, layout.home)
    except OSError as error:
        raise InstallError(f"cannot start {layout.codex} app-server: {error.strerror or error}") from None


def write_with_retry(
    server: cx.AppServer,
    mark: Checkpoint,
    read_point: str,
    edit: Callable[[dict], dict],
    write_point: str,
    unchanged: Callable[[dict], bool],
    before_write: Callable[[], None],
) -> tuple[dict, dict]:
    """config/read, the checkpoint, then batchWrite with that version unless the file already holds the value; on configVersionConflict read again, at most RETRIES times."""
    for attempt in range(RETRIES):
        read = server.request("config/read", {"includeLayers": True})
        mark(read_point)
        version = cx.user_layer(read)["version"]
        if unchanged(read):
            mark(write_point)
            return read, version
        before_write()
        try:
            server.request("config/batchWrite", {"edits": [edit(read)], "expectedVersion": version})
        except cx.AppServerError as error:
            if error.conflict and attempt < RETRIES - 1:
                mark("conflict")
                continue
            raise InstallError(f"config/batchWrite failed: {error}") from None
        mark(write_point)
        return read, version
    raise InstallError("config/batchWrite kept failing with configVersionConflict")


def python_version(python: str) -> str:
    try:
        proc = subprocess.run([python, "-I", "-c", "import sys; print(sys.version.split()[0])"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise InstallError(f"cannot run {python} to read its version: {error}") from None
    return proc.stdout.strip()


def changed_keys(before: dict[str, object], after: dict[str, object], ours: tuple[str, ...]) -> list[str]:
    lost = []
    for key, value in before.items():
        if any(key == k or key.startswith(k + ".") for k in ours):
            continue
        if value == "{}" and any(k.startswith(key + ".") for k in after):
            continue
        if after.get(key) != value:
            lost.append(key)
    return lost


def backup_config(layout: Layout) -> Path | None:
    if not layout.config_toml.exists():
        return None
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    for attempt in range(1, 100):
        backup = layout.config_toml.with_name(f"config.toml.silex-memory.{stamp}{'' if attempt == 1 else f'-{attempt}'}.bak")
        try:
            fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        with os.fdopen(fd, "wb") as handle:
            handle.write(layout.config_toml.read_bytes())
        return backup
    raise InstallError(f"cannot find a free backup name beside {layout.config_toml}")


def preflight(layout: Layout) -> tuple[Path, str, dict[str, str]]:
    for path, what in ((layout.venv, "memU venv"), (Path(layout.python), "memU's Python"), (Path(layout.memu_codex), "memu-codex"), (Path(SANDBOX_EXEC), "sandbox-exec")):
        if not path.exists():
            raise InstallError(f"{what} is missing: {path}")
    if not os.access(layout.codex, os.X_OK):
        raise InstallError(f"codex is not executable: {layout.codex}")
    direct_url = embedding.direct_url_path(layout.venv)
    commit = embedding.commit_in(direct_url)
    if direct_url is None or commit is None:
        raise InstallError(f"memU in {layout.venv} has no direct_url.json with a vcs_info.commit_id (an install from PyPI or Homebrew?); {embedding.setup_hint()}")
    if not layout.config_env.is_file():
        raise InstallError(f"{layout.config_env} is missing; {embedding.setup_hint()}")
    try:
        values = embedding.read_config_env(layout.config_env)
    except MemsyncError as error:
        raise InstallError(str(error)) from None
    problem = embedding.local_only_problem(values)
    if problem:
        raise InstallError(f"{layout.config_env}: {problem}; silex-memory supports only a local Ollama embedding endpoint")
    return direct_url, commit, values


def install(home: Path, codex_home: Path, repo: Path, codex: str, venv: Path, checkpoint: Checkpoint | None = None) -> dict:
    mark = checkpoint or (lambda name: None)
    layout = Layout(Path(os.path.realpath(home)), Path(os.path.realpath(codex_home)), Path(os.path.realpath(repo)), os.path.realpath(codex), Path(os.path.realpath(venv)))
    direct_url, commit, values = preflight(layout)
    settings = layout.settings(direct_url, commit)
    bad = unsafe_paths(settings, layout.python, str(layout.hook_root))
    if bad:
        raise InstallError(f"paths may only contain A-Z a-z 0-9 / . _ - because the hook interpolates them unquoted; offending: {bad}")
    Path(layout.state_dir).mkdir(mode=0o700, parents=True, exist_ok=True)
    # The lock lives in the state directory, never deleted, so uninstall can remove the hook root while a waiter
    # still holds the same inode (plan: decision 9); the root is made under the lock, so a waiter rebuilds it.
    with open(Path(layout.state_dir) / "codex-install.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        layout.hook_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        memu_env = memu_env_text(os.path.join(layout.state_dir, "current", "memu.sqlite3"), values["MEMU_EMBED_PROVIDER"], values["MEMU_EMBED_MODEL"], values["MEMU_BASE_URL"])
        version = build_version_dir(layout.hook_root, cx.HOOK_SOURCE.read_bytes(), memu_env, settings, layout.python)
        mark("built")
        backups: list[Path] = []
        backed_up = False

        def back_up_once() -> None:
            nonlocal backed_up
            if backed_up:
                return
            backed_up = True
            backup = backup_config(layout)
            if backup:
                backups.append(backup)
                print(f"setup: backup of config.toml: {backup} (restore with: cp {backup} {layout.config_toml})")
            mark("backed-up")

        command = hook_command(layout.python, version)
        entry = hook_entry(command)
        with start_app_server(layout) as server:
            snapshot_read, _ = write_with_retry(
                server,
                mark,
                "read-entry",
                lambda read: {"keyPath": "hooks.UserPromptSubmit", "value": with_our_group(layer_decision(read)[1], entry), "mergeStrategy": "replace"},
                "written-entry",
                lambda read: layer_decision(read)[1] == with_our_group(layer_decision(read)[1], entry),
                back_up_once,
            )
            snapshot = snapshot_of(snapshot_read)
            listing = server.request("hooks/list", {"cwds": [str(layout.home)]})
            mark("listed")
            ours = cx.our_entries(listing)
            problems = cx.listing_errors(listing) + [w for w in cx.listing_warnings(listing) if str(version) in w]
            if len(ours) != 1 or ours[0].get("command") != command:
                raise InstallError(f"hooks/list shows {len(ours)} silex-memory entries after writing hooks.UserPromptSubmit (lost key: hooks.UserPromptSubmit); restore from {backups[0] if backups else 'no backup was needed'} if needed")
            if ours[0].get("source") != "user" or ours[0].get("async") is not False or problems:
                raise InstallError(f"hooks/list entry is not a user, synchronous entry without errors: source {ours[0].get('source')}, async {ours[0].get('async')}, problems {problems}")
            key, current_hash = ours[0].get("key"), ours[0].get("currentHash")
            if not isinstance(key, str) or not isinstance(current_hash, str):
                raise InstallError("hooks/list gave no key and currentHash for our entry")
            trust_path = trust_key_path(key)
            write_with_retry(
                server,
                mark,
                "read-trust",
                lambda read: {"keyPath": trust_path, "value": current_hash, "mergeStrategy": "upsert"},
                "written-trust",
                lambda read: cx.flatten(cx.user_layer(read).get("config") or {}).get(f"hooks.state.{key}.trusted_hash") == json.dumps(current_hash),
                back_up_once,
            )
            listing = server.request("hooks/list", {"cwds": [str(layout.home)]})
            ours = cx.our_entries(listing)
            if len(ours) != 1 or ours[0].get("trustStatus") != "trusted":
                raise InstallError(f"Codex did not report our entry trusted after the trust write (lost key: {trust_path})")
            final = snapshot_of(server.request("config/read", {"includeLayers": True}))
        trust_flat = f"hooks.state.{key}.trusted_hash"
        lost = changed_keys(snapshot, final, ("hooks.UserPromptSubmit", trust_flat))
        if command not in final.get("hooks.UserPromptSubmit", ""):
            lost.append("hooks.UserPromptSubmit")
        if trust_flat not in final:
            lost.append(trust_path)
        if lost:
            raise InstallError(f"config.toml changed under the installer: {lost}; restore from {backups[0] if backups else 'no backup was needed'}")
        mark("verified")
        record = {
            "home": str(layout.home),
            "codex_home": str(layout.codex_home),
            "state_dir": layout.state_dir,
            "repo": str(layout.repo),
            "version_dir": str(version),
            "codex": layout.codex,
            "codex_version": cx.codex_version(layout.codex),
            "python": layout.python,
            "python_version": python_version(layout.python),
            "memu_commit": commit,
            "trust_key": key,
        }
        tmp = layout.installed_json.with_name(f".installed.json.tmp-{os.getpid()}")
        tmp.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, layout.installed_json)
        mark("installed")
    return record


PENDING = "uninstall-pending.json"


def _is_our_hook(hook: object) -> bool:
    return isinstance(hook, dict) and cx.is_ours(hook.get("command"))


def _others(listing: dict) -> list[list[object]]:
    """Every hook entry that is not ours, in order, as [source, command, trustStatus]: what removal must not change."""
    return [[e.get("source"), e.get("command"), e.get("trustStatus")] for e in cx.hook_entries(listing) if not cx.is_ours(e.get("command"))]


def _rekey(groups: list, state: dict, prefix: str) -> tuple[list, list[dict]]:
    """The groups that stay, and one edit per trust key whose value changes: the table for (kept[n], j) moves to (n, j)."""
    kept = [i for i, g in enumerate(groups) if not any(map(_is_our_hook, g.get("hooks") or []))]
    def key(i: int, j: int) -> str:
        return f"{prefix}:user_prompt_submit:{i}:{j}"
    def hooks_at(i: int) -> set[int]:
        found = set(range(len(groups[i].get("hooks") or []))) if i < len(groups) else set()
        marker = f"{prefix}:user_prompt_submit:{i}:"
        return found | {int(k[len(marker):]) for k in state if k.startswith(marker) and k[len(marker):].isdigit()}
    edits = []
    for n in range(len(groups)):
        source = kept[n] if n < len(kept) else None
        for j in sorted(hooks_at(n) | (hooks_at(source) if source is not None else set())):
            value = state.get(key(source, j)) if source is not None else None
            if value != state.get(key(n, j)):
                edits.append({"keyPath": f"hooks.state.{json.dumps(key(n, j))}", "value": value, "mergeStrategy": "replace"})
    return [groups[i] for i in kept], edits


def _verify(server: cx.AppServer, pending: dict, backup: str | None) -> None:
    listing = server.request("hooks/list", {"cwds": [pending["home"]]})
    if cx.our_entries(listing):
        raise InstallError(f"hooks/list still shows a silex-memory entry after the removal write; restore from {backup or 'the newest config.toml.silex-memory.*.bak'} if needed")
    if _others(listing) != pending["others"]:
        raise InstallError(f"another hook's command, order or trust changed during removal; restore config.toml from {backup or 'the newest config.toml.silex-memory.*.bak'}")


def remove(home: Path, codex_home: Path, codex: str, checkpoint: Checkpoint | None = None) -> dict:
    """Remove our UserPromptSubmit group and its trust table through the app-server, moving the trust of every later
    group down one index in the same write, then prove no other hook changed (plan: Design, Codex removal).
    The caller holds codex-install.lock; this function never takes it."""
    mark = checkpoint or (lambda name: None)
    layout = Layout(Path(os.path.realpath(home)), Path(os.path.realpath(codex_home)), REPO, os.path.realpath(codex), Path("/nonexistent"))
    pending_path = layout.hook_root / PENDING
    try:
        pending = json.loads(pending_path.read_text()) if pending_path.exists() else None
    except (OSError, ValueError) as error:
        raise InstallError(f"{pending_path} is unreadable ({error}); it records which hooks to verify, so inspect it, then move it aside and rerun") from None
    with start_app_server(layout) as server:
        for attempt in range(RETRIES):
            read = server.request("config/read", {"includeLayers": True})
            mark("read")
            version, groups = layer_decision(read)
            with_our_group(groups, {})  # refuses a group holding our entry beside another hook, as install does
            if not any(any(map(_is_our_hook, g.get("hooks") or [])) for g in groups):
                if pending is None:
                    return {"removed": False}
                _verify(server, pending, pending.get("backup"))
                pending_path.unlink()
                return {"removed": True, "verified": "pending"}
            listing = server.request("hooks/list", {"cwds": [str(layout.home)]})
            ours = cx.our_entries(listing)
            if len(ours) != 1 or not isinstance(ours[0].get("key"), str) or ":user_prompt_submit:" not in ours[0]["key"]:
                raise InstallError(f"hooks/list shows {len(ours)} silex-memory entries with no usable key; remove the group by hand")
            prefix = ours[0]["key"].rsplit(":user_prompt_submit:", 1)[0]
            tmp = pending_path.with_name(f".{PENDING}.tmp-{os.getpid()}")
            if pending is None:
                pending = {"home": str(layout.home), "config": str(layout.config_toml), "others": _others(listing), "backup": None}
                layout.hook_root.mkdir(mode=0o700, parents=True, exist_ok=True)
                tmp.write_text(json.dumps(pending) + "\n", encoding="utf-8")
                os.replace(tmp, pending_path)
                mark("pending")
            if not pending.get("backup"):
                # Also on a rerun after a crash right after the pending record: never write config.toml unbacked.
                backup = backup_config(layout)
                pending["backup"] = str(backup) if backup else None
                tmp.write_text(json.dumps(pending) + "\n", encoding="utf-8")
                os.replace(tmp, pending_path)
                mark("backup")
            state = (((cx.user_layer(read).get("config") or {}).get("hooks") or {}).get("state")) or {}
            kept, trust_edits = _rekey(groups, state, prefix)
            edits = [{"keyPath": "hooks.UserPromptSubmit", "value": kept or None, "mergeStrategy": "replace"}] + trust_edits
            try:
                server.request("config/batchWrite", {"edits": edits, "expectedVersion": version})
            except cx.AppServerError as error:
                if error.conflict and attempt < RETRIES - 1:
                    mark("conflict")
                    continue
                raise InstallError(f"config/batchWrite failed: {error}; restore from {pending['backup'] or 'no backup was needed'} if needed") from None
            mark("write")
            _verify(server, pending, pending["backup"])
            pending_path.unlink()
            mark("verified")
            return {"removed": True, "backup": pending["backup"], "rekeyed": len(trust_edits)}
    raise InstallError("config/batchWrite kept failing with configVersionConflict")


def uv_tool_venv() -> Path:
    try:
        proc = subprocess.run(["uv", "tool", "dir"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise InstallError(f"cannot run uv tool dir: {error}") from None
    if proc.returncode != 0 or not proc.stdout.strip():
        raise InstallError(f"uv tool dir failed (exit {proc.returncode}): {proc.stderr.strip()}")
    return Path(proc.stdout.strip()) / "memu-cli"


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--codex")
    parser.add_argument("--venv")
    parser.add_argument("--find-codex", action="store_true")
    args = parser.parse_args(argv)
    for name in ("CODEX_HOME", "MEMSYNC_STATE"):
        if os.environ.get(name) is not None:
            print(f"setup: {name} is set; silex-memory's Codex install assumes the default locations, unset it first", file=sys.stderr)
            return 1
    if args.find_codex:
        found = cx.find_codex()
        if not found:
            return 1
        print(found)
        return 0
    home = Path(os.path.expanduser("~"))
    codex = args.codex or cx.find_codex()
    if not codex:
        print("setup: codex not found on PATH or in the usual places", file=sys.stderr)
        return 1
    try:
        venv = Path(args.venv) if args.venv else uv_tool_venv()
        record = install(home, home / ".codex", REPO, codex, venv)
    except (InstallError, cx.AppServerError, OSError) as error:
        print(f"setup: codex hook install failed: {error}", file=sys.stderr)
        return 1
    print(f"setup: codex hook installed and trusted: {record['version_dir']}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
