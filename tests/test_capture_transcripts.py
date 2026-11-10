"""T2: discovery, eligibility and projection over synthetic transcripts (plan: Eligibility, Projection)."""

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from memsync.capture import state, transcripts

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

    def found(self, since=3 * 86400, idle=1800, now=None):
        return transcripts.discover(self.home, self.now if now is None else now, since, idle)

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
        self.assertEqual(transcripts.discover(empty, self.now, None, 0), ([], {}))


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
        self.assertEqual(counts.get("cut/orca-memory"), 1)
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


if __name__ == "__main__":
    unittest.main()
