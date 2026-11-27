"""Pinned evolve agent tests; all launchd calls use a temporary recorder."""

from __future__ import annotations

import importlib.util
import json
import os
import plistlib
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INSTALLER = ROOT / "memsync/bin/install_evolve_agent.py"
RUNNER = ROOT / "memsync/bin/evolve_run.py"
LABEL = "ai.opensilex.silex-memory.evolve"
LISTENER_LABEL = "ai.opensilex.silex-memory.evolve-listener"
DATA = (
    "memsync/capture/prompt.txt",
    "memsync/evolve/prompt-detect.txt",
    "memsync/evolve/prompt-lesson.txt",
    "memsync/evolve/prompt-same.txt",
)

spec = importlib.util.spec_from_file_location("test_evolve_runner", RUNNER)
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)

RECORDER = """#!/bin/sh
printf '%s\\n' "$*" >> "$RECORD"
if [ "$1" = print ]; then
    case ",${FAKE_LOADED:-}," in *",${2##*/},"*) exit 0 ;; esac
    code=${FAKE_PRINT_EXIT:-113}
    if [ "$code" = 113 ]; then
        printf 'Could not find service "%s"\\n' "${2##*/}" >&2
    fi
    exit "$code"
fi
exit 0
"""


class AgentFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name).resolve()
        self.home = self.base / "home"
        self.home.mkdir()
        self.state = self.base / "state"
        self.state.mkdir()
        self.store = self.base / "store"
        (self.store / ".git").mkdir(parents=True)
        (self.state / "store.json").write_text(json.dumps({"path": str(self.store)}))
        self.tool = self.base / "tool"
        shutil.copytree(
            ROOT / "memsync",
            self.tool / "memsync",
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        # Fixtures do not depend on the other evolve tasks having landed.
        for rel in DATA:
            path = self.tool / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"fixture: {rel}\n")
        (self.tool / "memsync/__main__.py").write_text(
            "import json, os\n"
            "from pathlib import Path\n"
            "def main(argv):\n"
            "    state = Path(os.environ['MEMSYNC_STATE'])\n"
            "    (state / 'invocation.json').write_text(json.dumps({\n"
            "        'argv': argv, 'origin': __file__}))\n"
            "    raise SystemExit(int(os.environ.get('EVOLVE_EXIT', '0')))\n"
        )
        self.record = self.base / "calls"
        self.launchctl = self.base / "launchctl"
        self.launchctl.write_text(RECORDER)
        self.launchctl.chmod(0o755)
        self.plist = self.home / "Library/LaunchAgents" / f"{LABEL}.plist"
        self.env = {
            **os.environ,
            "HOME": str(self.home),
            "MEMSYNC_STATE": str(self.state),
            "SILEX_MEMORY_LAUNCHCTL": str(self.launchctl),
            "RECORD": str(self.record),
        }
        self.env.pop("MEMSYNC_LOCK_HELD", None)
        self.env.pop("FAKE_PRINT_EXIT", None)

    def tearDown(self):
        for dirpath, _dirs, filenames in os.walk(self.base):
            Path(dirpath).chmod(0o700)
            for name in filenames:
                (Path(dirpath) / name).chmod(0o600)
        self.tmp.cleanup()

    def install(self, *extra, role="scan", ok=True, env=None):
        proc = subprocess.run(
            [
                sys.executable, "-B", str(INSTALLER),
                "--role", role, "--repo", str(self.tool),
                "--state", str(self.state), "--interpreter", sys.executable,
                *extra,
            ],
            env={**self.env, **(env or {})},
            capture_output=True,
            text=True,
            timeout=60,
        )
        if ok:
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return proc

    def calls(self):
        return self.record.read_text().splitlines() if self.record.exists() else []

    def bundles(self):
        return sorted((self.state / "evolve/agent").glob("v-*"))

    def bundle(self):
        bundles = self.bundles()
        self.assertEqual(len(bundles), 1)
        return bundles[0]

    def run_bundle(self, bundle, **env):
        return subprocess.run(
            [
                sys.executable, "-I", "-B",
                str(bundle / "memsync/bin/evolve_run.py"), str(bundle),
            ],
            cwd=bundle,
            env={**self.env, **env},
            capture_output=True,
            text=True,
            timeout=60,
        )

    def fake_interpreter(self, code):
        path = self.base / f"python-check-{code}"
        path.write_text(
            "#!/bin/sh\n"
            'printf "%s\\n" "$*" > "$CHECK_RECORD"\n'
            "printf 'capture check fixture output\\n'\n"
            f"exit {code}\n"
        )
        path.chmod(0o755)
        self.env["CHECK_RECORD"] = str(self.base / "check-args")
        return str(path)


