import fcntl
import json
import os
import stat
import subprocess
import sys
import time
import unittest
from pathlib import Path

from clirepo import CliRepo, doc
from memsync import EXIT_CONFLICT, EXIT_INVALID, EXIT_LOCKED

DRIVER = Path(__file__).resolve().parent / "capture_driver.py"
OLD = time.time() - 3600
SESSION = "11111111-1111-1111-1111-111111111111"
CODEX_SESSION = "22222222-2222-2222-2222-222222222222"


def claude_lines(turns, session=SESSION):
    out = []
    for role, text in turns:
        out.append(json.dumps({"type": role, "isMeta": False, "isSidechain": False, "entrypoint": "cli", "sessionId": session,
                               "timestamp": "2026-11-01T10:00:00.000Z", "uuid": f"u{len(out)}", "cwd": "/tmp/x",
                               "message": {"role": role, "content": text if role == "user" else [{"type": "text", "text": text}]}}))
    return "".join(line + "\n" for line in out)


def codex_lines(turns, session=CODEX_SESSION):
    out = [json.dumps({"timestamp": "2026-11-01T10:00:00.000Z", "type": "session_meta",
                       "payload": {"id": session, "source": "cli", "originator": "codex-tui", "cwd": "/tmp/x"}})]
    for role, text in turns:
        kind = "input_text" if role == "user" else "output_text"
        out.append(json.dumps({"timestamp": "2026-11-01T10:00:00.000Z", "type": "response_item",
                               "payload": {"type": "message", "role": role, "content": [{"type": kind, "text": text}]}}))
    return "".join(line + "\n" for line in out)


def fact(name, description="A preference", body=None):
    return f"FACT:{name}|{description}|{body or name.replace('-', ' ')}"


