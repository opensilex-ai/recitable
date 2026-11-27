"""A3: how this install is classified, `memsync setup`, the pre-A3 runner path, and review commands that need lark_oapi."""

from __future__ import annotations

import fcntl
import json
import os
import shlex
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
from memsync.capture import state, status  # noqa: E402


def entry_point(prefix: Path, receipt: bool) -> str:
    """A venv-shaped prefix with an executable `memsync` beside a (never run) interpreter path."""
    (prefix / "bin").mkdir(parents=True)
    entry = prefix / "bin" / "memsync"
    entry.write_text("#!/bin/sh\n")
    entry.chmod(0o755)
    if receipt:
        (prefix / "uv-receipt.toml").write_text("[tool]\n")
    return str(prefix / "bin" / "python")


class HowInstalledTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_uv_tool_venv_is_an_entry(self):
        prefix = self.base / "tools" / "recitable"
        python = entry_point(prefix, receipt=True)
        self.assertEqual(memsync.how_installed(str(prefix), "/base", python), "entry")

    def test_a_venv_with_an_entry_point_but_no_receipt_is_other(self):
        prefix = self.base / "cache" / "env"
        python = entry_point(prefix, receipt=False)
        self.assertEqual(memsync.how_installed(str(prefix), "/base", python), "other")

    def test_a_non_executable_entry_is_not_an_entry_point(self):
        prefix = self.base / "tools" / "recitable"
        python = entry_point(prefix, receipt=True)
        (prefix / "bin" / "memsync").chmod(0o644)
        self.assertEqual(memsync.how_installed(str(prefix), "/base", python), "source")

    def test_no_venv_is_a_source_tree(self):
        prefix = self.base / "tools" / "recitable"
        python = entry_point(prefix, receipt=True)
        self.assertEqual(memsync.how_installed(str(prefix), str(prefix), python), "source")

    def test_a_venv_without_an_entry_point_is_a_source_tree(self):
        prefix = self.base / "venv"
        (prefix / "bin").mkdir(parents=True)
        (prefix / "uv-receipt.toml").write_text("[tool]\n")
        self.assertEqual(memsync.how_installed(str(prefix), "/base", str(prefix / "bin" / "python")), "source")


