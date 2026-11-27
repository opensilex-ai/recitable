"""A5 T2: `memsync setup --dry-run` (what it prints, what it must not touch) and the setup gate.

Every case runs on a temporary HOME with fake uv/ollama/codex/zsh/launchctl/trash on PATH that log their argv, and a
throwaway memU venv layout. Nothing here reads or writes the real home.
"""

from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
import shlex
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import memsync  # noqa: E402
from memsync import __main__ as cli  # noqa: E402
from memsync import embedding  # noqa: E402
from memsync import footprint as fp  # noqa: E402

STUB = """#!/bin/bash
echo "$(basename "$0") $*" >> "$CALLS"
case "$(basename "$0") $1" in
  "uv tool") if [ "${3:-}" = "--bin" ]; then echo "$UV_BIN"; else echo "$UV_TOOLS"; fi ;;
  "ollama list") echo "nomic-embed-text:latest  abc  274 MB" ;;
  "zsh -lic") exit 1 ;;
esac
exit 0
"""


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


class Home:
    """A temporary home with the fake commands, a memU venv layout and a bin dir."""

    def __init__(self, test: unittest.TestCase):
        self.tmp = tempfile.TemporaryDirectory()
        test.addCleanup(self.tmp.cleanup)
        self.base = Path(os.path.realpath(self.tmp.name))
        self.home = self.base / "home"
        self.home.mkdir()
        self.venv = self.base / "uv-tools" / "memu-cli"
        self.purelib = self.venv / "lib" / "python3.12" / "site-packages"
        self.purelib.mkdir(parents=True)
        (self.venv / "bin").mkdir()
        self.uv_bin = self.base / "uv-bin"
        self.uv_bin.mkdir()
        self.bin_dir = self.base / "bin"
        self.bin_dir.mkdir()
        self.stubs = self.base / "stubs"
        self.stubs.mkdir()
        for name in ("uv", "ollama", "codex", "zsh", "launchctl", "trash"):
            (self.stubs / name).write_text(STUB)
            (self.stubs / name).chmod(0o755)
        self.calls = self.base / "calls.log"
        self.env = {
            "HOME": str(self.home),
            "PATH": f"{self.stubs}:{os.environ['PATH']}",
            "SILEX_MEMORY_BIN_DIR": str(self.bin_dir),
            "UV_TOOLS": str(self.base / "uv-tools"),
            "UV_BIN": str(self.uv_bin),
            "CALLS": str(self.calls),
        }

    def env_patch(self, extra: dict | None = None):
        """The environment a dry run sees: this home, and no relocated state or Codex home."""
        keep = {k: v for k, v in os.environ.items()
                if k not in ("CODEX_HOME", "MEMSYNC_STATE", "MEMSYNC_MEMU", "MEMSYNC_CRASH_AT")}
        return mock.patch.dict(os.environ, {**keep, **self.env, **(extra or {})}, clear=True)

    def run(self, *argv, extra_env: dict | None = None) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with self.env_patch(extra_env), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["setup", "--dry-run", *argv])
        return code, out.getvalue(), err.getvalue()

    def called(self) -> str:
        return self.calls.read_text() if self.calls.exists() else ""

    def make_venv_current(self, commit: str = embedding.MEMU_COMMIT) -> None:
        dist = self.purelib / "memu_cli-0.0.dist-info"
        dist.mkdir(parents=True, exist_ok=True)
        (dist / "direct_url.json").write_text(json.dumps({"url": "https://github.com/NevaMind-AI/memU",
                                                          "vcs_info": {"vcs": "git", "commit_id": commit}}))


