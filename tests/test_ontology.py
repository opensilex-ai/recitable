import json
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from memsync import MemsyncError, ontology as on

TOOL = Path(__file__).resolve().parent.parent


def doc(description="Prefer uv for Python tools", source="evolve, 2026-11-14", body="Use uv, not pip."):
    return f"---\ndescription: {description}\nsource: {source}\n---\n{body}\n"


def git(repo, *args):
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if proc.returncode != 0:
        raise AssertionError(f"git {args} failed: {proc.stderr}")
    return proc.stdout


def ev(session, ref, method="quote", date="2026-11-01"):
    return on.Evidence(session, ref, date, "silex-memory", method)


def unit(status="active", form="preference", evidence=None, since="2026-11-14", pending_since=None):
    if evidence is None:
        evidence = (ev("aaaa:s1", "r1"), ev("aaaa:s2", "r2"), ev("aaaa:s1", "r1", "model-durable"))
    return on.Unit(form, ("silex-memory",), None, status, tuple(evidence), since, pending_since)


class Fixture:
    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.repo = root / "store"
        self.state = root / "state"
        self.state.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.repo)], check=True)
        git(self.repo, "config", "user.name", "t")
        git(self.repo, "config", "user.email", "t@localhost")
        (self.repo / "memory").mkdir()
        (self.repo / "memory" / "manual.md").write_text(doc("A manual record"))
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "seed")
        self.store = on.Store(self.repo, self.state, "aaaaaaaaaaaa", today="2026-11-14")

    def p(self, rel):
        return self.repo / rel

    def promote(self, key="memory/uv", u=None, body=None):
        return self.store.apply(
            {self.p(on.record_path(key)): (body or doc()).encode(), self.p(on.unit_path(key)): on.dump_unit(u or unit())},
            rule="m1-recurrence", evidence=["r1", "r2"])

    def status(self):
        return git(self.repo, "status", "--porcelain", "--untracked-files=all")


class UnitSchema(unittest.TestCase):
    def test_round_trip(self):
        u = unit()
        self.assertEqual(on.parse_unit(on.dump_unit(u), "u"), u)

    def test_only_schema_fields_can_be_published(self):
        data = on.unit_dict(unit())
        self.assertEqual(set(data), set(on.UNIT_KEYS))
        data["quote"] = "the user's verbatim words"
        with self.assertRaisesRegex(MemsyncError, "keys must be exactly"):
            on.unit_from(data, "u")
        data = on.unit_dict(unit())
        data["evidence"][0]["text"] = "tool output"
        with self.assertRaisesRegex(MemsyncError, "keys must be exactly"):
            on.unit_from(data, "u")

    def test_evidence_ref_cannot_carry_free_text(self):
        data = on.unit_dict(unit())
        data["evidence"][0]["ref"] = "please always use pip"
        with self.assertRaisesRegex(MemsyncError, "ref"):
            on.unit_from(data, "u")


class Transitions(unittest.TestCase):
    def test_every_illegal_transition_is_refused(self):
        states = ("candidate", "active", "pending", "archived", "retracted")
        for source in states:
            for target in states:
                if (source, target) in on.TRANSITIONS:
                    on.Lifecycle.event(source, target)
                else:
                    with self.assertRaises(MemsyncError, msg=f"{source}->{target}"):
                        on.Lifecycle.event(source, target)

    def test_restore_of_a_lesson_retracted_while_pending_returns_to_pending(self):
        self.assertEqual(on.Lifecycle.event("retracted", "pending"), "restore")