class CommandTest(unittest.TestCase):
    """`command()` in the three cases, each built from the same real receipt and executable `how_installed()` reads."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def command_as(self, prefix: Path, base_prefix: str, python: str) -> str:
        with mock.patch.object(sys, "prefix", str(prefix)), mock.patch.object(sys, "base_prefix", base_prefix), \
                mock.patch.object(sys, "executable", python):
            return memsync.command()

    def test_a_uv_tool_venv_is_its_absolute_entry_path(self):
        prefix = self.base / "tools" / "recitable"
        python = entry_point(prefix, receipt=True)
        self.assertEqual(self.command_as(prefix, "/base", python), shlex.quote(str(prefix / "bin" / "memsync")))

    def test_a_venv_that_may_not_last_is_bare_memsync(self):
        prefix = self.base / "cache" / "env"
        python = entry_point(prefix, receipt=False)
        self.assertEqual(self.command_as(prefix, "/base", python), "memsync")

    def test_a_source_tree_names_the_checkout_and_the_running_interpreter(self):
        prefix = self.base / "tools" / "recitable"
        python = entry_point(prefix, receipt=True)
        self.assertEqual(self.command_as(prefix, str(prefix), python),
                         f"cd {shlex.quote(str(memsync.TOOL))} && {shlex.quote(python)} -m memsync")


class SetupCommandTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "silex"
        self.env = mock.patch.dict(os.environ, {"MEMSYNC_STATE": str(self.state)})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_setup_takes_no_lock_so_the_commands_its_script_runs_can(self):
        self.assertIs(cli.COMMANDS["setup"][1], False)
        seen = {}

        def script(argv, env):
            self.state.mkdir(parents=True, exist_ok=True)
            with open(self.state / "memsync.lock", "a") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(handle, fcntl.LOCK_UN)
            seen.update(argv=argv, python=env["MEMSYNC_PYTHON"])
            return subprocess.CompletedProcess(argv, 0)

        with mock.patch.object(memsync, "how_installed", return_value="entry"), \
                mock.patch.object(cli.subprocess, "run", side_effect=script):
            code = cli.main(["setup", "--capture", "--store", "/s"])
        self.assertEqual(code, 0)
        self.assertEqual(seen["argv"], ["/bin/bash", str(memsync.PACKAGE / "bin" / "setup-machine.sh"),
                                        "--capture", "--store", "/s"])
        self.assertEqual(seen["python"], sys.executable)

    def test_relative_store_paths_are_resolved_against_the_callers_directory(self):
        caller = Path(self.tmp.name) / "caller"
        (caller / "bare.git").mkdir(parents=True)
        seen = {}
        cwd = os.getcwd()
        os.chdir(caller)
        try:
            with mock.patch.object(memsync, "how_installed", return_value="entry"), \
                    mock.patch.object(cli.subprocess, "run",
                                      side_effect=lambda argv, env: seen.setdefault("argv", argv) and
                                      subprocess.CompletedProcess(argv, 0)):
                cli.main(["setup", "--store", "records", "--store-remote", "bare.git"])
                remote_url = cli.main(["setup", "--store-remote", "https://example.com/r.git"])
        finally:
            os.chdir(cwd)
        self.assertEqual(seen["argv"][2:], ["--store", str(caller.resolve() / "records"),
                                            "--store-remote", str(caller.resolve() / "bare.git")])
        self.assertEqual(remote_url, 0)

    def test_setup_refuses_an_environment_that_may_not_last(self):
        with mock.patch.object(memsync, "how_installed", return_value="other"), \
                mock.patch.object(cli.subprocess, "run") as run:
            code = cli.main(["setup"])
        self.assertEqual(code, 2)
        run.assert_not_called()


class RunnerPathTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "capture"
        self.bundle = self.root / "agent" / "v-abc"
        self.bundle.mkdir(parents=True)
        (self.bundle / "settings.json").write_text(json.dumps({"interpreter": "/usr/bin/python3"}))

    def tearDown(self):
        self.tmp.cleanup()

    def plist(self, runner: Path) -> dict:
        return {"ProgramArguments": ["/usr/bin/python3", "-I", "-B", str(runner), "--quiet"]}

    def test_the_current_and_the_pre_a3_runner_paths_are_recognized(self):
        for runner_dir in (state.RUNNER_DIR, state.LEGACY_RUNNER_DIR):
            with self.subTest(runner_dir=str(runner_dir)):
                self.assertEqual(status.plist_bundle(self.plist(self.bundle / runner_dir / "capture_run.py"), self.root),
                                 self.bundle)

    def test_any_other_runner_path_is_not(self):
        for rel in ("capture_run.py", "memsync/capture_run.py", "memsync/bin/x/capture_run.py", "lib/capture_run.py",
                    "memsync/bin/review_run.py"):
            with self.subTest(rel=rel):
                self.assertIsNone(status.plist_bundle(self.plist(self.bundle / rel), self.root))


class ReviewVenvTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "silex"
        (self.state / "review").mkdir(parents=True)
        self.env = mock.patch.dict(os.environ, {"MEMSYNC_STATE": str(self.state)})
        self.env.start()
        os.environ.pop("MEMSYNC_REVIEW_VENV", None)
        self.cwd = os.getcwd()

    def tearDown(self):
        os.chdir(self.cwd)
        self.env.stop()
        self.tmp.cleanup()

    def config(self, **values):
        (self.state / "review" / "config.json").write_text(json.dumps(values))

    def run_review(self, argv: list[str]):
        venv_python = str(Path(self.tmp.name) / "review-venv" / "bin" / "python")
        built = subprocess.CompletedProcess([], 0, stdout=f"{venv_python}\n", stderr="")
        with mock.patch.object(cli, "lark_importable", return_value=False), \
                mock.patch.object(cli.subprocess, "run", return_value=built) as run, \
                mock.patch.object(cli.os, "execv", side_effect=SystemExit(99)) as execv, \
                mock.patch.object(cli, "memu_binary", return_value="/memu-venv/bin/memu"):
            try:
                code = cli.main(argv)
            except SystemExit as stop:
                code = stop.code
        return code, run, execv, venv_python

    def test_paths_that_need_lark_rerun_themselves_in_the_review_venv(self):
        cases = [(["review", "pair"], {}), (["review", "listen"], {"repo": "/s"}),
                 (["review", "run", "--channel", "lark"], {}), (["review", "run"], {"channel": "lark"})]
        for argv, config in cases:
            with self.subTest(argv=argv, config=config):
                os.environ.pop("MEMSYNC_REVIEW_VENV", None)
                self.config(**config)
                code, run, execv, venv_python = self.run_review(argv)
                self.assertEqual(code, 99)
                self.assertIn("--venv-only", run.call_args.args[0])
                execv.assert_called_once_with(venv_python, [venv_python, "-I", "-c", cli.REVIEW_BOOTSTRAP,
                                                            str(memsync.TOOL), *argv])
                self.assertEqual(os.environ["MEMSYNC_REVIEW_VENV"], "1")
                self.assertEqual(os.getcwd(), self.cwd)

    def test_the_terminal_channel_and_login_stay_here(self):
        self.assertFalse(cli.needs_lark("run", mock.Mock(channel="terminal"), {"channel": "lark"}))
        self.assertFalse(cli.needs_lark("run", mock.Mock(channel=None), {}))
        self.assertFalse(cli.needs_lark("login", mock.Mock(), {"channel": "lark"}))

    def test_the_bootstrap_keeps_the_callers_directory_for_relative_paths(self):
        caller = Path(self.tmp.name) / "caller"
        (caller / "state").mkdir(parents=True)
        (caller / "settings.json").write_text("{}")
        probe = ("import os, sys; from memsync import __main__ as m; "
                 "m.main = lambda argv: print(os.getcwd(), os.path.isfile(argv[-1]), os.environ['MEMSYNC_STATE'], "
                 "os.path.isdir(os.environ['MEMSYNC_STATE']), m.TOOL) or 0")
        bootstrap = cli.REVIEW_BOOTSTRAP.replace("from memsync.__main__ import main; sys.exit(main(sys.argv[1:]))",
                                                 probe + "; sys.exit(m.main(sys.argv[1:]))")
        proc = subprocess.run([sys.executable, "-I", "-c", bootstrap, str(memsync.TOOL), "review", "run", "--settings",
                               "settings.json"], cwd=caller, env={**os.environ, "MEMSYNC_STATE": "state"},
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.stdout.split(), [str(caller.resolve()), "True", "state", "True", str(memsync.TOOL)],
                         proc.stderr)

    def test_a_second_failure_inside_the_review_venv_stops_instead_of_looping(self):
        self.config()
        os.environ["MEMSYNC_REVIEW_VENV"] = "1"
        code, run, execv, _ = self.run_review(["review", "pair"])
        self.assertEqual(code, 1)
        run.assert_not_called()
        execv.assert_not_called()


if __name__ == "__main__":
    unittest.main()