class AgentTest(AgentFixture):
    def test_install_modes_contents_calendar_and_noop(self):
        self.install()
        bundle = self.bundle()
        settings = json.loads((bundle / "settings.json").read_text())
        self.assertEqual(settings["repo"], str(self.store))
        self.assertEqual(settings["tool"], str(self.tool))
        self.assertEqual(settings["state"], str(self.state))
        self.assertEqual(settings["role"], "scan")
        self.assertEqual(settings["root"], str(bundle))
        files = {rel: (bundle / rel).read_bytes() for rel in settings["files"]}
        self.assertEqual(runner.bundle_digest(files, settings), settings["digest"])
        self.assertTrue(set(DATA).issubset(files))
        self.assertIn("memsync/bin/evolve_run.py", files)
        self.assertEqual(
            {p.relative_to(bundle).as_posix() for p in bundle.rglob("*") if p.is_file()},
            set(files) | {"settings.json"},
        )
        for dirpath, _dirs, filenames in os.walk(bundle):
            self.assertEqual(stat.S_IMODE(Path(dirpath).stat().st_mode), 0o500)
            for name in filenames:
                self.assertEqual(
                    stat.S_IMODE((Path(dirpath) / name).stat().st_mode), 0o400
                )
        data = plistlib.loads(self.plist.read_bytes())
        self.assertEqual(stat.S_IMODE(self.plist.stat().st_mode), 0o644)
        self.assertEqual(data["Label"], LABEL)
        self.assertEqual(data["StartCalendarInterval"], {"Hour": 9, "Minute": 0})
        self.assertNotIn("StartInterval", data)
        self.assertEqual(
            data["ProgramArguments"],
            [
                sys.executable, "-I", "-B",
                str(bundle / "memsync/bin/evolve_run.py"), str(bundle),
            ],
        )
        self.assertEqual(
            self.calls(),
            [
                f"print gui/{os.getuid()}/{LABEL}",
                f"print gui/{os.getuid()}/{LISTENER_LABEL}",
                f"bootout gui/{os.getuid()}/{LABEL}",
                f"bootstrap gui/{os.getuid()} {self.plist}",
            ],
        )
        before = len(self.calls())
        self.install()
        self.assertEqual([c for c in self.calls()[before:] if not c.startswith("print ")], [])
        self.assertEqual(self.bundles(), [bundle])

    def test_code_change_builds_new_bundle(self):
        self.install()
        old = self.bundle()
        with (self.tool / "memsync/__main__.py").open("a") as stream:
            stream.write("\n# changed code\n")
        self.install()
        self.assertEqual(len(self.bundles()), 2)
        new = next(path for path in self.bundles() if path != old)
        self.assertEqual(
            plistlib.loads(self.plist.read_bytes())["WorkingDirectory"], str(new)
        )
        self.assertEqual(len(self.calls()), 7)

    def test_host_check_failure_and_success(self):
        failing = self.fake_interpreter(1)
        proc = self.install("--interpreter", failing, role="host", ok=False)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("capture check fixture output", proc.stdout)
        self.assertIn(
            "evolve host role needs a working capture check; agent not installed",
            proc.stderr,
        )
        self.assertEqual(
            (self.base / "check-args").read_text().strip(),
            "-m memsync capture --check",
        )
        self.assertFalse(self.plist.exists())
        self.assertEqual(self.bundles(), [])
        self.assertEqual(self.calls(), [f"print gui/{os.getuid()}/{LABEL}", f"print gui/{os.getuid()}/{LISTENER_LABEL}"])
        passing = self.fake_interpreter(0)
        self.install("--interpreter", passing, role="host")
        self.assertTrue(self.plist.exists())
        settings = json.loads((self.bundle() / "settings.json").read_text())
        self.assertEqual(settings["role"], "host")

    def test_failed_host_check_preserves_existing_agent(self):
        self.install()
        original = self.plist.read_bytes()
        bundles = self.bundles()
        before = len(self.calls())
        self.install(
            "--interpreter", self.fake_interpreter(1), role="host", ok=False
        )
        self.assertEqual(self.plist.read_bytes(), original)
        self.assertEqual(self.bundles(), bundles)
        self.assertEqual([c for c in self.calls()[before:] if not c.startswith("print ")], [])

    def test_remove_deletes_plist_and_bundles_without_store(self):
        self.install()
        (self.state / "store.json").unlink()
        before = len(self.calls())
        self.install("--remove")
        self.assertFalse(self.plist.exists())
        self.assertFalse((self.state / "evolve/agent").exists())
        self.assertEqual(
            self.calls()[before:],
            [
                f"print gui/{os.getuid()}/{LISTENER_LABEL}",
                f"print gui/{os.getuid()}/{LISTENER_LABEL}",
                f"bootout gui/{os.getuid()}/{LABEL}",
                f"print gui/{os.getuid()}/{LABEL}",
            ],
        )

    def test_remove_preserves_loaded_job(self):
        self.install()
        self.env["FAKE_PRINT_EXIT"] = "0"
        proc = self.install("--remove", ok=False)
        self.assertEqual(proc.returncode, 1)
        self.assertTrue(self.plist.exists())
        self.assertEqual(len(self.bundles()), 1)

    def test_wrong_digest_is_refused_and_logged(self):
        self.install()
        bundle = self.bundle()
        path = bundle / "settings.json"
        settings = json.loads(path.read_text())
        settings["digest"] = "0" * 64
        path.chmod(0o600)
        path.write_text(json.dumps(settings))
        proc = self.run_bundle(bundle)
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("modified-bundle", proc.stderr)
        log = self.state / "evolve/agent.log"
        self.assertEqual(log.read_text().splitlines(), [runner.REFUSED])
        self.assertEqual(stat.S_IMODE(log.stat().st_mode), 0o600)
        self.assertFalse((self.state / "invocation.json").exists())

    def test_the_bundle_carries_every_file_its_code_reads_and_the_plist_sets_path(self):
        self.install()
        bundle = self.bundle()
        self.assertTrue((bundle / "memsync" / "config" / "memu_schema.json").is_file())
        proc = subprocess.run([sys.executable, "-I", "-B", "-c",
                               "import sys; sys.path.insert(0, sys.argv[1]); import memsync.index as i, memsync.evolve.signals as s; "
                               "print(i.SCHEMA_PATH.exists(), all((s.HERE / n).exists() for n in ('prompt-detect.txt', 'prompt-lesson.txt', 'prompt-same.txt')), i.__file__)",
                               str(bundle)], capture_output=True, text=True)
        self.assertTrue(proc.stdout.startswith("True True " + str(bundle)), proc.stdout + proc.stderr)
        self.assertIn("/usr/bin", plistlib.loads(self.plist.read_bytes())["EnvironmentVariables"]["PATH"])

    def test_a_changed_signed_setting_is_refused(self):
        self.install()
        bundle = self.bundle()
        path = bundle / "settings.json"
        settings = json.loads(path.read_text())
        settings["role"] = "host" if settings["role"] == "scan" else "scan"
        path.chmod(0o600)
        path.write_text(json.dumps(settings))
        proc = self.run_bundle(bundle)
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertFalse((self.state / "invocation.json").exists())

    def test_runner_uses_bundle_and_passes_exit_code(self):
        self.install()
        bundle = self.bundle()
        proc = self.run_bundle(bundle, EVOLVE_EXIT="0")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertEqual(proc.stderr, "")
        invocation = json.loads((self.state / "invocation.json").read_text())
        self.assertEqual(invocation["argv"][:2], ["evolve", "run"])
        self.assertIn(invocation["argv"][2:], ([], ["--weekly"]))
        self.assertEqual(
            Path(invocation["origin"]), bundle / "memsync/__main__.py"
        )
        proc = self.run_bundle(bundle, EVOLVE_EXIT="7")
        self.assertEqual(proc.returncode, 7, proc.stderr)
        self.assertIn(
            "FAIL exit=7",
            (self.state / "evolve/agent.log").read_text().splitlines()[-1],
        )
        self.assertEqual(list(bundle.rglob("__pycache__")), [])

    def test_unlisted_file_is_refused(self):
        self.install()
        bundle = self.bundle()
        bundle.chmod(0o700)
        (bundle / "extra.py").write_text("# unlisted\n")
        self.assertEqual(self.run_bundle(bundle).returncode, 2)

    def test_log_retention_and_permissions(self):
        log = self.state / "evolve/agent.log"
        log.parent.mkdir(parents=True)
        log.write_text("".join(f"line {i}\n" for i in range(1005)))
        log.chmod(0o644)
        runner.log(self.state, "new outcome")
        lines = log.read_text().splitlines()
        self.assertEqual(len(lines), 1000)
        self.assertEqual(lines[0], "line 6")
        self.assertEqual(lines[-1], "new outcome")
        self.assertEqual(stat.S_IMODE(log.stat().st_mode), 0o600)


