"""Tests for transcript usage scanning and coverage."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import runpy
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from memsync import ontology as on
from memsync.evolve import usage as u


FIXTURES = Path(__file__).parent / "fixtures" / "evolve"


def make_store(root: Path) -> on.Store:
    repo, state = root / "store", root / "state"
    state.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    for key, value in (("user.name", "t"), ("user.email", "t@localhost")):
        subprocess.run(["git", "-C", str(repo), "config", key, value], check=True)
    (repo / "README.md").write_text("x\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "seed"], check=True)
    return on.Store(repo, state, "aaaaaaaaaaaa", today="2026-11-14")


def git(repo: Path, *args: str) -> bytes:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True
    ).stdout


def fixture(name: str) -> bytes:
    return runpy.run_path(str(FIXTURES / f"{name}.py"))["DATA"]


def copy_fixtures(home: Path) -> tuple[Path, Path]:
    claude = home / ".claude/projects/fake/abcd1234.jsonl"
    codex = (
        home / ".codex/sessions/2026/11/11"
        / "rollout-fake-12345678-1111-2222-3333-444444444444.jsonl"
    )
    timestamp = dt.datetime(2026, 11, 13, tzinfo=dt.timezone.utc).timestamp()
    for kind, path in (("claude", claude), ("codex", codex)):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(fixture(kind))
        os.utime(path, (timestamp, timestamp))
    return claude, codex


def counts(uses: tuple[u.Use, ...] | list[u.Use]) -> dict[str, tuple[int, int]]:
    return {
        key: (entry.retrieved, entry.cited)
        for key, entry in u.summarize(uses).items()
    }


class PureUsageTests(unittest.TestCase):
    def test_exact_fixture_counts(self) -> None:
        expected = {
            "claude": {
                "memory/alpha": (4, 1),
                "skill/beta": (5, 1),
            },
            "codex": {
                "memory/alpha": (2, 1),
                "skill/beta": (2, 1),
            },
        }
        for kind, line_count, first in (
            ("claude", 13, "2026-11-10"),
            ("codex", 10, "2026-11-11"),
        ):
            with self.subTest(kind=kind):
                raw = fixture(kind)
                uses, end, lines, bad, earliest = u.scan_lines(
                    kind, raw, 0, "fake1234-session", "2026-11-13"
                )
                self.assertEqual(counts(uses), expected[kind])
                self.assertEqual(lines, line_count)
                self.assertEqual(bad, 2)
                self.assertEqual(earliest, first)
                self.assertEqual(end, raw.rfind(b"\n") + 1)
                self.assertTrue(all(use.session == f"{kind}:fake1234" for use in uses))
                self.assertTrue(all(use.date == first for use in uses))
                tail, finish, tail_lines, bad, earliest = u.scan_lines(
                    kind, raw + b"\n", end, "fake1234-session", "2026-11-13"
                )
                self.assertEqual(len(tail), 1)
                self.assertEqual(finish, len(raw) + 1)
                self.assertEqual((tail_lines, bad, earliest), (1, 0, "2026-11-12"))

    def test_tags_dates_offsets_and_per_kind_deduplication(self) -> None:
        self.assertEqual(
            u.tags_in(
                "[silex-memory memory/a @ x] [silex-memory memory/a @ y] "
                "[silex-memory skill/b-2 @ x] [silex-memory memory/Bad @ x] "
                "[silex-memory memory/-bad @ x] [silex-memory memory/a @x]"
            ),
            {"memory/a", "skill/b-2"},
        )
        prefix = b'{"type":"progress","timestamp":"invalid"}\n'
        obj = {
            "type": "attachment",
            "timestamp": "2026-11-11T00:30:00+02:00",
            "nested": ["é [silex-memory memory/a @ x]", "[silex-memory memory/a @ y]"],
        }
        line = (json.dumps(obj, ensure_ascii=False) + "\n").encode()
        uses, end, lines, bad, first = u.scan_lines(
            "claude", prefix + line + b"unfinished", len(prefix), "session123", "2026-11-13"
        )
        identity = f"claude\0session123\0{len(prefix)}\0memory/a\0retrieved"
        self.assertEqual(
            uses,
            [
                u.Use(
                    hashlib.sha256(identity.encode()).hexdigest()[:16],
                    "memory/a", "retrieved", "2026-11-10", "claude:session1",
                )
            ],
        )
        self.assertEqual((end, lines, bad, first), (len(prefix + line), 1, 0, "2026-11-10"))
        raw = (
            b'{"type":"user","message":{"content":['
            b'{"type":"text","text":"<system-reminder>[silex-memory memory/a @ x]</system-reminder>"},'
            b'{"type":"tool_result","content":"[silex-memory memory/a @ x]"}]}}\n'
            b'{"type":"assistant","timestamp":"bad","message":{"content":"[silex-memory memory/a @ x]"}}\n'
        )
        uses, _, _, _, first = u.scan_lines("claude", raw, 0, "abcdefgh", "2026-11-13")
        self.assertEqual(counts(uses), {"memory/a": (1, 1)})
        self.assertEqual(first, "2026-11-13")
        self.assertEqual(
            u.scan_lines("claude", b"no newline", 0, "abcdefgh", "2026-11-13"),
            ([], 0, 0, 0, None),
        )
        both = {
            "type": "system",
            "timestamp": "2026-11-14T00:00:00Z",
            "text": "[silex-memory memory/a @ x]",
        }
        self.assertEqual(
            len(u.scan_lines("claude", (json.dumps(both) + "\n").encode(), 0, "abcdefgh", "2026-11-13")[0]),
            1,
        )

    def test_summary_and_coverage(self) -> None:
        uses = [
            u.Use("1", "memory/a", "retrieved", "2026-11-01", "claude:abcd"),
            u.Use("2", "memory/a", "cited", "2026-11-10", "codex:abcd"),
            u.Use("3", "skill/b", "retrieved", "2026-11-11", "claude:abcd"),
        ]
        self.assertEqual(
            u.summarize(uses + [uses[0]]),
            {
                "memory/a": u.KeyUsage(1, 1, "2026-11-01", "2026-11-10"),
                "skill/b": u.KeyUsage(1, 0, "2026-11-11", "2026-11-11"),
            },
        )
        self.assertEqual(
            u.summarize(uses, since="2026-11-10")["memory/a"],
            u.KeyUsage(0, 1, "2026-11-10", "2026-11-10"),
        )
        coverage = {
            "aaaaaaaaaaaa": u.Coverage("aaaaaaaaaaaa", "2026-10-01", "2026-11-14"),
            "bbbbbbbbbbbb": u.Coverage("bbbbbbbbbbbb", "2026-10-15", "2026-10-30"),
        }
        self.assertEqual(
            u.coverage_state(coverage, "2026-11-14"),
            u.CoverageState("2026-10-15", ("bbbbbbbbbbbb",), False),
        )
        self.assertEqual(
            u.coverage_state(coverage, "2026-11-14", dropped=["bbbbbbbbbbbb"]),
            u.CoverageState("2026-10-01", (), True),
        )
        coverage["bbbbbbbbbbbb"] = u.Coverage("bbbbbbbbbbbb", None, "2026-10-31")
        self.assertEqual(
            u.coverage_state(coverage, "2026-11-14"),
            u.CoverageState(None, (), True),
        )
        self.assertEqual(u.coverage_state({}, "2026-11-14"), u.CoverageState(None, (), False))


class ScanTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = make_store(self.root)
        self.home = self.root / "home"
        self.claude, self.codex = copy_fixtures(self.home)
        self.ledger = self.store.repo / f"evolve/{self.store.host}/usage.jsonl"
        self.cursor = self.store.local.root / "usage-cursor.json"

    def test_incremental_completion_cursor_loss_and_rewrite(self) -> None:
        with patch.object(self.store, "apply", wraps=self.store.apply) as apply:
            result = u.scan(self.store, self.home)
            self.assertEqual(apply.call_count, 1)
            self.assertEqual(apply.call_args.kwargs, {"rule": "usage-scan"})
        self.assertEqual((result.files, result.lines, result.unreadable, result.new_uses), (2, 23, 4, 17))
        self.assertEqual(
            counts(result.uses),
            {"memory/alpha": (6, 2), "skill/beta": (7, 2)},
        )
        self.assertEqual(
            result.coverage[self.store.host],
            u.Coverage(self.store.host, "2026-11-10", "2026-11-14"),
        )
        self.assertEqual(
            {use.session for use in result.uses},
            {"claude:abcd1234", "codex:12345678"},
        )
        raw, head = self.ledger.read_bytes(), git(self.store.repo, "rev-parse", "HEAD")
        with patch.object(self.store, "apply", wraps=self.store.apply) as apply:
            again = u.scan(self.store, self.home)
            apply.assert_not_called()
        self.assertEqual((again.new_uses, again.lines), (0, 0))
        self.assertEqual(self.ledger.read_bytes(), raw)
        self.assertEqual(git(self.store.repo, "rev-parse", "HEAD"), head)

        for path in (self.claude, self.codex):
            with path.open("ab") as file:
                file.write(b"\n")
        completed = u.scan(self.store, self.home)
        self.assertEqual((completed.new_uses, completed.lines), (2, 2))
        self.assertEqual(
            counts(completed.uses),
            {
                "memory/alpha": (6, 2),
                "memory/tail": (0, 1),
                "skill/beta": (7, 2),
                "skill/tail": (1, 0),
            },
        )
        self.cursor.unlink()
        raw, head = self.ledger.read_bytes(), git(self.store.repo, "rev-parse", "HEAD")
        lost = u.scan(self.store, self.home)
        self.assertEqual(lost.new_uses, 0)
        self.assertEqual(self.ledger.read_bytes(), raw)
        self.assertEqual(git(self.store.repo, "rev-parse", "HEAD"), head)

        rewritten = self.claude.read_bytes().replace(
            b"memory/alpha", b"memory/gamma"
        )
        self.claude.write_bytes(rewritten)
        expected, _, _, _, _ = u.scan_lines(
            "claude", rewritten, 0, "abcd1234-fake", "2026-11-14"
        )
        known = {use.id for use in lost.uses}
        fresh = {use.id for use in expected} - known
        self.assertTrue(fresh)
        result = u.scan(self.store, self.home)
        self.assertEqual(result.new_uses, len(fresh))
        self.assertEqual({use.id for use in result.uses}, known | fresh)

        parsed_cursor = json.loads(self.cursor.read_bytes())
        for path in (self.claude, self.codex):
            data = path.read_bytes()
            self.assertEqual(
                parsed_cursor[str(path.resolve())],
                {"offset": len(data), "prefix": hashlib.sha256(data).hexdigest()},
            )

    def test_ledger_schema_privacy_and_validation(self) -> None:
        u.scan(self.store, self.home)
        raw = self.ledger.read_bytes()
        self.assertNotIn(b"PRIVATE_FIXTURE", raw)
        self.assertNotIn(str(self.home).encode(), raw)
        self.assertNotIn(b"[silex-memory", raw)
        for line in raw.splitlines():
            obj = json.loads(line)
            self.assertIsInstance(obj, dict)
            if obj["type"] == "use":
                self.assertEqual(set(obj), {"type", "id", "key", "kind", "date", "session"})
                self.assertRegex(obj["id"], r"^[0-9a-f]{16}$")
                self.assertRegex(obj["session"], on.SESSION_RE)
            else:
                self.assertEqual(obj["type"], "coverage")
                self.assertEqual(set(obj), {"type", "host", "first", "scanned"})
        on.validate_file(str(self.ledger.relative_to(self.store.repo)), raw)

    def test_dry_run_has_no_writes_and_ignores_cursor(self) -> None:
        head = git(self.store.repo, "rev-parse", "HEAD")
        before = sorted(str(path.relative_to(self.root)) for path in self.root.rglob("*"))
        dry = u.scan(self.store, self.home, dry_run=True)
        self.assertFalse(self.cursor.exists())
        self.assertFalse(self.ledger.exists())
        self.assertEqual(git(self.store.repo, "rev-parse", "HEAD"), head)
        self.assertEqual(
            sorted(str(path.relative_to(self.root)) for path in self.root.rglob("*")),
            before,
        )
        real = u.scan(self.store, self.home)
        self.assertEqual(dry.uses, real.uses)
        self.assertEqual(dry.coverage, real.coverage)
        cursor_bytes, ledger_bytes = self.cursor.read_bytes(), self.ledger.read_bytes()
        head = git(self.store.repo, "rev-parse", "HEAD")
        dry = u.scan(self.store, self.home, dry_run=True)
        self.assertEqual(dry.lines, 23)
        self.assertEqual(dry.new_uses, 0)
        self.assertEqual(dry.uses, real.uses)
        self.assertEqual(self.cursor.read_bytes(), cursor_bytes)
        self.assertEqual(self.ledger.read_bytes(), ledger_bytes)
        self.assertEqual(git(self.store.repo, "rev-parse", "HEAD"), head)

    def test_dirty_ledger_skips_and_preserves_cursor(self) -> None:
        u.scan(self.store, self.home)
        cursor = self.cursor.read_bytes()
        head = git(self.store.repo, "rev-parse", "HEAD")
        with self.ledger.open("ab") as file:
            file.write(
                b'{"type":"coverage","host":"aaaaaaaaaaaa",'
                b'"first":"2026-11-10","scanned":"2026-11-13"}\n'
            )
        with self.claude.open("ab") as file:
            file.write(b"\n")
        dirty = self.ledger.read_bytes()
        result = u.scan(self.store, self.home)
        self.assertEqual(result.skipped, (str(self.ledger.relative_to(self.store.repo)),))
        self.assertEqual(result.new_uses, 0)
        self.assertEqual(self.ledger.read_bytes(), dirty)
        self.assertEqual(self.cursor.read_bytes(), cursor)
        self.assertEqual(git(self.store.repo, "rev-parse", "HEAD"), head)
        self.assertNotIn("memory/tail", counts(result.uses))

    def test_merge_hosts_deduplication_and_last_coverage(self) -> None:
        first = u.scan(self.store, self.home)
        other = self.store.repo / "evolve/bbbbbbbbbbbb/usage.jsonl"
        other.parent.mkdir(parents=True)
        unique = u.Use("0123456789abcdef", "memory/remote", "cited", "2026-10-01", "codex:remote12")
        duplicate = first.uses[0]
        objects = [
            {"type": "use", **vars(duplicate)},
            {"type": "use", **vars(unique)},
            {"type": "coverage", "host": "bbbbbbbbbbbb", "first": "2026-10-01", "scanned": "2026-11-01"},
            {"type": "coverage", "host": "bbbbbbbbbbbb", "first": "2026-10-01", "scanned": "2026-11-14"},
        ]
        other.write_bytes(b"".join((json.dumps(obj) + "\n").encode() for obj in objects))
        uses, coverage = u.read_ledgers(self.store.repo)
        self.assertEqual(len(uses), len(first.uses) + 1)
        self.assertIn(unique, uses)
        self.assertEqual(coverage["bbbbbbbbbbbb"].scanned, "2026-11-14")
        merged = u.scan(self.store, self.home, dry_run=True)
        self.assertEqual(merged.uses, tuple(uses))
        self.assertEqual(merged.coverage, coverage)

    def test_discovery_subagents_fallback_sessions_and_coverage_updates(self) -> None:
        self.claude.unlink()
        self.codex.unlink()
        subagent = self.home / ".claude/projects/fake/group/subagents/agent1234.jsonl"
        codex = (
            self.home / ".codex/sessions/nested"
            / "rollout-fake-fedcba98-1111-2222-3333-444444444444.jsonl"
        )
        timestamp = dt.datetime(2026, 11, 9, tzinfo=dt.timezone.utc).timestamp()
        for kind, path in (("claude", subagent), ("codex", codex)):
            path.parent.mkdir(parents=True, exist_ok=True)
            obj = (
                {"type": "assistant", "message": {"content": "[silex-memory memory/a @ x]"}}
                if kind == "claude"
                else {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "[silex-memory memory/a @ x]"}],
                    },
                }
            )
            path.write_text(json.dumps(obj) + "\n")
            os.utime(path, (timestamp, timestamp))
        outside = self.root / "outside.jsonl"
        outside.write_bytes(fixture("claude"))
        (subagent.parent / "outside.jsonl").symlink_to(outside)
        self.assertEqual(
            u.transcript_files(self.home),
            [("claude", subagent.resolve()), ("codex", codex.resolve())],
        )
        result = u.scan(self.store, self.home)
        self.assertEqual({use.session for use in result.uses}, {"claude:agent123", "codex:fedcba98"})
        self.assertEqual(result.coverage[self.store.host].first, "2026-11-09")
        head = git(self.store.repo, "rev-parse", "HEAD")
        self.store.today = "2026-11-15"
        result = u.scan(self.store, self.home)
        self.assertEqual(result.new_uses, 0)
        self.assertEqual(result.coverage[self.store.host], u.Coverage(self.store.host, "2026-11-09", "2026-11-15"))
        self.assertNotEqual(git(self.store.repo, "rev-parse", "HEAD"), head)

    def test_empty_home_and_failed_transition(self) -> None:
        self.claude.unlink()
        self.codex.unlink()
        with patch.object(self.store, "apply", side_effect=RuntimeError("failed")):
            with self.assertRaisesRegex(RuntimeError, "failed"):
                u.scan(self.store, self.home)
        self.assertFalse(self.cursor.exists())
        self.assertFalse(self.ledger.exists())
        result = u.scan(self.store, self.home)
        self.assertEqual((result.files, result.lines, result.new_uses), (0, 0, 0))
        self.assertEqual(
            result.coverage[self.store.host],
            u.Coverage(self.store.host, None, "2026-11-14"),
        )
        head, raw = git(self.store.repo, "rev-parse", "HEAD"), self.ledger.read_bytes()
        u.scan(self.store, self.home)
        self.assertEqual(self.ledger.read_bytes(), raw)
        self.assertEqual(git(self.store.repo, "rev-parse", "HEAD"), head)


if __name__ == "__main__":
    unittest.main()
