#!/usr/bin/env python3
"""Drive memsync the way a user does, in throwaway homes, and keep the evidence.

  verify.py doctor                         read-only: is this checkout and machine worth driving?
  verify.py run <journey> [--embed fake]   run one journey from skills/verify/journeys/
  verify.py list                           list the journeys
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import pwd
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.request
from dataclasses import dataclass
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1]
REPO = SKILL.parents[1]
JOURNEYS = SKILL / "journeys"
EVIDENCE_ROOT = REPO / ".verify"
REAL_HOME = Path(os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir))
SANDBOX_EXEC = "/usr/bin/sandbox-exec"
OLLAMA = "http://localhost:11434"
OLLAMA_MODEL = "nomic-embed-text"
BASE_PATH = "/opt/homebrew/bin:/usr/bin:/bin"

sys.path.insert(0, str(REPO))
sys.dont_write_bytecode = True


def memu_venv() -> Path:
    named = os.environ.get("VERIFY_MEMU_VENV")
    if named:
        return Path(named)
    proc = subprocess.run(["uv", "tool", "dir"], capture_output=True, text=True)
    root = proc.stdout.strip() if proc.returncode == 0 and proc.stdout.strip() else str(REAL_HOME / ".local/share/uv/tools")
    return Path(root) / "memu-cli"


def real_store() -> Path | None:
    try:
        return Path(json.loads((REAL_HOME / ".memu/silex/store.json").read_text())["path"])
    except (OSError, ValueError, KeyError):
        return None


WATCHED_FILES = (".memu/config.env", ".codex/config.toml", ".codex/AGENTS.md", ".codex/hooks.json", ".claude/CLAUDE.md",
                 ".claude/settings.json", ".gitconfig")
WATCHED_LINKS = (".memu/silex/current",)
# Real Codex sessions write codex-hook/sessions and tmp on every prompt, so those two are left out.
WATCHED_TREES = {".memu/silex": (), ".memu/codex-hook": ("sessions", "tmp"), ".claude/skills": (), ".agents/skills": (),
                 ".config": (), "Library/LaunchAgents": ()}


def tree_entries(root: Path, skip: tuple[str, ...]) -> list[str]:
    """Path, type, mode, size and mtime of every entry, so any write below root changes the list."""
    if not root.exists():
        return ["absent"]
    entries = []
    for directory, dirnames, filenames in os.walk(root):
        if Path(directory) == root:
            dirnames[:] = [name for name in dirnames if name not in skip]
        for name in dirnames + filenames:
            path = Path(directory) / name
            try:
                st = path.lstat()
            except OSError:
                continue
            rel = path.relative_to(root)
            target = f" -> {os.readlink(path)}" if path.is_symlink() else ""
            entries.append(f"{rel} {st.st_mode:o} {st.st_size} {st.st_mtime_ns}{target}")
    return sorted(entries)


def fingerprint() -> dict[str, str | list[str]]:
    state: dict[str, str | list[str]] = {}
    for rel in WATCHED_FILES:
        try:
            state[f"~/{rel}"] = hashlib.sha256((REAL_HOME / rel).read_bytes()).hexdigest()
        except OSError:
            state[f"~/{rel}"] = "absent"
    for rel in WATCHED_LINKS:
        try:
            state[f"~/{rel}"] = os.readlink(REAL_HOME / rel)
        except OSError:
            state[f"~/{rel}"] = "absent"
    for rel, skip in WATCHED_TREES.items():
        state[f"~/{rel}/"] = tree_entries(REAL_HOME / rel, skip)
    venv = memu_venv()
    state[f"{venv}/"] = tree_entries(venv, ())
    store = real_store()
    if store is not None and store.is_dir():
        env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}
        head = subprocess.run(["git", "-C", str(store), "rev-parse", "HEAD"], capture_output=True, text=True, env=env).stdout.strip()
        dirty = subprocess.run(["git", "-C", str(store), "status", "--porcelain"], capture_output=True, text=True, env=env).stdout
        state[f"{store} (store)"] = f"{head} {hashlib.sha256(dirty.encode()).hexdigest()[:16]}"
    return state


def fingerprint_changes(before: dict, after: dict) -> dict[str, list[str]]:
    """Each watched key that differs, with up to 20 lines. '- <entry>' is gone or changed, '+ <entry>' is new or changed."""
    changes = {}
    for key in sorted(set(before) | set(after)):
        old, new = before.get(key), after.get(key)
        if old == new:
            continue
        if isinstance(old, list) and isinstance(new, list):
            lines = [f"- {e}" for e in sorted(set(old) - set(new))] + [f"+ {e}" for e in sorted(set(new) - set(old))]
        else:
            lines = [f"- {old}", f"+ {new}"]
        changes[key] = lines[:20]
    return changes


def checkout() -> dict:
    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, text=True).stdout.strip()

    return {"path": str(REPO), "commit": git("rev-parse", "--short", "HEAD"), "branch": git("branch", "--show-current"),
            "dirty": bool(git("status", "--porcelain", "--", "memsync"))}


def ollama_has_model() -> tuple[bool, str]:
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"{OLLAMA}/api/tags", timeout=3) as response:
            names = [m.get("name", "") for m in json.load(response).get("models", [])]
    except OSError as error:
        return False, f"no answer at {OLLAMA} ({error})"
    found = any(name.split(":")[0] == OLLAMA_MODEL for name in names)
    return found, f"{OLLAMA} answers; {OLLAMA_MODEL} {'present' if found else 'missing, run: ollama pull ' + OLLAMA_MODEL}"


def cmd_doctor(_args) -> int:
    from memsync import embedding

    venv = memu_venv()
    rows: list[tuple[str, bool, str]] = []
    rows.append(("python", sys.version_info >= (3, 12), f"{sys.executable} {sys.version.split()[0]} (needs 3.12+)"))
    rows.append(("git", shutil.which("git") is not None, shutil.which("git") or "missing"))
    rows.append(("sandbox-exec", os.access(SANDBOX_EXEC, os.X_OK), SANDBOX_EXEC))
    info = checkout()
    rows.append(("checkout", True, f"{info['path']} {info['branch']} @ {info['commit']}{' (memsync/ has uncommitted changes)' if info['dirty'] else ''}"))
    missing = [name for name in ("bin/memu", "bin/memu-claude-code", "bin/memu-codex", "bin/python") if not (venv / name).exists()]
    rows.append(("memU venv", not missing, f"{venv}" + (f" lacks {', '.join(missing)}" if missing else "")))
    commit = embedding.commit_in(embedding.direct_url_path(venv)) if venv.is_dir() else None
    rows.append(("memU commit", commit == embedding.MEMU_COMMIT, f"{commit} (memsync pins {embedding.MEMU_COMMIT[:12]})"))
    pth = any(venv.glob("lib/python3*/site-packages/memu_offline.pth"))
    rows.append(("offline .pth", pth, "installed in memU's venv" if pth else "missing; memU may phone home"))
    ok, detail = ollama_has_model()
    rows.append(("ollama", True, detail + ("" if ok else "; journeys need --embed fake")))
    rows.append(("real home", True, f"{REAL_HOME}, {len(fingerprint())} watched entries fingerprinted"))
    stale = sorted(str(p) for p in Path(tempfile.gettempdir()).glob("silex-verify-*"))
    rows.append(("leftover work dirs", True, ", ".join(stale) if stale else "none"))
    for name, good, detail in rows:
        print(f"{'ok  ' if good else 'FAIL'} {name:18} {detail}")
    failed = [name for name, good, _ in rows if not good]
    print(f"doctor: {'FAIL ' + ', '.join(failed) if failed else 'OK'}")
    return 1 if failed else 0


def remove_work(work: Path) -> None:
    """Delete a work dir this helper made. The Codex hook's version directory is read-only (0500), so open up modes first."""
    for directory, dirnames, _ in os.walk(work):
        for name in dirnames:
            path = Path(directory) / name
            if not path.is_symlink():
                path.chmod(0o700)
    shutil.rmtree(work)


