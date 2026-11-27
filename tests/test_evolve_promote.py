import json
import unittest
from dataclasses import replace
from unittest import mock

from memsync import ontology as on
from memsync.evolve import policy, promote, signals
from test_ontology import Fixture, doc, ev, git, unit


def cand(session, ref, description="Ask before pushing to main", body="Ask first.", kind="m1", form="convention",
         created="2026-11-14"):
    method = "quote" if kind == "m1" else "exit-code"
    return promote.Candidate(promote.candidate_id(kind, session, ref, description), kind, form, description, body,
                             session, ref, "2026-11-13", "proj", method, quote="q" if kind == "m1" else "",
                             command="pytest -q" if kind == "m2" else "", created=created)


class Stub:
    """Embeddings: identical texts are identical vectors, others orthogonal; the same-rule answer is configurable."""

    def __init__(self, same=True):
        self.same, self.asked = same, 0
        self.index: dict[str, int] = {}

    def embed(self, text):
        key = text.split("\n", 1)[0]
        i = self.index.setdefault(key, len(self.index))
        return [1.0 if j == i else 0.0 for j in range(64)]

    def ask(self, task, turns):
        self.asked += 1
        return (self.same,)


class Promote(unittest.TestCase):
    def setUp(self):
        self.f = Fixture()
        self.addCleanup(self.f.tmp.cleanup)
        self.stub = Stub()
        self.matcher = promote.Matcher(self.stub.ask, self.stub.embed)

    def run_promote(self, *cands, dry_run=False):
        return promote.promote(self.f.store, cands, self.matcher, lambda: None, dry_run=dry_run)

    def test_two_independent_sessions_promote_an_active_record(self):
        first = self.run_promote(cand("claude:aaaa0001", "r1"))
        self.assertEqual(first.stored, 1)
        report = self.run_promote(cand("claude:bbbb0002", "r2"))
        self.assertEqual(report.promoted, ["memory/ask-before-pushing-to-main"])
        u = on.parse_unit((self.f.repo / on.unit_path("memory/ask-before-pushing-to-main")).read_bytes(), "u")
        self.assertEqual(sorted(e.method for e in u.evidence), ["model-durable", "model-match", "quote", "quote"])
        self.assertEqual(on.check(self.f.store.view()), [])
        self.assertEqual(list(promote.candidates_dir(self.f.store).glob("*.json")), [])
        self.assertEqual(self.f.status(), "")

    def test_one_session_twice_or_a_copied_history_does_not_promote(self):
        self.run_promote(cand("claude:aaaa0001", "r1"))
        self.assertEqual(self.run_promote(cand("claude:aaaa0001", "r9")).promoted, [])
        self.assertEqual(self.run_promote(cand("claude:aaaa0001", "r1")).duplicates, 1)
        self.assertEqual(self.run_promote(cand("claude:cccc0003", "r1")).promoted, [])

    def test_a_different_rule_or_a_different_form_does_not_promote(self):
        self.run_promote(cand("claude:aaaa0001", "r1"))
        self.stub.same = False
        self.assertEqual(self.run_promote(cand("claude:bbbb0002", "r2")).promoted, [])
        self.stub.same = True
        self.assertEqual(self.run_promote(cand("claude:dddd0004", "r4", form="preference")).promoted, [])

    def test_below_the_similarity_threshold_the_model_is_not_asked(self):
        self.run_promote(cand("claude:aaaa0001", "r1", description="Use uv"))
        self.run_promote(cand("claude:bbbb0002", "r2", description="Tabs not spaces"))
        self.assertEqual(self.stub.asked, 0)

    def test_a_match_with_an_active_record_appends_evidence(self):
        self.run_promote(cand("claude:aaaa0001", "r1"))
        self.run_promote(cand("claude:bbbb0002", "r2"))
        report = self.run_promote(cand("claude:eeee0005", "r5"))
        self.assertEqual(report.merged, ["memory/ask-before-pushing-to-main"])
        u = on.parse_unit((self.f.repo / on.unit_path("memory/ask-before-pushing-to-main")).read_bytes(), "u")
        self.assertIn("r5", [e.ref for e in u.evidence])

    def test_a_match_with_an_archived_record_restores_it_and_with_a_tombstone_drops(self):
        self.run_promote(cand("claude:aaaa0001", "r1"))
        self.run_promote(cand("claude:bbbb0002", "r2"))
        key = "memory/ask-before-pushing-to-main"
        raw = (self.f.repo / on.record_path(key)).read_bytes()
        u = on.parse_unit((self.f.repo / on.unit_path(key)).read_bytes(), "u")
        self.f.store.apply({self.f.p(on.record_path(key)): None, self.f.p(on.archive_path(key)): raw,
                            self.f.p(on.unit_path(key)): on.dump_unit(replace(u, status="archived"))}, rule="unused-60d")
        self.assertEqual(self.run_promote(cand("claude:ffff0006", "r6")).restored, [key])
        self.assertEqual(on.state_of(self.f.store.view(), key), "active")
        u = on.parse_unit((self.f.repo / on.unit_path(key)).read_bytes(), "u")
        stone = on.Tombstone(key, raw.decode(), u)
        self.f.store.apply({self.f.p(on.record_path(key)): None, self.f.p(on.unit_path(key)): None,
                            self.f.p(on.tombstone_path(stone)): stone.dump()}, rule="user-retract")
        report = self.run_promote(cand("claude:abab0007", "r7"))
        self.assertEqual(report.dropped_retracted, 1)
        self.assertEqual(report.stored, 0)

    def test_two_lessons_become_a_local_pending_lesson(self):
        head = git(self.f.repo, "rev-parse", "HEAD")
        self.run_promote(cand("codex:aaaa0001", "call_1", kind="m2", form="lesson", body="When: a\nDo: b\nAvoid: c"))
        report = self.run_promote(cand("claude:bbbb0002", "toolu_2", kind="m2", form="lesson", body="When: a\nDo: b\nAvoid: c"))
        self.assertEqual(report.pended, ["memory/ask-before-pushing-to-main"])
        self.assertEqual(git(self.f.repo, "rev-parse", "HEAD"), head)
        pending = self.f.store.view().pending["memory/ask-before-pushing-to-main"]
        self.assertEqual(pending.unit.status, "pending")
        self.assertEqual(on.check(self.f.store.view()), [])

    def test_a_target_of_another_form_is_never_asked_about(self):
        self.run_promote(cand("claude:aaaa0001", "r1"))
        self.run_promote(cand("claude:bbbb0002", "r2"))
        asked = self.stub.asked
        report = self.run_promote(cand("claude:cccc0003", "r3", form="preference"))
        self.assertEqual(self.stub.asked, asked)
        self.assertEqual((report.merged, report.stored), ([], 1))

    def test_a_copy_later_in_the_same_batch_is_counted_as_a_copy(self):
        report = self.run_promote(cand("claude:aaaa0001", "r1"), cand("claude:bbbb0002", "r2"), cand("claude:cccc0003", "r2"))
        self.assertEqual(report.promoted, ["memory/ask-before-pushing-to-main"])
        self.assertEqual((report.copies, report.merged), (1, []))

    def test_candidates_expire_after_90_days(self):
        self.run_promote(cand("claude:aaaa0001", "r1", created="2026-08-01"))
        report = self.run_promote(cand("claude:bbbb0002", "r2", description="Something else"))
        self.assertEqual(report.expired, 1)
        self.assertEqual(len(list(promote.candidates_dir(self.f.store).glob("*.json"))), 1)

    def test_a_name_collision_gets_a_suffix(self):
        self.assertEqual(promote.slug("Ask first", {"ask-first"}), "ask-first-2")
        self.assertEqual(promote.slug("Ask first", {"ask-first", "ask-first-2"}), "ask-first-3")

    def test_dry_run_writes_nothing(self):
        self.run_promote(cand("claude:aaaa0001", "r1"))
        head = git(self.f.repo, "rev-parse", "HEAD")
        report = self.run_promote(cand("claude:bbbb0002", "r2"), dry_run=True)
        self.assertEqual(report.promoted, ["memory/ask-before-pushing-to-main"])
        self.assertEqual(git(self.f.repo, "rev-parse", "HEAD"), head)
        self.assertEqual(len(list(promote.candidates_dir(self.f.store).glob("*.json"))), 1)

    def test_candidate_files_are_private(self):
        import stat
        self.run_promote(cand("claude:aaaa0001", "r1"))
        path = next(promote.candidates_dir(self.f.store).glob("*.json"))
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)


