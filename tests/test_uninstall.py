"""A5 T3c: `memsync uninstall [--yes]` (plan logs/2026-11-12_A5_UNINSTALL_PLAN.md, Contract, I1, I4, I5, I6, I7).

Every case runs on a temporary HOME with a fake `uv` on PATH and a recording `SILEX_MEMORY_LAUNCHCTL`; the Codex cases
use tests/codexfix.py's real codex in a throwaway home. Nothing here reads or writes the real home, and no case calls
the real launchctl.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from memsync import __main__ as cli  # noqa: E402
from memsync import codex as cx  # noqa: E402
from memsync import footprint as fp  # noqa: E402
from memsync import uninstall  # noqa: E402

STUB = """#!/bin/bash
echo "$(basename "$0") $*" >> "$CALLS"
case "$*" in
  "tool dir --bin") echo "$UV_BIN" ;;
  "tool dir") echo "$UV_TOOLS" ;;
esac
exit 0
"""

# Records every call; `print` answers as launchd does for a job it no longer knows (exit 113, measured), or exits
# FAKE_PRINT_EXIT to stand for a job still loaded (0) or an unknown state (112).
RECORDER = """#!/bin/bash
printf "%s\\n" "$*" >> "$RECORD"
if [ "$1" = print ]; then
  case ",${FAKE_LOADED:-}," in *",${2##*/},"*) exit 0 ;; esac
  code=${FAKE_PRINT_EXIT:-113}
  [ "$code" = 113 ] && printf 'Bad request.\\nCould not find service "%s" in domain for user gui: 501\\n' "${2##*/}" >&2
  exit "$code"