class DryRunOutput(unittest.TestCase):
    def test_the_home_venv_and_bin_dir_are_unchanged_and_only_read_only_commands_run(self):
        h = Home(self)
        (h.home / ".codex").mkdir()
        before = snapshot(h.home, h.bin_dir, h.base / "uv-tools", h.uv_bin)
        code, out, err = h.run()
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        self.assertEqual(snapshot(h.home, h.bin_dir, h.base / "uv-tools", h.uv_bin), before, "the dry run wrote something")
        self.assertEqual(out.splitlines()[0], "DRY RUN: nothing was written")
        self.assertEqual(out.splitlines()[1], cli.SETUP_PARTIAL)
        calls = h.called()
        for forbidden in ("codex", "zsh", "launchctl", "trash", "app-server", "uv tool install"):
            self.assertNotIn(forbidden, calls)
        self.assertIn("uv tool dir", calls)
        self.assertIn("uv tool dir --bin", calls)
        self.assertIn("ollama list", calls)

    def test_every_path_of_every_entry_the_flags_bring_in_has_a_line(self):
        h = Home(self)
        (h.home / ".codex").mkdir()
        code, out, _ = h.run()
        self.assertEqual(code, 0)
        self.assertIn(f"create claude-block {h.home / '.claude' / 'CLAUDE.md'}", out)
        self.assertIn(f"skip (setup writes it only when the file already exists) "
                      f"claude-block-backup {h.home / '.claude' / 'CLAUDE.md.silex-memory.bak'}", out)
        self.assertIn(f"create store-pointer {h.home / '.memu' / 'silex' / 'store.json'}", out)
        self.assertIn(f"create codex-entry {h.home / '.codex' / 'config.toml'}", out)
        self.assertIn(f"skip (not written by setup) memu-mirrors {h.home / '.memu' / 'memory'}", out)
        self.assertIn(f"skip (not written by setup) locks {h.home / '.memu' / 'silex' / 'probe.lock'}", out)
        self.assertIn("leaves this machine:", out)
        self.assertIn("GitHub", out)

    def test_without_a_codex_home_every_codex_entry_is_a_skip(self):
        h = Home(self)
        code, out, _ = h.run()
        self.assertEqual(code, 0)
        self.assertIn(f"skip (no ~/.codex) codex-block {h.home / '.codex' / 'AGENTS.md'}", out)
        self.assertIn(f"skip (no ~/.codex) codex-entry {h.home / '.codex' / 'config.toml'}", out)
        self.assertIn(f"skip (no ~/.codex) locks {h.home / '.memu' / 'silex' / 'codex-install.lock'}", out)
        self.assertNotIn("maybe (setup checks codex features", out)


