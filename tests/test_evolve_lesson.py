import contextlib
import dataclasses
import json
import unittest

from clirepo import CliRepo, doc
from memsync import EXIT_INVALID
from memsync import ontology as on
from memsync.evolve import cli as evolve_cli, digest, retire
from test_evolve_accept import host, indexed, owner_accepts
from test_evolve_digest import full_digest
from test_ontology import Fixture, ev, git, unit

KEY = "memory/lesson"
BODY = "Import through the package when running tests."


def lesson_doc(description="Use the package import"):
    return f"---\ndescription: {description}\nsource: evolve, 2026-11-14\n---\n{BODY}\n"


def lesson_unit():
    return unit(status="pending", form="lesson", evidence=(ev("aaaa:s1", "t1", "exit-code"), ev("aaaa:s2", "t2", "exit-code"),
                                                           ev("aaaa:s1", "t1", "model-lesson")))


def pend(store, key=KEY, text=None):
    text = text or lesson_doc()
    store.apply({store.local.pending(key): on.Pending(lesson_unit(), text).dump()}, rule="m2-recurrence")
    on._write(store.local.evidence(key), json.dumps({"command": "pytest -q", "paths": ["src/imports.py"]}).encode(), private=True)
    return text


class LessonCli(unittest.TestCase):
    def setUp(self):
        self.r = CliRepo(records={"fruit": doc()})
        self.addCleanup(self.r.close)
        on.host_id(self.r.state)
        host(self.r.repo, self.r.state)
        self.store = on.Store(self.r.repo, self.r.state, on.host_id(self.r.state), today="2026-11-14")
        self.text = pend(self.store)

    def lesson(self, *args):
        return self.r.memsync("lesson", *args)

    def snapshot(self):
        return (self.r.git("rev-parse", "HEAD").stdout, self.r.git("status", "--porcelain", "--untracked-files=all").stdout,
                self.r.current(), self.store.local.pending(KEY).read_bytes() if self.store.local.pending(KEY).exists() else None)

    def accept(self):
        out = self.lesson("accept", KEY, "--yes")
        self.assertEqual(out.returncode, 0, out.stderr)
        return out

    def commit_clash(self):
        self.r.write("lesson", doc("The owner's own record", body="Mine."))
        self.r.git("add", "-A")
        self.r.git("commit", "-qm", "owner record")

    def test_list_prints_the_lesson_with_both_commands_and_says_when_none(self):
        out = self.lesson("list")
        self.assertEqual(out.returncode, 0, out.stderr)
        for text in (KEY, "Use the package import", BODY, "Command: pytest -q", "src/imports.py"):
            self.assertIn(text, out.stdout)
        self.assertIn(f"lesson accept {KEY}", out.stdout)
        self.assertIn(f"lesson reject {KEY}", out.stdout)
        self.assertNotIn(f"retract {KEY}", out.stdout)
        self.assertEqual(self.lesson("reject", KEY).returncode, 0)
        self.assertIn("no pending lessons", self.lesson("list").stdout)

    def test_list_during_a_name_clash_still_prints_the_lesson_not_the_record(self):
        self.commit_clash()
        out = self.lesson("list")
        self.assertIn(BODY, out.stdout)
        self.assertNotIn("Mine.", out.stdout)

    def test_list_on_a_mac_that_lost_the_host_role_still_prints_its_lessons(self):
        other = self.r.base / "other-state"
        other.mkdir()
        (self.r.repo / on.HOST_FILE).write_bytes(on.host_record(other, "the-mini"))
        self.r.git("add", "-A")
        self.r.git("commit", "-qm", "host moved")
        out = self.lesson("list")
        self.assertIn(BODY, out.stdout)
        self.assertIn("the-mini", out.stdout)

    def test_a_refused_reject_with_no_host_leaves_the_state_alone(self):
        (self.r.repo / on.HOST_FILE).unlink()
        self.r.git("add", "-A")
        self.r.git("commit", "-qm", "no host")
        (self.r.state / "host-id").unlink()
        self.assertEqual(self.lesson("reject", KEY).returncode, 1)
        self.assertFalse((self.r.state / "host-id").exists())

    def test_list_on_a_scan_only_mac_names_the_evolve_host(self):
        other = self.r.base / "other-state"
        other.mkdir()
        (self.r.repo / on.HOST_FILE).write_bytes(on.host_record(other, "the-mini"))
        self.r.git("add", "-A")
        self.r.git("commit", "-qm", "host moved")
        out = self.lesson("list")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("evolve host (the-mini)", out.stdout)
        self.assertNotIn("no pending lessons", out.stdout)

    def test_the_preview_shows_the_record_and_changes_nothing(self):
        before = self.snapshot()
        out = self.lesson("accept", KEY)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn(self.text, out.stdout)
        self.assertIn("retrievable by cloud sessions", out.stdout)
        self.assertIn("publish --yes", out.stdout)
        self.assertEqual(self.snapshot(), before)

    def test_accept_writes_the_pending_bytes_as_a_manual_record_and_indexes_it(self):
        self.accept()
        self.assertEqual((self.r.repo / "memory" / "lesson.md").read_text(), self.text)
        self.assertFalse(self.store.local.pending(KEY).exists())
        self.assertEqual([(a["rule"], a["from"], a["to"], a["evidence"]) for a in owner_accepts(self.r.repo)],
                         [("owner-accept", "pending", "active", [])])
        self.assertEqual(len(indexed(self.r, "lesson")), 1)
        self.assertEqual(self.r.git("status", "--porcelain", "--untracked-files=all").stdout, "")
        self.assertEqual(on.check(self.store.view()), [])
        self.assertEqual(self.r.memsync("validate").returncode, 0)

    def test_a_second_accept_says_already_accepted_and_writes_nothing(self):
        self.accept()
        before = self.snapshot()
        out = self.lesson("accept", KEY, "--yes")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("already accepted", out.stdout)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(len(owner_accepts(self.r.repo)), 1)

    def test_a_taken_name_refuses_accept_and_reject_and_changes_nothing(self):
        self.commit_clash()
        before = self.snapshot()
        record = (self.r.repo / "memory" / "lesson.md").read_bytes()
        for argv in (("accept", KEY, "--yes"), ("reject", KEY)):
            with self.subTest(argv=argv):
                out = self.lesson(*argv)
                self.assertEqual(out.returncode, EXIT_INVALID, out.stdout)
                self.assertIn("a record now holds the name", out.stderr)
                self.assertEqual(self.snapshot(), before)
                self.assertEqual((self.r.repo / "memory" / "lesson.md").read_bytes(), record)

    def test_an_untracked_file_on_the_record_path_changes_nothing(self):
        self.r.write("lesson", "untracked")
        before = self.snapshot()
        out = self.lesson("accept", KEY, "--yes")
        self.assertNotEqual(out.returncode, 0, out.stdout)
        self.assertIn("skipped: uncommitted changes in memory/lesson.md", out.stdout)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual((self.r.repo / "memory" / "lesson.md").read_text(), "untracked")

    def test_a_scan_only_mac_refuses_accept_and_reject(self):
        (self.r.repo / on.HOST_FILE).unlink()
        self.r.git("add", "-A")
        self.r.git("commit", "-qm", "no host")
        for argv in (("accept", KEY, "--yes"), ("reject", KEY)):
            with self.subTest(argv=argv):
                before = self.snapshot()
                out = self.lesson(*argv)
                self.assertEqual(out.returncode, 1, out.stdout)
                self.assertIn("evolve host", out.stderr)
                self.assertEqual(self.snapshot(), before)

    def test_reject_leaves_a_tombstone_restore_returns_it_and_an_active_record_is_refused(self):
        out = self.lesson("reject", KEY)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn(f"restore {KEY}", out.stdout)
        self.assertEqual(on.state_of(self.store.view(), KEY), "retracted")
        self.assertFalse((self.r.repo / "memory" / "lesson.md").exists())
        self.assertEqual(self.r.memsync("restore", KEY).returncode, 0)
        self.assertEqual(on.state_of(self.store.view(), KEY), "pending")
        self.accept()
        before = self.snapshot()
        out = self.lesson("reject", KEY)
        self.assertEqual(out.returncode, EXIT_INVALID, out.stdout)
        self.assertIn("not a pending lesson", out.stderr)
        self.assertEqual(self.snapshot(), before)

    def test_an_unknown_key_is_refused_naming_lesson_list(self):
        out = self.lesson("accept", "memory/nothing", "--yes")
        self.assertEqual(out.returncode, EXIT_INVALID)
        self.assertIn("lesson list", out.stderr)

    def test_status_points_at_lesson_list(self):
        self.assertIn("pending:     1 lesson(s), not active; review with `", self.r.memsync("status").stdout)
        self.assertIn("lesson list`", self.r.memsync("status").stdout)


