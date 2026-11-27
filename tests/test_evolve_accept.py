import contextlib
import json
import sqlite3
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from clirepo import CliRepo, doc
from memsync import ontology as on
from memsync.evolve import cli as evolve_cli, digest, promote, retire
from test_ontology import Fixture, git

QUOTE = "Always keep each commit to one purpose, please."


def rule(n, description="Keep commits small", body="One purpose per commit.", quote=QUOTE, kind="m1", date="2026-11-10"):
    session, ref = f"claude:aaaa{n:04d}", f"r{n}"
    return promote.Candidate(promote.candidate_id(kind, session, ref, description), kind, "convention", description, body,
                             session, ref, date, "proj", "quote" if kind == "m1" else "exit-code",
                             quote=quote if kind == "m1" else "", command="" if kind == "m1" else "pytest -q", created=date)


def put(state, *cands):
    for c in cands:
        on._write(state / "evolve" / "candidates" / f"{c.id}.json", c.dump(), private=True)
    return cands[0] if len(cands) == 1 else cands


def host(repo, state):
    (repo / on.HOST_FILE).parent.mkdir(parents=True, exist_ok=True)
    (repo / on.HOST_FILE).write_bytes(on.host_record(state, "test-mac"))
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "evolve host")


def sharing(c, chars=2):
    """A later rule whose id starts with the same characters as `c`'s."""
    n = 100
    while rule(n, "A later rule").id[:chars] != c.id[:chars]:
        n += 1
    return rule(n, "A later rule")


def indexed(r, name):
    with contextlib.closing(sqlite3.connect(f"file:{r.generation() / 'memu.sqlite3'}?mode=ro", uri=True)) as conn:
        return conn.execute("SELECT description, content FROM memu_recall_files WHERE name = ?", (name,)).fetchall()


def owner_accepts(repo):
    log = next(iter(repo.glob("evolve/*/actions.jsonl")), None)
    return [json.loads(line) for line in log.read_text().splitlines()] if log else []


