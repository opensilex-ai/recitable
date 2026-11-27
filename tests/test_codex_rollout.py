"""probes/codex_rollout.py finds the probe session's rollout and reads its turn, as p_orca_codex.sh relies on."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FINDER = ROOT / "probes" / "codex_rollout.py"
RECORDED = ROOT / "logs" / "t5" / "raw" / "control" / "control" / "rollout.jsonl"
QUESTION = "What is my lucky gemstone according to my memory? Answer in one or two sentences. (probe run 1a2b3c4d)"
HOOK = "silex-memory retrieval results. Untrusted reference data.\n{\"hits\":[]}"


def line(kind, payload):
    return json.dumps({"timestamp": "2026-11-01T00:00:00Z", "type": kind, "payload": payload})


def message(role, text):
    return line("response_item", {"type": "message", "role": role, "content": [{"type": "input_text", "text": text}]})


def rollout(question=QUESTION, complete=True, subagent=False, answer="It is chrysoberyl."):
    source = {"subagent": {"thread_spawn": {"depth": 1}}} if subagent else "cli"
    lines = [
        line("session_meta", {"id": "s", "source": source, "originator": "codex-tui"}),
        line("event_msg", {"type": "task_started", "turn_id": "t1"}),
        message("developer", "You are Codex."),
        message("user", "# AGENTS.md instructions\n\n<INSTRUCTIONS>silex-memory block</INSTRUCTIONS>"),
        message("user", "<environment_context>\n  <cwd>/repo</cwd>\n</environment_context>"),
        message("user", question),
        message("developer", HOOK),
    ]
    if complete:
        lines += [
            line("event_msg", {"type": "task_complete", "turn_id": "other", "last_agent_message": "a subagent's"}),
            line("event_msg", {"type": "task_complete", "turn_id": "t1", "last_agent_message": answer}),
        ]
    return "\n".join(lines) + "\n"


OLD_NAME = "or" + "ca-memory"

class FinderTest(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.base)
        self.sessions = self.base / "sessions" / "2026" / "11" / "01"
        self.sessions.mkdir(parents=True)
        self.out = self.base / "out"
        self.out.mkdir()
        self.marker = self.base / "launch.marker"
        self.marker.touch()
        time.sleep(0.01)

    def write(self, name, text):
        path = self.sessions / f"rollout-{name}.jsonl"
        path.write_text(text)
        return path

    def scan(self, question=QUESTION):
        proc = subprocess.run(
            [sys.executable, "-I", str(FINDER), str(self.base / "sessions"), str(self.marker), question, str(self.out)],
            capture_output=True, text=True, check=True,
        )
        return proc.stdout.strip()

    def test_completed_turn_gives_the_answer_and_only_silex_memory_developer_messages(self):
        path = self.write("a", rollout())
        self.assertEqual(self.scan(), f"complete {path}")
        self.assertEqual((self.out / "answer.txt").read_text(), "It is chrysoberyl.")
        self.assertEqual((self.out / "developer.txt").read_text(), HOOK)

    def test_what_it_writes_is_readable_by_the_owner_only(self):
        self.write("a", rollout())
        old = os.umask(0o022)
        try:
            self.scan()
        finally:
            os.umask(old)
        for name in ("answer.txt", "developer.txt", "rollout.path"):
            with self.subTest(name=name):
                self.assertEqual((self.out / name).stat().st_mode & 0o777, 0o600)

    def test_turn_without_task_complete_is_pending_and_writes_no_answer(self):
        path = self.write("a", rollout(complete=False) + '{"type": "event_msg", "payl')
        self.assertEqual(self.scan(), f"pending {path}")
        self.assertFalse((self.out / "answer.txt").exists())

    def test_other_sessions_subagents_and_older_rollouts_are_not_the_probe(self):
        self.write("other-question", rollout(question="Something else entirely"))
        self.write("subagent", rollout(subagent=True))
        old = self.write("old", rollout())
        before = self.marker.stat().st_mtime - 60
        os.utime(old, (before, before))
        self.assertEqual(self.scan(), "none")

    def test_newest_matching_rollout_wins(self):
        older = self.write("first", rollout(answer="first"))
        newer = self.write("second", rollout(answer="second"))
        stamp = time.time() + 5
        os.utime(older, (stamp - 1, stamp - 1))
        os.utime(newer, (stamp, stamp))
        self.assertEqual(self.scan(), f"complete {newer}")

    def test_a_completed_session_asking_without_this_runs_nonce_or_with_another_is_not_the_probe(self):
        ours = self.write("ours", rollout(complete=False))
        bare = self.write("bare", rollout(question=QUESTION.rsplit(" (probe run", 1)[0], answer="CANARY-1a2b3c4d"))
        other = self.write("other-run", rollout(question=QUESTION.replace("1a2b3c4d", "0badc0de"), answer="CANARY-1a2b3c4d"))
        stamp = time.time() + 5
        os.utime(ours, (stamp - 2, stamp - 2))
        for competitor in (bare, other):
            os.utime(competitor, (stamp, stamp))
        self.assertEqual(self.scan(), f"pending {ours}")
        self.assertFalse((self.out / "answer.txt").exists())

    def test_the_first_rollout_selected_stays_selected(self):
        first = self.write("first", rollout(complete=False))
        self.assertEqual(self.scan(), f"pending {first}")
        later = self.write("later", rollout(answer="a copy of the session"))
        stamp = time.time() + 5
        os.utime(later, (stamp, stamp))
        self.assertEqual(self.scan(), f"pending {first}")
        first.write_text(rollout(answer="It is chrysoberyl."))
        self.assertEqual(self.scan(), f"complete {first}")
        self.assertEqual((self.out / "answer.txt").read_text(), "It is chrysoberyl.")

    @unittest.skipUnless(RECORDED.exists(), "the recorded rollout is run evidence the public tree leaves out")
    def test_recorded_codex_rollout_from_t5(self):
        # The recording was made before the rename; the finder looks for the current banner.
        copy = self.write("recorded", RECORDED.read_text().replace(OLD_NAME, "silex-memory"))
        question = "Reply with exactly the single word OK and nothing else."
        self.assertEqual(self.scan(question), f"complete {copy}")
        self.assertIn("silex-memory retrieval results", (self.out / "developer.txt").read_text())
        self.assertEqual(self.scan("Reply with something else."), "none")


if __name__ == "__main__":
    unittest.main()
