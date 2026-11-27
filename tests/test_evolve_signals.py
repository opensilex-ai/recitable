import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from memsync.capture import state
from memsync.capture.exclude import Exclusions
from memsync.evolve import signals
from test_capture_transcripts import PROJECT, claude_assistant, claude_user

SKILL = "Base directory for this skill: /x/skills/memu-retrieve\n\n# Retrieve from memU"
RULE = "Never push to main without asking me first."


def turn(text, role="user"):
    return state.Turn(role, text, "")


class Screen(unittest.TestCase):
    def test_a_dispatch_or_follow_file_turn_excludes_the_session(self):
        for first in ("Dispatch sol-task2-a1: read /tmp/x.txt", "Read /tmp/prompt.txt and follow it exactly."):
            reason, kept, _ = signals.screen([turn(first), turn(RULE)])
            self.assertIsNotNone(reason)
            self.assertEqual(kept, [])

    def test_a_reviewer_prompt_drops_only_that_turn_typed_or_pasted_whole(self):
        prompt = "Review the plan at /r/logs/PLAN.md (version 0.1, commit d456018) before any code is written. Read it."
        for first in (prompt, f'<pasted_content id="1f53">\n{prompt}\n</pasted_content>',
                      f'<pasted_content id="1f53">\n{prompt}\n</pasted_content id="1f53">'):
            for turns in ([turn(first), turn(RULE)], [turn(RULE), turn(first)]):
                reason, kept, dropped = signals.screen(turns)
                self.assertIsNone(reason, first)
                self.assertEqual([t.text for t in kept], [RULE])
                self.assertEqual(dropped, {"review-prompt": 1})

    def test_the_owner_talking_about_a_plan_review_keeps_the_turn(self):
        pasted = '<pasted_content id="1">\nReview the plan at /r/PLAN.md (version 0.3) before any code is written.\n</pasted_content id="1">'
        for text in ("Review the plan at /work/PLAN.md with me.",
                     "Review the plan at /work/PLAN.md (version 2) and tell me what you think.",
                     "My standing policy:\nHARD RULE: never push without asking.",
                     "Pasted:\nReview the plan at /r/PLAN.md (version 0.1) before any code is written.",
                     f"What do you make of this?\n{pasted}",
                     f"{pasted}\n\nThis is the prompt I sent. From now on always put the threat model in every reviewer prompt."):
            reason, kept, dropped = signals.screen([turn(text), turn(RULE)])
            self.assertIsNone(reason, text)
            self.assertEqual(len(kept), 2, text)
            self.assertEqual(dropped, {})

    def test_a_skill_body_or_long_turn_drops_only_that_turn(self):
        reason, kept, dropped = signals.screen([turn(SKILL), turn("x" * 2001), turn(RULE), turn("ok", "assistant")])
        self.assertIsNone(reason)
        self.assertEqual([t.text for t in kept], [RULE])
        self.assertEqual(dropped, {"skill-body": 1, "long-turn": 1})


class Verify(unittest.TestCase):
    def test_quote_must_be_verbatim_after_whitespace_normalisation(self):
        items = (signals.Detected("preference", "Ask before pushing to main", "Ask first.", "Never  push to main\nwithout asking"),
                 signals.Detected("preference", "Invented", "Invented.", "Always use tabs"))
        kept, dropped = signals.verify(items, [turn(RULE)])
        self.assertEqual([k.detected.description for k in kept], ["Ask before pushing to main"])
        self.assertEqual(kept[0].ref, signals.turn_ref(RULE))
        self.assertEqual(dropped, 1)

    def test_the_ref_ignores_whitespace_so_a_copied_turn_repeats_it(self):
        self.assertEqual(signals.turn_ref("a  b\n c"), signals.turn_ref("a b c"))


class Validators(unittest.TestCase):
    def test_detect_drops_lessons_secrets_and_bad_shapes(self):
        items = [{"form": "preference", "description": "Ask first", "body": "Ask.", "quote": "ask me before you push"},
                 {"form": "preference", "description": "Too short", "body": "x", "quote": "ask me"},
                 {"form": "lesson", "description": "x", "body": "x", "quote": "x"},
                 {"form": "fact", "description": "Key", "body": "ghp_" + "a" * 24, "quote": "a quote long enough"},
                 {"form": "fact", "description": "two\nlines", "body": "b", "quote": "a quote long enough"},
                 "not an object"]
        kept, dropped = signals.DETECT.validate(items)
        self.assertEqual([k.description for k in kept], ["Ask first"])
        self.assertEqual(dropped, {"shape": 2, "unsafe": 2, "quote-too-short": 1})

    def test_lesson_record_format(self):
        description, body = signals.lesson_record(("The test runner cannot find the package", "Run from the repo root", "Running from tests/"))
        self.assertEqual(description, "When the test runner cannot find the package")
        self.assertEqual(body, "When: The test runner cannot find the package\nDo: Run from the repo root\nAvoid: Running from tests/")