fi
"""

HOLDER = """import fcntl, os, sys, time
path, create = sys.argv[1], sys.argv[2] == "1"
fd = os.open(path, os.O_WRONLY | (os.O_CREAT if create else 0), 0o600)
fcntl.flock(fd, fcntl.LOCK_EX)
print("locked", flush=True)
time.sleep(120)
"""

CODEX_GROUP = '/usr/bin/true silex-memory-hook=1'


def snapshot(*roots: Path) -> dict[str, tuple]:
    """Existence, kind, mode, symlink target and bytes of every path under each root."""
    tree: dict[str, tuple] = {}
    for root in roots:
        paths = [root]
        if root.is_dir() and not root.is_symlink():
            paths += sorted(root.rglob("*"))
        for path in paths:
            info = path.lstat()
            mode = stat.S_IMODE(info.st_mode)
            if stat.S_ISLNK(info.st_mode):
                tree[str(path)] = ("link", mode, os.readlink(path))
            elif stat.S_ISDIR(info.st_mode):
                tree[str(path)] = ("dir", mode, None)
            else:
                tree[str(path)] = ("file", mode, path.read_bytes())
    return tree


def without_stable_locks(state: Path, tree: dict[str, tuple]) -> dict[str, tuple]:
    locks = {str(state / name) for name, _kind in uninstall.STABLE_LOCKS}
    return {path: value for path, value in tree.items() if path not in locks}


class Fixture:
    """A throwaway HOME with the fake commands, a memU venv layout, a store, and the footprint built piece by piece."""

    def __init__(self, test: unittest.TestCase):
        self.tmp = tempfile.TemporaryDirectory()
        test.addCleanup(self.cleanup)
        self.base = Path(os.path.realpath(self.tmp.name))
        self.home = self.base / "home"
        self.home.mkdir()
        self.state = self.home / ".memu" / "silex"
        self.state.mkdir(parents=True)
        self.uv_tools = self.base / "uv-tools"
        self.venv = self.uv_tools / "memu-cli"
        self.purelib = self.venv / "lib" / "python3.12" / "site-packages"
        self.purelib.mkdir(parents=True)
        (self.venv / "bin").mkdir()
        self.uv_bin = self.base / "uv-bin"
        self.bin_dir = self.base / "bin"
        self.bin_dir.mkdir()
        self.stubs = self.base / "stubs"
        self.stubs.mkdir()
        for name in ("uv",):
            (self.stubs / name).write_text(STUB)
            (self.stubs / name).chmod(0o755)
        self.calls = self.base / "calls.log"
        self.record_path = self.base / "launchctl.log"
        self.launchctl = self.base / "launchctl"
        self.launchctl.write_text(RECORDER)
        self.launchctl.chmod(0o755)
        self.store_dir = self.base / "store"
        (self.store_dir / ".git").mkdir(parents=True)
        self.set_store(self.store_dir)
        self.env = {
            "HOME": str(self.home),
            "PATH": f"{self.stubs}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "SILEX_MEMORY_BIN_DIR": str(self.bin_dir),
            "SILEX_MEMORY_LAUNCHCTL": str(self.launchctl),
            "UV_TOOLS": str(self.uv_tools),
            "UV_BIN": str(self.uv_bin),
            "CALLS": str(self.calls),
            "RECORD": str(self.record_path),
        }

    def cleanup(self):
        for path in self.base.rglob("*"):
            if not path.is_symlink():
                try:
                    path.chmod(0o700 if path.is_dir() else 0o600)
                except OSError:
                    pass
        self.tmp.cleanup()

    # Environment and invocation.

    def env_patch(self, extra: dict | None = None):
        drop = ("CODEX_HOME", "MEMSYNC_STATE", "MEMSYNC_CRASH_AT", "MEMSYNC_MEMU")
        keep = {k: v for k, v in os.environ.items() if k not in drop}
        return mock.patch.dict(os.environ, {**keep, **self.env, **(extra or {})}, clear=True)

    def run(self, *argv, extra_env: dict | None = None) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with self.env_patch(extra_env), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["uninstall", *argv])
        return code, out.getvalue(), err.getvalue()

    def spawn(self, *argv, extra_env: dict | None = None) -> subprocess.CompletedProcess:
        env = {k: v for k, v in os.environ.items() if k not in ("CODEX_HOME", "MEMSYNC_STATE", "MEMSYNC_CRASH_AT")}
        env.update({**self.env, **(extra_env or {})})
        return subprocess.run([sys.executable, "-m", "memsync", "uninstall", *argv], cwd=str(ROOT), env=env,
                              capture_output=True, text=True, timeout=300)

    def calls_to_launchctl(self) -> list[str]:
        return self.record_path.read_text().splitlines() if self.record_path.exists() else []

    # The footprint, in pieces.

    def set_store(self, path: Path) -> None:
        self.store_dir = path
        (self.state / "store.json").write_text(json.dumps({"path": str(path)}))

    def receipt_record(self, entry_id: str, path: Path, action: str = "created", content: str = "sha256:0") -> dict:
        return {"id": entry_id, "path": str(fp.canonical(path)), "action": action, "content": content}

    def write_receipt(self, records: list[dict]) -> None:
        fp.store.write_private_json(self.state / "receipt.json", {"version": 1, "records": records})

    def add_receipted(self) -> tuple[Path, list[Path]]:
        data = (ROOT / "memsync" / "config" / "memu_offline.pth").read_bytes()
        pth = self.purelib / "memu_offline.pth"
        pth.write_bytes(data)
        rows = [self.receipt_record("offline-pth", pth, content=fp.digest(data))]
        links = []
        for name in ("memu", "memu-claude-code"):
            link = self.bin_dir / name
            link.symlink_to(self.venv / "bin" / name)
            links.append(link)
            rows.append(self.receipt_record("bin-links", link, content=str(self.venv / "bin" / name)))
        self.write_receipt(rows)
        return pth, links

    def add_legacy_receipted(self) -> tuple[Path, list[Path]]:
        """setup's `.pth` and links on disk with no receipt record, as an install older than the receipt leaves them."""
        data = (ROOT / "memsync" / "config" / "memu_offline.pth").read_bytes()
        pth = self.purelib / "memu_offline.pth"
        pth.write_bytes(data)
        links = []
        for name in ("memu", "memu-claude-code"):
            link = self.bin_dir / name
            link.symlink_to(self.venv / "bin" / name)
            links.append(link)
        return pth, links

    def add_blocks(self) -> tuple[Path, Path]:
        target = self.home / ".claude" / "CLAUDE.md"
        target.parent.mkdir(parents=True)
        target.write_text(f"my notes\n\n{fp.BEGIN}\nbody\n{fp.END}\n")
        agents = self.home / ".codex" / "AGENTS.md"
        agents.parent.mkdir(parents=True, exist_ok=True)
        agents.write_text(f"{fp.BEGIN}\nbody\n{fp.END}\n")
        return target, agents

    @staticmethod
    def tighten(root: Path) -> None:
        for dirpath, _dirs, filenames in os.walk(root, topdown=False):
            for name in filenames:
                os.chmod(os.path.join(dirpath, name), 0o400)
            os.chmod(dirpath, 0o500)

    def plist(self, label: str, program: list[str], working_dir: Path) -> Path:
        target = self.home / "Library" / "LaunchAgents" / f"{label}.plist"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(fp.plistlib.dumps({"Label": label, "ProgramArguments": program,
                                              "WorkingDirectory": str(working_dir)}))
        return target

    def add_agents(self, foreign_child: bool = False) -> dict[str, Path]:
        paths = {}
        runner = self.state / "capture" / "agent" / "v-1" / "memsync" / "bin" / "capture_run.py"
        runner.parent.mkdir(parents=True)
        runner.write_text("# capture runner\n")
        if foreign_child:
            (self.state / "capture" / "agent" / "notes.txt").write_text("mine\n")
        paths["capture_bundle"] = runner.parents[3]
        self.tighten(self.state / "capture" / "agent")
        paths["capture_plist"] = self.plist(fp.CAPTURE_LABEL, [sys.executable, "-I", "-B", str(runner), "--quiet"],
                                            runner.parents[2])
        review_runner = self.state / "review" / "agent" / "v-1" / "memsync" / "bin" / "review_run.py"
        review_runner.parent.mkdir(parents=True)
        review_runner.write_text("# review runner\n")
        (self.state / "review" / "agent" / "identity.json").write_text('{"bundle": "x"}\n')
        if foreign_child:
            (self.state / "review" / "agent" / "notes.md").write_text("mine\n")
        (self.state / "review" / "venv" / "v-1" / "bin").mkdir(parents=True)
        (self.state / "review" / "venv" / "v-1" / "bin" / "python").write_text("#!/bin/sh\n")
        paths["review_bundle"] = review_runner.parents[3]
        self.tighten(self.state / "review" / "agent")
        self.tighten(self.state / "review" / "venv")
        paths["review_daily"] = self.plist(fp.DAILY_LABEL, [sys.executable, "-I", "-B", str(review_runner), "daily"],
                                           review_runner.parents[2])
        paths["review_listener"] = self.plist(fp.LISTENER_LABEL, [sys.executable, "-I", "-B", str(review_runner), "listen"],
                                              review_runner.parents[2])
        return paths

    def add_evolve(self) -> dict[str, Path]:
        """The daily evolve agent and its Lark listener, both running one bundle (the listener in listen mode)."""
        runner = self.state / "evolve" / "agent" / "v-1" / "memsync" / "bin" / "evolve_run.py"
        runner.parent.mkdir(parents=True)
        runner.write_text("# evolve runner\n")
        bundle = runner.parents[2]
        self.tighten(self.state / "evolve" / "agent")
        return {"bundle": bundle,
                "daily": self.plist(fp.EVOLVE_LABEL, [sys.executable, "-I", "-B", str(runner), str(bundle)], bundle),
                "listener": self.plist(fp.EVOLVE_LISTENER_LABEL,
                                       [sys.executable, "-I", "-B", str(runner), str(bundle), "listen"], bundle)}

    def add_index(self) -> tuple[Path, Path]:
        generation = self.state / "gen" / "g1"
        generation.mkdir(parents=True)
        current = self.state / "current"
        current.symlink_to("gen/g1")
        return generation, current

    def add_hook_root(self, foreign_child: bool = False) -> Path:
        root = self.home / ".memu" / "codex-hook"
        (root / "v-abc").mkdir(parents=True, exist_ok=True)
        (root / "installed.json").write_text(json.dumps({"trust_key": f"{self.state}:user_prompt_submit:0:0"}))
        (root / "tmp").mkdir(exist_ok=True)
        (root / "sessions").mkdir(exist_ok=True)
        if foreign_child:
            (root / "notes.txt").write_text("mine\n")
        return root

    def add_doctor_mirror(self) -> Path:
        mirror = self.home / ".memu" / "memory" / "silex-probe-doctor-abc.md"
        mirror.parent.mkdir(parents=True, exist_ok=True)
        mirror.write_text("a doctor probe\n")
        return mirror

    def full(self) -> dict:
        return {"receipted": self.add_receipted(), "blocks": self.add_blocks(), "agents": self.add_agents(),
                "index": self.add_index(), "hook_root": self.add_hook_root(), "temp": self.add_orphan_temp()}

    def add_orphan_temp(self) -> Path:
        temp = self.state / ".store.json.tmp-31337"
        temp.write_text("half a write")
        return temp