class Verbs(unittest.TestCase):
    def test_a_correct_link_is_already_and_an_absent_one_is_maybe(self):
        h = Home(self)
        (h.bin_dir / "memu").symlink_to(h.venv / "bin" / "memu")
        code, out, _ = h.run()
        self.assertEqual(code, 0)
        self.assertIn(f"already bin-links {h.bin_dir / 'memu'}", out)
        self.assertIn(f"maybe ({cli.SETUP_LINKS_MAYBE}) bin-links {h.bin_dir / 'memu-claude-code'}", out)

    def test_a_link_holding_something_else_is_maybe_and_names_what_would_be_replaced(self):
        h = Home(self)
        (h.bin_dir / "memu").write_text("a file of mine")
        code, out, _ = h.run()
        self.assertEqual(code, 0)
        self.assertIn(f"maybe ({cli.SETUP_LINKS_MAYBE}) bin-links {h.bin_dir / 'memu'} "
                      f"(would replace {h.bin_dir / 'memu'}, a file)", out)

    def test_a_directory_at_a_bin_path_is_skipped(self):
        h = Home(self)
        (h.bin_dir / "memu").mkdir()
        code, out, _ = h.run()
        self.assertEqual(code, 0)
        self.assertIn(f"skip (directory) bin-links {h.bin_dir / 'memu'}", out)

    def test_an_offline_pth_with_other_bytes_is_a_change_and_ours_is_already(self):
        h = Home(self)
        ours = (ROOT / "memsync" / "config" / "memu_offline.pth").read_bytes()
        pth = h.purelib / "memu_offline.pth"
        pth.write_bytes(b"someone else's switches\n")
        code, out, _ = h.run()
        self.assertEqual(code, 0)
        self.assertIn(f"change offline-pth {pth}", out)
        pth.write_bytes(ours)
        _, out, _ = h.run()
        self.assertIn(f"already offline-pth {pth}", out)

    def test_the_hooks_feature_is_read_from_config_toml_not_by_running_codex(self):
        h = Home(self)
        (h.home / ".codex").mkdir()
        config = h.home / ".codex" / "config.toml"
        config.write_text("[features]\nhooks = false\n")
        code, out, _ = h.run()
        self.assertEqual(code, 0)
        self.assertIn("would stop: Codex hooks are disabled; run: codex features enable hooks", out)
        config.write_text("[features]\nhooks = true\n")
        _, out, _ = h.run()
        self.assertNotIn("would stop: Codex hooks are disabled", out)
        self.assertNotIn("maybe (setup checks codex features", out)
        config.write_text("model = \"x\"\n")
        _, out, _ = h.run()
        self.assertIn("maybe (setup checks codex features list; hooks may be on by default)", out)
        self.assertNotIn("codex ", h.called())

    def test_a_recognised_import_copy_is_a_trash(self):
        h = Home(self)
        (h.home / ".codex").mkdir()
        skill = h.home / ".claude" / "skills" / "memu-retrieve" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("skill for claude-code")
        copy = h.home / ".agents" / "skills" / "memu-retrieve"
        copy.mkdir(parents=True)
        (copy / "SKILL.md").write_text("skill for Codex")
        code, out, _ = h.run()
        self.assertEqual(code, 0)
        self.assertIn(f"trash agents-import-copy {copy}", out)
        self.assertNotIn("trash ", h.called())

    def test_a_symlinked_pth_destination_stops_before_writing(self):
        h = Home(self)
        elsewhere = h.base / "elsewhere.pth"
        elsewhere.write_text("not ours\n")
        pth = h.purelib / "memu_offline.pth"
        pth.symlink_to(elsewhere)
        code, out, _ = h.run()
        self.assertEqual(code, 0)
        self.assertIn(f"would stop: refusing to write through {pth}: it is a symlink or not a regular file; fix it by hand", out)
        self.assertIn(f"skip (destination is not a regular file) offline-pth {pth}", out)

    def test_a_symlinked_pth_whose_target_already_holds_our_bytes_is_already(self):
        h = Home(self)
        elsewhere = h.base / "elsewhere.pth"
        elsewhere.write_bytes((ROOT / "memsync" / "config" / "memu_offline.pth").read_bytes())
        pth = h.purelib / "memu_offline.pth"
        pth.symlink_to(elsewhere)
        code, out, _ = h.run()
        self.assertEqual(code, 0)
        self.assertNotIn("would stop: refusing to write through", out)
        self.assertIn(f"already offline-pth {pth}", out)

    def test_malformed_block_markers_are_reported_as_a_stop(self):
        h = Home(self)
        target = h.home / ".claude" / "CLAUDE.md"
        target.parent.mkdir()
        target.write_text(f"{fp.BEGIN}\n{fp.BEGIN}\n{fp.END}\n")
        code, out, _ = h.run()
        self.assertEqual(code, 0)
        self.assertIn("would stop: " + str(target) + " has 2 " + fp.BEGIN + " and 1 " + fp.END + " marker(s)", out)
        self.assertIn(f"skip (malformed markers) claude-block {target}", out)

    def test_a_venv_at_another_commit_is_a_change(self):
        h = Home(self)
        h.make_venv_current(commit="b" * 40)
        code, out, _ = h.run()
        self.assertEqual(code, 0)
        self.assertIn(f"change memu-venv {h.venv} (memU {('b' * 40)[:7]} to {embedding.MEMU_COMMIT[:7]})", out)

    def test_a_venv_without_a_recorded_commit_is_a_change(self):
        h = Home(self)
        code, out, _ = h.run()
        self.assertEqual(code, 0)
        self.assertIn(f"change memu-venv {h.venv} (memU here records no commit; setup installs the pinned one)", out)
        h.make_venv_current()
        _, out, _ = h.run()
        self.assertIn(f"already memu-venv {h.venv}", out)

    def test_capture_and_review_lines_appear_only_with_their_flags(self):
        h = Home(self)
        _, out, _ = h.run()
        self.assertNotIn("capture-agent", out)
        self.assertNotIn("built with pip", out)
        _, out, _ = h.run("--capture")
        self.assertIn(f"create capture-agent {h.home / 'Library' / 'LaunchAgents' / 'ai.opensilex.silex-memory.capture.plist'} "
                      "(only if the check passes)", out)
        self.assertIn("cloud models refused", out)
        self.assertNotIn("built with pip", out)
        _, out, _ = h.run("--review")
        for needle in ("built with pip", "Codex judge", "Lark"):
            self.assertIn(needle, out)
        self.assertIn("review-agents", out)

    def test_evolve_lines_appear_only_with_the_flag_and_the_host_role_names_its_check(self):
        h = Home(self)
        plist = h.home / "Library" / "LaunchAgents" / "ai.opensilex.silex-memory.evolve.plist"
        _, out, _ = h.run()
        self.assertNotIn("evolve-agent", out)
        _, out, _ = h.run("--evolve", "scan")
        self.assertIn(f"create evolve-agent {plist}", out)
        self.assertNotIn(f"create evolve-agent {plist} (only if the check passes)", out)
        self.assertIn("evolve reads transcripts locally", out)
        _, out, _ = h.run("--evolve", "host")
        self.assertIn(f"create evolve-agent {plist} (only if the check passes)", out)

    def test_lark_lists_the_listener_needs_the_host_role_and_is_not_available_yet(self):
        h = Home(self)
        _, out, _ = h.run("--evolve", "host", "--lark")
        self.assertIn("create evolve-listener", out)
        self.assertIn("replaces a review listener on this Mac", out)
        code, _, err = h.run("--evolve", "scan", "--lark")
        self.assertNotEqual(code, 0)
        self.assertIn("--lark needs --evolve host", err)

    def test_a_store_remote_names_the_clone(self):
        h = Home(self)
        code, out, _ = h.run("--store-remote", "https://example.com/r.git")
        self.assertEqual(code, 0)
        self.assertIn("the record store is cloned from https://example.com/r.git (a fetch; no records are sent)", out)

    def test_a_relocated_environment_is_refused(self):
        h = Home(self)
        code, out, err = h.run(extra_env={"CODEX_HOME": str(h.base / "elsewhere")})
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("CODEX_HOME is set", err)