class CaptureCliTest(unittest.TestCase):
    def setUp(self):
        self.r = CliRepo(records={})
        self.calls = self.r.base / "calls.jsonl"
        self.cap_root = self.r.state / "capture"

    def tearDown(self):
        self.r.close()

    def claude(self, turns, name=SESSION, mtime=OLD, project="-tmp-x"):
        path = self.r.home / ".claude" / "projects" / project / f"{name}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(claude_lines(turns, name))
        os.utime(path, (mtime, mtime))
        return path

    def codex(self, turns, session=CODEX_SESSION, mtime=OLD):
        path = self.r.home / ".codex" / "sessions" / "2026" / "11" / "01" / f"rollout-2026-11-01T10-00-00-{session}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(codex_lines(turns, session))
        os.utime(path, (mtime, mtime))
        return path

    def run_driver(self, *args, crash=None, env=None, timeout=120):
        extra = {"CAPTURE_FAKE_CALLS": str(self.calls), **(env or {})}
        if crash:
            extra["MEMSYNC_CRASH_AT"] = crash
        return subprocess.run([sys.executable, str(DRIVER), *args], cwd=self.r.repo, env={**self.r.env, **extra},
                              capture_output=True, text=True, timeout=timeout)

    def capture(self, *args, crash=None, env=None):
        return self.run_driver("capture", *args, crash=crash, env=env)

    def inbox(self, *args, crash=None):
        return self.run_driver("inbox", *args, crash=crash)

    def candidates(self) -> dict[str, dict]:
        folder = self.cap_root / "candidates"
        return {p.stem: json.loads(p.read_text()) for p in sorted(folder.glob("*.json"))} if folder.exists() else {}

    def by_name(self, name) -> str:
        return next(cid for cid, c in self.candidates().items() if c["name"] == name)

    def call_count(self) -> int:
        return len(self.calls.read_text().splitlines()) if self.calls.exists() else 0

    def asked_texts(self) -> list[str]:
        return [json.loads(line)["text"] for line in self.calls.read_text().splitlines()] if self.calls.exists() else []

    def ok(self, proc, code=0):
        self.assertEqual(proc.returncode, code, proc.stdout + proc.stderr)
        return proc

    # the run

    def test_capture_proposes_from_both_hosts_and_the_inbox_lists_them(self):
        self.claude([("user", fact("prefers-small-commits")), ("assistant", "Noted.")])
        self.codex([("user", fact("uses-uv")), ("assistant", "Fine.")])
        self.ok(self.capture())
        names = sorted(c["name"] for c in self.candidates().values())
        self.assertEqual(names, ["prefers-small-commits", "uses-uv"])
        counts = json.loads((self.cap_root / "last-run.json").read_text())["counts"]
        self.assertEqual((counts["new_snapshots"], counts["projected_turns"]), (2, 4))
        sources = sorted(c["source"] for c in self.candidates().values())
        self.assertEqual(sources, ["capture claude 2026-11-01", "capture codex 2026-11-01"])
        listing = self.ok(self.inbox()).stdout
        self.assertIn("memory/prefers-small-commits", listing)
        self.assertIn("memory/uses-uv", listing)
        before = self.call_count()
        self.ok(self.capture())
        self.assertEqual(self.call_count(), before, "a second run asked the model again about finished snapshots")

    def test_each_result_names_the_model_digest_and_prompt_that_produced_it(self):
        import hashlib

        self.claude([("user", fact("likes-tea"))])
        self.ok(self.capture())
        prompt = hashlib.sha256((self.r.repo / "memsync" / "capture" / "prompt.txt").read_bytes()).hexdigest()
        results = [json.loads(p.read_text()) for p in (self.cap_root / "snapshots").glob("*/*/result-*.json")]
        self.assertTrue(results)
        for result in results:
            self.assertEqual((result["model"], result["model_digest"], result["prompt_sha256"]), ("qwen2.5:14b", "d" * 64, prompt))

    def test_a_session_still_being_written_is_not_read(self):
        self.claude([("user", fact("busy"))], mtime=time.time())
        self.ok(self.capture())
        self.assertEqual(self.candidates(), {})
        self.assertEqual(self.call_count(), 0)

    def test_each_crash_point_resumes_without_a_second_model_call_or_a_duplicate(self):
        for point in ("after-snapshot", "after-result", "after-candidate", "after-cursor"):
            with self.subTest(point=point):
                self.tearDown()
                self.setUp()
                self.claude([("user", fact("likes-tea")), ("assistant", "ok"), ("user", fact("likes-jazz"))])
                crashed = self.capture(crash=point)
                self.assertEqual(crashed.returncode, 137, crashed.stdout + crashed.stderr)
                self.ok(self.capture())
                self.ok(self.capture())
                names = sorted(c["name"] for c in self.candidates().values())
                self.assertEqual(names, ["likes-jazz", "likes-tea"])
                bodies = sorted(c["body"] for c in self.candidates().values())
                self.assertEqual(bodies, ["likes jazz", "likes tea"], "a reworded second answer became a candidate")
                self.assertEqual(self.call_count(), 1)

    def test_a_crashed_snapshot_completes_from_its_inputs_whatever_the_transcript_did_since(self):
        for change in ("appended", "rewritten", "aged", "deleted", "model"):
            with self.subTest(change=change):
                self.tearDown()
                self.setUp()
                path = self.claude([("user", fact("first-fact"))])
                self.assertEqual(self.capture(crash="after-snapshot").returncode, 137)
                env = None
                if change == "appended":
                    with path.open("a") as handle:
                        handle.write(claude_lines([("user", fact("second-fact"))]))
                    os.utime(path, (OLD, OLD))
                elif change == "rewritten":
                    path.write_text(claude_lines([("user", fact("other-fact"))]))
                    os.utime(path, (OLD, OLD))
                elif change == "aged":
                    old = time.time() - 30 * 86400
                    os.utime(path, (old, old))
                elif change == "deleted":
                    path.unlink()
                else:
                    env = {"CAPTURE_FAKE_DIGEST": "e" * 64}
                self.ok(self.capture(env=env))
                names = {c["name"] for c in self.candidates().values()}
                self.assertIn("first-fact", names)
                if change == "appended":
                    self.assertIn("second-fact", names)
                if change == "rewritten":
                    self.assertIn("other-fact", names)

    def last_run(self) -> dict:
        return json.loads((self.cap_root / "last-run.json").read_text())

    def test_every_run_appends_its_record_to_runs_jsonl(self):
        self.claude([("user", fact("likes-tea"))])
        self.ok(self.capture())
        self.ok(self.capture())
        lines = (self.cap_root / "runs.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(json.loads(lines[-1]), self.last_run())
        self.assertEqual(stat.S_IMODE((self.cap_root / "runs.jsonl").stat().st_mode), 0o600)

    def test_the_cursor_records_the_file_size_not_the_end_of_the_last_line(self):
        path = self.claude([("user", fact("likes-tea"))])
        with open(path, "ab") as handle:
            handle.write(b'{"incomplete')
        os.utime(path, (OLD, OLD))
        self.ok(self.capture())
        [cursor] = [json.loads(p.read_text()) for p in (self.cap_root / "cursors").glob("*.json")]
        self.assertEqual(cursor["size_at_end"], path.stat().st_size)
        self.assertLess(cursor["done_offset"], cursor["size_at_end"])

    def test_a_transcript_that_vanishes_after_discovery_is_skipped_not_fatal(self):
        self.claude([("user", fact("likes-tea"))])
        self.ok(self.capture(env={"CAPTURE_FAKE_RAISE": "vanished"}))
        self.assertEqual(self.last_run()["outcome"], "ok")
        self.assertEqual(self.last_run()["counts"].get("vanished"), 1)

    def test_an_unexpected_error_is_recorded_as_a_failure(self):
        self.claude([("user", fact("likes-tea"))])
        crashed = self.capture("--quiet", env={"CAPTURE_FAKE_RAISE": "bug"})
        self.assertNotEqual(crashed.returncode, 0)
        self.assertEqual(self.last_run()["outcome"], "FAIL error:RuntimeError")
        self.assertIn("capture: FAIL error:RuntimeError", (self.cap_root / "agent.log").read_text())
        self.assertNotIn("injected", (self.cap_root / "agent.log").read_text(), "the log carries the class, not the message")

    def test_overlapping_runs_exit_7(self):
        self.claude([("user", fact("x-fact"))])
        lock = self.cap_root / "run.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        with open(lock, "a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            self.assertEqual(self.capture().returncode, EXIT_LOCKED)
            quiet = self.capture("--quiet")
            self.assertEqual(quiet.returncode, EXIT_LOCKED)
            self.assertEqual(quiet.stdout, "")
        log = self.cap_root / "agent.log"
        self.assertFalse(log.exists() and log.read_text().strip(), "an hourly run that found another one running logged a line")

    def test_decided_content_is_not_proposed_again_and_extracted_turns_are_not_resent(self):
        path = self.claude([("user", fact("likes-tea")), ("user", fact("likes-jazz"))])
        self.ok(self.capture())
        self.ok(self.inbox("reject", self.by_name("likes-tea")))
        path.write_text(claude_lines([("user", fact("likes-tea")), ("user", fact("likes-jazz")), ("user", fact("new-one"))]))
        os.utime(path, (OLD, OLD))
        self.ok(self.capture())
        texts = self.asked_texts()
        self.assertEqual(len(texts), 2)
        self.assertNotIn("likes-tea", texts[1], "a turn already in the ledger was sent again")
        self.assertIn("new-one", texts[1])
        names = sorted(c["name"] for c in self.candidates().values())
        self.assertEqual(names, ["likes-jazz", "likes-tea", "new-one"])
        self.assertIn("rejected", self.ok(self.inbox("show", self.by_name("likes-tea"))).stdout)

    def test_capture_versus_reject_never_recreates_a_rejected_candidate(self):
        self.claude([("user", fact("likes-tea"))])
        self.ok(self.capture())
        cid = self.by_name("likes-tea")
        self.ok(self.inbox("reject", cid))
        self.claude([("user", fact("likes-tea"))], name="33333333-3333-3333-3333-333333333333")
        self.ok(self.capture())
        self.assertEqual(list(self.candidates()), [cid])
        self.assertNotIn(cid, self.ok(self.inbox()).stdout)

    def test_a_quarantined_snapshot_does_not_stop_another_transcript_and_retry_and_discard_work(self):
        self.claude([("user", "ANSWER-FAIL " + "x" * 500)], name="44444444-4444-4444-4444-444444444444")
        self.codex([("user", fact("uses-uv"))])
        self.ok(self.capture())
        self.assertEqual([c["name"] for c in self.candidates().values()], ["uses-uv"])
        quarantined = list((self.cap_root / "snapshots").glob("*/*/quarantine.json"))
        self.assertEqual(len(quarantined), 1)
        skey = quarantined[0].parent.name
        self.ok(self.capture())
        self.ok(self.capture("--retry", skey))
        self.assertFalse(quarantined[0].exists())
        self.ok(self.capture())
        self.assertTrue(quarantined[0].exists())
        self.ok(self.capture("--discard", skey))
        self.assertTrue((quarantined[0].parent / "done.json").exists())
        cursors = [json.loads(p.read_text()) for p in (self.cap_root / "cursors").glob("*.json")]
        self.assertTrue(any(u["reason"] == f"discarded snapshot {skey}" for c in cursors for u in c["unreadable"]))
        calls = self.call_count()
        self.ok(self.capture())
        self.assertEqual(self.call_count(), calls)

    def test_an_answer_failure_splits_and_the_halves_are_extracted(self):
        long = [("user", fact(f"fact-{i}") + " " + "y" * 900) for i in range(4)] + [("user", "ANSWER-FAIL-BIG")]
        self.claude(long)
        self.ok(self.capture())
        names = sorted(c["name"] for c in self.candidates().values())
        self.assertEqual(names, [f"fact-{i}" for i in range(4)])
        pieces = sorted(p.name for p in (self.cap_root / "snapshots").glob("*/*/result-*.json"))
        self.assertGreater(len(pieces), 1)
        self.assertEqual(list((self.cap_root / "snapshots").glob("*/*/quarantine.json")), [])

    def test_a_truncation_in_the_servers_log_splits_the_piece(self):
        self.claude([("user", fact(f"fact-{i}") + " " + "y" * 900) for i in range(3)] + [("user", "TRUNCATE-ME")])
        self.ok(self.capture())
        self.assertEqual(sorted(c["name"] for c in self.candidates().values()), ["fact-0", "fact-1", "fact-2"])
        failed = [json.loads(p.read_text()) for p in (self.cap_root / "snapshots").glob("*/*/failed-*.json")]
        self.assertTrue(failed and all(f["reason"] == "truncated" for f in failed), failed)

    def test_a_transport_failure_stops_the_run_and_the_next_run_retries_the_same_piece(self):
        path = self.claude([("user", "TRANSPORT-FAIL " + fact("later"))])
        self.assertEqual(self.capture().returncode, 4)
        self.assertEqual(list((self.cap_root / "snapshots").glob("*/*/quarantine.json")), [])
        path.write_text(claude_lines([("user", "TRANSPORT-FAIL " + fact("later"))]))
        self.assertEqual(self.capture().returncode, 4)
        self.assertEqual(self.call_count(), 2)

    # inbox

    def accepted(self, name="likes-tea", body=None):
        self.claude([("user", fact(name, body=body))])
        self.ok(self.capture())
        return self.by_name(name)

    def record(self, name="likes-tea") -> Path:
        return self.r.repo / "memory" / f"{name}.md"

    def test_accept_writes_the_record_and_rebuilds(self):
        cid = self.accepted()
        self.ok(self.inbox("accept", cid))
        self.assertIn("likes tea", self.record().read_text())
        self.assertIn("source: capture claude 2026-11-01", self.record().read_text())
        self.assertEqual(self.r.manifest()["records"], [["memory", "likes-tea"]])
        self.assertNotIn(cid, self.ok(self.inbox()).stdout)

    def test_accept_of_an_existing_target_is_refused_and_overwrite_replaces(self):
        cid = self.accepted()
        self.r.write("likes-tea", doc(body="My own words."))
        before = self.record().read_bytes()
        refused = self.inbox("accept", cid)
        self.assertEqual(refused.returncode, EXIT_CONFLICT, refused.stderr)
        self.assertEqual(self.record().read_bytes(), before)
        self.assertIn("My own words.", self.ok(self.inbox("show", cid)).stdout)
        self.ok(self.inbox("accept", cid, "--overwrite"))
        self.assertIn("likes tea", self.record().read_text())

    def test_accept_with_another_name(self):
        cid = self.accepted()
        self.r.write("likes-tea", doc(body="Mine."))
        self.ok(self.inbox("accept", cid, "--name", "tea-preference"))
        self.assertIn("likes tea", self.record("tea-preference").read_text())
        self.assertIn("Mine.", self.record().read_text())

    def test_identical_bytes_need_no_overwrite_and_still_rebuild(self):
        cid = self.accepted()
        self.ok(self.inbox("accept", cid))
        self.ok(self.r.memsync("forget", "memory/likes-tea"))
        decision = self.cap_root / "decisions" / f"{cid}.json"
        decision.unlink()
        self.r.write("likes-tea", self.record_text(cid))
        self.ok(self.inbox("accept", cid))
        self.assertEqual(self.r.manifest()["records"], [["memory", "likes-tea"]])

    def record_text(self, cid) -> str:
        c = self.candidates()[cid]
        return f"---\ndescription: {c['description']}\nsource: {c['source']}\n---\n{c['body']}\n"

    def test_crash_after_intent_then_the_target_changes_keeps_the_users_bytes(self):
        for setup in ("remember", "create"):
            with self.subTest(setup=setup):
                self.tearDown()
                self.setUp()
                cid = self.accepted()
                if setup == "remember":
                    self.r.write("likes-tea", doc(body="Earlier."))
                    self.assertEqual(self.inbox("accept", cid, "--overwrite", crash="after-intent").returncode, 137)
                    self.ok(self.r.memsync("remember", "memory/likes-tea", "--description", "d", "--source", "s", stdin="Changed by me."))
                else:
                    self.assertEqual(self.inbox("accept", cid, crash="after-intent").returncode, 137)
                    self.r.write("likes-tea", doc(body="Created by me."))
                user_bytes = self.record().read_bytes()
                replay = self.inbox("accept", cid)
                self.assertEqual(replay.returncode, EXIT_CONFLICT, replay.stderr)
                self.assertEqual(self.record().read_bytes(), user_bytes)
                self.assertIn(f"memsync inbox abandon {cid}", replay.stderr)
                self.ok(self.inbox("abandon", cid))
                self.assertIn(cid, self.ok(self.inbox()).stdout)

    def test_a_replay_rechecks_the_repo_before_it_writes(self):
        cid = self.accepted()
        self.assertEqual(self.inbox("accept", cid, crash="after-intent").returncode, 137)
        merge_head = self.r.repo / ".git" / "MERGE_HEAD"
        merge_head.write_text(self.r.git("rev-parse", "HEAD").stdout)
        refused = self.inbox("accept", cid)
        self.assertEqual(refused.returncode, EXIT_CONFLICT, refused.stderr)
        self.assertFalse(self.record().exists(), "the replay wrote into a repo mid-merge")
        self.assertTrue((self.cap_root / "intents" / f"{cid}.json").exists())
        merge_head.unlink()
        self.ok(self.inbox("accept", cid))
        self.assertTrue(self.record().exists())

    def test_crash_after_record_then_accept_completes(self):
        cid = self.accepted()
        self.assertEqual(self.inbox("accept", cid, crash="after-record").returncode, 137)
        self.ok(self.inbox("accept", cid))
        self.assertTrue((self.cap_root / "decisions" / f"{cid}.json").exists())
        self.assertFalse((self.cap_root / "intents" / f"{cid}.json").exists())

    def test_crash_after_record_then_abandon_refuses_and_the_printed_forget_command_works(self):
        for overwrite in (False, True):
            with self.subTest(overwrite=overwrite):
                self.tearDown()
                self.setUp()
                cid = self.accepted()
                args = ["accept", cid]
                if overwrite:
                    self.r.write("likes-tea", doc(body="Old."))
                    self.r.git("add", "memory/likes-tea.md")
                    self.r.git("commit", "-q", "-m", "old record")
                    args.append("--overwrite")
                self.assertEqual(self.inbox(*args, crash="after-record").returncode, 137)
                refused = self.inbox("abandon", cid)
                self.assertEqual(refused.returncode, EXIT_CONFLICT, refused.stderr)
                self.assertIn(f"memsync inbox accept {cid}", refused.stderr)
                self.assertIn("memsync forget memory/likes-tea", refused.stderr)
                self.assertEqual("git show HEAD:memory/likes-tea.md" in refused.stderr, overwrite)
                rejected = self.inbox("reject", cid)
                self.assertNotEqual(rejected.returncode, 0)
                self.ok(self.r.memsync("forget", "memory/likes-tea"))
                self.ok(self.inbox("abandon", cid))
                self.ok(self.inbox("reject", cid))
                self.assertFalse(self.record().exists())

    def test_crash_after_decision_then_accept_finishes(self):
        cid = self.accepted()
        self.assertEqual(self.inbox("accept", cid, crash="after-decision").returncode, 137)
        self.ok(self.inbox("accept", cid))
        self.assertFalse((self.cap_root / "intents" / f"{cid}.json").exists())
        self.assertEqual(self.ok(self.inbox()).stdout.strip(), "inbox empty")

    def test_crash_after_intent_then_abandon_makes_the_candidate_pending(self):
        cid = self.accepted()
        self.assertEqual(self.inbox("accept", cid, crash="after-intent").returncode, 137)
        self.assertFalse(self.record().exists())
        self.ok(self.inbox("abandon", cid))
        self.assertIn(cid, self.ok(self.inbox()).stdout)
        self.ok(self.inbox("accept", cid))
        self.assertTrue(self.record().exists())

    def test_replay_refuses_other_options(self):
        cid = self.accepted()
        self.assertEqual(self.inbox("accept", cid, crash="after-intent").returncode, 137)
        refused = self.inbox("accept", cid, "--name", "other-name")
        self.assertEqual(refused.returncode, EXIT_INVALID, refused.stderr)
        self.assertIn("abandon", refused.stderr)

    def test_abandon_then_accept_overwrite(self):
        cid = self.accepted()
        self.assertEqual(self.inbox("accept", cid, crash="after-intent").returncode, 137)
        self.r.write("likes-tea", doc(body="Someone else."))
        self.ok(self.inbox("abandon", cid))
        self.ok(self.inbox("accept", cid, "--overwrite"))
        self.assertIn("likes tea", self.record().read_text())

    def test_rebuild_failure_then_recovery(self):
        cid = self.accepted()
        (self.r.control / "redirect").write_text("http://127.0.0.1:1/")
        (self.r.control / "mode").write_text("redirect")
        failed = self.inbox("accept", cid)
        self.assertNotEqual(failed.returncode, 0)
        self.assertTrue(self.record().exists())
        self.assertTrue((self.cap_root / "intents" / f"{cid}.json").exists())
        self.assertIn("accept in progress", self.ok(self.inbox()).stdout)
        (self.r.control / "mode").unlink()
        self.ok(self.inbox("accept", cid))
        self.assertEqual(self.r.manifest()["records"], [["memory", "likes-tea"]])

    def test_reject_refuses_unknown_and_in_progress(self):
        self.assertEqual(self.inbox("reject", "0" * 16).returncode, EXIT_INVALID)
        cid = self.accepted()
        self.assertEqual(self.inbox("accept", cid, crash="after-intent").returncode, 137)
        refused = self.inbox("reject", cid)
        self.assertEqual(refused.returncode, EXIT_INVALID)
        self.assertIn("abandon", refused.stderr)

    def test_rendering_escapes_terminal_sequences(self):
        # validate() drops control characters, so this candidate is hand-written: rendering is the second line of defence.
        cid = "f" * 16
        folder = self.cap_root / "candidates"
        folder.mkdir(parents=True, exist_ok=True)
        folder.chmod(0o700)
        (folder / f"{cid}.json").write_text(json.dumps({"id": cid, "key": "f" * 64, "name": "tea", "description": "d \x1b[2J",
            "body": "tea \x1b[31mred\x1b[0m please", "source": "capture claude 2026-11-01", "host": "claude", "session8": "11111111",
            "date": "2026-11-01", "skey": "s" * 24}))
        for args in (("show", cid), ()):
            shown = self.ok(self.inbox(*args)).stdout
            self.assertNotIn("\x1b", shown)
            self.assertIn("\\x1b", shown)

    def test_accept_waits_for_memsync_lock_and_fails_at_the_bound(self):
        cid = self.accepted()
        lock = self.r.state / "memsync.lock"
        with open(lock, "a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            started = time.monotonic()
            waited = self.inbox("accept", cid)
            elapsed = time.monotonic() - started
        self.assertEqual(waited.returncode, EXIT_LOCKED, waited.stderr)
        self.assertGreaterEqual(elapsed, 55)
        self.ok(self.inbox("accept", cid))


    # snapshots made before a rule that would have cut or skipped them

    def snapshot_files(self, name="snapshot.json"):
        return sorted((self.cap_root / "snapshots").glob(f"*/*/{name}"))

    def make_legacy(self, path: Path) -> None:
        meta = json.loads(path.read_text())
        del meta["rule"]
        path.write_text(json.dumps(meta))

    def unfinished(self, crash="after-snapshot", legacy=True) -> Path:
        self.claude([("user", fact("likes-tea")), ("assistant", "TAGLESS-PRIVATE-TAIL")])
        crashed = self.capture(crash=crash)
        self.assertEqual(crashed.returncode, 137, crashed.stdout + crashed.stderr)
        (snapshot,) = self.snapshot_files()
        self.assertFalse((snapshot.parent / "done.json").exists())
        if legacy:
            self.make_legacy(snapshot)
        return snapshot

    def assert_discarded(self, snapshot: Path, reason: str) -> None:
        done = json.loads((snapshot.parent / "done.json").read_text())
        self.assertIs(done["discarded"], True)
        meta = json.loads(snapshot.read_text())
        (cursor,) = [json.loads(p.read_text()) for p in (self.cap_root / "cursors").glob("*.json")]
        self.assertEqual(cursor["done_offset"], meta["end"])
        matching = [u for u in cursor["unreadable"] if u["reason"].endswith(reason)]
        self.assertEqual(len(matching), 1, cursor["unreadable"])

    def test_an_unfinished_snapshot_made_before_the_rule_is_discarded_and_never_reaches_the_model(self):
        snapshot = self.unfinished()
        self.ok(self.capture())
        self.assertEqual(self.call_count(), 0)
        self.assertEqual(self.candidates(), {})
        self.assert_discarded(snapshot, "made before the private-tag rule")
        self.assertEqual(self.last_run()["counts"]["stale_snapshots"], 1)
        self.ok(self.capture())
        self.assertEqual(self.call_count(), 0)

    def test_an_unfinished_snapshot_of_the_current_rule_is_finished_as_before(self):
        self.unfinished(legacy=False)
        self.ok(self.capture())
        self.assertEqual(self.call_count(), 1)
        self.assertEqual([c["name"] for c in self.candidates().values()], ["likes-tea"])
        self.assertNotIn("stale_snapshots", self.last_run()["counts"])

    def test_a_legacy_snapshot_whose_cursor_was_already_advanced_is_discarded(self):
        snapshot = self.unfinished(crash="after-cursor")
        calls = self.call_count()
        self.ok(self.capture())
        self.assertEqual(self.call_count(), calls)
        self.assert_discarded(snapshot, "made before the private-tag rule")

    def test_a_discard_stopped_between_its_two_writes_converges(self):
        snapshot = self.unfinished()
        crashed = self.capture(crash="after-discard-cursor")
        self.assertEqual(crashed.returncode, 137, crashed.stdout + crashed.stderr)
        self.assertFalse((snapshot.parent / "done.json").exists())
        self.ok(self.capture())
        self.assert_discarded(snapshot, "made before the private-tag rule")
        self.assertEqual(self.call_count(), 0)

    def test_a_quarantined_legacy_snapshot_is_discarded_and_retry_refuses_it(self):
        self.claude([("user", "ANSWER-FAIL " + "x" * 500)], name="44444444-4444-4444-4444-444444444444")
        self.ok(self.capture())
        (quarantine,) = self.snapshot_files("quarantine.json")
        self.ok(self.capture())
        self.assertTrue(quarantine.exists(), "a quarantined snapshot of the current rule stays quarantined")
        self.assertFalse((quarantine.parent / "done.json").exists())
        self.make_legacy(quarantine.parent / "snapshot.json")
        refused = self.capture("--retry", quarantine.parent.name)
        self.assertEqual(refused.returncode, EXIT_INVALID, refused.stdout + refused.stderr)
        self.assertTrue(quarantine.exists())
        calls = self.call_count()
        self.ok(self.capture())
        self.assertEqual(self.call_count(), calls)
        self.assert_discarded(quarantine.parent / "snapshot.json", "made before the private-tag rule")

    def exclude(self, text):
        (self.r.state / "capture-exclude").write_text(text)

    def test_an_unfinished_snapshot_of_a_newly_excluded_project_is_discarded(self):
        snapshot = self.unfinished(legacy=False)
        self.exclude("/tmp/x\n")
        self.ok(self.capture())
        self.assertEqual(self.call_count(), 0)
        self.assertEqual(self.candidates(), {})
        self.assert_discarded(snapshot, "excluded project")

    def test_an_unfinished_snapshot_of_a_deleted_transcript_is_discarded_only_when_patterns_exist(self):
        for patterns, calls in (("", 1), ("/elsewhere\n", 0)):
            with self.subTest(patterns=patterns):
                self.tearDown()
                self.setUp()
                snapshot = self.unfinished(legacy=False)
                next((self.r.home / ".claude" / "projects").glob("*/*.jsonl")).unlink()
                if patterns:
                    self.exclude(patterns)
                self.ok(self.capture())
                self.assertEqual(self.call_count(), calls)
                self.assertEqual((json.loads((snapshot.parent / "done.json").read_text())).get("discarded", False),
                                 not calls)

    def test_an_excluded_project_is_not_captured_and_a_malformed_file_fails_the_run(self):
        self.claude([("user", fact("likes-tea"))])
        self.exclude("/tmp/x\n")
        self.ok(self.capture())
        self.assertEqual(self.call_count(), 0)
        self.assertEqual(self.snapshot_files(), [])
        self.exclude("tmp/x\n")
        failed = self.capture()
        self.assertEqual(failed.returncode, EXIT_INVALID, failed.stdout + failed.stderr)
        self.assertIn("line 1", self.last_run()["outcome"])
        self.assertEqual(self.call_count(), 0)
        (self.r.state / "capture-exclude").unlink()
        self.ok(self.capture())
        self.assertEqual([c["name"] for c in self.candidates().values()], ["likes-tea"])

    def test_a_private_span_never_reaches_the_model(self):
        self.claude([("user", fact("likes-tea") + " <private>ACME-CLIENT-NAME</private>")])
        self.ok(self.capture())
        self.assertEqual(self.call_count(), 1)
        self.assertTrue(all("ACME-CLIENT-NAME" not in text for text in self.asked_texts()))
        (snapshot,) = self.snapshot_files()
        self.assertEqual(json.loads(snapshot.read_text())["rule"], 1)
        inputs = "".join(p.read_text() for p in snapshot.parent.glob("input-*.json"))
        self.assertNotIn("ACME-CLIENT-NAME", inputs)


if __name__ == "__main__":
    unittest.main()