class Invariants(unittest.TestCase):
    def view(self, files=None, **kw):
        base = {"memory/uv.md": doc().encode(), on.unit_path("memory/uv"): on.dump_unit(unit())}
        base.update(files or {})
        return on.View({k: v for k, v in base.items() if v is not None}, **kw)

    def assertOnly(self, view, prefix):
        problems = on.check(view)
        self.assertTrue(problems, "expected a violation")
        self.assertTrue(all(p.startswith(prefix) for p in problems), problems)

    def test_consistent_store_passes(self):
        self.assertEqual(on.check(self.view()), [])

    def test_i1_unit_without_evidence(self):
        u = unit(evidence=())
        self.assertIn("I1: memory/uv: a unit has no evidence", on.check(self.view({on.unit_path("memory/uv"): on.dump_unit(u)})))

    def test_i1_observed_evidence_without_ref(self):
        u = unit(evidence=(ev("aaaa:s1", None), ev("aaaa:s2", "r2"), ev("aaaa:s3", "r3"), ev("aaaa:s1", "r1", "model-durable")))
        problems = on.check(self.view({on.unit_path("memory/uv"): on.dump_unit(u)}))
        self.assertEqual(problems, ["I1: memory/uv: quote evidence needs a session and a ref"])

    def test_i2_one_session_is_not_two(self):
        u = unit(evidence=(ev("aaaa:s1", "r1"), ev("aaaa:s1", "r2"), ev("aaaa:s1", "r1", "model-durable")))
        self.assertOnly(self.view({on.unit_path("memory/uv"): on.dump_unit(u)}), "I2")

    def test_i2_copied_history_counts_once(self):
        u = unit(evidence=(ev("aaaa:s1", "r1"), ev("aaaa:fork", "r1"), ev("aaaa:s1", "r1", "model-durable")))
        self.assertOnly(self.view({on.unit_path("memory/uv"): on.dump_unit(u)}), "I2")

    def test_i3_merge_into_another_form_is_refused(self):
        with self.assertRaisesRegex(MemsyncError, "I3"):
            on.merge_evidence(unit(form="preference"), "lesson", [ev("aaaa:s3", "r3")])
        merged = on.merge_evidence(unit(), "preference", [ev("aaaa:s3", "r3"), ev("aaaa:s1", "r1")])
        self.assertEqual(len(merged.evidence), 4)

    def test_i4_model_content_without_model_evidence(self):
        u = unit(evidence=(ev("aaaa:s1", "r1"), ev("aaaa:s2", "r2")))
        self.assertOnly(self.view({on.unit_path("memory/uv"): on.dump_unit(u)}), "I4")

    def test_i4_lesson_active_only_when_allowed_and_after_the_window(self):
        lesson = unit(form="lesson", evidence=(ev("aaaa:s1", "t1", "exit-code"), ev("aaaa:s2", "t2", "exit-code"),
                                               ev("aaaa:s1", "t1", "model-lesson")),
                      since="2026-11-14", pending_since="2026-11-07")
        files = {on.unit_path("memory/uv"): on.dump_unit(lesson)}
        self.assertOnly(self.view(files), "I4")
        self.assertEqual(on.check(self.view(files, lessons_activate=True)), [])
        early = replace(lesson, pending_since="2026-11-08")
        self.assertOnly(self.view({on.unit_path("memory/uv"): on.dump_unit(early)}, lessons_activate=True), "I4")

    def test_i5_unit_and_candidate_sharing_a_retracted_ref(self):
        stone = on.Tombstone("memory/old", doc("Old"), unit(evidence=(ev("aaaa:s9", "r1"),)))
        files = {on.tombstone_path(stone): stone.dump()}
        self.assertOnly(self.view(files), "I5")
        clean = {on.tombstone_path(stone): stone.dump(), "memory/uv.md": None, on.unit_path("memory/uv"): None}
        self.assertOnly(self.view(clean, candidate_refs=frozenset({"r1"})), "I5")

    def test_location_record_in_two_places(self):
        self.assertOnly(self.view({"memory/manual.md": doc().encode(), "archive/memory/manual.md": doc().encode()}), "Location")

    def test_a_record_remembered_again_after_a_retract_is_consistent(self):
        stone = on.Tombstone("memory/manual", doc("Old wording"), None)
        view = self.view({"memory/manual.md": doc().encode(), on.tombstone_path(stone): stone.dump()})
        self.assertEqual(on.check(view), [])
        self.assertEqual(on.state_of(view, "memory/manual"), "active")
        view = self.view({on.tombstone_path(stone): stone.dump()})
        self.assertEqual(on.state_of(view, "memory/manual"), "retracted")

    def test_location_unit_status_must_match_record_place(self):
        self.assertOnly(self.view({on.unit_path("memory/uv"): on.dump_unit(unit(status="archived"))}), "Location")
        self.assertOnly(self.view({on.unit_path("memory/uv"): on.dump_unit(unit(status="pending"))}), "Location")

    def test_location_unit_without_record(self):
        self.assertOnly(self.view({"memory/uv.md": None}), "Location")


