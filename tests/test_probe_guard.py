"""Reserved silex-probe-* records never reach Git (I7), and probes serialize on probes/with_probe_lock.py."""

import contextlib
import os
import socket
import subprocess
import sys
import time
import unittest
from pathlib import Path

from clirepo import ROOT, CliRepo, command_for, doc
from memsync import EXIT_INVALID, MemsyncError, gitsync, records

PROBE_LOCK = ROOT / "probes" / "with_probe_lock.py"


def git_wrapper(directory: Path, log: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    wrapper = directory / "git"
    wrapper.write_text(f'#!/bin/sh\necho "$*" >> {str(log)!r}\nexec /usr/bin/git "$@"\n')
    wrapper.chmod(0o755)
    return wrapper


class PublishRefusalTest(unittest.TestCase):
    def setUp(self):
        self.r = CliRepo(remote=True)
        self.addCleanup(self.r.close)
        self.log = self.r.base / "git-calls.log"
        git_wrapper(self.r.base / "shims", self.log)
        self.r.env["PATH"] = f"{self.r.base / 'shims'}:{self.r.env['PATH']}"

    def git_calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def test_publish_yes_refuses_before_staging_naming_the_record_and_the_forget_command(self):
        self.r.write("silex-probe-smoke-1", doc(description="Probe", body="Tamarind."))
        head = self.r.git("rev-parse", "HEAD").stdout
        self.log.unlink(missing_ok=True)
        result = self.r.memsync("publish", "--yes")
        self.assertEqual(result.returncode, EXIT_INVALID, result.stderr)
        self.assertIn("memory/silex-probe-smoke-1", result.stderr)
        self.assertIn(f"{command_for(self.r.repo)} forget memory/silex-probe-smoke-1", result.stderr)
        self.assertEqual(self.r.git("diff", "--cached", "--name-only").stdout, "")
        self.assertEqual(self.r.git("rev-parse", "HEAD").stdout, head)
        self.assertFalse(any(call.startswith("add ") or " add " in call for call in self.git_calls()), self.git_calls())

    def test_publish_without_yes_refuses_too(self):
        self.r.write("silex-probe-canary-2", doc(description="Probe", body="Reply only CANARY."))
        result = self.r.memsync("publish")
        self.assertEqual(result.returncode, EXIT_INVALID, result.stderr)
        self.assertIn("memory/silex-probe-canary-2", result.stderr)
        self.assertNotIn("review only", result.stdout)

    def test_record_left_by_a_killed_probe_still_refuses(self):
        probe = subprocess.Popen([sys.executable, "-m", "memsync", "remember", "memory/silex-probe-smoke-9", "--description", "Probe", "--source", "probe"], cwd=self.r.repo, env=self.r.env, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        probe.communicate(b"Tamarind.")
        self.assertEqual(probe.returncode, 0)
        self.assertTrue((self.r.repo / "memory" / "silex-probe-smoke-9.md").exists())
        result = self.r.memsync("publish", "--yes")
        self.assertEqual(result.returncode, EXIT_INVALID)
        self.assertIn("memory/silex-probe-smoke-9", result.stderr)

    def test_skill_track_probe_is_refused_as_well(self):
        self.r.write("silex-probe-x", doc(description="Probe skill", body="# body"), track="skill")
        result = self.r.memsync("publish", "--yes")
        self.assertEqual(result.returncode, EXIT_INVALID)
        self.assertIn("skill/silex-probe-x", result.stderr)


class CheckpointTest(unittest.TestCase):
    """The refusal runs on the same scan whose result decides what may be staged."""

    def setUp(self):
        self.r = CliRepo(remote=True)
        self.addCleanup(self.r.close)
        self.saved = dict(os.environ)
        os.environ.clear()
        os.environ.update(self.r.env)
        self.addCleanup(self.restore)

    def restore(self):
        os.environ.clear()
        os.environ.update(self.saved)

    def inject_at(self, point):
        def checkpoint(name):
            if name == point:
                self.r.write("silex-probe-late", doc(description="Probe", body="Late."))

        return checkpoint

    def test_probe_created_before_the_scan_is_refused_with_nothing_staged(self):
        self.r.write("tea", doc(description="Tea", body="Oolong."))
        with self.assertRaises(MemsyncError) as caught:
            gitsync.publish(self.r.repo, True, "host", checkpoint=self.inject_at("cleared"))
        self.assertEqual(caught.exception.code, EXIT_INVALID)
        self.assertIn("memory/silex-probe-late", str(caught.exception))
        self.assertEqual(self.r.git("diff", "--cached", "--name-only").stdout, "")
        self.assertEqual(self.r.git("log", "--oneline").stdout.count("\n"), 1)

    def test_control_without_the_guard_stages_and_commits_the_probe(self):
        self.r.write("tea", doc(description="Tea", body="Oolong."))
        original = gitsync.refuse_probes
        gitsync.refuse_probes = lambda entries: None
        try:
            gitsync.publish(self.r.repo, True, "host", checkpoint=self.inject_at("cleared"))
        finally:
            gitsync.refuse_probes = original
        self.assertIn("memory/silex-probe-late.md", self.r.git("show", "--name-only", "--format=", "HEAD").stdout)

    def test_probe_created_after_the_scan_is_not_staged_and_publish_succeeds(self):
        """A staging-snapshot check, not a refusal: a record scan did not see is never staged."""
        self.r.write("tea", doc(description="Tea", body="Oolong."))
        summary = gitsync.publish(self.r.repo, True, "host", checkpoint=self.inject_at("scanned"))
        self.assertIn("committed memory/tea", summary)
        shown = self.r.git("show", "--name-only", "--format=", "HEAD").stdout
        self.assertIn("memory/tea.md", shown)
        self.assertNotIn("silex-probe-late", shown)
        self.assertTrue((self.r.repo / "memory" / "silex-probe-late.md").exists())
        self.assertEqual(self.r.git("diff", "--cached", "--name-only").stdout, "")


class ProbeLockTest(unittest.TestCase):
    def test_second_probe_waits_for_the_first(self):
        r = CliRepo(rebuild=False)
        self.addCleanup(r.close)
        env = {**r.env, "MEMSYNC_STATE": str(r.state)}
        marker = r.base / "second-ran"
        first = subprocess.Popen([sys.executable, str(PROBE_LOCK), "/bin/sh", "-c", "sleep 1.5"], env=env)
        time.sleep(0.3)
        second = subprocess.Popen([sys.executable, str(PROBE_LOCK), "/bin/sh", "-c", f"touch {marker}"], env=env)
        time.sleep(0.6)
        self.assertFalse(marker.exists(), "the second probe ran while the first held the lock")
        self.assertIsNone(first.poll())
        self.assertEqual(first.wait(timeout=10), 0)
        self.assertEqual(second.wait(timeout=10), 0)
        self.assertTrue(marker.exists())
        self.assertTrue((r.state / "probe.lock").exists())

    def test_killing_only_the_wrapper_keeps_the_lock_until_the_probe_command_exits(self):
        r = CliRepo(rebuild=False)
        self.addCleanup(r.close)
        env = {**r.env, "MEMSYNC_STATE": str(r.state)}
        pidfile, marker = r.base / "probe.pid", r.base / "second-ran"
        wrapper = subprocess.Popen([sys.executable, str(PROBE_LOCK), "/bin/sh", "-c", f"echo $$ > {pidfile}; exec sleep 3"], env=env)
        deadline = time.monotonic() + 10
        while not (pidfile.exists() and pidfile.read_text().strip()) and time.monotonic() < deadline:
            time.sleep(0.05)
        probe = int(pidfile.read_text())
        wrapper.kill()
        wrapper.wait()
        os.kill(probe, 0)
        second = subprocess.Popen([sys.executable, str(PROBE_LOCK), "/bin/sh", "-c", f"touch {marker}"], env=env)
        self.addCleanup(second.kill)
        time.sleep(1)
        os.kill(probe, 0)
        self.assertFalse(marker.exists(), "a second probe ran while the first probe's command still held the lock")
        self.assertEqual(second.wait(timeout=10), 0)
        self.assertTrue(marker.exists())

    def test_ctrl_c_lets_the_probe_commands_cleanup_trap_finish(self):
        r = CliRepo(rebuild=False)
        self.addCleanup(r.close)
        ready, cleaned = r.base / "ready", r.base / "cleaned"
        script = f'trap "sleep 1; touch {cleaned}; exit 130" INT; touch {ready}; while :; do sleep 0.1; done'
        wrapper = subprocess.Popen(
            [sys.executable, str(PROBE_LOCK), "/bin/bash", "-c", script],
            env={**r.env, "MEMSYNC_STATE": str(r.state)},
            start_new_session=True,
        )
        self.addCleanup(lambda: wrapper.poll() is None and os.killpg(wrapper.pid, 9))
        deadline = time.monotonic() + 10
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        os.killpg(wrapper.pid, 2)
        self.assertEqual(wrapper.wait(timeout=10), 130)
        self.assertTrue(cleaned.exists(), "the wrapper killed the probe before its cleanup trap finished")

    def test_a_second_ctrl_c_within_five_seconds_stops_a_probe_whose_cleanup_hangs(self):
        r = CliRepo(rebuild=False)
        self.addCleanup(r.close)
        ready, pidfile = r.base / "ready", r.base / "probe.pid"
        script = f"""trap 'trap "" INT TERM; sleep 60; exit 130' INT; echo $$ > {pidfile}; touch {ready}; while :; do sleep 0.1; done"""
        wrapper = subprocess.Popen(
            [sys.executable, str(PROBE_LOCK), "/bin/bash", "-c", script],
            env={**r.env, "MEMSYNC_STATE": str(r.state)},
            start_new_session=True,
        )
        def kill_group():
            with contextlib.suppress(ProcessLookupError):
                os.killpg(wrapper.pid, 9)
        self.addCleanup(kill_group)
        deadline = time.monotonic() + 10
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        os.killpg(wrapper.pid, 2)
        time.sleep(1)
        os.killpg(wrapper.pid, 2)
        self.assertEqual(wrapper.wait(timeout=20), 130)
        with self.assertRaises(ProcessLookupError):
            os.kill(int(pidfile.read_text()), 0)

    def test_exit_status_is_the_commands(self):
        r = CliRepo(rebuild=False)
        self.addCleanup(r.close)
        proc = subprocess.run([sys.executable, str(PROBE_LOCK), "/bin/sh", "-c", "exit 7"], env={**r.env, "MEMSYNC_STATE": str(r.state)})
        self.assertEqual(proc.returncode, 7)


if __name__ == "__main__":
    unittest.main()
