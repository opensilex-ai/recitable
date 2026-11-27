"""T2: discovery, eligibility and projection over synthetic transcripts (plan: Eligibility, Projection)."""

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from memsync.capture import state, transcripts
from memsync.capture.exclude import Exclusions

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "capture" / "home"
PROJECT = ".claude/projects/-tmp-proj-a"
S1 = "11111111-1111-1111-1111-111111111111"
S2 = "22222222-2222-2222-2222-222222222222"
S3 = "33333333-3333-3333-3333-333333333333"
CA = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
CB = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"


def turns(projection):
    return [(t.role, t.text) for t in projection.turns]


class CaptureTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(os.path.realpath(self.tmp.name)) / "home"
        shutil.copytree(FIXTURES, self.home)
        self.now = 1_800_000_000.0
        self.stamp()

    def tearDown(self):
        self.tmp.cleanup()

    def stamp(self, mtime=None):
        mtime = self.now - 3600 if mtime is None else mtime
        for dirpath, _dirnames, filenames in os.walk(self.home):
            for name in filenames:
                os.utime(Path(dirpath) / name, (mtime, mtime))

    def put(self, rel, data):
        path = self.home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        stamp = self.now - 3600
        os.utime(path, (stamp, stamp))
        return path

    def put_claude(self, session, records):
        lines = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)
        return self.put(f"{PROJECT}/{session}.jsonl", lines.encode("utf-8"))

    def found(self, since=3 * 86400, idle=1800, now=None, exclude=Exclusions()):
        return transcripts.discover(self.home, self.now if now is None else now, since, idle, exclude)

    def one(self, host, session):
        found, _skipped = self.found()
        return {(t.host, t.session): t for t in found}[(host, session)]


def claude_user(content, stamp, session, uuid, **extra):
    record = {
        "type": "user",
        "isMeta": False,
        "isSidechain": False,
        "entrypoint": "cli",
        "sessionId": session,
        "timestamp": stamp,
        "uuid": uuid,
        "cwd": "/tmp/x",
        "message": {"role": "user", "content": content},
    }
    record.update(extra)
    return record


def claude_assistant(content, stamp, session, uuid):
    return {
        "type": "assistant",
        "isMeta": False,
        "isSidechain": False,
        "entrypoint": "cli",
        "sessionId": session,
        "timestamp": stamp,
        "uuid": uuid,
        "cwd": "/tmp/x",
        "message": {"role": "assistant", "content": content},
    }


def cursor_after(t, projection):
    return state.Cursor(
        host=t.host,
        path=str(t.path),
        size_at_end=projection.end,
        prefix_sha256=projection.prefix_sha256,
        done_offset=projection.end,
    )