class Gate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(os.path.realpath(self.tmp.name))
        self.state = self.base / "silex"
        self.env = mock.patch.dict(os.environ, {"MEMSYNC_STATE": str(self.state)})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_the_script_runs_while_setup_holds_the_gate(self):
        seen = {}

        def script(argv, env):
            lock = self.state / "setup.lock"
            seen["exists"] = lock.exists()
            with open(lock, "a") as handle:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    seen["held"] = True
                else:
                    seen["held"] = False
                    fcntl.flock(handle, fcntl.LOCK_UN)
            return subprocess.CompletedProcess(argv, 0)

        with mock.patch.object(memsync, "how_installed", return_value="entry"), \
                mock.patch.object(cli.subprocess, "run", side_effect=script):
            code = cli.main(["setup"])
        self.assertEqual(code, 0)
        self.assertTrue(seen.get("exists"), "setup.lock did not exist while the script ran")
        self.assertTrue(seen.get("held"), "the script ran without the gate held")
        self.assertTrue((self.state / "setup.lock").exists(), "the gate file was deleted")
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o700)

    def test_a_gate_held_elsewhere_refuses_before_the_script_runs(self):
        self.state.mkdir(parents=True)
        with open(self.state / "setup.lock", "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            err = io.StringIO()
            with mock.patch.object(memsync, "how_installed", return_value="entry"), \
                    mock.patch.object(cli.subprocess, "run") as run, contextlib.redirect_stderr(err):
                code = cli.main(["setup"])
        self.assertEqual(code, 7)
        run.assert_not_called()
        self.assertIn("setup: " + str(self.state / "setup.lock") + " is held", err.getvalue())


HARNESS = """set -euo pipefail
say() {{ printf 'setup: %s\\n' "$*"; }}
die() {{ printf 'setup: %s\\n' "$*" >&2; exit 1; }}
ROOT={root}
PY={python}
VENV={venv}
{block}
"""


class ScriptSections(unittest.TestCase):
    """The .pth and link blocks of setup-machine.sh, extracted and run against a temporary HOME."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(os.path.realpath(self.tmp.name))
        self.home = self.base / "home"
        self.home.mkdir()
        self.venv = self.base / "venv"
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(self.venv)], check=True, capture_output=True)
        self.bin_dir = self.base / "bin"
        self.bin_dir.mkdir()
        self.stubs = self.base / "stubs"
        self.stubs.mkdir()
        (self.stubs / "zsh").write_text("#!/bin/sh\nexit 1\n")
        (self.stubs / "zsh").chmod(0o755)
        (self.stubs / "uv").write_text("#!/bin/sh\necho \"$HOME/uv-tools\"\n")
        (self.stubs / "uv").chmod(0o755)
        self.text = (ROOT / "memsync" / "bin" / "setup-machine.sh").read_text()
        self.receipt = self.home / ".memu" / "silex" / "receipt.json"

    def block(self, start: str, end: str) -> str:
        begin = self.text.index(start)
        return self.text[begin:self.text.index(end, begin)]

    def pth_block(self) -> str:
        return self.block('SITE=$("$VENV/bin/python"', '\nif ! "$VENV/bin/memu-claude-code" config')

    def link_block(self) -> str:
        return self.block("if zsh -lic 'command -v memu-claude-code'", "\nstore_step")

    def run_block(self, block: str, path_extra: str | None = None) -> subprocess.CompletedProcess:
        harness = self.base / "harness.sh"
        harness.write_text(HARNESS.format(root=shlex.quote(str(ROOT)), python=shlex.quote(sys.executable),
                                          venv=shlex.quote(str(self.venv)), block=block))
        env = {**{k: v for k, v in os.environ.items() if k not in ("CODEX_HOME", "MEMSYNC_STATE", "MEMSYNC_MEMU")},
               "HOME": str(self.home), "SILEX_MEMORY_BIN_DIR": str(self.bin_dir),
               "PATH": f"{self.stubs}:/usr/bin:/bin:/usr/sbin:/sbin"}
        return subprocess.run(["/bin/bash", str(harness)], env=env, capture_output=True, text=True, timeout=120)

    def records(self) -> list[dict]:
        return json.loads(self.receipt.read_text())["records"]

    def test_the_pth_is_recorded_before_it_is_written(self):
        ours = (ROOT / "memsync" / "config" / "memu_offline.pth").read_bytes()
        proc = self.run_block(self.pth_block())
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        site = Path(subprocess.run([str(self.venv / "bin" / "python"), "-I", "-c",
                                    'import sysconfig;print(sysconfig.get_paths()["purelib"])'],
                                   capture_output=True, text=True, check=True).stdout.strip())
        [record] = self.records()
        self.assertEqual((record["id"], record["action"], record["content"]),
                         ("offline-pth", "created", fp.digest(ours)))
        self.assertEqual(Path(record["path"]), fp.canonical(site / "memu_offline.pth"))
        self.assertEqual((site / "memu_offline.pth").read_bytes(), ours)
        again = self.run_block(self.pth_block())
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertIn("offline switches already installed", again.stdout)
        self.assertEqual(self.records(), [record], "a run that changed nothing rewrote the receipt")

    def test_a_failed_copy_still_leaves_the_record_written_first(self):
        pth = fp.canonical(Path(subprocess.run([str(self.venv / "bin" / "python"), "-I", "-c",
                                                'import sysconfig;print(sysconfig.get_paths()["purelib"])'],
                                               capture_output=True, text=True, check=True).stdout.strip()) / "memu_offline.pth")
        pth.write_bytes(b"someone else's switches\n")
        (self.stubs / "cp").write_text("#!/bin/sh\nexit 1\n")
        (self.stubs / "cp").chmod(0o755)
        proc = self.run_block(self.pth_block())
        self.assertNotEqual(proc.returncode, 0)
        [record] = self.records()
        self.assertEqual(record["action"], "replaced")
        self.assertEqual(pth.read_bytes(), b"someone else's switches\n")

    def test_a_symlinked_pth_destination_stops_setup(self):
        site = Path(subprocess.run([str(self.venv / "bin" / "python"), "-I", "-c",
                                    'import sysconfig;print(sysconfig.get_paths()["purelib"])'],
                                   capture_output=True, text=True, check=True).stdout.strip())
        elsewhere = self.base / "elsewhere.pth"
        elsewhere.write_text("keep me\n")
        (site / "memu_offline.pth").symlink_to(elsewhere)
        proc = self.run_block(self.pth_block())
        self.assertEqual(proc.returncode, 1)
        self.assertIn(f"refusing to write through {site / 'memu_offline.pth'}", proc.stderr)
        self.assertEqual(elsewhere.read_text(), "keep me\n")
        self.assertFalse(self.receipt.exists())

    def test_links_are_recorded_before_they_are_made_and_never_duplicated(self):
        proc = self.run_block(self.link_block())
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        records = {Path(r["path"]).name: r for r in self.records()}
        self.assertEqual(set(records), {"memu", "memu-claude-code"})
        for name, record in records.items():
            self.assertEqual((record["id"], record["action"], record["content"]),
                             ("bin-links", "created", str(self.venv / "bin" / name)))
            self.assertEqual(os.readlink(self.bin_dir / name), str(self.venv / "bin" / name))
        again = self.run_block(self.link_block())
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(len(self.records()), 2, "a correct link was recorded again")

    def test_an_existing_file_at_a_bin_path_is_replaced_and_the_record_says_replaced(self):
        (self.bin_dir / "memu").write_text("a file of mine")
        proc = self.run_block(self.link_block())
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        record = {Path(r["path"]).name: r for r in self.records()}["memu"]
        self.assertEqual((record["action"], record["content"]), ("replaced", str(self.venv / "bin" / "memu")))
        self.assertEqual(os.readlink(self.bin_dir / "memu"), str(self.venv / "bin" / "memu"))

    def test_a_directory_at_a_bin_path_is_skipped(self):
        (self.bin_dir / "memu").mkdir()
        proc = self.run_block(self.link_block())
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(f"skipping {self.bin_dir / 'memu'}: it is a directory", proc.stdout)
        self.assertTrue((self.bin_dir / "memu").is_dir() and not (self.bin_dir / "memu").is_symlink())
        self.assertNotIn("memu", {Path(r["path"]).name for r in self.records()})


if __name__ == "__main__":
    unittest.main()