class Engine(unittest.TestCase):
    def setUp(self):
        self.f = Fixture()
        self.addCleanup(self.f.tmp.cleanup)

    def test_promote_commits_only_its_paths_and_logs_derived_actions(self):
        (self.f.repo / "notes.txt").write_text("user work\n")
        out = self.f.promote()
        self.assertTrue(out.applied)
        self.assertEqual([(a["key"], a["from"], a["to"], a["rule"]) for a in out.actions],
                         [("memory/uv", "candidate", "active", "m1-recurrence")])
        self.assertEqual(self.f.status(), "?? notes.txt\n")
        shown = git(self.f.repo, "show", "--name-only", "--format=%s", "HEAD").split()
        self.assertIn("evolve/aaaaaaaaaaaa/actions.jsonl", shown)
        log = (self.f.repo / on.actions_path("aaaaaaaaaaaa")).read_text()
        self.assertEqual(json.loads(log)["evidence"], ["r1", "r2"])

    def test_failed_check_restores_own_paths_and_keeps_user_edit_byte_identical(self):
        (self.f.repo / "memory" / "manual.md").write_bytes(b"---\ndescription: half edited\n")
        before = (self.f.repo / "memory" / "manual.md").read_bytes()
        head = git(self.f.repo, "rev-parse", "HEAD")
        with self.assertRaises(on.CheckFailed) as caught:
            self.f.promote(u=unit(evidence=(ev("aaaa:s1", "r1"), ev("aaaa:s1", "r1", "model-durable"))))
        self.assertTrue(any(p.startswith("I2") for p in caught.exception.problems))
        self.assertEqual((self.f.repo / "memory" / "manual.md").read_bytes(), before)
        self.assertFalse((self.f.repo / "memory" / "uv.md").exists())
        self.assertFalse((self.f.repo / on.unit_path("memory/uv")).exists())
        self.assertFalse((self.f.repo / on.actions_path("aaaaaaaaaaaa")).exists())
        self.assertEqual(git(self.f.repo, "rev-parse", "HEAD"), head)
        self.assertEqual(self.f.status(), " M memory/manual.md\n")
        self.assertFalse(self.f.store.local.journal.exists())

    def test_transition_skips_a_path_with_uncommitted_user_changes(self):
        self.f.promote()
        (self.f.repo / "memory" / "uv.md").write_text(doc(body="The user's own edit."))
        stone = on.Tombstone("memory/uv", doc(), unit())
        out = self.f.store.apply({self.f.p("memory/uv.md"): None, self.f.p(on.unit_path("memory/uv")): None,
                                  self.f.p(on.tombstone_path(stone)): stone.dump()}, rule="retract")
        self.assertFalse(out.applied)
        self.assertEqual(out.skipped, ("memory/uv.md",))
        self.assertIn("The user's own edit.", (self.f.repo / "memory" / "uv.md").read_text())

    def test_retire_and_restore_is_byte_identical(self):
        self.f.promote()
        original = (self.f.repo / "memory" / "uv.md").read_bytes()
        archived = replace(unit(), status="archived")
        out = self.f.store.apply({self.f.p("memory/uv.md"): None, self.f.p("archive/memory/uv.md"): original,
                                  self.f.p(on.unit_path("memory/uv")): on.dump_unit(archived)}, rule="unused-60d")
        self.assertEqual([(a["from"], a["to"]) for a in out.actions], [("active", "archived")])
        out = self.f.store.apply({self.f.p("archive/memory/uv.md"): None, self.f.p("memory/uv.md"): original,
                                  self.f.p(on.unit_path("memory/uv")): on.dump_unit(unit())}, rule="user-restore")
        self.assertEqual([(a["from"], a["to"]) for a in out.actions], [("archived", "active")])
        self.assertEqual((self.f.repo / "memory" / "uv.md").read_bytes(), original)
        self.assertEqual(self.f.status(), "")

    def test_retract_of_a_manual_record_and_restore_removes_the_tombstone(self):
        text = (self.f.repo / "memory" / "manual.md").read_text()
        stone = on.Tombstone("memory/manual", text, None)
        self.f.store.apply({self.f.p("memory/manual.md"): None, self.f.p(on.tombstone_path(stone)): stone.dump()}, rule="user-retract")
        self.assertEqual(on.state_of(self.f.store.view(), "memory/manual"), "retracted")
        out = self.f.store.apply({self.f.p(on.tombstone_path(stone)): None, self.f.p("memory/manual.md"): text.encode()}, rule="user-restore")
        self.assertEqual([(a["from"], a["to"]) for a in out.actions], [("retracted", "active")])
        self.assertFalse(list((self.f.repo / on.TOMBSTONES).glob("*.json")))

    def test_pending_lesson_stays_local(self):
        lesson = unit(status="pending", form="lesson", evidence=(ev("aaaa:s1", "t1", "exit-code"), ev("aaaa:s2", "t2", "exit-code"),
                                                                  ev("aaaa:s1", "t1", "model-lesson")))
        pending = on.Pending(lesson, doc("When uv sync fails, clear the lock"))
        head = git(self.f.repo, "rev-parse", "HEAD")
        out = self.f.store.apply({self.f.store.local.pending("memory/uv-lock"): pending.dump()}, rule="m2-recurrence")
        self.assertEqual([(a["from"], a["to"]) for a in out.actions], [("candidate", "pending")])
        self.assertEqual(git(self.f.repo, "rev-parse", "HEAD"), head)
        self.assertFalse((self.f.repo / on.actions_path("aaaaaaaaaaaa")).exists())
        local_log = self.f.store.local.actions.read_text()
        self.assertIn('"to": "pending"', local_log)
        self.assertEqual(self.f.status(), "")