class Preview(unittest.TestCase):
    def test_preview_writes_nothing_and_lists_removable_and_kept_paths(self):
        f = Fixture(self)
        payload = f.full()
        f.add_hook_root(foreign_child=True)
        before = snapshot(f.home, f.bin_dir, f.uv_tools)
        code, out, err = f.run()
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        self.assertEqual(snapshot(f.home, f.bin_dir, f.uv_tools), before, "the preview wrote something")
        self.assertFalse((f.state / "setup.lock").exists(), "the preview took the gate")
        self.assertEqual(f.calls_to_launchctl(), [], "the preview called launchctl")
        self.assertEqual(out.splitlines()[0], "would remove:")
        self.assertIn(f"claude-block {fp.canonical(payload['blocks'][0])}", out)
        self.assertIn(f"capture-agent {fp.canonical(payload['agents']['capture_plist'])}", out)
        self.assertIn("would keep:", out)
        self.assertIn(f"codex-hook-root {fp.canonical(f.home / '.memu' / 'codex-hook' / 'notes.txt')} (foreign file)", out)
        self.assertIn("keeps:", out)

    def test_a_relocated_environment_is_refused_before_anything_is_listed(self):
        f = Fixture(self)
        f.full()
        code, out, err = f.run(extra_env={"CODEX_HOME": str(f.base / "elsewhere")})
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("CODEX_HOME is set", err)


class FullRun(unittest.TestCase):
    def test_a_full_run_reaches_pass_and_removes_every_removable_entry(self):
        f = Fixture(self)
        payload = f.full()
        pth, links = payload["receipted"]
        claude, agents = payload["blocks"]
        generation, current = payload["index"]
        store_before = snapshot(f.store_dir)
        code, out, err = f.run("--yes")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(err, "")
        self.assertIn("PASS uninstall: nothing removable of ours remains", out)
        self.assertNotIn("FAIL", out)
        for path in (pth, *links, agents, generation, current, payload["hook_root"], payload["temp"],
                     payload["agents"]["capture_plist"], payload["agents"]["review_daily"],
                     payload["agents"]["review_listener"], payload["agents"]["capture_bundle"],
                     payload["agents"]["review_bundle"], f.state / "gen", f.state / "current"):
            self.assertFalse(os.path.lexists(path), path)
        self.assertFalse((f.state / "receipt.json").exists())
        self.assertFalse((f.state / "store.json").exists())
        self.assertEqual(claude.read_text(), "my notes")
        self.assertEqual(snapshot(f.store_dir), store_before, "the store changed")

    def test_a_second_run_prints_already_gone_and_pass_and_changes_nothing(self):
        f = Fixture(self)
        f.full()
        self.assertEqual(f.run("--yes")[0], 0)
        before = snapshot(f.home, f.bin_dir, f.uv_tools)
        code, out, err = f.run("--yes")
        self.assertEqual(code, 0, out + err)
        self.assertIn("already gone claude-block", out)
        self.assertIn("already gone store-pointer", out)
        self.assertIn("PASS uninstall: nothing removable of ours remains", out)
        self.assertIn("keeps:", out)
        self.assertFalse([line for line in out.splitlines() if line.startswith("removed ")], out)
        self.assertNotIn("FAIL", out)
        self.assertEqual(snapshot(f.home, f.bin_dir, f.uv_tools), before, "the second run changed something")

    def test_the_last_line_names_the_tool_removal_for_a_uv_tool_install(self):
        f = Fixture(self)
        with mock.patch.object(uninstall, "how_installed", return_value="entry"):
            code, out, _ = f.run("--yes")
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines()[-1], "to remove the tool itself: uv tool uninstall recitable")

    def test_the_keychain_line_names_the_paired_app_id(self):
        f = Fixture(self)
        (f.state / "review").mkdir()
        (f.state / "review" / "config.json").write_text(json.dumps({"app_id": "cli_abc123", "repo": str(f.store_dir)}))
        code, out, _ = f.run("--yes")
        self.assertEqual(code, 0)
        self.assertIn("security delete-generic-password -s silex-memory.lark -a cli_abc123", out)

    def test_an_install_other_than_a_uv_tool_says_how_it_runs(self):
        f = Fixture(self)
        with mock.patch.object(uninstall, "how_installed", return_value="source"), \
                mock.patch.object(uninstall, "command", return_value="cd /somewhere && python -m memsync"):
            code, out, _ = f.run("--yes")
        self.assertEqual(code, 0)
        self.assertIn("memsync runs as cd /somewhere && python -m memsync", out.splitlines()[-1])