class DiscoverTest(CaptureTest):
    def test_eligible_transcripts_and_their_identity(self):
        found, _skipped = self.found()
        keys = {(t.host, t.session) for t in found}
        self.assertEqual(
            keys,
            {
                ("claude", S1),
                ("claude", S2),
                ("claude", S3),
                ("codex", CA),
                ("codex", CB),
            },
        )
        for t in found:
            self.assertIn(t.host, transcripts.HOSTS)
            self.assertEqual(t.path, t.path.resolve())
            self.assertEqual(t.tkey, state.tkey(t.host, str(t.path)))
            self.assertEqual(t.size, t.path.stat().st_size)
            self.assertEqual(t.mtime, t.path.stat().st_mtime)

    def test_skipped_counts_by_reason(self):
        _found, skipped = self.found()
        self.assertEqual(skipped.get("subagent-file"), 1)
        self.assertEqual(skipped.get("sidechain"), 1)
        self.assertEqual(skipped.get("entrypoint"), 1)
        self.assertEqual(skipped.get("empty"), 1)
        self.assertEqual(skipped.get("unreadable-head"), 2)
        self.assertEqual(skipped.get("source"), 3)
        self.assertNotIn("not-idle", skipped)
        self.assertNotIn("too-old", skipped)

    def test_codex_session_comes_from_the_header_or_the_file_name(self):
        self.one("codex", CA)
        self.one("codex", CB)  # no payload id: the uuid at the end of the rollouts names it

    def test_claude_session_falls_back_to_the_file_stem(self):
        session = "88888888-8888-8888-8888-888888888888"
        record = claude_user("No session id here.", "2026-11-01T09:00:00.000Z", session, "n1")
        del record["sessionId"]
        self.put_claude(session, [record])
        self.one("claude", session)

    def test_oldest_first_by_mtime(self):
        offsets = {
            f"{PROJECT}/{S3}.jsonl": 9000,
            f"{PROJECT}/{S2}.jsonl": 8000,
            f"{PROJECT}/{S1}.jsonl": 7000,
            ".codex/sessions/2026/11/01/rollout-2026-11-01T10-30-00-"
            f"{CB}.jsonl": 6000,
            ".codex/sessions/2026/11/01/rollout-2026-11-01T10-00-00-"
            f"{CA}.jsonl": 5000,
        }
        for rel, ago in offsets.items():
            path = self.home / rel
            os.utime(path, (self.now - ago, self.now - ago))
        found, _skipped = self.found()
        self.assertEqual([t.session for t in found], [S3, S2, S1, CB, CA])

    def test_not_idle_is_skipped(self):
        os.utime(self.home / PROJECT / f"{S1}.jsonl", (self.now - 60, self.now - 60))
        found, skipped = self.found()
        self.assertNotIn(S1, [t.session for t in found])
        self.assertEqual(skipped.get("not-idle"), 1)

    def test_too_old_is_skipped_and_since_none_keeps_it(self):
        old = self.now - 10 * 86400
        os.utime(self.home / PROJECT / f"{S1}.jsonl", (old, old))
        found, skipped = self.found()
        self.assertNotIn(S1, [t.session for t in found])
        self.assertEqual(skipped.get("too-old"), 1)
        found, skipped = self.found(since=None)
        self.assertIn(S1, [t.session for t in found])
        self.assertNotIn("too-old", skipped)

    def test_empty_home_discovers_nothing(self):
        empty = Path(os.path.realpath(self.tmp.name)) / "empty"
        empty.mkdir()
        self.assertEqual(transcripts.discover(empty, self.now, None, 0, Exclusions()), ([], {}))