class FakeReview:
    """The review installer's three entry points the listener needs, without a venv build or a pairing."""

    class InstallError(Exception):
        pass

    def __init__(self, python, paired=True):
        self.python, self.paired = Path(python), paired

    def paired_config(self, state_dir):
        if not self.paired:
            raise self.InstallError("config.json lacks app_id; run memsync review pair first")
        return {"app_id": "cli_x", "open_id": "ou_x", "repo": "/r"}

    def venv_python(self, repo, state_dir, interpreter):
        return self.python


class LarkListenerTest(AgentFixture):
    def setUp(self):
        super().setUp()
        spec = importlib.util.spec_from_file_location("test_evolve_installer", INSTALLER)
        self.installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.installer)
        self.check = self.fake_interpreter(0)
        self.listener = self.home / "Library/LaunchAgents" / f"{LISTENER_LABEL}.plist"
        self.review = FakeReview(self.check)

    def install_lark(self, review=None, **env):
        with mock.patch.dict(os.environ, {**self.env, **env}):
            return self.installer.install(self.tool, self.state, self.check, "host", self.home, str(self.launchctl),
                                          lark=True, review=review or self.review)

    def test_the_listener_runs_the_daily_bundle_in_listen_mode_with_the_review_python(self):
        result = self.install_lark()
        bundle = self.bundle()
        data = plistlib.loads(self.listener.read_bytes())
        self.assertEqual(data["Label"], LISTENER_LABEL)
        self.assertEqual(data["ProgramArguments"],
                         [self.check, "-I", "-B", str(bundle / "memsync/bin/evolve_run.py"), str(bundle), "listen"])
        self.assertEqual(data["WorkingDirectory"], str(bundle))
        self.assertTrue(data["KeepAlive"] and data["RunAtLoad"])
        self.assertEqual(data["ThrottleInterval"], 30)
        self.assertIn("/usr/bin", data["EnvironmentVariables"]["PATH"])
        self.assertEqual(stat.S_IMODE(self.listener.stat().st_mode), 0o644)
        self.assertIsNone(self.installer.footprint.plist_problem(self.listener, LISTENER_LABEL, self.state / "evolve/agent"))
        self.assertTrue(result["listener_changed"])
        self.assertIn(f"bootstrap gui/{os.getuid()} {self.listener}", self.calls())
        before = self.calls()
        self.assertFalse(self.install_lark(FAKE_LOADED=LISTENER_LABEL)["listener_changed"])
        self.assertEqual([c for c in self.calls()[len(before):] if not c.startswith("print ")], [])

    def test_a_listener_whose_bootstrap_failed_is_loaded_again_not_called_up_to_date(self):
        self.install_lark()
        before = len(self.calls())
        self.assertTrue(self.install_lark()["listener_changed"])
        self.assertIn(f"bootstrap gui/{os.getuid()} {self.listener}", self.calls()[before:])

    def test_lark_leaves_a_foreign_listener_alone(self):
        self.listener.parent.mkdir(parents=True, exist_ok=True)
        foreign = plistlib.dumps({"Label": LISTENER_LABEL, "ProgramArguments": ["/bin/sh", "-c", "true"]})
        self.listener.write_bytes(foreign)
        with self.assertRaisesRegex(self.installer.InstallError, "is not ours"):
            self.install_lark()
        self.listener.unlink()
        with self.assertRaisesRegex(self.installer.InstallError, "no plist of ours"):
            self.install_lark(FAKE_LOADED=LISTENER_LABEL)
        self.assertNotIn(f"bootout gui/{os.getuid()}/{LISTENER_LABEL}", self.calls())
        self.assertFalse(self.plist.exists())

    def test_a_same_label_plist_that_does_not_run_our_listener_is_left_alone(self):
        self.install_lark()
        ours = plistlib.loads(self.listener.read_bytes())
        elsewhere = self.home / "elsewhere.plist"
        elsewhere.write_bytes(plistlib.dumps(ours))
        for shape in ("daily mode", "other mode", "other bundle", "other working directory", "program override",
                      "symlink"):
            with self.subTest(shape):
                data = dict(ours, ProgramArguments=list(ours["ProgramArguments"]))
                if shape == "daily mode":
                    data["ProgramArguments"].pop()
                elif shape == "other mode":
                    data["ProgramArguments"][-1] = "run"
                elif shape == "other bundle":
                    data["ProgramArguments"][4] = str(self.home)
                elif shape == "other working directory":
                    data["WorkingDirectory"] = str(self.home)
                elif shape == "program override":
                    data["Program"] = "/bin/sh"
                self.listener.unlink()
                if shape == "symlink":
                    self.listener.symlink_to(elsewhere)
                else:
                    self.listener.write_bytes(plistlib.dumps(data))
                before = self.listener.read_bytes()
                calls = len(self.calls())
                with self.assertRaisesRegex(self.installer.InstallError, "is not ours"):
                    self.install_lark(FAKE_LOADED=LISTENER_LABEL)
                with mock.patch.dict(os.environ, {**self.env, "FAKE_LOADED": LISTENER_LABEL}), \
                        self.assertRaisesRegex(self.installer.InstallError, "is not ours"):
                    self.installer.remove(self.home, str(self.launchctl), self.state)
                self.assertEqual(self.listener.read_bytes(), before)
                self.assertNotIn(f"bootout gui/{os.getuid()}/{LISTENER_LABEL}", self.calls()[calls:])

    def test_a_changed_bundle_restarts_the_listener_on_it(self):
        self.install_lark()
        old = self.bundle()
        with (self.tool / "memsync/__main__.py").open("a") as stream:
            stream.write("\n# changed code\n")
        before = len(self.calls())
        self.install_lark()
        new = next(path for path in self.bundles() if path != old)
        self.assertEqual(plistlib.loads(self.listener.read_bytes())["WorkingDirectory"], str(new))
        self.assertIn(f"bootout gui/{os.getuid()}/{LISTENER_LABEL}", self.calls()[before:])
        self.assertIn(f"bootstrap gui/{os.getuid()} {self.listener}", self.calls()[before:])

    def test_lark_is_refused_for_a_scan_mac_unpaired_lark_or_a_review_agent(self):
        proc = self.install("--lark", ok=False)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("--lark needs --role host", proc.stderr)
        with self.assertRaisesRegex(self.installer.InstallError, "review pair"):
            self.install_lark(FakeReview(self.check, paired=False))
        review_plist = self.home / "Library/LaunchAgents" / "ai.opensilex.silex-memory.review-daily.plist"
        review_plist.parent.mkdir(parents=True, exist_ok=True)
        review_plist.write_text("x")
        with self.assertRaisesRegex(self.installer.InstallError, r"/memsync/bin/install_review_agents\.py --remove"):
            self.install_lark()
        review_plist.unlink()
        with self.assertRaisesRegex(self.installer.InstallError, "review agent"):
            self.install_lark(FAKE_LOADED="ai.opensilex.silex-memory.review-listener")
        self.assertFalse(self.plist.exists())
        self.assertFalse(self.listener.exists())
        self.assertEqual(self.bundles(), [])

    def test_a_review_venv_without_lark_oapi_is_refused(self):
        with self.assertRaisesRegex(self.installer.InstallError, "lark-oapi"):
            self.install_lark(FakeReview(self.fake_interpreter(1)))
        self.assertFalse(self.listener.exists())

    def test_a_reinstall_without_lark_removes_the_listener_and_says_so(self):
        self.install_lark()
        proc = self.install("--interpreter", self.check, role="host")
        self.assertFalse(self.listener.exists())
        self.assertTrue(self.plist.exists())
        self.assertIn("the next weekly card has no buttons", proc.stdout)
        self.assertIn(f"bootout gui/{os.getuid()}/{LISTENER_LABEL}", self.calls())

    def test_a_foreign_listener_plist_is_left_alone(self):
        self.listener.parent.mkdir(parents=True, exist_ok=True)
        self.listener.write_bytes(plistlib.dumps({"Label": LISTENER_LABEL, "ProgramArguments": ["/bin/sh", "-c", "true"]}))
        proc = self.install(ok=False)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("is not ours", proc.stderr)
        self.assertTrue(self.listener.exists())
        self.assertNotIn(f"bootout gui/{os.getuid()}/{LISTENER_LABEL}", self.calls())

    def test_a_foreign_daily_plist_is_left_alone(self):
        self.plist.parent.mkdir(parents=True, exist_ok=True)
        foreign = plistlib.dumps({"Label": LABEL, "ProgramArguments": ["/bin/sh", "-c", "true"]})
        self.plist.write_bytes(foreign)
        for role in ("scan", "host"):
            with self.subTest(role):
                proc = self.install(role=role, ok=False)
                self.assertEqual(proc.returncode, 1)
                self.assertIn("is not ours", proc.stderr)
        with self.assertRaisesRegex(self.installer.InstallError, "is not ours"):
            self.install_lark()
        self.assertEqual(self.plist.read_bytes(), foreign)
        self.assertFalse(any(c.startswith(("bootout", "bootstrap")) for c in self.calls()), self.calls())

    def test_remove_leaves_everything_when_the_daily_plist_has_a_program_override(self):
        self.install_lark()
        bundles = self.bundles()
        for key in ("Program", "BundleProgram"):
            with self.subTest(key):
                data = plistlib.loads(self.plist.read_bytes())
                data.pop("Program", None)
                data.pop("BundleProgram", None)
                data[key] = "/bin/sh"
                self.plist.write_bytes(plistlib.dumps(data))
                before, calls = self.plist.read_bytes(), len(self.calls())
                with mock.patch.dict(os.environ, {**self.env, "FAKE_LOADED": f"{LABEL},{LISTENER_LABEL}"}), \
                        self.assertRaisesRegex(self.installer.InstallError, "is not ours"):
                    self.installer.remove(self.home, str(self.launchctl), self.state)
                self.assertEqual(self.plist.read_bytes(), before)
                self.assertTrue(self.listener.exists())
                self.assertEqual(self.bundles(), bundles)
                self.assertFalse(any(c.startswith("bootout") for c in self.calls()[calls:]), self.calls()[calls:])

    def test_a_foreign_listener_stops_a_reinstall_before_the_daily_agent_changes(self):
        self.install()
        daily, bundles = self.plist.read_bytes(), self.bundles()
        self.listener.write_bytes(plistlib.dumps({"Label": LISTENER_LABEL, "ProgramArguments": ["/bin/sh", "-c", "true"]}))
        with (self.tool / "memsync/__main__.py").open("a") as stream:
            stream.write("\n# changed code\n")
        calls = len(self.calls())
        proc = self.install(ok=False)
        self.assertIn("is not ours", proc.stderr)
        self.assertEqual(self.plist.read_bytes(), daily)
        self.assertEqual(self.bundles(), bundles)
        self.assertFalse(any(c.startswith(("bootout", "bootstrap")) for c in self.calls()[calls:]), self.calls()[calls:])

    def test_a_daily_label_loaded_without_a_plist_is_left_alone(self):
        proc = self.install(ok=False, env={"FAKE_LOADED": LABEL})
        self.assertIn("no plist of ours", proc.stderr)
        self.assertFalse(self.plist.exists())
        self.assertFalse(any(c.startswith(("bootout", "bootstrap")) for c in self.calls()), self.calls())

    def test_remove_takes_both_jobs_then_the_bundles(self):
        self.install_lark()
        proc = self.install("--remove")
        self.assertFalse(self.listener.exists())
        self.assertFalse(self.plist.exists())
        self.assertFalse((self.state / "evolve/agent").exists())
        self.assertIn(str(self.listener), proc.stdout)

    def test_the_label_is_the_one_the_weekly_run_checks(self):
        from memsync.evolve import cardindex
        self.assertEqual(self.installer.LISTENER_LABEL, cardindex.LISTENER_LABEL)