class CrashPoints(unittest.TestCase):
    def test_each_step_crash_point_then_a_rerun_reaches_pass(self):
        for step in range(1, 7):
            with self.subTest(step=step):
                f = Fixture(self)
                f.full()
                proc = f.spawn("--yes", extra_env={"MEMSYNC_CRASH_AT": f"uninstall-after-{step}"})
                self.assertEqual(proc.returncode, 137, proc.stdout + proc.stderr)
                code, out, err = f.run("--yes")
                self.assertEqual(code, 0, out + err)
                self.assertIn("PASS uninstall", out)


class Locks(unittest.TestCase):
    def hold(self, path: Path, create: bool = True) -> subprocess.Popen:
        path.parent.mkdir(parents=True, exist_ok=True)
        proc = subprocess.Popen([sys.executable, "-c", HOLDER, str(path), "1" if create else "0"],
                                stdout=subprocess.PIPE, text=True)
        self.addCleanup(self.stop, proc)
        self.assertEqual(proc.stdout.readline().strip(), "locked")
        return proc

    @staticmethod
    def stop(proc: subprocess.Popen) -> None:
        proc.kill()
        proc.wait()

    def test_each_held_lock_refuses_with_7_and_changes_nothing(self):
        locks = [("setup.lock", "setup"), ("memsync.lock", "memsync"), ("probe.lock", "probe"),
                 ("codex-install.lock", "codex install"), ("capture/state.lock", "capture"),
                 ("capture/run.lock", "capture"), ("review/review.lock", "review"), ("review/daily.lock", "review"),
                 ("review/card.lock", "review")]
        for name, kind in locks:
            with self.subTest(lock=name):
                f = Fixture(self)
                f.full()
                path = f.state / name
                proc = self.hold(path)
                before = without_stable_locks(f.state, snapshot(f.home, f.bin_dir, f.uv_tools))
                code, out, err = f.run("--yes")
                self.assertEqual(code, 7, out + err)
                self.assertIn(f"{path} is held", err)
                self.assertIn(f"a {kind} run is in progress", err)
                self.assertEqual("FAIL" in out, False, out)
                self.assertEqual(without_stable_locks(f.state, snapshot(f.home, f.bin_dir, f.uv_tools)), before)
                self.stop(proc)

    def test_the_setup_gate_is_taken_even_before_a_first_setup(self):
        f = Fixture(self)
        shutil.rmtree(f.home / ".memu")
        proc = self.hold(f.state / "setup.lock")
        code, _out, err = f.run("--yes")
        self.assertEqual(code, 7, err)
        self.assertIn("a setup run is in progress", err)
        self.stop(proc)
        shutil.rmtree(f.home / ".memu")
        code, out, _ = f.run("--yes")
        self.assertEqual(code, 0, out)
        self.assertTrue((f.state / "setup.lock").exists())

    def test_absent_capture_and_review_locks_are_not_created(self):
        f = Fixture(self)
        f.full()
        code, out, _ = f.run("--yes")
        self.assertEqual(code, 0, out)
        for name in ("capture/state.lock", "capture/run.lock", "review/review.lock", "review/daily.lock",
                     "review/card.lock"):
            self.assertFalse((f.state / name).exists(), f"{name} was created")
        for name, _kind in uninstall.STABLE_LOCKS:
            self.assertTrue((f.state / name).exists(), f"{name} was not created")