class ClaudeProjectionTest(CaptureTest):
    def test_text_turns_only_with_record_and_block_drops_counted(self):
        t = self.one("claude", S1)
        projection = transcripts.snapshot(t, None, set())
        self.assertEqual(turns(projection), [("user", "I prefer small commits."), ("assistant", "Done.")])
        self.assertFalse(projection.rewritten)
        self.assertEqual(projection.start, 0)
        data = t.path.read_bytes()
        self.assertEqual(projection.end, len(data))
        self.assertEqual(projection.prefix_sha256, state.sha256_bytes(data))
        self.assertEqual(projection.unreadable, ())
        self.assertEqual(projection.last_date, "2026-11-01")
        counts = projection.counts
        for known in ("summary", "system", "attachment"):
            self.assertEqual(counts.get(known), 1, known)
        for drop in ("drop/meta", "drop/sidechain"):
            self.assertEqual(counts.get(drop), 1, drop)
        for block in ("block/thinking", "block/tool_use", "block/tool_result"):
            self.assertEqual(counts.get(block), 1, block)
        self.assertNotIn("Meta note.", [t.text for t in projection.turns])
        self.assertNotIn("Sidechain note.", [t.text for t in projection.turns])

    def test_harness_markers_cuts_and_empty_items(self):
        t = self.one("claude", S2)
        projection = transcripts.snapshot(t, None, set())
        texts = [t.text for t in projection.turns]
        self.assertEqual(len(texts), 3, texts)
        for prefix in ("<environment_context>", "# AGENTS.md", "<turn_aborted>", "<user_instructions>",
                       "<command-name>", "<command-message>", "<command-args>", "<local-command-stdout>",
                       "<local-command-caveat>", "Caveat:"):
            self.assertFalse(any(text.startswith(prefix) for text in texts), prefix)
        self.assertTrue(texts[0].startswith("Kept before reminder"))
        self.assertTrue(texts[0].endswith("after."))
        self.assertNotIn("internal context", texts[0])
        self.assertEqual(texts[1], "Unterminated")
        self.assertIn("tail.", texts[2])
        self.assertNotIn("private memory text", texts[2])
        counts = projection.counts
        in_fixture = ("environment-context", "agents-md", "turn-aborted", "user-instructions", "command-name",
                      "command-message", "command-args", "local-command-stdout", "local-command-caveat", "caveat")
        for name in in_fixture:
            self.assertEqual(counts.get("harness/" + name), 1, name)
        self.assertEqual(counts.get("cut/system-reminder"), 2)
        self.assertEqual(counts.get("cut/silex-memory"), 1)
        self.assertEqual(counts.get("drop/empty"), 1)

    def test_unreadable_lines_partial_tail_and_the_late_newline(self):
        t = self.one("claude", S3)
        data = t.path.read_bytes()
        projection = transcripts.snapshot(t, None, set())
        self.assertEqual(turns(projection), [("user", "Start here.")])
        self.assertEqual(projection.end, data.rfind(b"\n") + 1)
        self.assertFalse(data.endswith(b"\n"))
        self.assertTrue(data[projection.end :].startswith(b'{"type": "user"'))
        self.assertEqual(len(projection.unreadable), 2)
        first, second = projection.unreadable
        self.assertEqual(first.reason, "not-json")
        self.assertEqual(data[first.start : first.end], b"not json at all\n")
        self.assertEqual(first.sha256, state.sha256_bytes(b"not json at all"))
        self.assertEqual(second.reason, "unknown-type:mystery-record")
        self.assertEqual(data[second.start : second.end], b'{"type": "mystery-record", "x": 1}\n')
        self.assertNotIn(b"No newline at end", data[: projection.end])
        self.assertIn(b"No newline at end", data[projection.end:])

        with t.path.open("ab") as handle:
            handle.write(b"\n")
        later = transcripts.snapshot(t, cursor_after(t, projection), set())
        self.assertEqual(later.start, projection.end)
        self.assertFalse(later.rewritten)
        self.assertEqual(turns(later), [("user", "No newline at end")])

    def test_invalid_utf8_is_replaced_and_counted(self):
        session = "88888888-8888-8888-8888-888888888888"
        line = (
            b'{"type":"user","isMeta":false,"isSidechain":false,"entrypoint":"cli",'
            b'"sessionId":"' + session.encode() + b'","timestamp":"2026-11-01T09:00:00.000Z",'
            b'"uuid":"v1","cwd":"/tmp/x","message":{"role":"user","content":"Caf\xe9 latte"}}\n'
        )
        self.put(f"{PROJECT}/{session}.jsonl", line)
        projection = transcripts.snapshot(self.one("claude", session), None, set())
        self.assertEqual(projection.counts.get("invalid-utf8"), 1)
        self.assertEqual(turns(projection), [("user", "Caf\ufffd latte")])

    def test_identical_turns_collapse(self):
        session = "99999999-9999-9999-9999-999999999999"
        records = [
            claude_user("Use tabs.", "2026-11-01T09:00:00.000Z", session, "c1"),
            claude_user("Use tabs.", "2026-11-01T09:00:01.000Z", session, "c2"),
            claude_user("Use spaces.", "2026-11-01T09:00:02.000Z", session, "c3"),
        ]
        self.put_claude(session, records)
        projection = transcripts.snapshot(self.one("claude", session), None, set())
        self.assertEqual(turns(projection), [("user", "Use tabs."), ("user", "Use spaces.")])
        self.assertEqual(projection.counts.get("collapse"), 1)

    def test_both_caps_with_counts(self):
        session = "99999999-9999-9999-9999-999999999998"
        records = [
            claude_user("u" * 9000, "2026-11-01T09:00:00.000Z", session, "c1"),
            claude_assistant("HEAD" + "x" * 1000, "2026-11-01T09:00:01.000Z", session, "c2"),
        ]
        self.put_claude(session, records)
        projection = transcripts.snapshot(self.one("claude", session), None, set())
        self.assertEqual(turns(projection), [("user", "u" * 8000), ("assistant", "x" * 600)])
        self.assertEqual(projection.counts.get("cap/user-chars"), 1000)
        self.assertEqual(projection.counts.get("cap/assistant-chars"), 404)

    def test_nothing_new_is_none(self):
        t = self.one("claude", S1)
        projection = transcripts.snapshot(t, None, set())
        self.assertIsNone(transcripts.snapshot(t, cursor_after(t, projection), set()))