class Reconcile(unittest.TestCase):
    def setUp(self):
        self.f = Fixture()
        self.addCleanup(self.f.tmp.cleanup)
        self.f.promote()

    def test_forget_of_a_promoted_record_is_reconciled_not_a_failure(self):
        (self.f.repo / "memory" / "uv.md").unlink()
        self.assertEqual(self.f.store.reconcile(), [])  # not committed yet: the user's work in progress
        git(self.f.repo, "commit", "-qam", "memsync: publish from b: memory/uv")
        outcomes = self.f.store.reconcile()
        self.assertEqual([a["rule"] for o in outcomes for a in o.actions], ["reconcile-forgotten"])
        self.assertFalse((self.f.repo / on.unit_path("memory/uv")).exists())
        self.assertEqual(self.f.status(), "")
        self.assertEqual(self.f.store.reconcile(), [])
        self.f.promote(key="memory/other")  # the next run is not stopped

    def test_forget_also_removes_the_local_words(self):
        words = self.f.store.local.evidence("memory/uv")
        words.parent.mkdir(parents=True, exist_ok=True)
        words.write_text('{"quotes": ["use uv"], "command": "", "paths": []}')
        (self.f.repo / "memory" / "uv.md").unlink()
        git(self.f.repo, "commit", "-qam", "memsync: publish from b: memory/uv")
        self.f.store.reconcile()
        self.assertFalse(words.exists())

    def test_user_edit_gains_user_evidence_once(self):
        (self.f.repo / "memory" / "uv.md").write_text(doc(body="Use uv; the user reworded it."))
        git(self.f.repo, "commit", "-qam", "memsync: publish from b: memory/uv")
        sha = git(self.f.repo, "log", "-1", "--format=%h").strip()
        outcomes = self.f.store.reconcile()
        self.assertEqual([a["rule"] for o in outcomes for a in o.actions], ["reconcile-user-edit"])
        u = on.parse_unit((self.f.repo / on.unit_path("memory/uv")).read_bytes(), "u")
        self.assertEqual(u.evidence[-1], on.Evidence(None, sha, "2026-11-14", None, "user"))
        self.assertEqual(self.f.store.reconcile(), [])