class StoreGuard(unittest.TestCase):
    def test_an_open_move_refuses_with_7_and_changes_nothing(self):
        f = Fixture(self)
        f.full()
        (f.state / "move.json").write_text(json.dumps({"from": str(f.store_dir), "to": str(f.base / "newstore"),
                                                       "remote": None, "shape": "fresh", "agents": []}))
        before = without_stable_locks(f.state, snapshot(f.home, f.bin_dir, f.uv_tools))
        code, out, err = f.run("--yes")
        self.assertEqual(code, 7, out + err)
        self.assertIn("a store move is unfinished", err)
        self.assertIn("move-store --to", err)
        self.assertIn("--abort", err)
        self.assertEqual(out, "")
        self.assertEqual(without_stable_locks(f.state, snapshot(f.home, f.bin_dir, f.uv_tools)), before)

    def test_an_unparseable_pointer_refuses_with_8_and_changes_nothing(self):
        for content in ("{not json", json.dumps({"path": "relative/store"})):
            with self.subTest(pointer=content):
                f = Fixture(self)
                f.full()
                (f.state / "store.json").write_text(content)
                before = without_stable_locks(f.state, snapshot(f.home, f.bin_dir, f.uv_tools))
                code, out, err = f.run("--yes")
                self.assertEqual(code, 8, out + err)
                self.assertIn("store.json", err)
                self.assertEqual(out, "")
                self.assertEqual(without_stable_locks(f.state, snapshot(f.home, f.bin_dir, f.uv_tools)), before)

    def test_an_absent_pointer_proceeds(self):
        f = Fixture(self)
        f.full()
        (f.state / "store.json").unlink()
        code, out, _ = f.run("--yes")
        self.assertEqual(code, 0, out)
        self.assertIn("PASS uninstall", out)

    def test_a_store_overlap_fails_the_entry_and_keeps_the_pointer_and_the_store(self):
        f = Fixture(self)
        store = f.home / ".claude"
        (store / ".git").mkdir(parents=True)
        f.set_store(store)
        target = store / "CLAUDE.md"
        target.write_text(f"x\n\n{fp.BEGIN}\nbody\n{fp.END}\n")
        f.add_receipted()
        f.add_agents()
        f.add_index()
        f.add_hook_root()
        before = snapshot(store)
        code, out, _ = f.run("--yes")
        self.assertEqual(code, 1, out)
        self.assertIn("FAIL claude-block:", out)
        self.assertIn("overlaps the store", out)
        self.assertNotIn("PASS uninstall", out)
        self.assertTrue((f.state / "store.json").exists(), "the store pointer went with the store still there")
        self.assertTrue((f.state / "receipt.json").exists(), "the receipt went after a failed step")
        self.assertIn("kept receipt: claude-block failed or still has removable paths", out)
        self.assertIn(fp.BEGIN, target.read_text())
        self.assertEqual(snapshot(store), before, "the store changed")
        again, out, _ = f.run("--yes")
        self.assertEqual(again, 1, out)
        self.assertTrue((f.state / "store.json").exists(), "the rerun lost the store guard")
        self.assertEqual(snapshot(store), before)


class CodexEntry(unittest.TestCase):
    def test_a_missing_codex_fails_the_entry_names_the_backup_and_keeps_the_root(self):
        f = Fixture(self)
        payload = f.full()
        config = f.home / ".codex" / "config.toml"
        config.write_text(f'[hooks]\nUserPromptSubmit = [{{ hooks = [{{ type = "command", command = "{CODEX_GROUP}", '
                          'timeout = 3 }] }]\n')
        backup = f.home / ".codex" / "config.toml.silex-memory.20260101T000000Z.bak"
        backup.write_text(config.read_text())
        with mock.patch.object(cx, "find_codex", return_value=None):
            code, out, err = f.run("--yes")
        self.assertEqual(code, 1, out + err)
        self.assertIn("FAIL codex-entry:", out)
        self.assertIn("[[hooks.UserPromptSubmit]]", out)
        self.assertIn("[hooks.state.", out)
        self.assertIn(str(backup), out)
        self.assertIn("kept codex-hook-root: codex-entry failed or still has removable paths", out)
        self.assertNotIn("PASS uninstall", out)
        self.assertTrue(config.exists() and backup.exists())
        self.assertTrue(payload["hook_root"].exists(), "the hook root went although codex-entry failed")
        self.assertTrue((f.state / "receipt.json").exists())
        for path in (payload["receipted"][0], *payload["receipted"][1], payload["index"][0],
                     payload["agents"]["capture_plist"]):
            self.assertFalse(os.path.lexists(path), path)