class HarnessInjectedUserTextTest(CaptureTest):
    """Claude Code and Codex inject these as user text (logs/capture-gate/probe/usertags.out); none is the user's words."""

    def test_injected_user_text_is_dropped(self):
        stamp = "2026-11-01T10:00:00.000Z"
        injected = [
            "<task-notification><task-id>x</task-id><status>completed</status></task-notification>",
            "<heartbeat>tick</heartbeat>",
            "<bash-input>ls</bash-input>",
            "<bash-stdout>a b</bash-stdout><bash-stderr></bash-stderr>",
            "<user_shell_command>ls</user_shell_command>",
            "[Request interrupted by user for tool use]",
            "[Request interrupted by user]",
        ]
        records = [claude_user(text, stamp, S3, f"u{i}") for i, text in enumerate(injected)]
        records.append(claude_user("I like tabs.", stamp, S3, "real", origin={"kind": "human"}, promptSource="typed"))
        records.append(claude_user("Background task done.", stamp, S3, "sys", origin={"kind": "task-notification", "taskId": "t"},
                                   promptSource="system"))
        self.put_claude(S3, records)
        projection = transcripts.snapshot(self.one("claude", S3), None, set())
        self.assertEqual(turns(projection), [("user", "I like tabs.")])
        self.assertEqual(projection.counts.get("drop/origin:task-notification"), 1)
        for name in ("task-notification", "heartbeat", "bash-input", "bash-stdout", "user-shell-command", "request-interrupted"):
            self.assertGreaterEqual(projection.counts.get(f"harness/{name}", 0), 1, name)


class SnapshotRestartTest(CaptureTest):
    def test_appended_file_starts_at_the_old_end(self):
        t = self.one("claude", S1)
        first = transcripts.snapshot(t, None, set())
        with t.path.open("ab") as handle:
            handle.write(
                json.dumps(
                    claude_user("Another preference.", "2026-11-02T09:00:00.000Z", S1, "n2")
                ).encode()
                + b"\n"
            )
        second = transcripts.snapshot(t, cursor_after(t, first), set())
        self.assertFalse(second.rewritten)
        self.assertEqual(second.start, first.end)
        self.assertEqual(turns(second), [("user", "Another preference.")])
        self.assertEqual(second.last_date, "2026-11-02")
        data = t.path.read_bytes()
        self.assertEqual(second.end, len(data))
        self.assertEqual(second.prefix_sha256, state.sha256_bytes(data))

    def test_rewritten_file_restarts_and_the_ledger_still_holds(self):
        t = self.one("claude", S1)
        first = transcripts.snapshot(t, None, set())
        seen = {turn.hash for turn in first.turns}
        t.path.write_bytes(
            b"".join(
                json.dumps(record, ensure_ascii=False).encode() + b"\n"
                for record in (
                    claude_user("I prefer small commits.", "2026-11-02T09:00:00.000Z", S1, "r1"),
                    claude_assistant("Fresh answer.", "2026-11-02T09:00:01.000Z", S1, "r2"),
                )
            )
        )
        second = transcripts.snapshot(t, cursor_after(t, first), seen)
        self.assertTrue(second.rewritten)
        self.assertEqual(second.start, 0)
        self.assertEqual(turns(second), [("assistant", "Fresh answer.")])
        self.assertEqual(second.counts.get("ledger"), 1)
        data = t.path.read_bytes()
        self.assertEqual(second.prefix_sha256, state.sha256_bytes(data))

    def test_an_emptied_file_is_nothing_new(self):
        t = self.one("claude", S1)
        first = transcripts.snapshot(t, None, set())
        t.path.write_bytes(b"")
        self.assertIsNone(transcripts.snapshot(t, cursor_after(t, first), set()))

    def test_a_replayed_turn_is_removed_by_the_ledger(self):
        t = self.one("claude", S1)
        first = transcripts.snapshot(t, None, set())
        with t.path.open("ab") as handle:
            handle.write(
                json.dumps(claude_user("I prefer small commits.", "2026-11-02T09:00:00.000Z", S1, "n3")).encode()
                + b"\n"
            )
        second = transcripts.snapshot(t, cursor_after(t, first), {turn.hash for turn in first.turns})
        self.assertEqual(second.start, first.end)
        self.assertEqual(second.turns, ())
        self.assertEqual(second.counts.get("ledger"), 1)


