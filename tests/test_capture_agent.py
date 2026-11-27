"""T6: the capture agent, its pinned bundle, and the run that refuses a modified one (plan: Automation).

Every install goes to a temporary HOME and the launchctl recorder names in SILEX_MEMORY_LAUNCHCTL, so no test touches
the real launchd or the real ~/Library/LaunchAgents. The launchd command itself is run for real only from the installed
bundle, with the real memU interpreter, a temporary HOME, a free port and a fake ollama that exits at once, so the run
ends with FAIL start before any model or transcript is involved.
"""

import json
import hashlib
import os
import fcntl
import time
import plistlib
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INSTALLER = ROOT / "memsync" / "bin" / "install_capture_agent.py"
SETUP = ROOT / "memsync" / "bin" / "setup-machine.sh"
BUNDLED = ("capture_run.py", "capture_extract.py", "capture_server_guard.py")
LABEL = "ai.opensilex.silex-memory.capture"
MEMU_PYTHON = Path.home() / ".local/share/uv/tools/memu-cli/bin/python"


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def digest_of(files: dict[str, bytes], settings: dict) -> str:
    """The runner's recipe, restated: the copied files, then every settings field but files, digest and root."""
    digest = hashlib.sha256()
    for rel in sorted(files):
        digest.update(rel.encode("utf-8") + b"\0")
        digest.update(files[rel])
    signed = {k: v for k, v in settings.items() if k not in ("files", "digest", "root")}
    digest.update(b"settings\0" + json.dumps(signed, sort_keys=True, separators=(",", ":")).encode("utf-8"))
    return digest.hexdigest()


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


from memsync.capture import state  # noqa: E402


# Records every call; `print` answers as launchd does for a job it no longer knows (exit 113, measured), or exits
# FAKE_PRINT_EXIT to stand for a job still loaded (0) or an unknown state (112).
RECORDER = """#!/bin/bash
printf "%s\\n" "$*" >> "$RECORD"
if [ "$1" = print ]; then
  code=${FAKE_PRINT_EXIT:-113}
  [ "$code" = 113 ] && printf 'Bad request.\\nCould not find service "%s" in domain for user gui: 501\\n' "${2##*/}" >&2
  exit "$code"
fi
"""


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(os.path.realpath(self.tmp.name))
        self.repo = self.make_repo()
        self.store = self.base / "store"
        (self.store / ".git").mkdir(parents=True)
        self.home = self.base / "home"
        self.home.mkdir()
        self.state = self.base / "silex"
        self.state.mkdir()
        (self.state / "store.json").write_text(json.dumps({"path": str(self.store)}))
        self.record = self.base / "launchctl.log"
        self.launchctl = self.make_recorder()
        self.plist = self.home / "Library" / "LaunchAgents" / f"{LABEL}.plist"
        self.interpreter = str(MEMU_PYTHON) if MEMU_PYTHON.exists() else sys.executable

    def tearDown(self):
        # Bundles are 0500/0400, so a parent must be made writable before its entries can be removed.
        for root, _dirs, files in os.walk(self.base):
            os.chmod(root, 0o700)
            for name in files:
                try:
                    os.chmod(os.path.join(root, name), 0o600)
                except OSError:
                    pass
        self.tmp.cleanup()

    def make_repo(self) -> Path:
        repo = self.base / "repo"
        shutil.copytree(ROOT / "memsync", repo / "memsync", ignore=shutil.ignore_patterns("__pycache__"))
        return repo

    def make_recorder(self) -> Path:
        script = self.base / "launchctl"
        script.write_text(RECORDER)
        script.chmod(0o755)
        return script

    def env(self) -> dict:
        return {**({"FAKE_PRINT_EXIT": self.print_exit} if getattr(self, "print_exit", None) else {}),
            "HOME": str(self.home),
            "MEMSYNC_STATE": str(self.state),
            "SILEX_MEMORY_LAUNCHCTL": str(self.launchctl),
            "RECORD": str(self.record),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin"),
        }

    def run_install(self, *extra: str, ok: bool = True) -> subprocess.CompletedProcess:
        proc = subprocess.run([sys.executable, str(INSTALLER), "--repo", str(self.repo), "--state", str(self.state),
                               "--interpreter", self.interpreter, *extra],
                              env=self.env(), capture_output=True, text=True, timeout=180)
        if ok:
            self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc

    def calls(self) -> list[str]:
        return self.record.read_text().splitlines() if self.record.exists() else []

    def bundles(self) -> list[Path]:
        root = self.state / "capture" / "agent"
        return sorted(path for path in root.iterdir() if path.name.startswith("v-"))

    def bundle(self) -> Path:
        found = self.bundles()
        self.assertEqual(len(found), 1, found)
        return found[0]

    def settings(self, bundle: Path) -> dict:
        return json.loads((bundle / "settings.json").read_text())

    def retarget_args(self) -> list[str]:
        """Install options that point the agent at a free port and a fake ollama that exits at once. They are signed
        into the digest like every setting, so a test may not edit settings.json in place."""
        fake = self.base / "ollama"
        fake.write_text("#!/bin/sh\nexit 1\n")
        fake.chmod(0o755)
        return ["--port", str(free_port()), "--ollama", str(fake), "--models-dir", str(self.base / "models"),
                "--ollama-home", str(self.base / "ollama-home")]

    def run_capture(self, bundle: Path, interpreter: str | None = None) -> subprocess.CompletedProcess:
        return subprocess.run([interpreter or self.interpreter, "-I", "-B", str(bundle / "memsync" / "bin" / "capture_run.py"),
                               "--quiet"], env={"HOME": str(self.home)}, cwd=str(bundle),
                              capture_output=True, text=True, timeout=180)

    def last_run(self) -> dict:
        return json.loads((self.state / "capture" / "last-run.json").read_text())


