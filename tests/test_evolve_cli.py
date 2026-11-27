import json
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from clirepo import CliRepo, doc
from memsync import MemsyncError, ontology as on
from memsync.evolve import cli as evolve_cli

TAG = "[silex-memory memory/fruit @ abc1234 · source: machine-a]"


def transcript(home, lines):
    path = home / ".claude" / "projects" / "-tmp-proj" / "11111111-2222-3333-4444-555555555555.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))
    return path


RETRIEVAL = {"type": "user", "sessionId": "11111111-2222-3333-4444-555555555555", "timestamp": "2026-11-13T08:00:00Z",
             "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1",
                                                      "content": f'{{"hits": [{{"description": "Fruit {TAG}"}}]}}'}]}}
CITATION = {"type": "assistant", "sessionId": "11111111-2222-3333-4444-555555555555", "timestamp": "2026-11-13T08:00:05Z",
            "message": {"role": "assistant", "content": [{"type": "text", "text": f"Persimmon. {TAG}"}]}}
USER_TEXT = {"type": "user", "sessionId": "11111111-2222-3333-4444-555555555555", "timestamp": "2026-11-13T08:01:00Z",
             "message": {"role": "user", "content": f"what does {TAG} mean?"}}


class EvolveCli(unittest.TestCase):
    def setUp(self):
        self.r = CliRepo(records={"fruit": doc(), "tea": doc("Tea", body="Oolong.")})
        self.addCleanup(self.r.close)
        transcript(self.r.home, [RETRIEVAL, CITATION, USER_TEXT])

    def run_ok(self, *args):
        result = self.r.memsync(*args)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def make_host(self):
        on.host_id(self.r.state)
        (self.r.repo / on.HOST_FILE).parent.mkdir(parents=True, exist_ok=True)
        (self.r.repo / on.HOST_FILE).write_bytes(on.host_record(self.r.state, "test-mac"))
        self.r.git("add", "-A")
        self.r.git("commit", "-qm", "evolve host")

    def test_scan_dry_run_prints_counts_and_writes_nothing(self):
        head = self.r.git("rev-parse", "HEAD").stdout
        out = self.run_ok("evolve", "scan", "--dry-run")
        self.assertIn("memory/fruit 1 1 2026-11-13 2026-11-13", out)
        self.assertIn("coverage start: 2026-11-13", out)
        self.assertEqual(self.r.git("rev-parse", "HEAD").stdout, head)
        self.assertFalse((self.r.repo / "evolve").exists())
        self.assertFalse((self.r.state / "evolve" / "usage-cursor.json").exists())

    def test_scan_commits_the_ledger_and_status_reports_it(self):
        out = self.run_ok("evolve", "scan")
        self.assertIn("2 new uses", out)
        self.assertIn("usage-scan", self.r.git("log", "-1", "--format=%s").stdout)
        self.assertIn("0 new uses", self.run_ok("evolve", "scan"))
        status = self.r.memsync("status").stdout
        self.assertIn("evolve:      no evolve host yet", status)
        self.assertRegex(status, r"usage scan:  last \d{4}-\d{2}-\d{2}")

    def test_set_host_records_this_mac_and_status_names_it(self):
        out = self.run_ok("evolve", "set-host", "--name", "studio")
        self.assertIn("is the evolve host", out)
        self.assertIn("evolve/host.json", self.r.git("show", "--name-only", "--format=", "HEAD").stdout)
        self.assertIn("this Mac is the evolve host (studio)", self.r.memsync("status").stdout)
        self.assertIn("undo with", self.run_ok("retract", "memory/tea"))

    def test_setup_lark_needs_the_evolve_host_role(self):
        for argv in (("setup", "--lark"), ("setup", "--evolve", "scan", "--lark")):
            result = self.r.memsync(*argv)
            self.assertEqual(result.returncode, 2, argv)
            self.assertIn("--lark needs --evolve host", result.stderr)

    def test_retract_and_restore_need_the_evolve_host(self):
        result = self.r.memsync("retract", "memory/fruit")
        self.assertEqual(result.returncode, 1)
        self.assertIn("does not know the evolve host yet", result.stderr)
        self.assertIn("setup --evolve host", result.stderr)

    def test_retract_and_restore_change_the_index(self):
        self.make_host()
        out = self.run_ok("retract", "memory/fruit")
        self.assertIn("undo with", out)
        self.assertFalse((self.r.repo / "memory" / "fruit.md").exists())
        self.assertNotIn(["memory", "fruit"], self.r.manifest()["records"])
        self.run_ok("restore", "memory/fruit")
        self.assertEqual((self.r.repo / "memory" / "fruit.md").read_text(), doc())
        self.assertIn(["memory", "fruit"], self.r.manifest()["records"])
        self.assertEqual(self.r.git("status", "--porcelain").stdout, "")

    def test_retire_dry_run_states_whether_coverage_allows_it(self):
        self.run_ok("evolve", "scan")
        out = self.run_ok("evolve", "retire", "--dry-run")
        self.assertIn("retirement allowed; 2 active records", out)
        self.assertIn("would archive nothing", out)

    def test_weekly_run_writes_a_private_digest_and_digest_prints_it(self):
        self.make_host()
        out = self.run_ok("evolve", "run", "--weekly", "--no-signals")
        self.assertIn("digest:", out)
        files = sorted((self.r.state / "evolve" / "digests").glob("*.md"))
        self.assertEqual(len(files), 1)
        self.assertEqual(stat.S_IMODE(files[0].stat().st_mode), 0o600)
        self.assertIn("## Retirement", files[0].read_text())
        self.assertIn("card not sent: not configured", out)
        self.assertIn("evolve card: WARN not sent", self.r.memsync("status").stdout)
        printed = self.run_ok("digest")
        self.assertIn("silex-memory weekly digest", printed)
        self.assertNotIn("##", printed)

    def test_a_paired_review_venv_sends_the_card_and_status_says_so(self):
        import stat
        self.make_host()
        python = self.r.state / "review" / "venv" / "v-0123456789abcdef" / "bin" / "python"
        python.parent.mkdir(parents=True)
        sent = self.r.base / "sent.json"
        python.write_text(f"#!/bin/sh\ncp \"$4\" {sent}\necho om_test_message\n")
        python.chmod(0o755)
        (self.r.state / "review" / "config.json").write_text(json.dumps({"app_id": "cli_x", "open_id": "ou_x"}))
        out = self.run_ok("evolve", "run", "--weekly", "--no-signals")
        self.assertIn("card sent: om_test_message", out)
        sent_data = json.loads(sent.read_text())
        self.assertTrue(sent_data["payload"]["title"].startswith("silex-memory weekly digest"))
        self.assertIsNone(sent_data["buttons"])  # no loaded listener, so a read-only card
        self.assertFalse((self.r.state / "evolve" / "lark" / "cards").exists())
        self.assertIn("evolve card: sent for", self.r.memsync("status").stdout)

    def test_digest_dry_run_lists_a_retraction_with_its_restore_command(self):
        self.make_host()
        self.run_ok("retract", "memory/tea")
        out = self.run_ok("digest", "--dry-run")
        self.assertIn("memory/tea: retracted (rule: user-retract)", out)
        self.assertIn("memsync restore memory/tea", out)
        self.assertFalse((self.r.state / "evolve" / "digests").exists())