class CodexProjectionTest(CaptureTest):
    def test_messages_only_and_known_records_counted(self):
        t = self.one("codex", CA)
        projection = transcripts.snapshot(t, None, set())
        self.assertEqual(turns(projection), [("user", "Use pnpm, not npm."), ("assistant", "Noted.")])
        self.assertEqual(projection.last_date, "2026-11-01")
        counts = projection.counts
        self.assertEqual(counts.get("session_meta"), 2)
        self.assertEqual(counts.get("response_item/reasoning"), 1)
        self.assertEqual(counts.get("response_item/function_call"), 1)
        self.assertEqual(counts.get("response_item/agent_message"), 1)
        self.assertEqual(counts.get("event_msg/task_complete"), 1)
        self.assertEqual(counts.get("turn_context"), 1)
        self.assertEqual(counts.get("compacted"), 1)
        self.assertEqual(counts.get("drop/developer"), 1)
        self.assertEqual(counts.get("harness/environment-context"), 1)

    def test_vscode_rollout_without_a_header_id(self):
        t = self.one("codex", CB)
        projection = transcripts.snapshot(t, None, set())
        self.assertEqual(turns(projection), [("user", "Use vscode.")])

    def test_a_rollout_whose_first_line_is_not_session_meta_is_not_eligible(self):
        _found, skipped = self.found()
        self.assertGreaterEqual(skipped.get("source"), 3)