class Provenance(unittest.TestCase):
    def test_a_foreign_child_in_each_dir_entry_is_kept_and_listed(self):
        f = Fixture(self)
        f.add_hook_root(foreign_child=True)
        f.add_agents(foreign_child=True)
        children = [f.home / ".memu" / "codex-hook" / "notes.txt",
                    f.state / "capture" / "agent" / "notes.txt",
                    f.state / "review" / "agent" / "notes.md"]
        code, out, _ = f.run("--yes")
        self.assertEqual(code, 0, out)
        self.assertIn("PASS uninstall", out)
        for child in children:
            self.assertTrue(child.exists(), child)
            self.assertIn(f"{fp.canonical(child)}", out)
        self.assertIn("foreign file", out)

    def test_a_legacy_pth_and_link_without_a_receipt_are_kept_with_their_rm(self):
        f = Fixture(self)
        pth, links = f.add_legacy_receipted()
        code, out, _ = f.run("--yes")
        self.assertEqual(code, 0, out)
        self.assertIn("PASS uninstall", out)
        self.assertNotIn("FAIL", out)
        self.assertTrue(pth.exists())
        for link in links:
            self.assertTrue(link.is_symlink())
            self.assertIn(f"rm {fp.canonical(link)}", out)
        self.assertIn(f"rm {fp.canonical(pth)}", out)
        self.assertIn("kept offline-pth: ", out)
        self.assertIn("kept bin-links: ", out)
        self.assertNotIn("already gone offline-pth", out)
        self.assertNotIn("already gone bin-links", out)

    def test_orphan_temps_in_our_state_dir_go_and_others_stay_with_their_rm(self):
        f = Fixture(self)
        (f.home / ".claude").mkdir()
        ours = [f.state / ".store.json.tmp-4242", f.state / ".receipt.json.tmp-7"]
        elsewhere = f.home / ".claude" / ".CLAUDE.md.tmp-99"
        lookalikes = [f.state / ".store.json.tmp-mine", f.home / ".claude" / "CLAUDE.md.tmp-99"]
        for path in ours + [elsewhere] + lookalikes:
            path.write_text("half a write")
        code, out, _ = f.run("--yes")
        self.assertEqual(code, 0, out)
        self.assertIn("PASS uninstall", out)
        self.assertEqual([p for p in ours if p.exists()], [])
        self.assertEqual([p for p in [elsewhere] + lookalikes if not p.exists()], [])
        self.assertIn(f"interrupted-writes-elsewhere {fp.canonical(elsewhere)}", out)
        self.assertIn(f"rm {fp.canonical(elsewhere)}", out)
    def test_doctor_mirrors_in_memus_directory_are_kept_and_listed(self):
        f = Fixture(self)
        mirrors = f.home / ".memu" / "memory"
        mirrors.mkdir(parents=True)
        doctor = mirrors / "silex-probe-doctor-abc.md"
        doctor.write_text("x")
        code, out, _ = f.run("--yes")
        self.assertEqual(code, 0, out)
        self.assertTrue(doctor.exists())
        self.assertIn(f"doctor-mirrors {fp.canonical(doctor)}", out)
        self.assertIn(f"rm {fp.canonical(doctor)}", out)

    def test_a_bundle_whose_job_is_still_loaded_without_a_plist_is_kept(self):
        f = Fixture(self)
        agents = f.add_agents()
        for plist in (f.home / "Library" / "LaunchAgents").glob("*.plist"):
            plist.unlink()
        code, out, _ = f.run("--yes", extra_env={"FAKE_PRINT_EXIT": "0"})
        self.assertEqual(code, 1, out)
        self.assertIn("FAIL capture-agent: launchd still has ai.opensilex.silex-memory.capture loaded", out)
        self.assertIn("kept capture-bundles: capture-agent failed", out)
        self.assertTrue(any((f.state / "capture" / "agent").glob("v-*")), "the bundle went while its job was loaded")

    def test_a_mixed_review_pair_checks_the_label_without_a_plist(self):
        f = Fixture(self)
        f.add_agents()
        (f.home / "Library" / "LaunchAgents" / f"{fp.LISTENER_LABEL}.plist").unlink()
        subprocess.run(["chmod", "-R", "u+w", str(f.state / "review" / "agent")], check=True)
        shutil.rmtree(f.state / "review" / "agent")
        code, out, _ = f.run("--yes", extra_env={"FAKE_LOADED": fp.LISTENER_LABEL})
        self.assertEqual(code, 1, out)
        self.assertIn(f"FAIL review-agents: launchd still has {fp.LISTENER_LABEL} loaded", out)
        self.assertNotIn("PASS uninstall", out)

    def test_a_loaded_label_with_neither_plist_nor_bundle_fails(self):
        f = Fixture(self)
        code, out, _ = f.run("--yes", extra_env={"FAKE_PRINT_EXIT": "0"})
        self.assertEqual(code, 1, out)
        self.assertIn("FAIL capture-agent: launchd still has ai.opensilex.silex-memory.capture loaded", out)
        self.assertIn("FAIL review-agents: launchd still has ai.opensilex.silex-memory.review-daily loaded", out)
        self.assertNotIn("PASS uninstall", out)
        self.assertIn("launchctl bootout gui/", out)

    def test_an_unknown_launchd_state_fails_closed(self):
        f = Fixture(self)
        f.add_agents()
        for plist in (f.home / "Library" / "LaunchAgents").glob("*.plist"):
            plist.unlink()
        code, out, _ = f.run("--yes", extra_env={"FAKE_PRINT_EXIT": "112"})
        self.assertEqual(code, 1, out)
        self.assertIn("FAIL capture-agent: launchctl print ai.opensilex.silex-memory.capture exited 112", out)
        self.assertTrue(any((f.state / "capture" / "agent").glob("v-*")))

    def test_the_preview_shows_dependants_of_a_failing_step_as_kept(self):
        f = Fixture(self)
        f.add_hook_root()
        (f.home / ".codex").mkdir()
        (f.home / ".codex" / "hooks.json").write_text(json.dumps({"hooks": [{"command": "/x/python -I /y/codex_prompt_hook.py silex-memory-hook=1"}]}))
        code, out, _ = f.run()
        self.assertEqual(code, 0)
        removes = out.split("would keep:")[0]
        self.assertNotIn("codex-hook-root", removes)
        self.assertIn("(its step will FAIL: codex-entry will fail)", out)
    def test_a_corrupt_pending_record_fails_codex_entry_and_the_run_finishes(self):
        f = Fixture(self)
        hook = f.home / ".memu" / "codex-hook"
        hook.mkdir(parents=True)
        (hook / "uninstall-pending.json").write_text("{not json")
        (f.home / ".codex").mkdir()
        (f.home / ".codex" / "config.toml").write_text('model = "x"\n')
        code, out, _ = f.run("--yes", extra_env={"PATH": f"{f.stubs}:/usr/bin:/bin"})
        self.assertEqual(code, 1, out)
        self.assertIn("FAIL codex-entry", out)
        self.assertIn("FAIL uninstall:", out)

    def test_foreign_and_outside_receipt_records_are_listed_and_nothing_else_is_deleted(self):
        f = Fixture(self)
        pth, _links = f.add_legacy_receipted()
        outside = f.base / "elsewhere"
        outside.mkdir()
        alias = outside / "memu"
        alias.symlink_to(f.venv / "bin" / "memu")
        f.write_receipt([f.receipt_record("bin-links", alias, content=str(f.venv / "bin" / "memu")),
                         f.receipt_record("bin-links", f.home / ".claude" / "settings.json"),
                         f.receipt_record("offline-pth", outside / "not-ours.pth")])
        code, out, _ = f.run("--yes")
        self.assertEqual(code, 0, out)
        self.assertIn("PASS uninstall", out)
        self.assertEqual(out.count("foreign to this registry"), 2, out)
        self.assertIn(f"receipt bin-links {fp.canonical(alias)}: setup made it, but this run's directories", out)
        self.assertTrue(alias.is_symlink(), "an outside alias with the same link text was unlinked")
        self.assertTrue(pth.exists())
        self.assertTrue((f.state / "receipt.json").exists(), "the receipt went while it named a link like ours elsewhere")

    def test_a_record_written_through_var_matches_the_private_var_path(self):
        f = Fixture(self)
        spelt = Path(f.tmp.name) / "uv-tools" / "memu-cli" / "lib" / "python3.12" / "site-packages" / "memu_offline.pth"
        data = (ROOT / "memsync" / "config" / "memu_offline.pth").read_bytes()
        spelt.write_bytes(data)
        self.assertNotEqual(str(spelt), str(fp.canonical(spelt)))
        ctx = fp.Context(home=f.home, venv=fp.canonical(f.venv), uv_bin=fp.canonical(f.uv_bin),
                         bin_dir=fp.canonical(f.bin_dir), store=fp.canonical(f.store_dir))
        fp.record(ctx, "offline-pth", spelt, "created", fp.digest(data))
        [record] = json.loads((f.state / "receipt.json").read_text())["records"]
        self.assertEqual(record["path"], str(fp.canonical(spelt)))
        code, out, _ = f.run("--yes")
        self.assertEqual(code, 0, out)
        self.assertFalse(os.path.lexists(fp.canonical(spelt)))

    def test_an_unreadable_receipt_keeps_every_outside_object_and_still_goes(self):
        f = Fixture(self)
        pth, links = f.add_legacy_receipted()
        (f.state / "receipt.json").write_text("{not json")
        code, out, _ = f.run("--yes")
        self.assertEqual(code, 0, out)
        self.assertIn("PASS uninstall", out)
        self.assertTrue(pth.exists())
        for link in links:
            self.assertTrue(link.is_symlink())
        self.assertIn("the receipt could not be read", out)
        self.assertFalse((f.state / "receipt.json").exists())

    def test_a_replaced_link_is_removed_and_says_the_original_cannot_be_restored(self):
        f = Fixture(self)
        link = f.bin_dir / "memu"
        link.symlink_to(f.venv / "bin" / "memu")
        f.write_receipt([f.receipt_record("bin-links", link, "replaced", str(f.venv / "bin" / "memu"))])
        code, out, _ = f.run("--yes")
        self.assertEqual(code, 0, out)
        self.assertFalse(os.path.lexists(link))
        self.assertIn("setup replaced what was there, so the original cannot be restored", out)

    def test_a_changed_bin_dir_is_explained_and_the_link_kept(self):
        f = Fixture(self)
        pth, links = f.add_receipted()
        other = f.base / "other-bin"
        other.mkdir()
        code, out, _ = f.run("--yes", extra_env={"SILEX_MEMORY_BIN_DIR": str(other)})
        self.assertEqual(code, 0, out)
        self.assertIn("SILEX_MEMORY_BIN_DIR", out)
        for link in links:
            self.assertTrue(link.is_symlink(), "a link under another SILEX_MEMORY_BIN_DIR was unlinked")
        self.assertFalse(os.path.lexists(pth))
        self.assertTrue((f.state / "receipt.json").exists(), "the receipt went while it still authorised the links")
        self.assertIn("kept receipt:", out)
        code, out, _ = f.run("--yes")
        self.assertEqual(code, 0, out)
        for link in links:
            self.assertFalse(os.path.lexists(link), "the rerun with setup's value did not remove the link")
        self.assertFalse((f.state / "receipt.json").exists(), "the receipt survived once nothing it names remained")

    def test_a_displaced_receipt_keeps_the_pointer_so_the_rerun_still_guards_the_store(self):
        f = Fixture(self)
        store = f.base / "custom-store"
        (store / ".git").mkdir(parents=True)
        f.set_store(store)
        setup_bin = store / "bin"
        setup_bin.mkdir()
        links = []
        records = []
        for name in fp.BIN_NAMES:
            link = setup_bin / name
            link.symlink_to(f.venv / "bin" / name)
            links.append(link)
            records.append(f.receipt_record("bin-links", link, content=str(f.venv / "bin" / name)))
        f.write_receipt(records)
        other = f.base / "other-bin"
        other.mkdir()
        code, out, _ = f.run("--yes", extra_env={"SILEX_MEMORY_BIN_DIR": str(other)})
        self.assertEqual(code, 0, out)
        self.assertTrue((f.state / "store.json").exists(), "the pointer went while the receipt stayed")
        self.assertIn("kept store-pointer:", out)
        code, out, _ = f.run("--yes", extra_env={"SILEX_MEMORY_BIN_DIR": str(setup_bin)})
        self.assertEqual(code, 1, out)
        self.assertIn("overlaps the store", out)
        for link in links:
            self.assertTrue(link.is_symlink(), "a link inside the store was unlinked")
        self.assertTrue((f.state / "store.json").exists())

    def test_a_bootout_that_leaves_the_job_loaded_keeps_the_plist_and_its_bundles(self):
        for exit_code in ("0", "112"):
            with self.subTest(print_exit=exit_code):
                f = Fixture(self)
                payload = f.full()
                code, out, _ = f.run("--yes", extra_env={"FAKE_PRINT_EXIT": exit_code})
                self.assertEqual(code, 1, out)
                self.assertIn("FAIL capture-agent:", out)
                self.assertIn("may still be loaded", out)
                self.assertIn("kept capture-bundles: capture-agent failed or still has removable paths", out)
                self.assertNotIn("PASS uninstall", out)
                self.assertTrue(payload["agents"]["capture_plist"].exists())
                self.assertTrue(payload["agents"]["capture_bundle"].exists())
                self.assertTrue(payload["agents"]["review_daily"].exists())
                self.assertTrue(payload["agents"]["review_bundle"].exists())

    def test_a_same_label_foreign_plist_alone_fails_with_its_hand_commands(self):
        f = Fixture(self)
        plist = f.plist(fp.CAPTURE_LABEL, ["/usr/bin/python3", "/tmp/someone-else.py"], f.home)
        code, out, _ = f.run("--yes")
        self.assertEqual(code, 1, out)
        self.assertIn("FAIL capture-agent:", out)
        self.assertIn("foreign LaunchAgent", out)
        self.assertNotIn("PASS uninstall", out)
        self.assertIn(f"launchctl bootout gui/{os.getuid()}/{fp.CAPTURE_LABEL}", out)
        self.assertIn(f"rm {fp.canonical(plist)}", out)
        self.assertTrue(plist.exists())
        self.assertEqual([c for c in f.calls_to_launchctl() if c.startswith("bootout")], [], "a foreign job was booted out")