class BundleTest(Base):
    def test_a_foreign_plist_under_our_label_is_left_alone(self):
        self.plist.parent.mkdir(parents=True)
        foreign = plistlib.dumps({"Label": LABEL, "ProgramArguments": ["/bin/sh", "-c", "true"]})
        self.plist.write_bytes(foreign)
        proc = self.run_install(ok=False)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("is not ours", proc.stderr)
        self.assertEqual(self.plist.read_bytes(), foreign)
        self.assertFalse(any(c.startswith(("bootout", "bootstrap")) for c in self.calls()), self.calls())

    def test_a_bundle_cannot_write_the_store_or_the_checkout_it_was_copied_from(self):
        from memsync.capture import confine

        self.run_install()
        bundle = self.bundle()
        loaded = state.Settings.from_json(self.settings(bundle))
        self.assertEqual((loaded.repo, loaded.root, loaded.tool), (self.store, bundle, self.repo))
        profile = confine.client_profile(self.state / "capture", loaded.protected)
        allowed = self.base / "allowed"
        for target, denied in ((self.repo, True), (self.store, True), (allowed, False)):
            target.mkdir(exist_ok=True)
            probe = target / "written-by-the-child"
            proc = subprocess.run(["/usr/bin/sandbox-exec", "-p", profile, "/usr/bin/touch", str(probe)],
                                  capture_output=True, text=True, timeout=30)
            self.assertEqual(probe.exists(), not denied, target)
            if denied:
                self.assertIn("Operation not permitted", proc.stderr)

    def test_install_builds_a_pinned_bundle_and_the_plist(self):
        self.run_install()
        bundle = self.bundle()
        settings = self.settings(bundle)
        self.assertEqual(settings["root"], str(bundle))
        self.assertEqual(settings["repo"], str(self.store))
        self.assertNotEqual(settings["repo"], str(self.repo))
        self.assertEqual(settings["state"], str(self.state))
        self.assertEqual(bundle.name, f"v-{settings['digest']}")
        self.assertEqual(settings["digest"], digest_of({rel: (bundle / rel).read_bytes() for rel in settings["files"]}, settings))
        rels = set(settings["files"])
        self.assertIn("memsync/capture/prompt.txt", rels)
        self.assertIn("memsync/capture/state.py", rels)
        for rel in BUNDLED:
            self.assertIn(f"memsync/bin/{rel}", rels)
        self.assertEqual(sorted(p.relative_to(bundle).as_posix() for p in bundle.rglob("*") if p.is_file()),
                         sorted(rels | {"settings.json"}))
        for dirpath, _dirnames, filenames in os.walk(bundle):
            self.assertEqual(mode(Path(dirpath)), 0o500, dirpath)
            for name in filenames:
                self.assertEqual(mode(Path(dirpath) / name), 0o400, name)
        self.assertEqual(mode(self.state / "capture"), 0o700)

        data = plistlib.loads(self.plist.read_bytes())
        self.assertEqual(data["Label"], LABEL)
        self.assertEqual(data["ProgramArguments"],
                         [self.interpreter, "-I", "-B", str(bundle / "memsync" / "bin" / "capture_run.py"), "--quiet"])
        self.assertEqual(data["WorkingDirectory"], str(bundle))
        self.assertNotIn("EnvironmentVariables", data)
        self.assertEqual(data["StartInterval"], 3600)
        self.assertEqual(data["ProcessType"], "Background")
        self.assertIs(data["LowPriorityIO"], True)
        self.assertEqual(data["StandardOutPath"], "/dev/null")
        self.assertEqual(data["StandardErrorPath"], "/dev/null")
        self.assertIs(data["RunAtLoad"], False)
        target = f"gui/{os.getuid()}/{LABEL}"
        self.assertEqual(self.calls(), [f"print {target}", f"bootout {target}", f"bootstrap gui/{os.getuid()} {self.plist}"])

    def test_bundle_settings_name_a_store_distinct_from_the_source_checkout(self):
        self.run_install()
        settings = self.settings(self.bundle())
        self.assertEqual(settings["repo"], str(self.store))
        self.assertNotEqual(settings["repo"], str(self.repo))
        self.assertEqual(settings["root"], str(self.bundle()))

    def test_remove_works_without_a_store(self):
        (self.state / "store.json").unlink()
        self.run_install("--remove")
        self.assertFalse(self.plist.exists())

    def test_install_without_a_store_prints_its_remedy_and_uses_its_exit_code(self):
        (self.state / "store.json").unlink()
        proc = self.run_install(ok=False)
        self.assertEqual(proc.returncode, 8, proc.stderr)
        self.assertIn("no record store", proc.stderr)

    def test_a_stale_staging_directory_is_swept_at_the_next_install(self):
        agent = self.state / "capture" / "agent"
        stale = agent / ".tmp-99999-deadbeef" / "v-x"
        stale.mkdir(parents=True)
        (stale / "f.py").write_text("x")
        os.chmod(stale, 0o500)
        old = time.time() - 7200
        os.utime(stale.parent, (old, old))
        self.run_install()
        self.assertFalse(stale.parent.exists())

    def test_an_identical_rerun_is_a_noop(self):
        self.run_install()
        bundle = self.bundle()
        calls = self.calls()
        self.run_install()
        self.assertEqual(self.calls(), calls, "the rerun called launchctl")
        self.assertEqual(self.bundles(), [bundle])

    def test_changed_source_builds_a_new_bundle_and_replaces_the_plist(self):
        self.run_install()
        old = self.bundle()
        before = len(self.calls())
        with open(self.repo / "memsync" / "capture" / "prompt.txt", "a", encoding="utf-8") as handle:
            handle.write("\n# a change that must reach the agent only through a reinstall\n")
        self.run_install()
        new = next(path for path in self.bundles() if path != old)
        self.assertEqual(len(self.bundles()), 2)
        self.assertTrue(old.exists(), "the old bundle is kept, like index generations")
        target = f"gui/{os.getuid()}/{LABEL}"
        self.assertEqual(self.calls()[before:], [f"bootout {target}", f"bootstrap gui/{os.getuid()} {self.plist}"])
        self.assertEqual(plistlib.loads(self.plist.read_bytes())["WorkingDirectory"], str(new))

    def test_remove_boots_out_and_deletes_the_plist_but_keeps_bundles(self):
        self.run_install()
        bundle = self.bundle()
        before = len(self.calls())
        self.run_install("--remove")
        self.assertFalse(self.plist.exists())
        self.assertEqual(self.bundles(), [bundle])
        self.assertEqual(self.calls()[before:], [f"bootout gui/{os.getuid()}/{LABEL}", f"print gui/{os.getuid()}/{LABEL}"])

    def test_remove_keeps_the_plist_when_the_job_is_still_loaded_or_its_state_unknown(self):
        self.run_install()
        for code in ("0", "112"):
            self.print_exit = code
            proc = self.run_install("--remove", ok=False)
            self.assertEqual(proc.returncode, 1, code)
            self.assertIn("may still be loaded", proc.stderr)
            self.assertTrue(self.plist.exists(), f"the plist went although print exited {code}")
            self.assertEqual(len(self.bundles()), 1)

    def test_a_direct_run_waits_for_memsync_lock(self):
        lock = open(self.state / "memsync.lock", "a")
        fcntl.flock(lock, fcntl.LOCK_EX)
        proc = subprocess.Popen([sys.executable, str(INSTALLER), "--repo", str(self.repo), "--state", str(self.state),
                                 "--interpreter", self.interpreter], env=self.env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        time.sleep(2)
        self.assertIsNone(proc.poll(), "the installer did not wait for memsync.lock")
        self.assertFalse(self.plist.exists(), "the installer wrote its plist while uninstall held memsync.lock")
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()
        out, err = proc.communicate(timeout=180)
        self.assertEqual(proc.returncode, 0, err)
        self.assertTrue(self.plist.exists())

    def test_remove_without_a_plist_boots_nothing_out(self):
        before = len(self.calls())
        proc = self.run_install("--remove")
        self.assertIn("no plist", proc.stdout)
        self.assertEqual([c for c in self.calls()[before:] if c.startswith("bootout")], [], "a label with no plist was booted out")

    def test_remove_leaves_a_plist_whose_program_is_not_the_runner(self):
        self.run_install()
        data = plistlib.loads(self.plist.read_bytes())
        data["ProgramArguments"][3] = str(Path(data["ProgramArguments"][3]).with_name("other.py"))
        self.plist.write_bytes(plistlib.dumps(data))
        before = len(self.calls())
        proc = self.run_install("--remove", ok=False)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("is not ours", proc.stderr)
        self.assertEqual(self.calls()[before:], [])

    def test_remove_leaves_a_same_label_plist_that_runs_another_program_unbooted(self):
        self.plist.parent.mkdir(parents=True)
        self.plist.write_bytes(plistlib.dumps({"Label": LABEL, "ProgramArguments": ["/usr/bin/python3", "/tmp/someone-else.py"]}))
        before = len(self.calls())
        proc = self.run_install("--remove", ok=False)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("is not ours", proc.stderr)
        self.assertTrue(self.plist.exists())
        self.assertEqual(self.calls()[before:], [], "a foreign job was booted out")

    @unittest.skipUnless(MEMU_PYTHON.exists(), "the real memU interpreter is not installed")
    def test_the_plist_command_runs_the_bundle_twice_without_bytecode_or_a_refusal(self):
        self.run_install(*self.retarget_args())
        bundle = self.bundle()
        data = plistlib.loads(self.plist.read_bytes())
        self.assertEqual(data["ProgramArguments"][0], self.interpreter)
        for attempt in (1, 2):
            proc = subprocess.run(data["ProgramArguments"], env={"HOME": str(self.home)},
                                  cwd=data["WorkingDirectory"], capture_output=True, text=True, timeout=180)
            self.assertNotEqual(proc.returncode, 2, f"run {attempt} refused: {proc.stderr}")
            last = self.last_run()
            self.assertEqual(Path(last["memsync_file"]).resolve(),
                             (bundle / "memsync" / "__init__.py").resolve(), f"run {attempt}")
            self.assertTrue(bundle.resolve() in Path(last["memsync_file"]).resolve().parents)
            self.assertEqual(list(bundle.rglob("__pycache__")), [], f"run {attempt} wrote bytecode")
        self.assertTrue(last["outcome"].startswith("FAIL"), last)
        self.assertNotIn("modified-bundle", (self.state / "capture" / "agent.log").read_text())

    def test_a_repo_edit_without_reinstall_leaves_the_old_bundle_running(self):
        marker = "# MARKER-ONLY-IN-THE-OLD-BUNDLE\n"
        with open(self.repo / "memsync" / "capture" / "prompt.txt", "a", encoding="utf-8") as handle:
            handle.write(marker)
        self.run_install(*self.retarget_args())
        bundle = self.bundle()
        prompt = self.repo / "memsync" / "capture" / "prompt.txt"
        prompt.write_text(prompt.read_text().replace(marker, "# the repo moved on after the install\n"))
        (self.repo / "memsync" / "capture" / "extra.py").write_text("# only a reinstall would copy this\n")
        proc = self.run_capture(bundle)
        self.assertNotEqual(proc.returncode, 2, proc.stderr)
        self.assertTrue(bundle.resolve() in Path(self.last_run()["memsync_file"]).resolve().parents)
        self.assertIn(marker, (bundle / "memsync" / "capture" / "prompt.txt").read_text())
        self.assertNotIn(marker, prompt.read_text())
        self.assertFalse((bundle / "memsync" / "capture" / "extra.py").exists())

    def test_a_modified_bundle_file_is_refused(self):
        self.run_install()
        bundle = self.bundle()
        target = bundle / "memsync" / "capture" / "state.py"
        target.chmod(0o600)
        target.write_bytes(target.read_bytes() + b"\n# tampered\n")
        self.assert_refused(bundle)

    def test_an_unlisted_file_is_refused(self):
        self.run_install()
        bundle = self.bundle()
        bundle.chmod(0o700)
        (bundle / "extra.py").write_text("# not in settings.json\n")
        self.assert_refused(bundle)

    def test_settings_rewritten_to_match_modified_files_is_refused(self):
        self.run_install()
        bundle = self.bundle()
        target = bundle / "memsync" / "capture" / "state.py"
        target.chmod(0o600)
        target.write_bytes(target.read_bytes() + b"\n# tampered\n")
        settings_path = bundle / "settings.json"
        settings_path.chmod(0o600)
        settings = self.settings(bundle)
        settings["files"] = {rel: hashlib.sha256((bundle / rel).read_bytes()).hexdigest() for rel in settings["files"]}
        settings["digest"] = digest_of({rel: (bundle / rel).read_bytes() for rel in settings["files"]}, settings)
        settings_path.write_text(json.dumps(settings, indent=1, sort_keys=True) + "\n")
        self.assert_refused(bundle)

    def test_a_changed_settings_field_is_refused(self):
        # settings.json names the code and binaries a run starts; each field but root is in the digest, and root is
        # bound to the bundle itself (Codex impl r1 item 2).
        for key, value in (("root", str(ROOT)), ("interpreter", "/bin/sh"), ("ollama", "/bin/sh"), ("models_dir", "/tmp")):
            with self.subTest(key=key):
                self.run_install()
                bundle = self.bundle()
                settings_path = bundle / "settings.json"
                original = settings_path.read_bytes()
                settings_path.chmod(0o600)
                settings = json.loads(original)
                settings[key] = value
                settings_path.write_text(json.dumps(settings, indent=1, sort_keys=True) + "\n")
                self.assert_refused(bundle)
                settings_path.write_bytes(original)
                settings_path.chmod(0o400)

    def assert_refused(self, bundle: Path) -> None:
        log = self.state / "capture" / "agent.log"
        log.unlink(missing_ok=True)
        proc = subprocess.run([sys.executable, "-I", "-B", str(bundle / "memsync" / "bin" / "capture_run.py"), "--quiet"],
                              env={"HOME": str(self.home)}, capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 2, (proc.returncode, proc.stdout, proc.stderr))
        self.assertEqual(log.read_text().splitlines(), ["capture: FAIL modified-bundle"])


class ExcludeBundleTest(Base):
    def test_an_installed_bundle_refuses_to_run_with_a_malformed_exclusion_file(self):
        from memsync import EXIT_INVALID

        self.run_install()
        (self.state / "capture-exclude").write_text("/work/ok\nnot/absolute\n")
        proc = self.run_capture(self.bundle())
        self.assertEqual(proc.returncode, EXIT_INVALID, proc.stdout + proc.stderr)
        outcome = self.last_run()["outcome"]
        self.assertIn("capture-exclude", outcome)
        self.assertIn("line 2", outcome)


class SetupTest(unittest.TestCase):
    """The capture step of setup-machine.sh, run in isolation, and its argument parsing."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(os.path.realpath(self.tmp.name))
        self.home = self.base / "home"
        self.home.mkdir()
        self.state = self.base / "silex"
        self.plist = self.home / "Library" / "LaunchAgents" / f"{LABEL}.plist"
        self.repo = self.base / "repo"
        (self.repo / "memsync" / "bin").mkdir(parents=True)
        (self.repo / "memsync" / "__init__.py").write_text("")
        (self.repo / "memsync" / "__main__.py").write_text(
            "import os, sys\n"
            "print('capture check: fake')\n"
            "print(os.environ.get('FAKE_CAPTURE_OUTPUT', ''))\n"
            "sys.exit(int(os.environ.get('FAKE_CAPTURE_EXIT', '0')))\n")
        self.installed = self.base / "installed.txt"
        (self.repo / "memsync" / "bin" / "install_capture_agent.py").write_text(
            "import os\nfrom pathlib import Path\nPath(os.environ['INSTALL_RECORD']).write_text('called\\n')\n")

    def tearDown(self):
        self.tmp.cleanup()

    def capture_step(self, capture: bool, exit_code: int, output: str = "") -> subprocess.CompletedProcess:
        harness = self.base / "harness.sh"
        harness.write_text("\n".join([
            "set -u",
            "say() { printf 'setup: %s\\n' \"$*\"; }",
            "die() { printf 'setup: %s\\n' \"$*\" >&2; exit 1; }",
            self.function_text(),
            "CAPTURE_FAILED=0",
            "capture_step",
            'printf "HARNESS-END\\n"',
            "capture_verdict",
            "",
        ]))
        env = {
            "HOME": str(self.home),
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            "ROOT": str(self.repo),
            "PY": "python3",
            "VENV": str(self.base / "venv"),
            "CAPTURE": "1" if capture else "0",
            "INSTALL_RECORD": str(self.installed),
            "FAKE_CAPTURE_EXIT": str(exit_code),
            "FAKE_CAPTURE_OUTPUT": output,
        }
        return subprocess.run(["/bin/bash", str(harness)], env=env, capture_output=True, text=True, timeout=120)

    def function_text(self) -> str:
        text = SETUP.read_text()
        parts = []
        for name in ("capture_step", "capture_verdict"):
            start = text.index(f"\n{name}() {{") + 1
            parts.append(text[start:text.index("\n}\n", start) + 3])
        return "\n".join(parts)

    def test_without_capture_the_step_does_nothing(self):
        proc = self.capture_step(capture=False, exit_code=0)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("HARNESS-END", proc.stdout)
        self.assertFalse(self.installed.exists(), "the installer ran without --capture")
        self.assertFalse(self.plist.exists())

    def test_a_passing_check_installs_the_agent(self):
        proc = self.capture_step(capture=True, exit_code=0)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(self.installed.exists(), proc.stdout + proc.stderr)
        self.assertIn("capture agent installed", proc.stdout)
        self.assertFalse(self.plist.exists(), "the test's installer stub writes no plist")

    def test_a_failing_check_installs_nothing_and_reports_its_output(self):
        proc = self.capture_step(capture=True, exit_code=4, output="capture: FAIL server-stop")
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("capture check failed (above); the capture agent is not installed", proc.stderr)
        self.assertIn("capture: FAIL server-stop", proc.stdout)
        self.assertIn("capture check failed; agent not installed", proc.stdout)
        self.assertNotIn("capture is running", proc.stdout)
        self.assertFalse(self.installed.exists())
        self.assertFalse(self.plist.exists())

    def test_capture_already_running_is_reported_without_installing(self):
        for exit_code, output in ((7, ""), (4, "capture: FAIL port")):
            with self.subTest(exit_code=exit_code, output=output):
                self.installed.unlink(missing_ok=True)
                proc = self.capture_step(capture=True, exit_code=exit_code, output=output)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("capture is running; rerun later", proc.stdout)
                self.assertNotIn("agent not installed", proc.stdout)
                self.assertFalse(self.installed.exists())
                self.assertFalse(self.plist.exists())

    def test_an_unknown_argument_dies_with_usage_before_any_other_check(self):
        # PATH holds no uv or ollama: if parsing ran late, the next check would die with its own message instead.
        proc = subprocess.run(["/bin/bash", str(SETUP), "--nonsense"],
                              env={"HOME": str(self.home), "MEMSYNC_STATE": str(self.state), "PATH": "/nonexistent",
                                   "MEMSYNC_PYTHON": sys.executable},
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 1)
        text = (proc.stdout + proc.stderr).lower()
        self.assertIn("usage", text)
        self.assertNotIn("uv is required", text)
        self.assertFalse(self.plist.exists())

    def test_the_script_refuses_to_run_without_memsync_python(self):
        proc = subprocess.run(["/bin/bash", str(SETUP)], env={"HOME": str(self.home), "PATH": "/usr/bin:/bin"},
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("run: memsync setup", proc.stderr)
        self.assertEqual(proc.stdout, "")


if __name__ == "__main__":
    unittest.main()