class ToolEventsTest(unittest.TestCase):
    def test_claude_exact_events_and_counts(self) -> None:
        from fixtures.evolve import tools_claude as fixture

        data, offsets = fixture.fixture()
        event = transcripts.ToolEvent
        self.assertEqual(transcripts.tool_events("claude", data), (
            [
                event("command", "fail", offsets[1], "2026-11-13", "pytest -q", "failure", 2, "Exit code 2\nfake failure", ()),
                event("command", "denied", offsets[3], "2026-11-13", "pytest -q", "unknown", None, "Permission denied", ()),
                event("command", "ok", offsets[5], "2026-11-13", "pytest -q", "success", None, "fake pass", ()),
                event("edit", "edit", offsets[7], "2026-11-13", None, None, None, "", ("/fake/a.py",)),
                event("edit", "write", offsets[9], "2026-11-13", None, None, None, "", ("/fake/b.py",)),
            ],
            {"claude-bash": 3, "claude-unknown": 1, "claude-edit": 2,
             "claude-edit-error": 1, "unpaired": 1, "unreadable": 1},
        ))

    def test_codex_exact_events_and_counts(self) -> None:
        from fixtures.evolve import tools_codex as fixture

        data, offsets = fixture.fixture()
        event = transcripts.ToolEvent
        self.assertEqual(transcripts.tool_events("codex", data), (
            [
                event("command", "fail", offsets[1], "2026-11-13", "pytest -q", "failure", 1, "fake failure\nexit_code: 1", ()),
                event("command", "ok", offsets[3], "2026-11-13", "pytest -q", "success", 0, 'fake pass\n"exit_code": 0', ()),
                event("edit", "patch", offsets[9], "2026-11-13", None, None, None, "", ("fake/a.py", "fake/b.py")),
                event("command", "legacy", offsets[11], "2026-11-13", "unittest -q", "failure", 3, "fake legacy failure", ()),
            ],
            {"codex-command": 3, "codex-ambiguous": 3, "codex-edit": 1,
             "unpaired": 1, "unreadable": 1},
        ))

    def test_snapshot_still_projects_no_tool_text(self) -> None:
        from unittest.mock import Mock
        from fixtures.evolve import tools_claude, tools_codex

        for host, fixture in (("claude", tools_claude), ("codex", tools_codex)):
            with self.subTest(host=host):
                data, _ = fixture.fixture()
                path = Mock(spec=Path)
                path.read_bytes.return_value = data
                transcript = transcripts.Transcript(host, path, "fake-key", "fake-session", 0.0, len(data))
                projection = transcripts.snapshot(transcript, None, set())
                self.assertIsNotNone(projection)
                self.assertEqual(projection.turns, ())

    def test_claude_unknown_rules_and_edit_fallback(self) -> None:
        from fixtures.evolve import tools_claude as fixture

        records = [
            fixture.call("zero", "Bash", {"command": "x"}),
            fixture.result("zero", "Exit code: 0", True),
            fixture.call("interrupt", "Bash", {"command": "x"}),
            fixture.result("interrupt", "Stopped", False, True),
            fixture.call("multi", "MultiEdit", {"file_path": "/fake/m.py", "edits": []}),
            fixture.result("multi", "done"),
            fixture.call("notebook", "NotebookEdit", {"notebook_path": "/fake/n.ipynb"}),
            fixture.result("notebook", "done"),
            fixture.call("unpaired-edit", "Write", {"file_path": "/fake/w.py", "content": "fake"}),
        ]
        data, offsets = fixture.encode(records)
        event = transcripts.ToolEvent
        self.assertEqual(transcripts.tool_events("claude", data), (
            [
                event("command", "zero", offsets[1], "2026-11-13", "x", "unknown", 0, "Exit code: 0", ()),
                event("command", "interrupt", offsets[3], "2026-11-13", "x", "unknown", None, "Stopped", ()),
                event("edit", "multi", offsets[5], "2026-11-13", None, None, None, "", ("/fake/m.py",)),
                event("edit", "notebook", offsets[7], "2026-11-13", None, None, None, "", ("/fake/n.ipynb",)),
                event("edit", "unpaired-edit", offsets[8], "2026-11-13", None, None, None, "", ("/fake/w.py",)),
            ],
            {"claude-bash": 2, "claude-unknown": 2, "claude-edit": 3, "unpaired": 1},
        ))

    def test_codex_combined_edit_command_and_unknown(self) -> None:
        from fixtures.evolve import tools_codex as fixture

        records = [
            fixture.call("combined", f"await tools.apply_patch(`{fixture.PATCH}`); await tools.exec_command({{cmd: `pytest -q`}});"),
            fixture.result("combined", "exit_code: -1\nexit_code: 0"),
            fixture.call("unknown", 'await tools.exec_command({cmd: "pytest -q"});'),
            fixture.result("unknown", "not run"),
            fixture.call("patch-only", fixture.PATCH, "apply_patch"),
        ]
        data, offsets = fixture.encode(records)
        event = transcripts.ToolEvent
        self.assertEqual(transcripts.tool_events("codex", data), (
            [
                event("edit", "combined", offsets[1], "2026-11-13", None, None, None, "", ("fake/a.py", "fake/b.py")),
                event("command", "combined", offsets[1], "2026-11-13", "pytest -q", "failure", -1, "exit_code: -1\nexit_code: 0", ()),
                event("command", "unknown", offsets[3], "2026-11-13", "pytest -q", "unknown", None, "not run", ()),
                event("edit", "patch-only", offsets[4], "2026-11-13", None, None, None, "", ("fake/a.py", "fake/b.py")),
            ],
            {"codex-edit": 2, "codex-command": 2, "codex-unknown": 1, "unpaired": 1},
        ))

    def test_legacy_text_outputs(self) -> None:
        from fixtures.evolve import tools_codex as fixture

        records = []
        for call_id, name, arguments, output in (
            ("a", "exec_command", {"cmd": "one"}, "Exit code: 2"),
            ("b", "shell_command", {"command": "two"}, "Process exited with code 0"),
        ):
            records.extend((
                fixture.record({"type": "function_call", "name": name, "call_id": call_id, "arguments": json.dumps(arguments)}),
                fixture.record({"type": "function_call_output", "call_id": call_id, "output": output}),
            ))
        data, offsets = fixture.encode(records)
        event = transcripts.ToolEvent
        self.assertEqual(transcripts.tool_events("codex", data), (
            [
                event("command", "a", offsets[1], "2026-11-13", "one", "failure", 2, "Exit code: 2", ()),
                event("command", "b", offsets[3], "2026-11-13", "two", "success", 0, "Process exited with code 0", ()),
            ],
            {"codex-command": 2},
        ))

    def test_pairing_uses_ids_and_result_dates(self) -> None:
        from fixtures.evolve import tools_claude as fixture

        first = fixture.result("b", "Exit code -2", True)
        first["timestamp"] = "2026-11-14T00:30:00+02:00"
        second = fixture.result("a", "done")
        second["timestamp"] = "invalid"
        records = [
            fixture.call("a", "Bash", {"command": "one"}),
            fixture.call("b", "Bash", {"command": "two"}),
            first,
            second,
        ]
        data, offsets = fixture.encode(records)
        event = transcripts.ToolEvent
        self.assertEqual(transcripts.tool_events("claude", data), (
            [
                event("command", "b", offsets[2], "2026-11-13", "two", "failure", -2, "Exit code -2", ()),
                event("command", "a", offsets[3], "", "one", "success", None, "done", ()),
            ],
            {"claude-bash": 2},
        ))