class EvolveListener(unittest.TestCase):
    def test_uninstall_removes_the_listener_with_the_daily_agent_then_their_bundles(self):
        f = Fixture(self)
        evolve = f.add_evolve()
        code, out, err = f.run("--yes")
        self.assertEqual(code, 0, out + err)
        self.assertIn("PASS uninstall", out)
        for path in evolve.values():
            self.assertFalse(os.path.lexists(path), path)
        self.assertIn(f"bootout gui/{os.getuid()}/{fp.EVOLVE_LISTENER_LABEL}", f.calls_to_launchctl())

    def test_a_listener_that_stays_loaded_keeps_both_plists_and_the_bundles(self):
        f = Fixture(self)
        evolve = f.add_evolve()
        code, out, _ = f.run("--yes", extra_env={"FAKE_LOADED": fp.EVOLVE_LISTENER_LABEL})
        self.assertEqual(code, 1, out)
        self.assertIn("FAIL evolve-agent:", out)
        self.assertNotIn("PASS uninstall", out)
        for path in evolve.values():
            self.assertTrue(path.exists(), path)


class InFlightHook(unittest.TestCase):
    def test_a_stopped_hook_process_fails_the_root_by_pid_and_a_rerun_passes(self):
        f = Fixture(self)
        root = f.add_hook_root()
        script = root / "v-x" / "codex_prompt_hook.py"
        script.parent.mkdir()
        script.write_text("import time\ntime.sleep(60)\n")
        process = subprocess.Popen([sys.executable, "-I", str(script)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (process.kill(), process.wait()))
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not any(str(script) in line for line in
                                                     subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True,
                                                                    text=True).stdout.splitlines()):
            time.sleep(0.05)
        process.send_signal(signal.SIGSTOP)
        with mock.patch.object(uninstall, "HOOK_POLL_SECONDS", 0.6):
            code, out, _ = f.run("--yes")
        self.assertEqual(code, 1, out)
        self.assertIn("FAIL codex-hook-root:", out)
        self.assertIn(str(process.pid), out)
        self.assertIn("still running", out)
        self.assertFalse((root / "v-x").exists())
        self.assertTrue((root / "installed.json").exists())
        process.kill()
        process.wait()
        with mock.patch.object(uninstall, "HOOK_POLL_SECONDS", 0.6):
            code, out, _ = f.run("--yes")
        self.assertEqual(code, 0, out)
        self.assertIn("PASS uninstall", out)
        self.assertFalse(root.exists())