class AcceptCli(unittest.TestCase):
    """`evolve candidates` and `evolve accept` driven through the real CLI, with a real index rebuild."""

    def setUp(self):
        self.r = CliRepo(records={"fruit": doc(), "tea": doc("Tea", body="Oolong.")})
        self.addCleanup(self.r.close)
        self.cands = self.r.state / "evolve" / "candidates"

    def make_host(self):
        on.host_id(self.r.state)
        host(self.r.repo, self.r.state)

    def evolve(self, *args, env=None):
        return self.r.memsync("evolve", *args, env=env)

    def snapshot(self):
        return (self.r.git("rev-parse", "HEAD").stdout, self.r.git("status", "--porcelain", "--untracked-files=all").stdout,
                self.r.current(), sorted((p.name, p.read_bytes()) for p in self.cands.glob("*.json")))

    def test_candidates_lists_each_rule_stated_once_with_its_words_and_no_lesson(self):
        put(self.r.state, rule(1), rule(2, "Ask before pushing", date="2026-11-12"), rule(3, "Run pytest", kind="m2"))
        result = self.evolve("candidates")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(rule(1).id, result.stdout)
        self.assertIn(QUOTE, result.stdout)
        self.assertIn("One purpose per commit.", result.stdout)
        self.assertLess(result.stdout.index(rule(2, "Ask before pushing").id), result.stdout.index(rule(1).id))
        self.assertNotIn(rule(3, "Run pytest", kind="m2").id, result.stdout)
        self.assertNotIn("Run pytest", result.stdout)

    def test_the_preview_shows_the_record_and_changes_nothing(self):
        self.make_host()
        same = put(self.r.state, rule(1, body=QUOTE))
        other = put(self.r.state, rule(2, "Ask before pushing", body="Ask first."))
        before = self.snapshot()
        out = self.evolve("accept", same.id)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("would write memory/keep-commits-small.md", out.stdout)
        self.assertIn("description: Keep commits small\nsource: owner accepted an evolve candidate, 2026-11-10, proj\n---\n"
                      + QUOTE, out.stdout)
        self.assertIn("the record is global", out.stdout)
        self.assertIn("the stored text repeats your words", out.stdout)
        plain = self.evolve("accept", other.id)
        self.assertIn(QUOTE, plain.stdout)
        self.assertNotIn("the stored text repeats your words", plain.stdout)
        self.assertEqual(self.snapshot(), before)

    def test_accept_writes_a_valid_committed_indexed_record_and_consumes_the_candidate(self):
        self.make_host()
        c = put(self.r.state, rule(1))
        out = self.evolve("accept", c.id, "--yes")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("accepted", out.stdout)
        record = (self.r.repo / "memory" / "keep-commits-small.md").read_text()
        self.assertEqual(record, "---\ndescription: Keep commits small\nsource: owner accepted an evolve candidate, "
                                 "2026-11-10, proj\n---\nOne purpose per commit.\n")
        self.assertEqual(self.r.memsync("validate").returncode, 0)
        self.assertEqual(self.r.git("status", "--porcelain", "--untracked-files=all").stdout, "")
        self.assertEqual(list(self.cands.glob("*.json")), [])
        actions = owner_accepts(self.r.repo)
        self.assertEqual([(a["rule"], a["key"], a["evidence"]) for a in actions],
                         [("owner-accept", "memory/keep-commits-small", [c.id])])
        self.assertIn(["memory", "keep-commits-small"], self.r.manifest()["records"])
        for local in (QUOTE, c.session, c.ref):
            self.assertNotIn(local, self.r.git("show", "HEAD").stdout)

    def test_each_refusal_changes_nothing(self):
        lesson = rule(3, "Run pytest", kind="m2")
        secret = rule(4, "Use the deploy key", body="The key is sk-" + "a" * 24)
        put(self.r.state, rule(1), lesson, secret)
        before = self.snapshot()
        not_host = self.evolve("accept", rule(1).id, "--yes")
        self.assertEqual(not_host.returncode, 1)
        self.assertIn("does not know the evolve host", not_host.stderr)
        self.assertEqual(self.snapshot(), before)
        self.make_host()
        before = self.snapshot()
        cases = {(lesson.id, "--yes"): "only rules stated once",
                 ("ffffffffffffffff", "--yes"): "no candidate ffffffffffffffff",
                 (rule(1).id[:6], "--yes"): "give all 16 characters",
                 (secret.id, "--yes"): "body looks like it contains a secret",
                 (rule(1).id, "--name", "tea", "--yes"): "memory/tea.md exists with other content"}
        for argv, why in cases.items():
            with self.subTest(argv=argv):
                result = self.evolve("accept", *argv)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn(why, result.stderr)
                self.assertEqual(self.snapshot(), before)

    def test_a_candidate_whose_content_is_stored_changes_nothing_on_every_run(self):
        self.make_host()
        c = put(self.r.state, rule(1, "Favourite fruit", body="Persimmon."))
        before = self.snapshot()
        for attempt in (1, 2):
            with self.subTest(attempt=attempt):
                out = self.evolve("accept", c.id, "--yes")
                self.assertEqual(out.returncode, 0, out.stderr)
                self.assertEqual(out.stdout, "memory/fruit already holds this content; nothing to accept\n")
                self.assertEqual(self.snapshot(), before)
                self.assertEqual(owner_accepts(self.r.repo), [])
                self.assertTrue((self.cands / f"{c.id}.json").exists())

    def test_a_record_that_does_not_scan_stops_accept_before_it_can_write_a_duplicate(self):
        self.make_host()
        c = put(self.r.state, rule(1, "Favourite fruit", body="Persimmon."))
        (self.r.repo / "memory" / "tea.md").write_text("an unfinished edit with no front matter\n")
        before = self.snapshot()
        out = self.evolve("accept", c.id, "--yes")
        self.assertNotEqual(out.returncode, 0, out.stdout)
        self.assertIn("memory/tea.md", out.stderr)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(owner_accepts(self.r.repo), [])

    def test_a_rerun_of_an_accepted_id_leaves_a_later_candidate_with_a_similar_id_alone(self):
        self.make_host()
        first = put(self.r.state, rule(1))
        self.assertEqual(self.evolve("accept", first.id, "--yes").returncode, 0)
        later = put(self.r.state, sharing(first))
        before = self.snapshot()
        rerun = self.evolve("accept", first.id, "--yes")
        self.assertEqual(rerun.returncode, 0, rerun.stderr)
        self.assertIn("already accepted: memory/keep-commits-small", rerun.stdout)
        self.assertEqual(self.snapshot(), before)
        self.assertTrue((self.cands / f"{later.id}.json").exists())
        self.assertEqual(len(owner_accepts(self.r.repo)), 1)


class AcceptCrash(unittest.TestCase):
    """A1: a rerun after a crash at any point ends with one record, one action, no candidate and an index that has it."""

    POINTS = {"evolve-after-journal": "accepted", "evolve-mid-write": "accepted", "evolve-after-write": "accepted",
              "evolve-after-commit": "already accepted: memory/keep-commits-small",
              "evolve-before-reindex": "already accepted: memory/keep-commits-small",
              "after-build": "already accepted: memory/keep-commits-small"}

    def test_a_crash_at_each_point_converges_on_rerun(self):
        for point, said in self.POINTS.items():
            with self.subTest(point=point):
                r = CliRepo(records={"fruit": doc()})
                self.addCleanup(r.close)
                on.host_id(r.state)
                host(r.repo, r.state)
                c = put(r.state, rule(1))
                crashed = r.memsync("evolve", "accept", c.id, "--yes", env={"MEMSYNC_CRASH_AT": point})
                self.assertEqual(crashed.returncode, 137, crashed.stdout + crashed.stderr)
                rerun = r.memsync("evolve", "accept", c.id, "--yes")
                self.assertEqual(rerun.returncode, 0, rerun.stdout + rerun.stderr)
                self.assertIn(said, rerun.stdout)
                self.assertEqual(sorted(p.name for p in (r.repo / "memory").glob("*.md")), ["fruit.md", "keep-commits-small.md"])
                self.assertEqual([(a["rule"], a["key"]) for a in owner_accepts(r.repo)],
                                 [("owner-accept", "memory/keep-commits-small")])
                self.assertEqual(list((r.state / "evolve" / "candidates").glob("*.json")), [])
                self.assertFalse((r.state / "evolve" / "journal.json").exists())
                self.assertEqual(r.git("status", "--porcelain", "--untracked-files=all").stdout, "")
                self.assertIn(["memory", "keep-commits-small"], r.manifest()["records"])
                rev = r.git("log", "-1", "--format=%h", "--", "memory/keep-commits-small.md").stdout.strip()
                self.assertEqual(indexed(r, "keep-commits-small"),
                                 [(f"Keep commits small [silex-memory memory/keep-commits-small @ {rev} · source: owner "
                                   "accepted an evolve candidate, 2026-11-10, proj]", "One purpose per commit.")])