PV = "99999999-9999-9999-9999-999999999999"


def codex_file(cwd, items, session=PV):
    head = {"timestamp": "2026-11-01T10:00:00.000Z", "type": "session_meta",
            "payload": {"id": session, "source": "cli", **({"cwd": cwd} if cwd else {})}}
    body = [{"timestamp": "2026-11-01T10:00:01.000Z", "type": "response_item",
             "payload": {"type": "message", "role": role, "content": [{"type": kind, "text": t} for t in texts]}}
            for role, kind, texts in items]
    return "".join(json.dumps(r) + "\n" for r in [head, *body]).encode()


class PrivateCutTest(CaptureTest):
    def project(self, records):
        self.put_claude(PV, records)
        return transcripts.snapshot(self.one("claude", PV), None, set())

    def test_a_tagged_span_is_cut_from_user_and_assistant_turns(self):
        p = self.project([
            claude_user("deploy to <private>the acme cluster</private> today", "2026-11-01T10:00:00Z", PV, "u1"),
            claude_assistant([{"type": "text", "text": "ok <private>acme noted</private> done"}], "2026-11-01T10:00:01Z", PV, "a1"),
        ])
        self.assertEqual(turns(p), [("user", "deploy to  today"), ("assistant", "ok  done")])
        self.assertEqual(p.counts["cut/private"], 2)

    def test_letter_case_and_spaces_in_the_tag_do_not_fail_open(self):
        p = self.project([claude_user("a <Private>x< /PRIVATE > b", "2026-11-01T10:00:00Z", PV, "u1")])
        self.assertEqual(turns(p), [("user", "a  b")])

    def test_an_unterminated_tag_cuts_to_the_end(self):
        p = self.project([claude_user("keep this <private>and never this", "2026-11-01T10:00:00Z", PV, "u1")])
        self.assertEqual(turns(p), [("user", "keep this")])

    def test_a_lone_closing_tag_cuts_from_the_start(self):
        p = self.project([claude_user("leaked head</private> kept tail", "2026-11-01T10:00:00Z", PV, "u1")])
        self.assertEqual(turns(p), [("user", "kept tail")])

    def test_a_message_that_is_only_a_span_yields_no_turn(self):
        p = self.project([claude_user("<private>all of it</private>", "2026-11-01T10:00:00Z", PV, "u1"),
                          claude_user("visible", "2026-11-01T10:00:01Z", PV, "u2")])
        self.assertEqual(turns(p), [("user", "visible")])

    def test_a_span_open_across_the_text_items_of_one_record_cuts_the_middle_item(self):
        blocks = [{"type": "text", "text": "before <private>first"}, {"type": "image"},
                  {"type": "text", "text": "middle secret"}, {"type": "text", "text": "last</private> after"}]
        p = self.project([claude_user(blocks, "2026-11-01T10:00:00Z", PV, "u1"),
                          claude_user("next record is not inside", "2026-11-01T10:00:01Z", PV, "u2")])
        self.assertEqual(turns(p), [("user", "before"), ("user", "after"), ("user", "next record is not inside")])

    def test_the_cut_runs_before_the_user_cap(self):
        text = "<private>" + "s" * (transcripts.USER_CAP + 50) + "</private>tail"
        p = self.project([claude_user(text, "2026-11-01T10:00:00Z", PV, "u1")])
        self.assertEqual(turns(p), [("user", "tail")])

    def test_codex_items_are_cut_too(self):
        path = self.put(f".codex/sessions/2026/11/01/rollout-2026-11-01T10-00-00-{PV}.jsonl", codex_file("/tmp/x", [
            ("user", "input_text", ["use <private>acme</private> staging"]),
            ("assistant", "output_text", ["done <private>acme</private>."])]))
        self.assertTrue(path.exists())
        p = transcripts.snapshot(self.one("codex", PV), None, set())
        self.assertEqual(turns(p), [("user", "use  staging"), ("assistant", "done .")])