class CodexCrashPoints(unittest.TestCase):
    """The three Codex removal checkpoints, against the real app-server in a throwaway home."""

    def fixture(self):
        from codexfix import CodexFixture

        f = CodexFixture(self)
        stubs = f.base / "stubs"
        stubs.mkdir(exist_ok=True)
        (stubs / "uv").write_text(STUB)
        (stubs / "uv").chmod(0o755)
        (f.base / "uv-bin").mkdir(exist_ok=True)
        # The recording launchctl here too: with the real one, a LaunchAgent loaded on the test Mac (an installed
        # evolve agent, say) made the uninstall refuse and the test depend on the machine it runs on.
        (f.base / "launchctl").write_text(RECORDER)
        (f.base / "launchctl").chmod(0o755)
        f.env = {"HOME": str(f.home), "PATH": f"{stubs}:{os.environ['PATH']}",
                 "UV_TOOLS": str(f.base / "uv-tools"), "UV_BIN": str(f.base / "uv-bin"),
                 "CALLS": str(f.base / "calls.log"), "SILEX_MEMORY_LAUNCHCTL": str(f.base / "launchctl"),
                 "RECORD": str(f.base / "launchctl.log")}
        return f

    def run_cli(self, f, extra_env: dict | None = None) -> subprocess.CompletedProcess:
        env = {k: v for k, v in os.environ.items() if k not in ("CODEX_HOME", "MEMSYNC_STATE", "MEMSYNC_CRASH_AT")}
        env.update({**f.env, **(extra_env or {})})
        return subprocess.run([sys.executable, "-m", "memsync", "uninstall", "--yes"], cwd=str(ROOT), env=env,
                              capture_output=True, text=True, timeout=300)

    def test_each_codex_crash_point_then_a_rerun_reaches_pass(self):
        for point in ("pending", "backup", "write"):
            with self.subTest(point=point):
                f = self.fixture()
                f.install()
                self.assertEqual(len(f.ours()), 1)
                crashed = self.run_cli(f, {"MEMSYNC_CRASH_AT": f"uninstall-codex-after-{point}"})
                self.assertEqual(crashed.returncode, 137, crashed.stdout + crashed.stderr)
                again = self.run_cli(f)
                self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
                self.assertIn("PASS uninstall", again.stdout)
                self.assertIn("restart running Codex sessions", again.stdout)
                self.assertEqual(f.ours(), [])


if __name__ == "__main__":
    unittest.main()