class ManualRecord(unittest.TestCase):
    def test_a_rule_already_written_by_hand_is_not_promoted_again(self):
        f = Fixture()
        self.addCleanup(f.tmp.cleanup)
        stub = Stub()
        stub.embed = lambda text: [1.0, 0.0]
        report = promote.promote(f.store, [cand("claude:aaaa0001", "r1")], promote.Matcher(stub.ask, stub.embed), lambda: None)
        self.assertEqual((report.already_recorded, report.stored), (1, 0))
        self.assertEqual(list(promote.candidates_dir(f.store).glob("*.json")), [])


class PendingWindow(unittest.TestCase):
    def setUp(self):
        self.f = Fixture()
        self.addCleanup(self.f.tmp.cleanup)
        lesson = unit(status="pending", form="lesson", evidence=(ev("aaaa:s1", "t1", "exit-code"), ev("aaaa:s2", "t2", "exit-code"),
                                                                  ev("aaaa:s1", "t1", "model-lesson")))
        self.f.store.apply({self.f.store.local.pending("memory/lesson"): on.Pending(lesson, doc("A lesson")).dump()}, rule="m2-recurrence")

    def test_the_digest_sets_pending_since_once(self):
        self.assertEqual(promote.mark_shown(self.f.store, lambda: None), ["memory/lesson"])
        self.assertEqual(self.f.store.view().pending["memory/lesson"].unit.pending_since, "2026-11-14")
        self.assertEqual(promote.mark_shown(self.f.store, lambda: None), [])

    def test_no_lesson_activates_while_the_user_has_not_allowed_it(self):
        promote.mark_shown(self.f.store, lambda: None)
        later = replace(self.f.store, today="2026-11-30", lessons_activate=True)
        self.assertEqual(promote.activate_due(later, lambda: None), ([], []))
        self.assertIn("memory/lesson", later.view().pending)

    def test_when_allowed_a_lesson_activates_after_the_window_and_keeps_its_name(self):
        promote.mark_shown(self.f.store, lambda: None)
        with mock.patch.object(policy, "LESSONS_ACTIVATE", True):
            early = replace(self.f.store, today="2026-11-20", lessons_activate=True)
            self.assertEqual(promote.activate_due(early, lambda: None), ([], []))
            later = replace(self.f.store, today="2026-11-21", lessons_activate=True)
            self.assertEqual(promote.activate_due(later, lambda: None), (["memory/lesson"], []))
        self.assertEqual(on.state_of(later.view(), "memory/lesson"), "active")

    def test_when_the_name_was_taken_meanwhile_activation_is_refused(self):
        promote.mark_shown(self.f.store, lambda: None)
        (self.f.repo / "memory" / "lesson.md").write_text(doc("The user's own record"))
        git(self.f.repo, "add", "-A")
        git(self.f.repo, "commit", "-qm", "memsync: publish")
        with mock.patch.object(policy, "LESSONS_ACTIVATE", True):
            later = replace(self.f.store, today="2026-11-21", lessons_activate=True)
            self.assertEqual(promote.activate_due(later, lambda: None), ([], ["memory/lesson"]))
        self.assertIn("The user's own record", (self.f.repo / "memory" / "lesson.md").read_text())


if __name__ == "__main__":
    unittest.main()