class LessonCard(unittest.TestCase):
    def pending_items(self, n):
        template = full_digest().items[1]
        return tuple(dataclasses.replace(template, key=f"lesson/PRIVATE_KEY_{i}", description=f"PRIVATE_DESC_{i}",
                                         body=f"PRIVATE_BODY_{i}") for i in range(n))

    def test_the_card_counts_pending_lessons_and_leaks_none_of_their_text(self):
        source = full_digest()
        d = dataclasses.replace(source, items=(source.items[0], *self.pending_items(2)))
        payload = digest.card_payload(d)
        section = next(s for s in payload["sections"] if s["heading"] == "Pending lessons")
        self.assertEqual(len(section["lines"]), 1)
        self.assertIn("2 lesson(s) wait for your review, as of this digest", section["lines"][0])
        self.assertIn("lesson list", section["lines"][0])
        text = json.dumps(payload)
        for secret in ("PRIVATE_KEY", "PRIVATE_DESC", "PRIVATE_BODY"):
            self.assertNotIn(secret, text)

    def test_the_card_has_no_pending_section_when_there_are_none(self):
        source = full_digest()
        d = dataclasses.replace(source, items=tuple(i for i in source.items if i.action != "pending"))
        self.assertNotIn("Pending lessons", json.dumps(digest.card_payload(d)))