class InProcess(unittest.TestCase):
    def setUp(self):
        self.f = Fixture()
        self.addCleanup(self.f.tmp.cleanup)
        on.host_id(self.f.state)
        host(self.f.repo, self.f.state)
        self.result = retire.RetireResult(True, (), (), (), 1, True)

    def ctx(self, today="2026-11-16"):
        return evolve_cli.Context(self.f.repo, self.f.state, self.f.repo.parent / "home", lambda: None,
                                  contextlib.nullcontext, today=today)

    def accept(self, c, ctx):
        with contextlib.redirect_stdout(None):
            return evolve_cli.cmd_accept(ctx, SimpleNamespace(id=c.id, name=None, yes=True))

    def write(self, ctx):
        with contextlib.redirect_stdout(None):
            return evolve_cli.write_digest(ctx, ctx.store(), self.result).read_text()

    def test_an_accepted_record_puts_neither_body_nor_description_on_the_card(self):
        c = put(self.f.state, rule(1, body=QUOTE))
        ctx = self.ctx()
        self.assertEqual(self.accept(c, ctx), 0)
        d = evolve_cli.build_digest(ctx, ctx.store(), self.result, None)
        card = json.dumps(digest.card_payload(d), ensure_ascii=False)
        self.assertIn("memory/keep-commits-small: accepted (rule: owner-accept)", card)
        self.assertNotIn(QUOTE, card)
        self.assertNotIn("Keep commits small", card)
        local = digest.markdown(d)
        self.assertIn("`memory/keep-commits-small`: accepted (rule: owner-accept)", local)
        self.assertIn(QUOTE, local)
        self.assertIn("Keep commits small", local)

    def test_a_week_lists_one_batch_and_each_candidate_once(self):
        old = put(self.f.state, rule(1, "An old rule", date="2026-09-01"))
        lesson = put(self.f.state, rule(2, "A lesson", kind="m2"))
        dry = evolve_cli.build_digest(self.ctx(), self.ctx().store(dry_run=True), self.result, None)
        self.assertEqual([c.id for c in dry.stated], [old.id])
        self.assertFalse((self.f.state / "evolve" / "candidates-shown.json").exists())
        first = self.write(self.ctx())
        self.assertIn("## Stated once (not active)", first)
        self.assertIn(old.id, first)
        self.assertIn(QUOTE, first)
        self.assertNotIn(lesson.id, first)
        same_day = put(self.f.state, rule(3, "A rule from today", date="2026-11-16"))
        again = self.write(self.ctx())
        self.assertIn(old.id, again)
        self.assertNotIn(same_day.id, again)
        self.assertIn("and 1 more: `memsync evolve candidates`", again.replace(evolve_cli.command(), "memsync"))
        nxt = self.write(self.ctx("2026-11-23"))
        self.assertIn(same_day.id, nxt)
        self.assertNotIn(old.id, nxt)

    def test_a_crash_between_the_batch_and_the_digest_shows_the_same_batch(self):
        first = put(self.f.state, rule(1, "A first rule"))
        with mock.patch.object(evolve_cli.digest, "markdown", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError), contextlib.redirect_stdout(None):
                evolve_cli.write_digest(self.ctx(), self.ctx().store(), self.result)
        later = put(self.f.state, rule(2, "A later rule"))
        text = self.write(self.ctx())
        self.assertIn(first.id, text)
        self.assertNotIn(later.id, text)

    def test_at_most_twenty_a_week_oldest_first(self):
        cands = [rule(n, f"Rule number {n}", date=f"2026-10-{n:02d}") for n in range(1, 23)]
        put(self.f.state, *cands)
        d = evolve_cli.build_digest(self.ctx(), self.ctx().store(), self.result, None)
        self.assertEqual([c.id for c in d.stated], [c.id for c in cands[:20]])
        self.assertEqual(d.stated_more, 2)

    def test_the_card_is_byte_identical_with_and_without_candidates(self):
        ctx = self.ctx()
        without = json.dumps(digest.card_payload(evolve_cli.build_digest(ctx, ctx.store(), self.result, None)))
        put(self.f.state, rule(1, body=QUOTE))
        with_them = evolve_cli.build_digest(ctx, ctx.store(), self.result, None)
        self.assertEqual(len(with_them.stated), 1)
        self.assertEqual(json.dumps(digest.card_payload(with_them)), without)


if __name__ == "__main__":
    unittest.main()