class ListenAndButtonStatus(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state, self.home = Path(tmp.name) / "state", Path(tmp.name) / "home"
        (self.state / "review").mkdir(parents=True)
        (self.state / "review" / "config.json").write_text(json.dumps({"app_id": "cli_x", "open_id": "ou_x"}))
        self.ctx = SimpleNamespace(state=self.state)

    def test_listen_needs_lark_oapi_and_otherwise_serves_with_the_review_pairing(self):
        from memsync.evolve import listener
        with mock.patch.dict(sys.modules, {"lark_oapi": None}), mock.patch.object(listener, "serve") as serve:
            with self.assertRaises(MemsyncError) as caught:
                evolve_cli.cmd_listen(self.ctx, SimpleNamespace())
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("review venv", str(caught.exception))
        serve.assert_not_called()
        with mock.patch.dict(sys.modules, {"lark_oapi": SimpleNamespace()}), mock.patch.object(listener, "serve") as serve:
            self.assertEqual(evolve_cli.cmd_listen(self.ctx, SimpleNamespace()), 0)
        serve.assert_called_once_with(self.ctx, {"app_id": "cli_x", "open_id": "ou_x"})

    def test_status_says_why_each_press_waits_and_counts_the_rest(self):
        from memsync.evolve import buttons, cardindex
        self.assertEqual(buttons.status_lines(self.state, self.home), [])
        press = buttons.Press("ev1", "ou_x", "om_1", "2026-W47", "memory/tea", "retract")
        buttons.enqueue(self.state, press)
        queued = cardindex.lark_root(self.state) / "queue" / "ev1.json"
        data = json.loads(queued.read_text())
        data["waiting"] = "Undecided: cannot read an action log"
        queued.write_text(json.dumps(data))
        done = cardindex.lark_root(self.state) / "done"
        done.mkdir(parents=True)
        (done / "ev2.json").write_text(json.dumps({"outcome": "needs-terminal"}))
        (done / "ev3.json").write_text(json.dumps({"outcome": "applied"}))
        (cardindex.lark_root(self.state) / "unknown.json").write_text(json.dumps({"count": 2, "week": "2026-W46"}))
        plist = cardindex.listener_plist(self.home)
        plist.parent.mkdir(parents=True)
        plist.write_text("x")
        with mock.patch.object(cardindex, "listener_ready", return_value=False):
            lines = buttons.status_lines(self.state, self.home)
        self.assertEqual(lines[0], "lark buttons: WARN listener installed but not loaded; presses get no answer")
        self.assertIn("lark press:  retract memory/tea waits (Undecided: cannot read an action log)", lines)
        self.assertTrue(any(line.startswith("lark presses: 1 in the last 30 days") for line in lines), lines)
        self.assertTrue(any("2 on cards this Mac did not send" in line and "2026-W46" in line for line in lines), lines)

    def test_the_digest_counts_every_log_and_an_unreadable_host_folder_stops_it(self):
        repo, local = self.state.parent / "repo", on.Local(self.state / "evolve")
        (repo / "evolve" / "h1").mkdir(parents=True)
        (repo / "evolve" / "h1" / "actions.jsonl").write_text('{"time": "1"}\n{"time": "2"}\n')
        local.root.mkdir(parents=True)
        local.actions.write_text('{"time": "3"}\n')
        self.assertEqual(evolve_cli._log_lengths(repo, local), {"evolve/h1/actions.jsonl": 2, "local": 1})
        self.assertEqual(len(evolve_cli._actions(repo, local, {"evolve/h1/actions.jsonl": 1})), 2)
        (repo / "evolve" / "h1").chmod(0)
        try:
            with self.assertRaises(PermissionError):
                evolve_cli._log_lengths(repo, local)
        finally:
            (repo / "evolve" / "h1").chmod(0o700)

    def test_a_permission_error_reaches_the_terminal_as_one_line(self):
        args = SimpleNamespace(command="restore", key="memory/tea")
        error = PermissionError(13, "Permission denied", "/store/evolve/abcd")
        with mock.patch.object(evolve_cli, "cmd_restore", side_effect=error):
            with self.assertRaises(MemsyncError) as caught:
                evolve_cli.dispatch(self.ctx, args)
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("cannot access /store/evolve/abcd (Permission denied)", str(caught.exception))


class ReviewRound1(unittest.TestCase):
    def setUp(self):
        self.r = CliRepo(records={"fruit": doc(), "tea": doc("Tea", body="Oolong.")})
        self.addCleanup(self.r.close)
        transcript(self.r.home, [RETRIEVAL])
        EvolveCli.make_host(self)

    run_ok = EvolveCli.run_ok

    def test_an_action_on_the_digest_day_after_the_digest_appears_in_the_next_one(self):
        self.run_ok("retract", "memory/fruit")
        self.run_ok("evolve", "run", "--weekly", "--no-signals")
        self.assertIn("memory/fruit: retracted", self.run_ok("digest"))
        self.run_ok("retract", "memory/tea")
        nxt = self.run_ok("digest", "--dry-run")
        self.assertIn("memory/tea: retracted", nxt)
        self.assertNotIn("memory/fruit", nxt)

    def test_a_failed_run_is_reported_in_the_digest_and_status(self):
        log = self.r.repo / "evolve" / "bbbbbbbbbbbb" / "actions.jsonl"
        log.parent.mkdir(parents=True)
        log.write_text("not json\n")
        self.r.git("add", "-A")
        self.r.git("commit", "-qm", "a broken log")
        result = self.r.memsync("evolve", "run", "--weekly", "--no-signals")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("evolve run failed", result.stderr)
        digest_text = next((self.r.state / "evolve" / "digests").glob("*.md")).read_text()
        self.assertIn("FAILED:", digest_text)
        self.assertIn("evolve run:  FAIL", self.r.memsync("status").stdout)

    def test_a_standing_check_problem_is_reported_in_status_and_the_digest(self):
        bad = self.r.repo / "evolve" / "units" / "memory" / "ghost.json"
        bad.parent.mkdir(parents=True)
        bad.write_text(json.dumps({"form": "fact", "scope": ["p"], "condition": None, "status": "active",
                                   "evidence": [], "since": "2026-11-01", "pending_since": None}))
        self.r.git("add", "-A")
        self.r.git("commit", "-qm", "a hand-damaged unit")
        status = self.r.memsync("status")
        self.assertIn("evolve check: FAIL I1: memory/ghost", status.stdout)
        self.assertEqual(status.returncode, 1)
        self.assertIn("store check: I1: memory/ghost", self.run_ok("digest", "--dry-run"))


class SignalsRun(unittest.TestCase):
    """run_signals and the dry-run guards, in process, with a stubbed model and embeddings."""

    def setUp(self):
        import os, time, contextlib
        from memsync.evolve import cli as evolve_cli, signals
        from test_ontology import Fixture
        from test_capture_transcripts import PROJECT, claude_assistant, claude_user
        self.f = Fixture()
        self.addCleanup(self.f.tmp.cleanup)
        self.home = self.f.repo.parent / "home"
        rule = "Never push to main without asking me first."
        for n, sid in enumerate(("aaaaaaaa-0000-0000-0000-000000000001", "bbbbbbbb-0000-0000-0000-000000000002")):
            path = self.home / PROJECT / f"{sid}.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            lines = [claude_user(f"{rule} (session {n})", "2026-11-13T08:00:00Z", sid, "u1"),
                     claude_assistant("Done.", "2026-11-13T08:00:01Z", sid, "a1")]
            path.write_text("".join(json.dumps(x) + "\n" for x in lines))
            os.utime(path, (time.time() - 3600, time.time() - 3600))
        self.ctx = evolve_cli.Context(self.f.repo, self.f.state, self.home, lambda: None, contextlib.nullcontext)
        self.signals, self.cli, self.rule = signals, evolve_cli, rule

    def ask(self, task, turns):
        if task is self.signals.DETECT:
            return tuple(self.signals.Detected("convention", "Ask before pushing to main", "Ask first.", t.text)
                         for t in turns if self.rule in t.text)
        return (True,)

    def embed(self, text):
        return [1.0, 0.0] if "push" in text.lower() else [0.0, 1.0]

    def test_two_sessions_promote_through_the_run_and_the_cursor_is_kept(self):
        counts = self.cli.run_signals(self.ctx, self.f.store, self.ask, self.embed, since=None, budget=60, dry_run=False)
        self.assertEqual(counts["promoted"], 1)
        self.assertEqual(counts["sessions_read"], 2)
        self.assertTrue((self.f.state / "evolve" / "signals-cursor.json").exists())
        again = self.cli.run_signals(self.ctx, self.f.store, self.ask, self.embed, since=None, budget=60, dry_run=False)
        self.assertEqual(again["candidates"], 0)

    def test_the_local_digest_shows_the_quotes_and_the_card_does_not(self):
        from memsync.evolve import digest, retire
        import stat
        self.cli.run_signals(self.ctx, self.f.store, self.ask, self.embed, since=None, budget=60, dry_run=False)
        evidence = self.f.state / "evolve" / "evidence" / "memory" / "ask-before-pushing-to-main.json"
        self.assertEqual(stat.S_IMODE(evidence.stat().st_mode), 0o600)
        d = self.cli.build_digest(self.ctx, self.f.store, retire.RetireResult(True, (), (), (), 2, True), None)
        for text in (digest.markdown(d), digest.terminal(d)):
            self.assertIn(f"{self.rule} (session 0)", text)
            self.assertIn(f"{self.rule} (session 1)", text)
        self.assertNotIn(self.rule, json.dumps(digest.card_payload(d)))

    def test_retract_removes_the_local_words(self):
        from memsync import ontology as on
        from memsync.evolve import retire
        self.cli.run_signals(self.ctx, self.f.store, self.ask, self.embed, since=None, budget=60, dry_run=False)
        (self.f.repo / on.HOST_FILE).parent.mkdir(parents=True, exist_ok=True)
        (self.f.repo / on.HOST_FILE).write_bytes(on.host_record(self.f.state, "test-mac"))
        import subprocess
        subprocess.run(["git", "-C", str(self.f.repo), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(self.f.repo), "commit", "-qm", "host"], check=True)
        store = on.Store(self.f.repo, self.f.state, on.host_id(self.f.state), today="2026-11-14")
        retire.retract(store, "memory/ask-before-pushing-to-main", lambda: None)
        self.assertFalse((self.f.state / "evolve" / "evidence" / "memory" / "ask-before-pushing-to-main.json").exists())

    def test_a_card_that_hangs_or_a_broken_config_still_leaves_the_local_digest(self):
        from unittest import mock
        from memsync.evolve import retire
        python = self.f.state / "review" / "venv" / "v-0123456789abcdef" / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.write_text("#!/bin/sh\nsleep 5\n")
        python.chmod(0o755)
        config = self.f.state / "review" / "config.json"
        result = retire.RetireResult(True, (), (), (), 1, True)
        for broken in ('{"app_id": "cli_x", "open_id": "ou_x"}', "not json"):
            with self.subTest(config=broken):
                config.write_text(broken)
                with mock.patch.object(self.cli, "CARD_TIMEOUT", 1):
                    path = self.cli.write_digest(self.ctx, self.f.store, result)
                self.assertTrue(path.exists())
                card = json.loads((self.f.state / "evolve" / "card.json").read_text())
                self.assertFalse(card["ok"])
                path.unlink()

    def test_a_dry_run_writes_nothing(self):
        head = git_head(self.f.repo)
        counts = self.cli.run_signals(self.ctx, self.f.store, self.ask, self.embed, since=None, budget=60, dry_run=True)
        self.assertEqual(counts["would_promote"], 1)
        self.assertEqual(git_head(self.f.repo), head)
        self.assertFalse((self.f.state / "evolve" / "signals-cursor.json").exists())
        self.assertFalse((self.f.state / "evolve" / "candidates").exists())

    def test_the_guards_fail_on_no_tool_events_or_mostly_automated_sessions(self):
        ok = {"tool_events:claude": 3, "tool_events:codex": 1, "sessions_read": 4, "sessions_excluded:dispatch": 4}
        self.assertEqual(self.cli._guards(ok), [])
        self.assertEqual(self.cli._guards({**ok, "tool_events:codex": 0}), ["no codex tool events in the window"])
        self.assertIn("more than half", self.cli._guards({**ok, "sessions_excluded:dispatch": 5})[0])


def git_head(repo):
    import subprocess
    return subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout


if __name__ == "__main__":
    unittest.main()