class AfterAccept(unittest.TestCase):
    def test_the_next_card_shows_the_accepted_key_with_no_body_and_the_store_checks_clean(self):
        f = Fixture()
        self.addCleanup(f.tmp.cleanup)
        on.host_id(f.state)
        host(f.repo, f.state)
        pend(f.store)
        ctx = evolve_cli.Context(f.repo, f.state, f.repo.parent / "home", lambda: None, contextlib.nullcontext, today="2026-11-16")
        from memsync.evolve import lesson
        import argparse
        seen = evolve_cli._log_lengths(f.repo, ctx.store().local)
        with contextlib.redirect_stdout(None):
            self.assertEqual(lesson.cmd_accept(ctx, argparse.Namespace(key=KEY, yes=True)), 0)
        result = retire.RetireResult(True, (), (), (), 1, True)
        d = evolve_cli.build_digest(ctx, ctx.store(), result, {"time": "2026-11-15T00:00:00Z", "seen": seen})
        self.assertEqual(on.check(ctx.store().view()), [])
        card = json.dumps(digest.card_payload(d), ensure_ascii=False)
        self.assertIn(f"{KEY}: accepted (rule: owner-accept)", card)
        self.assertNotIn(BODY, card)
        self.assertNotIn("Use the package import", card)
        self.assertNotIn("Pending lessons", card)


if __name__ == "__main__":
    unittest.main()
