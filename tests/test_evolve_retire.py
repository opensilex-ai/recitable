"""Boundary and transition tests for retirement policy."""

from __future__ import annotations

import datetime as dt
import json
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from memsync import MemsyncError, ontology as on
from memsync.evolve import policy, retire as rt, usage
from tests.test_index import Fixture


TODAY = "2026-11-14"
OLD = "2026-07-01"
KEY = "memory/fig"


def days_ago(days: int) -> str:
    return (
        dt.date.fromisoformat(TODAY) - dt.timedelta(days=days)
    ).isoformat()


def evidence() -> tuple[on.Evidence, ...]:
    return (
        on.Evidence("claude:a", "shared", OLD, "project", "quote"),
        on.Evidence("claude:b", "second", OLD, "project", "exit-code"),
        on.Evidence("claude:c", "model", OLD, "project", "model-match"),
    )


def unit(status: str = "active", form: str = "fact") -> on.Unit:
    return on.Unit(
        form, ("project",), None, status, evidence(), OLD,
        OLD if status == "pending" else None,
    )


class RetireTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = Fixture()
        self.addCleanup(self.fixture.close)
        self.repo = self.fixture.repo
        self.state = self.fixture.state
        self.fixture.commit()
        self.git("commit", "--amend", "--no-edit", "--date=2026-07-01T12:00:00Z")
        host_file = self.repo / on.HOST_FILE
        host_file.parent.mkdir(parents=True, exist_ok=True)
        host_file.write_bytes(on.host_record(self.state, "test-mac"))
        self.fixture.commit("designate evolve host")
        self.store = on.Store(
            self.repo, self.state, on.host_id(self.state), today=TODAY
        )
        self.calls: list[str] = []
        self.coverage = {
            self.store.host: usage.Coverage(self.store.host, OLD, TODAY)
        }

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(self.repo), *args],
            check=True, capture_output=True, text=True,
        ).stdout.strip()

    def reindex(self) -> None:
        self.calls.append("reindex")

    def run_retire(
        self,
        uses: list[usage.Use] | None = None,
        dry_run: bool = False,
    ) -> rt.RetireResult:
        return rt.retire(
            self.store, uses or [], self.coverage, TODAY,
            self.reindex, dry_run=dry_run,
        )

    def use(
        self, days: int, key: str = KEY, kind: str = "retrieved", identity: int = 1
    ) -> usage.Use:
        return usage.Use(
            f"{identity:016x}", key, kind, days_ago(days), "claude:a"
        )

    def install_unit(self, value: on.Unit, key: str = KEY) -> None:
        path = self.repo / on.unit_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(on.dump_unit(value))
        self.fixture.commit("seed unit")

    def install_pending(self, key: str = "memory/lesson") -> on.Pending:
        pending = on.Pending(
            unit("pending", "lesson"),
            "---\ndescription: When the build fails, clear the cache\nsource: test\n---\nClear the cache, then rebuild.\n",
        )
        path = self.store.local.pending(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(pending.dump())
        return pending

    def test_59_days_kept_60_days_archived(self) -> None:
        result = self.run_retire([self.use(59)])
        self.assertNotIn(KEY, [item.key for item in result.archived])
        result = self.run_retire([self.use(60)])
        note = next(item for item in result.archived if item.key == KEY)
        self.assertEqual(note.last, days_ago(60))
        self.assertEqual(note.clock_start, OLD)
        self.assertFalse((self.repo / on.record_path(KEY)).exists())
        self.assertTrue((self.repo / on.archive_path(KEY)).exists())

    def test_short_coverage_keeps_everything(self) -> None:
        self.coverage[self.store.host] = usage.Coverage(
            self.store.host, days_ago(30), TODAY
        )
        result = self.run_retire()
        self.assertTrue(result.ran)
        self.assertEqual(result.archived, ())
        self.assertEqual(self.calls, [])

    def test_unknown_coverage_start_is_safe(self) -> None:
        self.coverage[self.store.host] = usage.Coverage(
            self.store.host, None, TODAY
        )
        self.assertEqual(self.run_retire().archived, ())

    def test_unit_restore_resets_clock(self) -> None:
        self.install_unit(unit())
        self.run_retire()
        earlier = replace(self.store, today=days_ago(10))
        rt.restore(earlier, KEY, self.reindex)
        restored = self.store.view().units[KEY]
        self.assertEqual(restored.since, days_ago(10))
        self.assertEqual(restored.status, "active")
        self.assertNotIn(KEY, [item.key for item in self.run_retire().archived])

    def test_manual_restore_resets_clock(self) -> None:
        self.run_retire()
        rt.restore(replace(self.store, today=days_ago(10)), KEY, self.reindex)
        self.assertNotIn(KEY, [item.key for item in self.run_retire().archived])

    def test_stale_host_and_forget_host(self) -> None:
        other = "123456abcdef"
        self.coverage[other] = usage.Coverage(other, OLD, days_ago(15))
        before = self.git("rev-parse", "HEAD")
        result = self.run_retire()
        self.assertFalse(result.ran)
        self.assertEqual(result.stale, (other,))
        self.assertEqual(result.archived, ())
        self.assertEqual(before, self.git("rev-parse", "HEAD"))
        self.assertTrue(rt.forget_host(self.store, other, self.reindex).applied)
        self.assertEqual(rt.dropped_hosts(self.repo), {other})
        log = self.repo / on.actions_path(self.store.host)
        line = log.read_bytes().splitlines()[-1]
        expected = {
            "time": TODAY, "host": self.store.host,
            "rule": "forget-host", "dropped": other,
        }
        self.assertEqual(line, json.dumps(expected, sort_keys=True).encode())
        self.assertTrue(self.run_retire().ran)
        with self.assertRaises(MemsyncError):
            rt.forget_host(self.store, self.store.host, self.reindex)

    def test_scan_14_days_old_is_current(self) -> None:
        self.coverage["123456abcdef"] = usage.Coverage(
            "123456abcdef", OLD, days_ago(14)
        )
        self.assertTrue(self.run_retire(dry_run=True).ran)

    def test_ledger_without_coverage_blocks_retirement(self) -> None:
        ledger = self.repo / "evolve/123456abcdef/usage.jsonl"
        ledger.parent.mkdir(parents=True, exist_ok=True)
        ledger.write_bytes(b"")
        self.fixture.commit("seed empty ledger")
        result = self.run_retire()
        self.assertFalse(result.ran)
        self.assertEqual(result.stale, ("123456abcdef",))

    def test_uncommitted_manual_record_is_not_eligible(self) -> None:
        path = self.repo / "memory/uncommitted.md"
        path.write_bytes((self.repo / on.record_path(KEY)).read_bytes())
        result = self.run_retire()
        self.assertNotIn("memory/uncommitted", [item.key for item in result.archived])
        self.assertTrue(path.exists())

    def test_manual_archive_restore_is_byte_identical_and_clean(self) -> None:
        path = self.repo / on.record_path(KEY)
        raw = path.read_bytes()
        self.run_retire()
        self.assertEqual((self.repo / on.archive_path(KEY)).read_bytes(), raw)
        outcome = rt.restore(self.store, KEY, self.reindex)
        self.assertTrue(outcome.applied)
        self.assertEqual(path.read_bytes(), raw)
        self.assertFalse((self.repo / on.archive_path(KEY)).exists())
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(on.check(self.store.view()), [])

    def test_manual_retract_restore_removes_tombstone(self) -> None:
        path = self.repo / on.record_path(KEY)
        raw = path.read_bytes()
        stone = on.Tombstone(KEY, raw.decode(), None)
        outcome = rt.retract(self.store, KEY, self.reindex)
        self.assertTrue(outcome.applied)
        self.assertEqual(outcome.actions[0]["evidence"], [stone.name[:16]])
        stone_path = self.repo / on.tombstone_path(stone)
        self.assertTrue(stone_path.exists())
        self.assertFalse(path.exists())
        rt.restore(self.store, KEY, self.reindex)
        self.assertEqual(path.read_bytes(), raw)
        self.assertFalse(stone_path.exists())
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_latest_retract_identifies_tombstone(self) -> None:
        path = self.repo / on.record_path(KEY)
        original = path.read_bytes()
        old_stone = on.Tombstone(KEY, original.decode(), None)
        rt.retract(self.store, KEY, self.reindex)
        rt.restore(self.store, KEY, self.reindex)
        changed = original + b"\nA later committed addition.\n"
        path.write_bytes(changed)
        self.fixture.commit("edit restored record")
        rt.retract(self.store, KEY, self.reindex)
        new_stone = on.Tombstone(KEY, changed.decode(), None)
        old_path = self.repo / on.tombstone_path(old_stone)
        old_path.write_bytes(old_stone.dump())
        self.fixture.commit("retain historical tombstone")
        self.assertNotEqual(old_stone.name, new_stone.name)
        rt.restore(self.store, KEY, self.reindex)
        self.assertEqual(path.read_bytes(), changed)
        self.assertFalse((self.repo / on.tombstone_path(new_stone)).exists())
        self.assertTrue(old_path.exists())

    def test_missing_retract_evidence_refuses_and_lists_candidates(self) -> None:
        raw = (self.repo / on.record_path(KEY)).read_text()
        rt.retract(self.store, KEY, self.reindex)
        log = self.repo / on.actions_path(self.store.host)
        actions = [json.loads(line) for line in log.read_text().splitlines()]
        actions[-1]["evidence"] = []
        log.write_text(
            "".join(json.dumps(action, sort_keys=True) + "\n" for action in actions)
        )
        self.fixture.commit("remove tombstone identity")
        with self.assertRaises(MemsyncError) as caught:
            rt.restore(self.store, KEY, self.reindex)
        self.assertIn(on.Tombstone(KEY, raw, None).name, str(caught.exception))
        self.assertIn("candidates", str(caught.exception))

    def test_retract_drops_related_pending_and_candidate_in_one_commit(self) -> None:
        self.install_unit(unit())
        pending_key = "memory/lesson"
        self.install_pending(pending_key)
        candidate = self.store.local.root / "candidates/example.json"
        candidate.parent.mkdir(parents=True, exist_ok=True)
        candidate.write_text('{"evidence": ["shared", "candidate-only"]}\n')
        self.store.candidate_refs = frozenset({"shared", "candidate-only", "retained"})
        before = int(self.git("rev-list", "--count", "HEAD"))
        outcome = rt.retract(
            self.store, KEY, self.reindex,
            {candidate: {"shared", "candidate-only"}},
        )
        self.assertTrue(outcome.applied)
        self.assertFalse(candidate.exists())
        self.assertFalse(self.store.local.pending(pending_key).exists())
        self.assertEqual(int(self.git("rev-list", "--count", "HEAD")), before + 1)
        self.assertEqual(
            on.check(replace(self.store, candidate_refs=frozenset({"retained"})).view()),
            [],
        )
        self.assertEqual(self.calls, ["reindex"])

    def test_pending_retract_is_local_and_restores_pending(self) -> None:
        key = "memory/lesson"
        pending = self.install_pending(key)
        pending_raw = self.store.local.pending(key).read_bytes()
        before = self.git("rev-parse", "HEAD")
        outcome = rt.retract(self.store, key, self.reindex)
        self.assertTrue(outcome.applied)
        stone = on.Tombstone(key, pending.record, pending.unit)
        self.assertTrue(self.store.local.tombstone(stone).exists())
        self.assertFalse((self.repo / on.tombstone_path(stone)).exists())
        changed = self.git("diff", "--name-only", before, "HEAD").splitlines()
        self.assertEqual(changed, [])
        self.assertIn('"to": "retracted"', self.store.local.actions.read_text())
        rt.restore(self.store, key, self.reindex)
        self.assertFalse(self.store.local.tombstone(stone).exists())
        self.assertEqual(self.store.local.pending(key).read_bytes(), pending_raw)
        self.assertEqual(on.state_of(self.store.view(), key), "pending")
        self.assertFalse((self.repo / on.record_path(key)).exists())
        self.assertEqual(on.check(self.store.view()), [])

    def test_archived_unit_retract_and_restore(self) -> None:
        self.install_unit(unit())
        self.run_retire()
        rt.retract(self.store, KEY, self.reindex)
        self.assertEqual(on.state_of(self.store.view(), KEY), "retracted")
        rt.restore(self.store, KEY, self.reindex)
        restored = self.store.view().units[KEY]
        self.assertEqual(restored.status, "active")
        self.assertEqual(restored.since, TODAY)
        self.assertEqual(restored.evidence, evidence())

    def test_invalid_lifecycle_requests_refuse(self) -> None:
        with self.assertRaises(MemsyncError):
            rt.restore(self.store, KEY, self.reindex)
        with self.assertRaises(MemsyncError):
            rt.retract(self.store, "memory/missing", self.reindex)
        rt.retract(self.store, KEY, self.reindex)
        with self.assertRaises(MemsyncError):
            rt.retract(self.store, KEY, self.reindex)
        self.install_pending()
        with self.assertRaises(MemsyncError):
            rt.restore(self.store, "memory/lesson", self.reindex)

    def test_dirty_record_is_skipped(self) -> None:
        path = self.repo / on.record_path(KEY)
        edited = path.read_bytes() + b"\nUser working-tree edit.\n"
        path.write_bytes(edited)
        result = self.run_retire()
        self.assertIn(KEY, result.skipped)
        self.assertNotIn(KEY, [item.key for item in result.archived])
        self.assertEqual(path.read_bytes(), edited)
        self.assertFalse((self.repo / on.archive_path(KEY)).exists())

    def test_dry_run_changes_nothing(self) -> None:
        before = self.git("rev-parse", "HEAD")
        result = self.run_retire(dry_run=True)
        self.assertIn(KEY, [item.key for item in result.archived])
        self.assertEqual(self.git("rev-parse", "HEAD"), before)
        self.assertTrue((self.repo / on.record_path(KEY)).exists())
        self.assertEqual(self.calls, [])

    def test_all_retrieved_uses_only_retrievals_in_window(self) -> None:
        active = [
            key for key, locations in self.store.view().locations.items()
            if locations in (["memory"], ["skill"])
        ]
        uses = [self.use(1, key, identity=i + 1) for i, key in enumerate(active)]
        result = self.run_retire(uses, dry_run=True)
        self.assertEqual(result.records_active, len(active))
        self.assertTrue(result.all_retrieved)
        self.assertFalse(
            self.run_retire([self.use(1, kind="cited")], dry_run=True).all_retrieved
        )

    def test_host_refusal_names_host_and_missing_role_remedies(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            other_state = Path(directory)
            (self.repo / on.HOST_FILE).write_bytes(
                on.host_record(other_state, "studio")
            )
            self.fixture.commit("move evolve role")
        commands = (
            lambda: rt.retract(self.store, KEY, self.reindex),
            lambda: rt.restore(self.store, KEY, self.reindex),
            lambda: rt.forget_host(self.store, "123456abcdef", self.reindex),
        )
        for command in commands:
            with self.subTest(command=command):
                with self.assertRaises(MemsyncError) as caught:
                    command()
                self.assertEqual(caught.exception.code, 1)
                self.assertIn("studio", str(caught.exception))
        (self.repo / on.HOST_FILE).unlink()
        self.fixture.commit("remove role")
        for command in commands:
            with self.assertRaises(MemsyncError) as caught:
                command()
            self.assertEqual(caught.exception.code, 1)
            self.assertIn("pull", str(caught.exception))
            self.assertIn("setup --evolve host", str(caught.exception))

    def test_real_index_archive_and_restore(self) -> None:
        latest: list[object] = []

        def rebuild() -> None:
            latest.append(self.fixture.rebuild())

        rebuild()
        rt.retire(self.store, [], self.coverage, TODAY, rebuild)
        manifest = json.loads(
            (latest[-1].generation / "manifest.json").read_text()
        )
        self.assertNotIn(["memory", "fig"], manifest["records"])
        rt.restore(self.store, KEY, rebuild)
        manifest = json.loads(
            (latest[-1].generation / "manifest.json").read_text()
        )
        self.assertIn(["memory", "fig"], manifest["records"])

    def test_a_manual_record_remembered_again_counts_from_its_latest_addition(self) -> None:
        path = self.repo / on.record_path(KEY)
        text = path.read_bytes()
        self.git("rm", "-q", on.record_path(KEY))
        self.git("commit", "-qm", "forget", "--date=2026-08-01T12:00:00Z")
        path.write_bytes(text)
        self.git("add", on.record_path(KEY))
        self.git("commit", "-qm", "remember again", f"--date={days_ago(10)}T12:00:00Z")
        result = self.run_retire()
        self.assertNotIn(KEY, [item.key for item in result.archived])
        self.assertTrue(path.exists())

    def test_restore_refuses_a_key_that_is_live_again(self) -> None:
        self.run_retire()
        self.assertTrue((self.repo / on.archive_path(KEY)).exists())
        (self.repo / on.record_path(KEY)).write_text("---\ndescription: New\nsource: user\n---\nThe user's new record.\n")
        self.fixture.commit("remember again")
        with self.assertRaisesRegex(MemsyncError, "cannot restore"):
            rt.restore(self.store, KEY, self.reindex)
        self.assertIn("The user's new record.", (self.repo / on.record_path(KEY)).read_text())


    def test_retract_loads_candidates_itself_and_takes_a_rule(self) -> None:
        from memsync.evolve import promote
        self.install_unit(unit())
        cand = promote.Candidate("c" * 16, "m1", "convention", "d", "b", "claude:zzzz0001", "shared", OLD, "p", "quote",
                                 quote="a quote long enough", created=TODAY)
        path = promote.candidates_dir(self.store) / f"{cand.id}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(cand.dump())
        rt.retract(self.store, KEY, self.reindex, rule="lark-retract")
        self.assertFalse(path.exists())
        rt.restore(self.store, KEY, self.reindex)
        rules = [json.loads(l)["rule"] for l in (self.repo / on.actions_path(self.store.host)).read_text().splitlines()]
        self.assertEqual(rules[-2:], ["lark-retract", "user-restore"])


class NeverCitedTests(unittest.TestCase):
    def test_threshold_citations_window_and_order(self) -> None:
        uses: list[usage.Use] = []
        identity = 0
        for key, count in (
            ("memory/z", 5),
            ("memory/a", 5),
            ("memory/four", 4),
            ("memory/cited", 5),
            ("memory/old", 5),
            ("memory/future", 5),
        ):
            for _ in range(count):
                identity += 1
                date = (
                    days_ago(61) if key == "memory/old"
                    else "2026-11-15" if key == "memory/future"
                    else days_ago(60)
                )
                uses.append(
                    usage.Use(
                        f"{identity:016x}", key, "retrieved", date, "claude:a"
                    )
                )
        uses.append(usage.Use("ffffffffffffffff", "memory/cited", "cited", TODAY, "claude:a"))
        uses.append(uses[0])
        self.assertEqual(
            rt.never_cited(uses, dt.date.fromisoformat(TODAY)),
            [("memory/a", 5), ("memory/z", 5)],
        )

    def test_policy_has_one_lesson_window_source(self) -> None:
        self.assertEqual(policy.UNUSED_DAYS, 60)
        self.assertEqual(policy.STALE_DAYS, 14)
        self.assertEqual(policy.NEVER_CITED_MIN, 5)
        self.assertEqual(policy.SIMILARITY, 0.80)
        self.assertEqual(policy.CANDIDATE_EXPIRY_DAYS, 90)
        self.assertFalse(policy.LESSONS_ACTIVATE)
        self.assertEqual(policy.LESSON_WINDOW_DAYS, on.LESSON_WINDOW_DAYS)


if __name__ == "__main__":
    unittest.main()