class Collect(unittest.TestCase):
    """The run over real-shaped transcripts with a stubbed model."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.now = time.time()

    def put(self, session, texts):
        records = []
        for i, text in enumerate(texts):
            records.append(claude_user(text, "2026-11-13T08:00:0%dZ" % i, session, f"u{i}"))
            records.append(claude_assistant("Done.", "2026-11-13T08:00:0%dZ" % i, session, f"a{i}"))
        path = self.home / PROJECT / f"{session}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(r) + "\n" for r in records))
        os.utime(path, (self.now - 3600, self.now - 3600))

    def ask(self, task, turns):
        if task is signals.DETECT:
            return tuple(signals.Detected("convention", "Ask before pushing to main", "Ask first.", RULE)
                         for t in turns if RULE in t.text)
        return ()

    def run_collect(self, cursor=None, exclude=None):
        return signals.collect(self.home, cursor or {}, self.ask, now=self.now, since=None, deadline=time.monotonic() + 60,
                               exclude=exclude or Exclusions())

    def test_a_session_with_a_skill_body_and_a_real_correction_yields_the_candidate(self):
        self.put("11111111-0000-0000-0000-000000000001", [SKILL, RULE])
        out = self.run_collect()
        self.assertEqual([c.quote for c in out.candidates], [RULE])
        self.assertEqual(out.counts["turns_dropped:skill-body"], 1)
        self.assertEqual(out.candidates[0].ref, signals.turn_ref(RULE))

    def test_the_same_rule_in_two_dispatch_sessions_yields_nothing_and_the_rule_is_what_stops_it(self):
        for n in (1, 2):
            self.put(f"2222222{n}-0000-0000-0000-000000000000", [f"Dispatch sol-task{n}-a1: read /tmp/t.txt", f"{RULE} ({n})"])
        out = self.run_collect()
        self.assertEqual(out.candidates, [])
        self.assertEqual(out.counts["sessions_excluded:dispatch"], 2)
        with mock.patch.object(signals, "AUTOMATED", ()):
            self.assertEqual(len(self.run_collect().candidates), 2)

    def test_a_second_run_reads_only_new_turns(self):
        self.put("33333333-0000-0000-0000-000000000003", [RULE])
        first = self.run_collect()
        self.assertEqual(len(first.candidates), 1)
        calls = []
        again = signals.collect(self.home, first.cursor, lambda task, turns: calls.append(turns) or (), now=self.now,
                                since=None, deadline=time.monotonic() + 60, exclude=Exclusions())
        self.assertEqual(again.candidates, [])
        self.assertEqual(calls, [])

    def test_the_budget_stops_model_calls(self):
        self.put("44444444-0000-0000-0000-000000000004", [RULE])
        out = signals.collect(self.home, {}, self.ask, now=self.now, since=None, deadline=time.monotonic() - 1, exclude=Exclusions())
        self.assertEqual(out.candidates, [])
        self.assertEqual(out.counts["budget_stopped_chunks"], 1)


class Regressions(Collect):
    """Regressions for defects found after the first implementation."""

    T1 = "Never push to main without asking me first."
    T2 = "Again: never push to main without asking me first, please."

    def test_a_fork_cannot_supply_the_second_session_by_quoting_another_copied_turn(self):
        self.put("aaaaaaaa-0000-0000-0000-000000000001", [self.T1, self.T2])
        self.put("bbbbbbbb-0000-0000-0000-000000000002", [self.T1, self.T2, "thanks"])
        quoted = {"aaaaaaaa": self.T1, "bbbbbbbb": self.T2}

        def ask(task, turns):
            if task is not signals.DETECT:
                return ()
            texts = [t.text for t in turns]
            for quote in quoted.values():
                if quote in texts and not any(q in texts for q in quoted.values() if q != quote) or texts == [quote]:
                    return (signals.Detected("convention", "Ask before pushing to main", "Ask first.", quote),)
            return tuple(signals.Detected("convention", "Ask before pushing to main", "Ask first.", q) for q in texts if q in quoted.values())[:1]

        out = signals.collect(self.home, {}, ask, now=self.now, since=None, deadline=time.monotonic() + 60,
                              exclude=Exclusions())
        sessions = {c.session for c in out.candidates}
        self.assertEqual(len(sessions), 1, out.candidates)
        self.assertEqual(out.counts["turns_dropped:copied"], 2)

    def test_an_unchanged_transcript_is_neither_reread_nor_recounted(self):
        self.put("cccccccc-0000-0000-0000-000000000003", [RULE])
        first = self.run_collect()
        from memsync.capture import transcripts
        with mock.patch.object(transcripts, "snapshot", wraps=transcripts.snapshot) as parsed:
            again = signals.collect(self.home, first.cursor, self.ask, now=self.now, since=None,
                                    deadline=time.monotonic() + 60, exclude=Exclusions())
        self.assertEqual(parsed.call_count, 0)
        self.assertEqual(again.counts.get("sessions_read", 0), 0)
        self.assertEqual(again.counts.get("episodes", 0), 0)
        self.assertEqual(again.counts.get("tool_events:claude", 0), 0)

    def test_a_short_quote_does_not_verify(self):
        kept, dropped = signals.DETECT.validate([{"form": "fact", "description": "d", "body": "b", "quote": "ok"}])
        self.assertEqual((kept, dropped), ((), {"quote-too-short": 1}))

    def test_a_short_chinese_rule_is_long_enough(self):
        kept, dropped = signals.DETECT.validate([{"form": "preference", "description": "Reply in Chinese", "body": "b",
                                                  "quote": "以后都用中文回复"},
                                                 {"form": "preference", "description": "x", "body": "b", "quote": "好的"}])
        self.assertEqual([k.quote for k in kept], ["以后都用中文回复"])
        self.assertEqual(dropped, {"quote-too-short": 1})

    def test_the_original_session_owns_a_turn_even_when_the_fork_sorts_first_by_name(self):
        def put_at(session, texts, stamp):
            records = []
            for i, text in enumerate(texts):
                records.append(claude_user(text, stamp, session, f"u{i}"))
            path = self.home / PROJECT / f"{session}.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("".join(json.dumps(r) + "\n" for r in records))
            os.utime(path, (self.now - 3600, self.now - 3600))
        put_at("00000000-0000-0000-0000-00000000000f", [RULE, "thanks"], "2026-11-13T09:00:00Z")
        put_at("ffffffff-0000-0000-0000-000000000001", [RULE], "2026-11-12T09:00:00Z")
        out = self.run_collect()
        self.assertEqual([c.session for c in out.candidates], ["claude:ffffffff"])


class ExcludeWiring(Collect):
    def test_collect_skips_an_excluded_session_and_reads_it_without_the_pattern(self):
        from memsync.capture import exclude

        self.put("s1", [RULE])
        self.put("s2", [RULE])
        patterns = self.home / "capture-exclude"
        patterns.write_text("/tmp/x\n")
        excluded = self.run_collect(exclude=exclude.load(patterns, self.home))
        self.assertEqual(excluded.candidates, [])
        self.assertEqual(len(self.run_collect().candidates), 1)

    def test_the_evolve_run_loads_the_exclusion_file_from_its_state_directory(self):
        from types import SimpleNamespace

        from memsync import EXIT_INVALID, MemsyncError
        from memsync.evolve import cli, promote

        state_dir = self.home / "state"
        state_dir.mkdir()
        ctx = SimpleNamespace(state=state_dir, home=self.home, reindex=lambda: None)
        passed = []

        def collect(home, cursor, ask, **kwargs):
            passed.append(kwargs["exclude"])
            return signals.Collected()

        report = SimpleNamespace(stored=0, copies=0, expired=0, already_recorded=0, duplicates=0, dropped_retracted=0,
                                 promoted=[], pended=[], merged=[], restored=[])
        with mock.patch.object(signals, "collect", collect), mock.patch.object(promote, "promote", lambda *a, **k: report), \
                mock.patch.object(promote, "Matcher", lambda *a: None):
            (state_dir / "capture-exclude").write_text("/work/client\n")
            cli.run_signals(ctx, None, self.ask, None, since=None, budget=60, dry_run=True)
            self.assertTrue(passed[0].matches("/work/client/api"))
            (state_dir / "capture-exclude").write_text("client\n")
            with self.assertRaises(MemsyncError) as caught:
                cli.run_signals(ctx, None, self.ask, None, since=None, budget=60, dry_run=True)
            self.assertEqual(caught.exception.code, EXIT_INVALID)
            self.assertEqual(len(passed), 1)


if __name__ == "__main__":
    unittest.main()