class SetupForwardsLark(unittest.TestCase):
    """setup-machine.sh's evolve_step in a harness, with a fake installer and memsync that log their arguments."""

    def run_step(self, evolve, lark):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "repo/memsync/bin").mkdir(parents=True)
            (base / "repo/memsync/__init__.py").write_text("")
            logger = "import os, sys\nopen(os.environ['STEP_LOG'], 'a').write(' '.join(sys.argv[1:]) + '\\n')\n"
            (base / "repo/memsync/__main__.py").write_text(logger)
            (base / "repo/memsync/bin/install_evolve_agent.py").write_text(logger)
            text = (ROOT / "memsync/bin/setup-machine.sh").read_text()
            start = text.index("\nevolve_step() {") + 1
            harness = base / "harness.sh"
            harness.write_text("\n".join(["set -u", "say() { printf 'setup: %s\\n' \"$*\"; }",
                                           "die() { printf 'setup: %s\\n' \"$*\" >&2; exit 1; }",
                                           text[start:text.index("\n}\n", start) + 3], "EVOLVE_FAILED=0", "evolve_step", ""]))
            env = {"PATH": "/usr/bin:/bin", "ROOT": str(base / "repo"), "PY": sys.executable, "VENV": str(base / "venv"),
                   "EVOLVE": evolve, "LARK": lark, "STEP_LOG": str(base / "steps.log")}
            proc = subprocess.run(["/bin/bash", str(harness)], env=env, capture_output=True, text=True, timeout=60)
            steps = (base / "steps.log").read_text().splitlines() if (base / "steps.log").exists() else []
            return proc, steps

    def test_lark_reaches_the_installer_only_when_asked_and_only_for_the_host(self):
        proc, steps = self.run_step("host", "1")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(steps[0].endswith("--lark"), steps)
        proc, steps = self.run_step("host", "")
        self.assertNotIn("--lark", steps[0])
        proc, steps = self.run_step("scan", "1")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("--lark needs --evolve host", proc.stderr)
        self.assertEqual(steps, [])


class WeeklyTest(unittest.TestCase):
    def test_monday_or_a_digest_seven_days_old_is_weekly(self):
        last = datetime(2026, 11, 16, 9)
        self.assertTrue(runner.weekly(datetime(2026, 11, 16, 9), last))
        for day in range(17, 23):
            with self.subTest(day=day):
                self.assertFalse(runner.weekly(datetime(2026, 11, day, 9), last))
        self.assertTrue(runner.weekly(datetime(2026, 11, 24, 9), last))
        self.assertTrue(runner.weekly(datetime(2026, 11, 18, 9), None))


if __name__ == "__main__":
    unittest.main()