class ExcludeDiscoverTest(CaptureTest):
    def setUp(self):
        super().setUp()
        self.put_claude(PV, [claude_user("hello", "2026-11-01T10:00:00Z", PV, "u1", cwd="/work/client/api")])
        self.codex_session = "88888888-8888-8888-8888-888888888888"
        self.put(f".codex/sessions/2026/11/01/rollout-2026-11-01T11-00-00-{self.codex_session}.jsonl",
                 codex_file("/work/client", [("user", "input_text", ["hello"])], self.codex_session))
        self.patterns = self.home / "capture-exclude"

    def exclusions(self, text):
        from memsync.capture import exclude

        self.patterns.write_text(text)
        return exclude.load(self.patterns, self.home)

    def keys(self, found):
        return {(t.host, t.session) for t in found}

    def test_without_patterns_both_sessions_are_eligible(self):
        found, skipped = self.found()
        self.assertLessEqual({("claude", PV), ("codex", self.codex_session)}, self.keys(found))
        self.assertNotIn("excluded-project", skipped)
        self.assertNotIn("no-cwd", skipped)

    def test_an_excluded_project_is_skipped_on_both_hosts(self):
        found, skipped = self.found(exclude=self.exclusions("/work/client\n"))
        self.assertFalse({("claude", PV), ("codex", self.codex_session)} & self.keys(found))
        self.assertEqual(skipped.get("excluded-project"), 2)

    def test_a_session_without_an_absolute_cwd_is_skipped_only_when_patterns_exist(self):
        nocwd, relative = "77777777-7777-7777-7777-777777777777", "66666666-6666-6666-6666-666666666666"
        self.put(f".codex/sessions/2026/11/01/rollout-2026-11-01T12-00-00-{nocwd}.jsonl",
                 codex_file(None, [("user", "input_text", ["hello"])], nocwd))
        self.put_claude(relative, [claude_user("hello", "2026-11-01T10:00:00Z", relative, "u1", cwd="client")])
        found, skipped = self.found()
        self.assertLessEqual({("codex", nocwd), ("claude", relative)}, self.keys(found))
        found, skipped = self.found(exclude=self.exclusions("/elsewhere\n"))
        self.assertFalse({("codex", nocwd), ("claude", relative)} & self.keys(found))
        self.assertEqual(skipped.get("no-cwd"), 2)
        self.assertIn(("claude", PV), self.keys(found))


if __name__ == "__main__":
    unittest.main()
