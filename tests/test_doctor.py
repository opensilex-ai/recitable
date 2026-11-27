"""`memsync doctor`: T2 cases 1-22 from logs/2026-11-11_DOCTOR_PLAN.md, written from the Contract only.

Every case asserts something a user can see: stdout and stderr lines, exit codes, the record store, the current
manifest, the mirror directory, this state's temporary directories, and processes that are alive or gone. The hosts
are generated fakes (tests/doctorfix.py) that log what they were asked and answer from the fake memU, so no test
needs a model turn or the network.
"""

from __future__ import annotations

import fcntl
import os
import re
import signal
import subprocess
import time
import unittest

from clirepo import command_for
from doctorfix import DoctorRepo, alive, line_with
from memsync import EXIT_INVALID, EXIT_LOCKED

def supervisor_running(state) -> bool:
    listing = subprocess.run(["ps", "-axo", "command="], capture_output=True, text=True).stdout
    return any("doctor_host.py" in line and str(state) in line for line in listing.splitlines())


INDEX_LINE = re.compile(r"^PASS index: .*?(memory/silex-probe-doctor-[0-9a-f]{6}) @ uncommitted", re.M)
QUESTION = "doctor check word for run"


def cite_line(host: str) -> re.Pattern:
    return re.compile(rf"^PASS {host}: answer cites .*?(memory/silex-probe-doctor-[0-9a-f]{{6}}) @ uncommitted", re.M)