def resolve_journey(name: str) -> Path:
    path = Path(name)
    if not path.suffix:
        path = JOURNEYS / f"{name}.py"
    path = path.resolve()
    if not path.is_file():
        raise SystemExit(f"verify: no journey at {path}; see: {Path(__file__).name} list")
    return path


def sandbox_profile(work: Path) -> str:
    """Writes only below the work dir (and not under the real home or Homebrew), no reads of the real host state,
    network to loopback only."""
    denied_reads = [REAL_HOME / p for p in (".memu", ".claude", ".codex", ".ssh", ".config", ".silex-memory", "Library/Keychains")]
    store = real_store()
    if store is not None:
        denied_reads.append(Path(os.path.realpath(store)))
    reads = " ".join(f'(subpath "{p}")' for p in denied_reads)
    return (f'(version 1)(allow default)'
            f'(deny file-write* (subpath "{REAL_HOME}") (subpath "/opt/homebrew"))'
            f'(allow file-write* (subpath "{work}"))'
            f'(deny file-read* {reads})'
            f'(deny network-outbound)(allow network-outbound (remote ip "localhost:*") (remote unix-socket))')


def cmd_run(args) -> int:
    journey = resolve_journey(args.journey)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    evidence = Path(os.path.realpath(EVIDENCE_ROOT)) / f"{stamp}-{journey.stem}"
    evidence.mkdir(parents=True)
    work = Path(os.path.realpath(tempfile.mkdtemp(prefix="silex-verify-")))
    if REAL_HOME in work.parents:
        raise SystemExit(f"verify: the temp dir {work} is inside the real home; set TMPDIR elsewhere")
    signal.signal(signal.SIGTERM, lambda signum, _frame: sys.exit(128 + signum))
    report = {"journey": os.path.relpath(journey, REPO), "checkout": checkout(), "embed": args.embed,
              "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "error": None}
    before = fingerprint()
    d = None
    try:
        d = Driver(evidence, work, args.embed, memu_venv())
        report["memu_venv"] = str(d.venv)
        spec = importlib.util.spec_from_file_location(f"journey_{journey.stem}", journey)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.run(d)
    except BaseException:
        report["error"] = traceback.format_exc()
    finally:
        if d is not None:
            d.close()
        if args.keep:
            report["work_dir_kept"] = str(work)
        else:
            try:
                remove_work(work)
            except OSError as error:
                report["error"] = report["error"] or f"cleanup could not remove {work}: {error}"
    after = fingerprint()
    changed = fingerprint_changes(before, after)
    checks = d.checks if d else []
    passed = sum(1 for c in checks if c["ok"])
    good = not report["error"] and checks and passed == len(checks) and not changed
    report.update({"steps": d.steps if d else [], "checks": checks, "real_home": {"watched": sorted(before), "changed": changed},
                   "verdict": "PASSED" if good else "FAILED"})
    (evidence / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    if changed:
        print(f"FAIL real home changed: {', '.join(changed)}")
    else:
        print(f"ok   real home unchanged ({len(before)} watched entries)")
    if report["error"]:
        print(f"FAIL the journey raised: {report['error'].strip().splitlines()[-1]}")
    print(f"{report['verdict']} {passed}/{len(checks)} checks; evidence: {evidence}")
    return 0 if good else 1


@dataclass
class Result:
    exit: int
    out: str
    err: str


@dataclass
class Home:
    name: str
    path: Path
    env: dict[str, str]

    @property
    def state(self) -> Path:
        return self.path / ".memu" / "silex"

    @property
    def store(self) -> Path:
        return self.path / ".silex-memory"


class Driver:
    """The API a journey's run(d) receives. Every command's argv, exit code, stdout and stderr land in the evidence."""

    def __init__(self, evidence: Path, work: Path, embed: str, venv: Path):
        self.evidence, self.work, self.venv = evidence, work, venv
        self.steps: list[dict] = []
        self.checks: list[dict] = []
        self.profile = sandbox_profile(work)
        self._server = None
        if embed == "fake":
            import tests.fake_embed as fake_embed

            self._server = fake_embed.serve(work / "fake-embed")
            self.base_url = fake_embed.base_url(work / "fake-embed")
        else:
            self.base_url = f"{OLLAMA}/v1"
        self.embed = embed
        (work / "gitconfig").write_text("[user]\n\tname = verify\n\temail = verify@localhost\n")

    def home(self, name: str) -> Home:
        """An empty home with the config.env memsync setup would write for a local Ollama, and nothing else."""
        path = self.work / "homes" / name
        (path / ".memu").mkdir(parents=True)
        (path / "tmp").mkdir()
        values = {"MEMU_MEMORY_MODE": "local", "MEMU_DB": f"{path}/.memu/silex/current/memu.sqlite3", "MEMU_EMBED_PROVIDER": "openai",
                  "MEMU_EMBED_MODEL": OLLAMA_MODEL, "MEMU_API_KEY": "local", "MEMU_BASE_URL": self.base_url, "MEMU_TELEMETRY": "0"}
        (path / ".memu" / "config.env").write_text("".join(f"{k}={v}\n" for k, v in values.items()))
        env = {"PATH": BASE_PATH, "HOME": str(path), "TMPDIR": str(path / "tmp"), "LANG": "en_US.UTF-8",
               "GIT_CONFIG_GLOBAL": str(self.work / "gitconfig"), "GIT_CONFIG_NOSYSTEM": "1", "PYTHONDONTWRITEBYTECODE": "1",
               "MEMSYNC_MEMU": str(self.venv / "bin" / "memu")}
        return Home(name, path, env)

    def close(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()

    def sh(self, home: Home, argv: list[str], label: str, stdin: str = "", sandboxed: bool = True) -> Result:
        """Run argv in home's environment, under the run's sandbox profile unless sandboxed is False."""
        n = len(self.steps) + 1
        slug = f"{n:02d}-{home.name}-{label}"
        started = time.monotonic()
        wrapped = [SANDBOX_EXEC, "-p", self.profile, *argv] if sandboxed else argv
        proc = subprocess.run(wrapped, cwd=REPO, env=home.env, input=stdin, capture_output=True, text=True, timeout=300)
        (self.evidence / f"{slug}.out").write_text(proc.stdout)
        (self.evidence / f"{slug}.err").write_text(proc.stderr)
        self.steps.append({"n": n, "home": home.name, "label": label, "argv": argv, "stdin": stdin, "exit": proc.returncode,
                           "sandboxed": sandboxed, "seconds": round(time.monotonic() - started, 2), "stdout": f"{slug}.out", "stderr": f"{slug}.err"})
        print(f"     $ {' '.join(argv[2:] if argv[1:3] == ['-m', 'memsync'] else argv)[:110]} -> exit {proc.returncode}")
        return Result(proc.returncode, proc.stdout, proc.stderr)

    def memsync(self, home: Home, *args: str, stdin: str = "") -> Result:
        return self.sh(home, [sys.executable, "-m", "memsync", *args], args[0], stdin)

    def retrieve(self, home: Home, query: str) -> list[dict]:
        """Run memu-claude-code retrieve, as Claude Code's memu-retrieve skill does, and return its parsed hits."""
        result = self.sh(home, [str(self.venv / "bin" / "memu-claude-code"), "retrieve", query], "retrieve")
        try:
            return json.loads(result.out).get("hits") or []
        except ValueError:
            return []

    def git(self, home: Home, repo: Path, *args: str) -> Result:
        return self.sh(home, ["git", "-C", str(repo), *args], f"git-{args[0]}")

    def bare_remote(self, home: Home, name: str) -> Path:
        path = self.work / "remotes" / f"{name}.git"
        path.parent.mkdir(exist_ok=True)
        self.sh(home, ["git", "init", "-q", "--bare", "-b", "main", str(path)], "git-init-bare")
        return path

    def install_codex_hook(self, home: Home) -> list[str]:
        """Build the hook's version directory with the installer's own functions and return the command Codex runs.
        The config.toml entry and its trust, written through Codex's app-server, are not made."""
        from memsync import codex as cx
        from memsync import embedding

        installer = cx.load_bin("install_codex_hook")
        layout = installer.Layout(home.path, home.path / ".codex", REPO, "/usr/bin/false", self.venv)
        direct_url = embedding.direct_url_path(self.venv)
        settings = layout.settings(direct_url, embedding.commit_in(direct_url))
        bad = installer.unsafe_paths(settings, layout.python, str(layout.hook_root))
        if bad:
            raise RuntimeError(f"the hook interpolates paths unquoted and these are unsafe: {bad}; set TMPDIR to a plain path")
        Path(layout.state_dir).mkdir(mode=0o700, parents=True, exist_ok=True)
        memu_env = installer.memu_env_text(os.path.join(layout.state_dir, "current", "memu.sqlite3"), "openai", OLLAMA_MODEL, self.base_url)
        version = installer.build_version_dir(layout.hook_root, cx.HOOK_SOURCE.read_bytes(), memu_env, settings, layout.python)
        self.steps.append({"n": len(self.steps) + 1, "home": home.name, "label": "install-codex-hook", "version_dir": str(version)})
        print(f"     built the Codex hook version directory {version}")
        return [layout.python, "-I", str(version / "codex_prompt_hook.py"), "silex-memory-hook=1"]

    def hook(self, home: Home, command: list[str], event: dict) -> Result:
        """Run the hook as Codex does, event JSON on stdin, outside the run's profile. The hook puts its memU child in a
        sandbox-exec profile of its own, and macOS refuses to apply a sandbox inside a restrictive one."""
        return self.sh(home, command, f"hook-{event.get('hook_event_name', 'event')}", json.dumps(event), sandboxed=False)

    def check(self, label: str, ok: object, detail: object = None) -> bool:
        self.checks.append({"label": label, "ok": bool(ok), "detail": detail})
        print(f"{'ok  ' if ok else 'FAIL'} {label}" + ("" if ok or detail is None else f": {json.dumps(detail)[:300]}"))
        return bool(ok)


def cmd_list(_args) -> int:
    for path in sorted(JOURNEYS.glob("*.py")):
        doc = (path.read_text().split('"""')[1].strip().splitlines() or [""])[0] if '"""' in path.read_text() else ""
        print(f"{path.stem:16} {doc}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("doctor")
    sub.add_parser("list")
    run = sub.add_parser("run")
    run.add_argument("journey", help="a name from skills/verify/journeys/ or a path to a journey file")
    run.add_argument("--embed", choices=("ollama", "fake"), default="ollama", help="fake: the repo's loopback stand-in for Ollama")
    run.add_argument("--keep", action="store_true", help="keep the temp work dir for inspection")
    args = parser.parse_args()
    return {"doctor": cmd_doctor, "list": cmd_list, "run": cmd_run}[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