CRASH_SCRIPT = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from memsync import ontology as on
sys.path.insert(0, sys.argv[2])
import test_ontology as t
repo, state = Path(sys.argv[3]), Path(sys.argv[4])
store = on.Store(repo, state, "aaaaaaaaaaaa", today="2026-11-14")
store.apply({repo / "memory/uv.md": t.doc().encode(), repo / on.unit_path("memory/uv"): on.dump_unit(t.unit())}, rule="m1")
"""


class Crash(unittest.TestCase):
    def test_a_crash_at_each_point_converges(self):
        for point in ("evolve-after-journal", "evolve-mid-write", "evolve-after-write", "evolve-after-commit"):
            with self.subTest(point=point):
                f = Fixture()
                self.addCleanup(f.tmp.cleanup)
                proc = subprocess.run([sys.executable, "-c", CRASH_SCRIPT, str(TOOL), str(TOOL / "tests"), str(f.repo), str(f.state)],
                                      env={**os.environ, "MEMSYNC_CRASH_AT": point}, capture_output=True, text=True)
                self.assertEqual(proc.returncode, 137, proc.stderr)
                self.assertTrue(f.store.local.journal.exists())
                done = f.store.recover()
                expected = {"evolve-after-journal": "rolled back", "evolve-mid-write": "rolled back",
                            "evolve-after-write": "completed", "evolve-after-commit": "completed (already committed)"}
                self.assertEqual(done, expected[point])
                self.assertFalse(f.store.local.journal.exists())
                self.assertEqual(f.status(), "")
                self.assertEqual(on.check(f.store.view()), [])
                state = on.state_of(f.store.view(), "memory/uv")
                self.assertEqual(state, "candidate" if done == "rolled back" else "active")
                self.assertIsNone(f.store.recover())


class Host(unittest.TestCase):
    def setUp(self):
        self.f = Fixture()
        self.addCleanup(self.f.tmp.cleanup)

    def test_host_id_is_created_once(self):
        first = on.host_id(self.f.state)
        self.assertRegex(first, on.HOST_ID_RE)
        self.assertEqual(on.host_id(self.f.state), first)

    def test_refusal_before_host_json_names_both_ways_out(self):
        with self.assertRaises(MemsyncError) as caught:
            on.require_host(self.f.repo, self.f.state)
        self.assertEqual(caught.exception.code, 1)
        self.assertIn("pull", str(caught.exception))
        self.assertIn("setup --evolve host", str(caught.exception))

    def test_scan_mac_refuses_and_names_the_host(self):
        other = Path(self.f.tmp.name) / "other-state"
        other.mkdir()
        (self.f.repo / on.HOST_FILE).parent.mkdir(parents=True)
        (self.f.repo / on.HOST_FILE).write_bytes(on.host_record(other, "studio"))
        with self.assertRaisesRegex(MemsyncError, "studio"):
            on.require_host(self.f.repo, self.f.state)
        on.require_host(self.f.repo, other)



class OlderInstall(unittest.TestCase):
    """An install that predates evolve scans only the record tracks, so archive/ and evolve/ change nothing for it."""

    def test_store_with_archive_and_evolve_still_scans_and_indexes(self):
        import test_index
        from memsync import index, records
        f = test_index.Fixture()
        self.addCleanup(f.close)
        f.commit()
        plain = records.digest(records.scan(f.repo))
        (f.repo / "archive" / "memory").mkdir(parents=True)
        (f.repo / "archive" / "memory" / "old.md").write_text(doc("Old"))
        (f.repo / on.UNITS / "memory").mkdir(parents=True)
        (f.repo / on.UNITS / "memory" / "fig.json").write_bytes(on.dump_unit(unit()))
        f.commit("evolve files")
        self.assertEqual(records.digest(records.scan(f.repo)), plain)
        built = f.rebuild()
        manifest = json.loads((built.generation / "manifest.json").read_text())
        self.assertEqual(sorted(manifest["records"]), [["memory", "fig"], ["memory", "fruit"]])


class ReviewRound1(unittest.TestCase):
    """Defects the wave-1 code review found (Fable and Gemini, round 1)."""

    def setUp(self):
        self.f = Fixture()
        self.addCleanup(self.f.tmp.cleanup)

    def archive_and_remember_again(self, with_unit=True):
        if with_unit:
            self.f.promote()
        else:
            (self.f.repo / "memory" / "uv.md").write_text(doc())
            git(self.f.repo, "add", "-A")
            git(self.f.repo, "commit", "-qm", "memsync: publish from a: memory/uv")
        original = (self.f.repo / "memory" / "uv.md").read_bytes()
        writes = {self.f.p("memory/uv.md"): None, self.f.p("archive/memory/uv.md"): original}
        if with_unit:
            writes[self.f.p(on.unit_path("memory/uv"))] = on.dump_unit(replace(unit(), status="archived"))
        self.assertTrue(self.f.store.apply(writes, rule="unused-60d").applied)
        (self.f.repo / "memory" / "uv.md").write_text(doc(body="The user's new record."))
        git(self.f.repo, "add", "-A")
        git(self.f.repo, "commit", "-qm", "memsync: publish from b: memory/uv")
        return original

    def test_a_record_remembered_over_an_archived_key_does_not_block_other_transitions(self):
        self.archive_and_remember_again()
        self.assertTrue(any(p.startswith("Location") for p in on.check(self.f.store.view())))
        self.assertTrue(self.f.promote(key="memory/other").applied)

    def test_reconcile_keeps_the_users_record_and_tombstones_the_archived_copy(self):
        for with_unit in (True, False):
            with self.subTest(with_unit=with_unit):
                self.setUp()
                original = self.archive_and_remember_again(with_unit)
                outcomes = self.f.store.reconcile()
                self.assertIn("reconcile-user-remembered", [a["rule"] for o in outcomes for a in o.actions])
                self.assertIn("The user's new record.", (self.f.repo / "memory" / "uv.md").read_text())
                self.assertFalse((self.f.repo / "archive" / "memory" / "uv.md").exists())
                stones = [on.parse_tombstone(p.read_bytes(), str(p)) for p in (self.f.repo / on.TOMBSTONES).glob("*.json")]
                self.assertEqual([s.record.encode() for s in stones], [original])
                self.assertEqual(on.check(self.f.store.view()), [])
                self.assertEqual(on.state_of(self.f.store.view(), "memory/uv"), "active")
                self.assertEqual(self.f.status(), "")

    def test_recover_rollback_leaves_a_path_the_user_changed_after_the_crash(self):
        self.f.promote()
        original = (self.f.repo / "memory" / "uv.md").read_bytes()
        script = CRASH_SCRIPT.replace(
            'store.apply({repo / "memory/uv.md": t.doc().encode(), repo / on.unit_path("memory/uv"): on.dump_unit(t.unit())}, rule="m1")',
            'store.apply({repo / "archive/memory/uv.md": (repo / "memory/uv.md").read_bytes(), repo / "memory/uv.md": None, '
            'repo / on.unit_path("memory/uv"): on.dump_unit(t.replace(t.unit(), status="archived"))}, rule="unused-60d")')
        proc = subprocess.run([sys.executable, "-c", script, str(TOOL), str(TOOL / "tests"), str(self.f.repo), str(self.f.state)],
                              env={**os.environ, "MEMSYNC_CRASH_AT": "evolve-mid-write"}, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 137, proc.stderr)
        self.assertTrue((self.f.repo / "archive" / "memory" / "uv.md").exists())
        (self.f.repo / "memory" / "uv.md").write_bytes(original + b"The user's edit after the crash.\n")
        done = self.f.store.recover()
        self.assertIn("left paths changed since the crash", done)
        self.assertIn(b"The user's edit after the crash.", (self.f.repo / "memory" / "uv.md").read_bytes())
        self.assertFalse((self.f.repo / "archive" / "memory" / "uv.md").exists())
        self.assertFalse(self.f.store.local.journal.exists())

    def test_recover_does_not_commit_a_result_that_fails_the_check(self):
        bad = unit(evidence=(ev("aaaa:s1", "r1"), ev("aaaa:s1", "r1", "model-durable")))
        record, unit_file = self.f.p("memory/bad.md"), self.f.p(on.unit_path("memory/bad"))
        posts = {record: doc().encode(), unit_file: on.dump_unit(bad)}
        journal = {str(p): {"pre": None, "post": on._b64(raw)} for p, raw in posts.items()}
        for path, raw in posts.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)
        (self.f.repo / "memory" / ".bad.md.tmp-999").write_text("partial")
        self.f.store.local.root.mkdir(parents=True, exist_ok=True)
        self.f.store.local.journal.write_text(json.dumps({"rule": "m1", "keys": ["memory/bad"], "paths": journal}))
        head = git(self.f.repo, "rev-parse", "HEAD")
        self.assertEqual(self.f.store.recover(), "rolled back")
        self.assertEqual(git(self.f.repo, "rev-parse", "HEAD"), head)
        self.assertFalse(record.exists())
        self.assertFalse(unit_file.exists())
        self.assertFalse((self.f.repo / "memory" / ".bad.md.tmp-999").exists())
        self.assertEqual(self.f.status(), "")

    def test_a_refused_transition_writes_nothing(self):
        before = self.f.status()
        with self.assertRaises(on.CheckFailed):
            self.f.promote(u=unit(evidence=(ev("aaaa:s1", "r1"), ev("aaaa:s1", "r1", "model-durable"))))
        self.assertFalse(self.f.store.local.journal.exists())
        self.assertEqual(self.f.status(), before)

    def test_local_evolve_files_are_private(self):
        import stat as st
        lesson = unit(status="pending", form="lesson", evidence=(ev("aaaa:s1", "t1", "exit-code"), ev("aaaa:s2", "t2", "exit-code"),
                                                                  ev("aaaa:s1", "t1", "model-lesson")))
        path = self.f.store.local.pending("memory/lesson")
        self.f.store.apply({path: on.Pending(lesson, doc("A lesson")).dump()}, rule="m2-recurrence")
        self.assertEqual(st.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(st.S_IMODE(self.f.store.local.actions.stat().st_mode), 0o600)
        self.assertEqual(st.S_IMODE(path.parent.stat().st_mode), 0o700)

    def test_published_logs_allow_only_the_defined_line_shapes(self):
        action = {"time": "2026-11-14T10:00:00Z", "host": "aaaaaaaaaaaa", "rule": "unused-60d", "key": "memory/uv",
                  "from": "active", "to": "archived", "evidence": ["r1"]}
        use = {"type": "use", "id": "0123456789abcdef", "key": "memory/uv", "kind": "cited", "date": "2026-11-14",
               "session": "claude:abcd1234"}
        on.validate_file("evolve/aaaaaaaaaaaa/actions.jsonl", (json.dumps(action) + "\n").encode())
        on.validate_file("evolve/aaaaaaaaaaaa/usage.jsonl", (json.dumps(use) + "\n").encode())
        for rel, line in (("evolve/aaaaaaaaaaaa/actions.jsonl", {**action, "quote": "the user's words"}),
                          ("evolve/aaaaaaaaaaaa/actions.jsonl", {**action, "evidence": ["has spaces in it"]}),
                          ("evolve/aaaaaaaaaaaa/usage.jsonl", {**use, "output": "tool output"}),
                          ("evolve/aaaaaaaaaaaa/usage.jsonl", {"key": "memory/uv", "retrieved": 1})):
            with self.subTest(line=line), self.assertRaises(MemsyncError):
                on.validate_file(rel, (json.dumps(line) + "\n").encode())

    def test_a_crash_after_the_commit_then_a_user_edit_is_completed_not_rolled_back(self):
        self.f.promote()
        script = CRASH_SCRIPT.replace(
            'store.apply({repo / "memory/uv.md": t.doc().encode(), repo / on.unit_path("memory/uv"): on.dump_unit(t.unit())}, rule="m1")',
            'store.apply({repo / "archive/memory/uv.md": (repo / "memory/uv.md").read_bytes(), repo / "memory/uv.md": None, '
            'repo / on.unit_path("memory/uv"): on.dump_unit(t.replace(t.unit(), status="archived"))}, rule="unused-60d")')
        proc = subprocess.run([sys.executable, "-c", script, str(TOOL), str(TOOL / "tests"), str(self.f.repo), str(self.f.state)],
                              env={**os.environ, "MEMSYNC_CRASH_AT": "evolve-after-commit"}, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 137, proc.stderr)
        (self.f.repo / "memory" / "uv.md").write_text(doc(body="The user's new record."))
        self.assertEqual(self.f.store.recover(), "completed (already committed)")
        self.assertEqual(self.f.status(), "?? memory/uv.md\n")
        self.assertTrue((self.f.repo / "archive" / "memory" / "uv.md").exists())
        self.assertTrue(self.f.promote(key="memory/other").applied)

    def test_a_commit_message_never_names_a_key_that_lives_only_on_this_mac(self):
        self.f.promote()
        lesson = unit(status="pending", form="lesson", evidence=(ev("aaaa:s1", "r1", "exit-code"), ev("aaaa:s9", "t9", "exit-code"),
                                                                  ev("aaaa:s1", "r1", "model-lesson")))
        pending_path = self.f.store.local.pending("memory/secret-lesson")
        self.f.store.apply({pending_path: on.Pending(lesson, doc("A lesson")).dump()}, rule="m2-recurrence")
        stone = on.Tombstone("memory/uv", (self.f.repo / "memory" / "uv.md").read_text(), unit())
        self.f.store.apply({self.f.p("memory/uv.md"): None, self.f.p(on.unit_path("memory/uv")): None,
                            self.f.p(on.tombstone_path(stone)): stone.dump(), pending_path: None}, rule="user-retract")
        self.assertFalse(pending_path.exists())
        log = git(self.f.repo, "log", "--format=%B")
        self.assertIn("memory/uv", log)
        self.assertNotIn("secret-lesson", log)
        self.assertNotIn("secret-lesson", (self.f.repo / on.actions_path("aaaaaaaaaaaa")).read_text())

    def test_a_dry_run_store_does_not_create_a_host_id(self):
        self.assertEqual(on.host_id(self.f.state, create=False), on.UNKNOWN_HOST)
        self.assertFalse((self.f.state / "host-id").exists())



class ActionLogs(unittest.TestCase):
    def test_absent_logs_are_left_out_and_an_unreadable_host_folder_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, local = Path(tmp) / "repo", on.Local(Path(tmp) / "local")
            self.assertEqual(on.read_action_logs(repo, local), [])
            for host in ("bbbb", "aaaa", "cccc"):
                (repo / "evolve" / host).mkdir(parents=True)
            (repo / "evolve" / "host.json").write_text("{}")
            (repo / on.actions_path("bbbb")).write_bytes(b"b\n")
            (repo / on.actions_path("aaaa")).write_bytes(b"a\n")
            local.root.mkdir()
            local.actions.write_bytes(b"l\n")
            self.assertEqual([raw for _, raw in on.read_action_logs(repo, local)], [b"a\n", b"b\n", b"l\n"])
            self.assertEqual([raw for _, raw in on.read_action_logs(repo)], [b"a\n", b"b\n"])
            (repo / "evolve" / "bbbb").chmod(0)
            try:
                with self.assertRaises(PermissionError):
                    on.read_action_logs(repo, local)
            finally:
                (repo / "evolve" / "bbbb").chmod(0o700)


if __name__ == "__main__":
    unittest.main()