class DoctorTest(unittest.TestCase):
    def repo(self, records=None) -> DoctorRepo:
        return DoctorRepo(self, records)

    # -- case 1 --------------------------------------------------------------------------------------------------

    def test_case_1_without_yes_prints_the_plan_and_changes_nothing(self):
        d = self.repo()
        d.install_codex()
        manifest = (d.state / "current" / "manifest.json").read_bytes()
        records = sorted(path.name for path in (d.repo / "memory").iterdir())

        result = d.doctor()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("doctor will:", result.stdout)
        self.assertIn("memory/silex-probe-doctor-<nonce>", result.stdout)
        self.assertIn("Nothing was changed. Rerun with --yes to run the check.", result.stdout)
        self.assertIn("claude", result.stdout)
        self.assertIn("codex", result.stdout)
        self.assertEqual(d.events(), [], "a dry run must not start a host")
        self.assertEqual(sorted(path.name for path in (d.repo / "memory").iterdir()), records)
        self.assertEqual((d.state / "current" / "manifest.json").read_bytes(), manifest)
        self.assertFalse((d.state / "probe.lock").exists())

    # -- cases 2, 3, 4 -------------------------------------------------------------------------------------------

    def test_case_2_claude_happy_path(self):
        d = self.repo()
        d.spec(claude={"emit": ["word", "tag"]})

        result = d.doctor("--yes", "--host", "claude")

        out = result.stdout
        self.assertEqual(result.returncode, 0, out + result.stderr)
        index = INDEX_LINE.search(out)
        cited = cite_line("claude").search(out)
        self.assertIsNotNone(index, out)
        self.assertIsNotNone(cited, out)
        self.assertEqual(index.group(1), cited.group(1), "the indexed record and the cited one differ")
        self.assertIn("PASS claude: answer contains the check word", out)
        self.assertIn("PASS cleanup", out)
        self.assertIn("doctor: OK (1 host checked)", out)
        self.assertNotIn("FAIL", out)

        start = d.host_events("claude", "start")[0]
        expected = ["-p", "--no-session-persistence", "--tools", "Bash", "Skill",
                    "--allowedTools", "Skill", "Bash(memu-claude-code retrieve:*)"]
        self.assertEqual(start["argv"][:len(expected)], expected, start["argv"])
        self.assertIn(QUESTION, start["stdin"])
        self.assertNotIn(QUESTION, " ".join(start["argv"]), "the question must arrive on stdin, not as an argument")
        d.assert_clean()

    def test_case_3_codex_happy_path(self):
        d = self.repo()
        d.install_codex()
        d.spec(codex={"emit": ["word", "tag"], "output": "file"})

        result = d.doctor("--yes", "--host", "codex")

        out = result.stdout
        self.assertEqual(result.returncode, 0, out + result.stderr)
        index = INDEX_LINE.search(out)
        cited = cite_line("codex").search(out)
        self.assertIsNotNone(index, out)
        self.assertIsNotNone(cited, out)
        self.assertEqual(index.group(1), cited.group(1))
        self.assertIn("PASS codex: answer contains the check word", out)
        self.assertIn("PASS cleanup", out)
        self.assertIn("doctor: OK (1 host checked)", out)

        argv = d.host_events("codex", "start")[0]["argv"]
        self.assertEqual(argv[0], "exec", argv)
        self.assertIn("--ephemeral", argv)
        self.assertIn("--skip-git-repo-check", argv)
        self.assertEqual(argv[argv.index("-s") + 1], "read-only")
        workdir = argv[argv.index("-C") + 1]
        self.assertTrue(os.path.basename(workdir).startswith(f"memsync-doctor-{d.state_id()}-"), argv)
        self.assertFalse(os.path.exists(workdir), "the supervisor's directory outlived the run")
        self.assertTrue(argv[argv.index("-o") + 1].endswith("answer.txt"), argv)
        self.assertEqual(argv[-1], "-")
        self.assertNotIn(QUESTION, " ".join(argv))
        self.assertTrue(d.host_events("codex", "answer")[0]["path"].endswith("answer.txt"))
        d.assert_clean()

    def test_case_4_both_hosts(self):
        d = self.repo()
        d.install_codex()
        d.spec(claude={"emit": ["word", "tag"]}, codex={"emit": ["word", "tag"], "output": "file"})

        result = d.doctor("--yes")

        out = result.stdout
        self.assertEqual(result.returncode, 0, out + result.stderr)
        self.assertEqual(len(line_with(out, "PASS claude: answer contains the check word")), 1, out)
        self.assertEqual(len(line_with(out, "PASS codex: answer contains the check word")), 1, out)
        self.assertIsNotNone(cite_line("claude").search(out), out)
        self.assertIsNotNone(cite_line("codex").search(out), out)
        self.assertEqual(len(line_with(out, "PASS index")), 1, out)
        self.assertIn("doctor: OK (2 hosts checked)", out)
        d.assert_clean()

    # -- cases 5, 6 -----------------------------------------------------------------------------------------------

    def test_case_5_claude_answer_without_the_word_fails(self):
        d = self.repo()
        d.spec(claude={"emit": ["marker"]})

        result = d.doctor("--yes", "--host", "claude")

        out = result.stdout
        self.assertEqual(result.returncode, 1, out + result.stderr)
        self.assertTrue(line_with(out, "FAIL claude: answer contains the check word"), out)
        self.assertIn("PASS cleanup", out)
        self.assertNotIn(d.marker, out + result.stderr, "an answer must never be printed")
        d.assert_clean()

    def test_case_5_codex_answer_without_the_word_fails(self):
        d = self.repo()
        d.install_codex()
        d.spec(codex={"emit": ["marker"], "output": "file"})

        result = d.doctor("--yes", "--host", "codex")

        out = result.stdout
        self.assertEqual(result.returncode, 1, out + result.stderr)
        self.assertTrue(line_with(out, "FAIL codex: answer contains the check word"), out)
        self.assertIn("PASS cleanup", out)
        self.assertNotIn(d.marker, out + result.stderr, "an answer must never be printed")
        d.assert_clean()

    def test_case_6_word_without_the_tag_fails_the_cite_check(self):
        d = self.repo()
        d.spec(claude={"emit": ["word"]})

        result = d.doctor("--yes", "--host", "claude")

        out = result.stdout
        self.assertEqual(result.returncode, 1, out + result.stderr)
        self.assertTrue(line_with(out, "FAIL claude: answer cites"), out)
        self.assertIn("PASS claude: answer contains the check word", out)
        self.assertIn("PASS cleanup", out)
        d.assert_clean()

    # -- case 7 ---------------------------------------------------------------------------------------------------

    def test_case_7_host_exit_three_is_named(self):
        d = self.repo()
        d.spec(claude={"emit": ["word", "tag"], "exit": 3})

        result = d.doctor("--yes", "--host", "claude")

        out = result.stdout
        self.assertEqual(result.returncode, 1, out + result.stderr)
        failed = line_with(out, "FAIL claude:")
        self.assertTrue(any("3" in line for line in failed), out)
        self.assertNotIn("PASS claude: answer contains the check word", out)
        self.assertIn("PASS cleanup", out)
        d.assert_clean()

    def test_case_7_host_exit_124_is_not_reported_as_a_timeout(self):
        d = self.repo()
        d.spec(claude={"emit": ["word", "tag"], "exit": 124})

        result = d.doctor("--yes", "--host", "claude")

        out = result.stdout
        self.assertEqual(result.returncode, 1, out + result.stderr)
        failed = line_with(out, "FAIL claude:")
        self.assertTrue(any("124" in line for line in failed), out)
        self.assertFalse(any("timeout" in line.lower() for line in failed), out)
        self.assertIn("PASS cleanup", out)
        d.assert_clean()

    def test_case_7c_supervisor_killed_from_outside_leaves_nothing(self):
        d = self.repo()
        d.install_codex()
        d.spec(codex={"emit": ["marker", "word"], "output": "file", "grandchild": "sleep",
                      "after": "sleep", "after_seconds": 60})
        sleeper = d.sleeper()
        proc = d.popen("--yes", "--host", "codex")
        start = d.wait_for("codex", "start", proc)
        d.wait_for("codex", "answer", proc)
        grandchild = d.wait_for("codex", "grandchild", proc)["child"]
        supervisor = start["ppid"]
        listing = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True).stdout
        self.assertTrue(any(part.split()[0] == str(supervisor) and "doctor_host.py" in part
                            for part in listing.splitlines() if part.split()),
                        f"pid {supervisor} is not the doctor supervisor: {listing}")
        os.kill(supervisor, signal.SIGKILL)

        out, err = proc.communicate(timeout=120)

        self.assertEqual(proc.returncode, 1, out + err)
        failed = [line for line in out.splitlines() if line.startswith("FAIL codex:")]
        self.assertTrue(any("supervisor failed" in line and "-9" in line for line in failed), out)
        self.assertIn("PASS cleanup", out)
        d.wait_until(lambda: not alive(start["pid"]) and not alive(grandchild), 20,
                     "the codex host and its grandchild")
        self.assertTrue(alive(sleeper.pid), "an unrelated session's process was killed")
        self.assertEqual(d.temp_dirs(), [])
        self.assertEqual(d.marker_files(), [], "the answer survived on disk")
        self.assertNotIn(d.marker, out + err)
        d.assert_clean()

    def test_case_7b_large_answer_is_drained_and_checked(self):
        d = self.repo()
        d.spec(claude={"emit": ["word", "tag"], "big": 102400})

        result = d.doctor("--yes", "--host", "claude", "--timeout", "20")

        out = result.stdout
        self.assertEqual(result.returncode, 0, out + result.stderr)
        self.assertIn("PASS claude: answer contains the check word", out)
        self.assertIsNotNone(cite_line("claude").search(out), out)
        self.assertIn("PASS cleanup", out)
        d.assert_clean()

    # -- case 8 ---------------------------------------------------------------------------------------------------

    def test_case_8_timeout_ends_the_host_and_its_grandchild(self):
        d = self.repo()
        d.spec(claude={"retrieve": False, "emit": [], "grandchild": "sleep",
                       "after": "sleep", "after_seconds": 60})
        proc = d.popen("--yes", "--host", "claude", "--timeout", "2")
        start = d.wait_for("claude", "start", proc)
        grandchild = d.wait_for("claude", "grandchild", proc)["child"]

        out, err = proc.communicate(timeout=120)

        self.assertEqual(proc.returncode, 1, out + err)
        failed = [line for line in out.splitlines() if line.startswith("FAIL claude:")]
        self.assertTrue(any("timeout" in line.lower() for line in failed), out)
        self.assertIn("PASS cleanup", out)
        d.wait_until(lambda: not alive(start["pid"]) and not alive(grandchild), 20,
                     "the timed-out host and its grandchild")
        d.assert_clean()

    # -- case 10 --------------------------------------------------------------------------------------------------

    def test_case_10_leftover_record_and_mirror_are_removed(self):
        d = self.repo()
        key = "memory/silex-probe-doctor-aaaaaa"
        leftover = d.leftover_record()
        mirror = d.home / ".memu" / "memory" / "silex-probe-doctor-aaaaaa.md"
        self.assertTrue(leftover.exists() and mirror.exists())
        d.spec(claude={"emit": ["word", "tag"]})

        result = d.doctor("--yes", "--host", "claude")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"cleanup: removed leftover {key}", result.stdout)
        self.assertFalse(leftover.exists(), "the leftover record is still in the store")
        self.assertFalse(mirror.exists(), "the leftover mirror is still there")
        d.assert_clean()

    # -- case 11 --------------------------------------------------------------------------------------------------

    def test_case_11_probe_lock_held_elsewhere_exits_7(self):
        d = self.repo()
        d.spec(claude={"emit": ["word", "tag"]})
        handle = open(d.state / "probe.lock", "a")
        self.addCleanup(handle.close)
        fcntl.flock(handle, fcntl.LOCK_EX)

        result = d.doctor("--yes", "--host", "claude")

        self.assertEqual(result.returncode, EXIT_LOCKED, result.stdout + result.stderr)
        self.assertIn("another probe or doctor is running", result.stderr)
        self.assertEqual(d.canary_keys(), [])
        self.assertEqual(d.events(), [])
        self.assertEqual(d.temp_dirs(), [])

    # -- case 12, 13 ----------------------------------------------------------------------------------------------

    def test_case_12_no_host_available_exits_2_and_writes_nothing(self):
        d = self.repo()
        d.remove_host("claude")
        manifest = (d.state / "current" / "manifest.json").read_bytes()

        for args in ((), ("--yes",)):
            result = d.doctor(*args)
            out = result.stdout
            self.assertEqual(result.returncode, EXIT_INVALID, f"doctor {' '.join(args)}: {out}{result.stderr}")
            self.assertIn("doctor: no host to check", out)
            self.assertIn("SKIP claude: claude not found on PATH", out)
            self.assertTrue(line_with(out, "SKIP codex:"), out)
            self.assertFalse((d.state / "probe.lock").exists(), "a host-less run took the probe lock")
            self.assertEqual(d.canary_keys(), [])
            self.assertEqual((d.state / "current" / "manifest.json").read_bytes(), manifest)

    def test_case_13_codex_without_the_hook_is_skipped(self):
        d = self.repo()
        d.remove_host("claude")

        result = d.doctor("--host", "codex")

        out = result.stdout
        self.assertEqual(result.returncode, EXIT_INVALID, out + result.stderr)
        self.assertIn(f"SKIP codex: Codex found, but setup did not install the memory hook; run {command_for(d.repo)} setup", out)
        self.assertEqual(d.canary_keys(), [])
        self.assertFalse((d.state / "probe.lock").exists())

    # -- case 14 --------------------------------------------------------------------------------------------------

    def test_case_14_remember_works_while_a_host_runs(self):
        d = self.repo()
        d.spec(claude={"remember": True, "emit": ["word", "tag"]})

        result = d.doctor("--yes", "--host", "claude")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("PASS claude: answer contains the check word", result.stdout)
        remembered = d.host_events("claude", "remember")
        self.assertTrue(remembered, "the host never tried to remember")
        self.assertEqual(remembered[0]["code"], 0, remembered[0])
        self.assertTrue((d.repo / "memory" / "during-doctor.md").exists(),
                        "remember was blocked while a host ran")
        forgotten = d.r.memsync("forget", "memory/during-doctor")
        self.assertEqual(forgotten.returncode, 0, forgotten.stderr)
        d.assert_clean()

    # -- case 15 --------------------------------------------------------------------------------------------------

    def test_case_15_index_leg_failure_skips_the_hosts(self):
        d = self.repo()
        d.install_codex()
        d.env["MEMSYNC_MEMU"] = str(d.no_hit_memu())
        d.spec(claude={"emit": ["word", "tag"]}, codex={"emit": ["word", "tag"], "output": "file"})

        result = d.doctor("--yes")

        out = result.stdout
        self.assertEqual(result.returncode, 1, out + result.stderr)
        self.assertTrue(line_with(out, "FAIL index"), out)
        self.assertIn("SKIP claude: index leg failed", out)
        self.assertIn("SKIP codex: index leg failed", out)
        self.assertIn("PASS cleanup", out)
        self.assertEqual(d.events(), [], "a host ran although the index leg failed")
        d.assert_clean()

    # -- case 16 --------------------------------------------------------------------------------------------------

    def test_case_16_cleanup_rebuild_failure_and_the_next_run_repair(self):
        d = self.repo()
        control = d.base / "go"
        d.spec(claude={"wait_for": str(control), "emit": ["word", "tag"]})
        proc = d.popen("--yes", "--host", "claude")
        d.wait_for("claude", "start", proc)
        d.r.stop_endpoint()
        control.write_text("go")
        out, err = proc.communicate(timeout=180)

        self.assertEqual(proc.returncode, 1, out + err)
        failed = [line for line in out.splitlines() if line.startswith("FAIL cleanup:")]
        self.assertTrue(failed, out)
        self.assertIn(f"; rerun {command_for(d.repo)} doctor --yes", failed[0])
        self.assertEqual(d.canary_keys(), [])
        self.assertEqual([path.name for path in d.mirror_canaries()], [])
        leftover = [key for key in d.manifest_keys() if key.split("/")[-1].startswith("silex-probe-doctor-")]
        self.assertEqual(len(leftover), 1, d.manifest_keys())

        d.restart_endpoint()
        d.spec(claude={"emit": ["word", "tag"]})
        repaired = d.doctor("--yes", "--host", "claude")

        self.assertEqual(repaired.returncode, 0, repaired.stdout + repaired.stderr)
        self.assertIn(f"cleanup: removed leftover {leftover[0]}", repaired.stdout)
        self.assertIn("PASS cleanup", repaired.stdout)
        d.assert_clean()

    # -- case 17 --------------------------------------------------------------------------------------------------

    def test_case_17_sigterm_cleans_up_and_exits_143(self):
        d = self.repo()
        d.spec(claude={"emit": ["word", "tag"], "after": "sleep", "after_seconds": 60})
        proc = d.popen("--yes", "--host", "claude")
        start = d.wait_for("claude", "start", proc)
        proc.send_signal(signal.SIGTERM)

        out, err = proc.communicate(timeout=120)

        self.assertEqual(proc.returncode, 143, out + err)
        self.assertIn("PASS cleanup", out)
        self.assertEqual(d.canary_keys(), [])
        self.assertEqual([path.name for path in d.mirror_canaries()], [])
        self.assertEqual(d.temp_dirs(), [])
        d.wait_until(lambda: not alive(start["pid"]), 20, "the host process group")
        self.assertEqual([key for key in d.manifest_keys() if "silex-probe-doctor-" in key], [])
        d.assert_clean()

    # -- case 18, 19 ----------------------------------------------------------------------------------------------

    def test_case_18_sigkill_leaves_the_canary_and_the_next_run_removes_it(self):
        d = self.repo()
        d.spec(claude={"grandchild": "sleep", "trap_term": True, "emit": ["word", "tag"],
                       "after": "sleep", "after_seconds": 60})
        proc = d.popen("--yes", "--host", "claude")
        start = d.wait_for("claude", "start", proc)
        grandchild = d.wait_for("claude", "grandchild", proc)["child"]
        os.kill(proc.pid, signal.SIGKILL)
        proc.communicate(timeout=60)

        d.wait_until(lambda: not alive(start["pid"]) and not alive(grandchild), 20,
                     "the host and its grandchild after doctor was killed")
        self.assertTrue(d.host_events("claude", "end"), "the supervisor did not end the host with SIGTERM")
        canaries = d.canary_keys()
        self.assertEqual(len(canaries), 1, canaries)

        d.spec(claude={"emit": ["word", "tag"]})
        result = d.doctor("--yes", "--host", "claude")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"cleanup: removed leftover {canaries[0]}", result.stdout)
        self.assertIn("doctor: OK (1 host checked)", result.stdout)
        d.assert_clean()

    def test_case_19_sigkill_while_the_host_holds_the_answer_keeps_no_copy(self):
        d = self.repo()
        d.install_codex()
        d.spec(codex={"output": "file", "emit": ["marker"], "after": "sleep", "after_seconds": 60})
        proc = d.popen("--yes", "--host", "codex")
        start = d.wait_for("codex", "start", proc)
        d.wait_for("codex", "answer", proc)
        os.kill(proc.pid, signal.SIGKILL)
        out, err = proc.communicate(timeout=60)

        d.wait_until(lambda: not alive(start["pid"]), 20, "the codex host")
        d.wait_until(lambda: d.temp_dirs() == [], 20, "this state's temporary directories")
        self.assertEqual(d.marker_files(), [], "the answer survived on disk")
        self.assertNotIn(d.marker, out + err)

    def test_case_19_sigkill_before_reading_keeps_no_copy(self):
        d = self.repo()
        d.install_codex()
        d.spec(codex={"output": "file", "emit": ["marker"]})

        result = d.r.memsync("doctor", "--yes", "--host", "codex",
                             env={**d.env, "MEMSYNC_CRASH_AT": "doctor-before-read"}, timeout=180)

        self.assertEqual(result.returncode, 137, result.stdout + result.stderr)
        self.assertTrue(d.host_events("codex", "answer"), "the host never wrote its answer")
        d.wait_until(lambda: d.temp_dirs() == [], 20, "this state's temporary directories")
        self.assertEqual(d.marker_files(), [], "the answer survived on disk")
        self.assertNotIn(d.marker, result.stdout + result.stderr)

    def test_case_19b_sigkill_at_the_launch_boundary(self):
        d = self.repo()
        d.spec(claude={"grandchild": "sleep", "emit": ["word", "tag"],
                       "after": "sleep", "after_seconds": 60})

        result = d.r.memsync("doctor", "--yes", "--host", "claude",
                             env={**d.env, "MEMSYNC_CRASH_AT": "doctor-after-launch"}, timeout=180)

        self.assertEqual(result.returncode, 137, result.stdout + result.stderr)
        # The supervisor may end the host before it logs anything; wait for the supervisor, then for every host
        # process that did start.
        d.wait_until(lambda: not supervisor_running(d.state), 20, "the supervisor after doctor was killed at launch")
        pids = [e["pid"] for e in d.host_events("claude", "start")] + [e["child"] for e in d.host_events("claude", "grandchild")]
        d.wait_until(lambda: not any(alive(pid) for pid in pids), 20,
                     "the host and its grandchild after doctor was killed at launch")
        canaries = d.canary_keys()
        self.assertEqual(len(canaries), 1, canaries)
        d.spec(claude={"emit": ["word", "tag"]})
        repaired = d.doctor("--yes", "--host", "claude")
        self.assertEqual(repaired.returncode, 0, repaired.stdout + repaired.stderr)
        self.assertIn(f"cleanup: removed leftover {canaries[0]}", repaired.stdout)
        d.assert_clean()

    # -- case 20 --------------------------------------------------------------------------------------------------

    def test_case_20_grandchild_after_a_normal_exit_is_ended_and_noted(self):
        d = self.repo()
        d.spec(claude={"grandchild": "ignore-term", "emit": ["word", "tag"]})
        sleeper = d.sleeper()

        result = d.doctor("--yes", "--host", "claude")

        out = result.stdout
        self.assertEqual(result.returncode, 0, out + result.stderr)
        self.assertIn("PASS claude: answer contains the check word", out)
        self.assertIn("note claude: processes left by the host were ended", out)
        grandchild = d.host_events("claude", "grandchild")[0]["child"]
        d.wait_until(lambda: not alive(grandchild), 20, "the grandchild the host left behind")
        self.assertTrue(alive(sleeper.pid), "an unrelated session's process was killed")
        d.assert_clean()

    # -- case 21, 21a, 22 -----------------------------------------------------------------------------------------

    def test_case_21a_leftover_directory_of_this_state_is_removed(self):
        d = self.repo()
        state_id = d.state_id()
        self.assertNotEqual(state_id, "00000000")
        mine = d.tmpdir / f"memsync-doctor-{state_id}-x"
        mine.mkdir()
        other = d.tmpdir / "memsync-doctor-00000000-x"
        other.mkdir()
        d.spec(claude={"emit": ["word", "tag"]})

        result = d.doctor("--yes", "--host", "claude")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"cleanup: removed leftover directory {mine}", result.stdout)
        self.assertFalse(mine.exists())
        self.assertTrue(other.exists(), "another state's directory was removed")
        other.rmdir()
        d.assert_clean()

    def test_case_21_second_run_while_a_supervisor_ends_a_host_exits_7(self):
        d = self.repo()
        d.spec(claude={"ignore_term": True, "emit": ["word", "tag"],
                       "after": "sleep", "after_seconds": 60})
        first = d.popen("--yes", "--host", "claude")
        d.wait_for("claude", "start", first)
        os.kill(first.pid, signal.SIGKILL)
        first.communicate(timeout=60)
        canaries = d.canary_keys()
        self.assertEqual(len(canaries), 1, "the first run left no canary to clean up")

        second = d.doctor("--yes", "--host", "claude")

        self.assertEqual(second.returncode, EXIT_LOCKED, second.stdout + second.stderr)
        self.assertIn("another probe or doctor is running", second.stderr)
        self.assertEqual(d.canary_keys(), canaries, "the blocked run wrote to the store")

        d.wait_until(d.lock_free, 30, "the probe lock")
        d.spec(claude={"emit": ["word", "tag"]})
        third = d.doctor("--yes", "--host", "claude")
        self.assertEqual(third.returncode, 0, third.stdout + third.stderr)
        self.assertIn(f"cleanup: removed leftover {canaries[0]}", third.stdout)
        d.assert_clean()

    def test_case_22_second_sigterm_during_cleanup_is_ignored(self):
        d = self.repo()
        d.spec(claude={"ignore_term": True, "emit": ["word", "tag"],
                       "after": "sleep", "after_seconds": 60})
        proc = d.popen("--yes", "--host", "claude")
        d.wait_for("claude", "start", proc)
        proc.send_signal(signal.SIGTERM)
        time.sleep(0.5)
        proc.send_signal(signal.SIGTERM)

        out, err = proc.communicate(timeout=120)

        self.assertEqual(proc.returncode, 143, out + err)
        self.assertIn("PASS cleanup", out)
        self.assertEqual(d.canary_keys(), [])
        self.assertEqual(d.temp_dirs(), [])
        d.assert_clean()
