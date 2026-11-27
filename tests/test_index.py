import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import fake_embed
import hookdir
from memsync import EXIT_CONFLICT, EXIT_INDEX, MemsyncError, embedding, index, records

ROOT = Path(__file__).resolve().parents[1]
FAKE = Path(__file__).parent / "fake_memu" / "bin" / "memu"
ENV_KEYS = ("HOME", "MEMU_CONFIG_ENV", *embedding.PINNED_KEYS)
DEFAULT_RECORDS = {"fruit": "Persimmon.", "fig": "Black fig."}
DDL = """
CREATE TABLE IF NOT EXISTS memu_recall_files (id TEXT PRIMARY KEY, track TEXT, name TEXT, description TEXT, content TEXT);
CREATE TABLE IF NOT EXISTS memu_recall_file_segments (recall_file_id TEXT, track TEXT, text TEXT);
CREATE TABLE IF NOT EXISTS memu_resources (id TEXT);
"""


def git(repo, *args, check=True):
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr or proc.stdout}")
    return proc


def current_target(state):
    return os.readlink(state / "current")


def generations(state):
    root = state / "gen"
    return {path.name for path in root.iterdir()} if root.is_dir() else set()


class Fixture:
    """A throwaway repo, state directory and HOME whose config.env names an in-process fake embedding endpoint."""

    def __init__(self, bodies=None):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.repo = root / "repo"
        self.state = root / "state"
        self.home = root / "home"
        self.control = root / "embed"
        self.server = fake_embed.serve(self.control)
        (self.home / ".memu").mkdir(parents=True)
        (self.home / ".memu" / "config.env").write_text(fake_embed.config_env_text(fake_embed.base_url(self.control)))
        self.saved = {key: os.environ.get(key) for key in ENV_KEYS}
        for key in ENV_KEYS:
            os.environ.pop(key, None)
        os.environ["HOME"] = str(self.home)
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.repo)], check=True)
        git(self.repo, "config", "user.email", "t@example.com")
        git(self.repo, "config", "user.name", "t")
        for name, body in (DEFAULT_RECORDS if bodies is None else bodies).items():
            self.write(name, body)

    def write(self, name, body, track="memory", description=None):
        path = self.repo / track / f"{name}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"---\ndescription: {description or name}\nsource: test\n---\n{body}\n")

    def commit(self, message="seed"):
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", message)

    def rebuild(self, now=None):
        return index.rebuild(self.repo, self.state, str(FAKE)) if now is None else index.rebuild(
            self.repo, self.state, str(FAKE), now=now
        )

    def close(self):
        self.server.shutdown()
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.tmp.cleanup()


class RebuildTest(unittest.TestCase):
    def setUp(self):
        self.f = Fixture()
        self.addCleanup(self.f.close)
        self.f.commit()

    def test_first_build_then_skip(self):
        first = self.f.rebuild()
        self.assertFalse(first.skipped)
        self.assertEqual(first.generation.parent, self.f.state / "gen")
        self.assertTrue((first.generation / "manifest.json").is_file())
        manifest = json.loads((first.generation / "manifest.json").read_text())
        self.assertEqual(manifest["digest"], first.digest)
        self.assertEqual(sorted(manifest["records"]), [["memory", "fig"], ["memory", "fruit"]])
        target = current_target(self.f.state)
        second = self.f.rebuild()
        self.assertTrue(second.skipped)
        self.assertIsNone(second.generation)
        self.assertEqual(current_target(self.f.state), target)

    def test_payload_carries_the_tagged_description_and_body(self):
        result = self.f.rebuild()
        with sqlite3.connect(result.generation / "memu.sqlite3") as conn:
            row = conn.execute(
                "SELECT description, content FROM memu_recall_files WHERE name = 'fruit'"
            ).fetchone()
        entry = next(e for e in records.scan(self.f.repo) if e.record.name == "fruit")
        self.assertEqual(row[0], entry.tagged_description())
        self.assertEqual(row[1], entry.record.body.strip())
        self.assertIn("[silex-memory memory/fruit @", row[0])

    def test_change_and_rebuild(self):
        self.f.rebuild()
        target = current_target(self.f.state)
        self.f.write("fig", "Black fig, changed.")
        result = self.f.rebuild()
        self.assertFalse(result.skipped)
        self.assertNotEqual(current_target(self.f.state), target)

    def assert_corrupt(self, mode, expected):
        self.f.rebuild()
        target = current_target(self.f.state)
        self.f.write("fig", "Black fig, changed.")
        os.environ["FAKE_MEMU_CORRUPT"] = mode
        self.addCleanup(os.environ.pop, "FAKE_MEMU_CORRUPT", None)
        with self.assertRaises(MemsyncError) as caught:
            self.f.rebuild()
        self.assertEqual(caught.exception.code, EXIT_INDEX)
        self.assertIn(expected, str(caught.exception))
        self.assertEqual(current_target(self.f.state), target)

    def test_missing_record(self):
        self.assert_corrupt("missing-record", "list-files")

    def test_wrong_description(self):
        self.assert_corrupt("description", "description/content compare")

    def test_dropped_segment(self):
        self.assert_corrupt("drop-segment", "segment compare")

    def test_extra_segment(self):
        self.assert_corrupt("extra-segment", "segment compare")

    def test_verify_refuses_a_stale_duplicate_row_beside_the_canonical_row(self):
        result = self.f.rebuild()
        db = result.generation / "memu.sqlite3"
        with sqlite3.connect(db) as conn:
            file_id = conn.execute("SELECT id FROM memu_recall_files WHERE name = 'fruit'").fetchone()[0]
        hookdir.stale_duplicate_first(db, file_id)
        env = {**embedding.memu_environment(), "MEMU_DB": str(db)}
        with self.assertRaises(MemsyncError) as caught:
            index._verify(str(FAKE), env, result.generation, records.scan(self.f.repo))
        self.assertEqual(caught.exception.code, EXIT_INDEX)
        self.assertIn("memory/fruit", str(caught.exception))
        self.assertIn("2 rows", str(caught.exception))

    def assert_memu_fails(self, stage):
        self.f.rebuild()
        target = current_target(self.f.state)
        self.f.write("fig", "changed")
        os.environ["FAKE_MEMU_FAIL"] = stage
        self.addCleanup(os.environ.pop, "FAKE_MEMU_FAIL", None)
        with self.assertRaises(MemsyncError) as caught:
            self.f.rebuild()
        self.assertEqual(caught.exception.code, EXIT_INDEX)
        self.assertIn(stage, str(caught.exception))
        self.assertEqual(current_target(self.f.state), target)

    def test_commit_failure(self):
        self.assert_memu_fails("commit")

    def test_list_files_failure(self):
        self.assert_memu_fails("list-files")

    def crash(self, point):
        before = generations(self.f.state)
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys\nfrom pathlib import Path\nfrom memsync import index\n"
                "index.rebuild(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3])\n",
                str(self.f.repo),
                str(self.f.state),
                str(FAKE),
            ],
            env={**os.environ, "MEMSYNC_CRASH_AT": point},
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 137, proc.stderr)
        new = generations(self.f.state) - before
        self.assertEqual(len(new), 1)
        return next(iter(new))

    def test_crash_after_build_is_pruned_once_old(self):
        self.f.rebuild()
        target = current_target(self.f.state)
        self.f.write("fig", "Black fig, changed.")
        orphan = self.crash("after-build")
        self.assertEqual(current_target(self.f.state), target)
        self.assertFalse((self.f.state / "gen" / orphan / "manifest.json").exists())
        result = self.f.rebuild()
        self.assertFalse(result.skipped)
        self.assertIn(orphan, generations(self.f.state))
        self.f.write("fig", "Black fig, again.")
        self.f.rebuild(now=lambda: time.time() + 3700)
        self.assertNotIn(orphan, generations(self.f.state))

    def test_crash_after_manifest_keeps_a_complete_generation(self):
        self.f.rebuild()
        target = current_target(self.f.state)
        self.f.write("fig", "Black fig, changed.")
        orphan = self.crash("after-manifest")
        self.assertEqual(current_target(self.f.state), target)
        self.assertTrue((self.f.state / "gen" / orphan / "manifest.json").is_file())
        self.f.rebuild()
        self.f.write("fig", "Black fig, again.")
        self.f.rebuild(now=lambda: time.time() + 3700)
        self.assertTrue((self.f.state / "gen" / orphan / "manifest.json").is_file())

    def test_crash_before_swap_keeps_a_complete_generation(self):
        self.f.rebuild()
        target = current_target(self.f.state)
        self.f.write("fig", "Black fig, changed.")
        orphan = self.crash("before-swap")
        self.assertEqual(current_target(self.f.state), target)
        self.assertTrue((self.f.state / "gen" / orphan / "manifest.json").is_file())
        self.assertFalse((self.f.state / "current").is_symlink() and current_target(self.f.state).endswith(orphan))
        self.assertEqual(len(list(self.f.state.glob("current.tmp-*"))), 1)
        self.f.rebuild()
        self.assertEqual(list(self.f.state.glob("current.tmp-*")), [])

    def test_complete_generations_are_never_deleted(self):
        self.f.rebuild()
        for body in ("one", "two", "three"):
            self.f.write("fig", body)
            self.f.rebuild()
        self.f.write("fig", "four")
        self.f.rebuild(now=lambda: time.time() + 10**6)
        self.assertEqual(len(generations(self.f.state)), 5)


class RecoveryTest(unittest.TestCase):
    def setUp(self):
        self.f = Fixture()
        self.addCleanup(self.f.close)
        self.f.commit()

    def make_real_current(self, recall_files=0, resources=0):
        path = self.f.state / "current"
        path.mkdir(parents=True)
        conn = sqlite3.connect(path / "memu.sqlite3")
        conn.executescript(DDL)
        for index in range(recall_files):
            conn.execute(
                "INSERT INTO memu_recall_files (id, track, name, description, content) VALUES (?, 'memory', ?, 'd', 'c')",
                (f"file-{index}", f"name-{index}"),
            )
        for index in range(resources):
            conn.execute("INSERT INTO memu_resources (id) VALUES (?)", (f"resource-{index}",))
        conn.commit()
        conn.close()

    def test_absent(self):
        self.assertIsNone(index.current_manifest(self.f.state))
        result = self.f.rebuild()
        self.assertFalse(result.skipped)
        self.assertTrue((self.f.state / "current").is_symlink())

    def test_dangling_symlink(self):
        (self.f.state / "gen").mkdir(parents=True)
        os.symlink("gen/does-not-exist", self.f.state / "current")
        self.assertIsNone(index.current_manifest(self.f.state))
        result = self.f.rebuild()
        self.assertFalse(result.skipped)
        self.assertEqual(current_target(self.f.state), f"gen/{result.generation.name}")

    def test_empty_real_directory_is_renamed(self):
        (self.f.state / "current").mkdir(parents=True)
        self.f.rebuild()
        self.assertTrue((self.f.state / "current").is_symlink())
        self.assertEqual(len(list(self.f.state.glob("current.stray-*"))), 1)

    def test_real_directory_with_empty_database_is_renamed(self):
        self.make_real_current()
        self.f.rebuild()
        self.assertTrue((self.f.state / "current").is_symlink())
        self.assertEqual(len(list(self.f.state.glob("current.stray-*"))), 1)

    def test_resource_only_database_is_renamed_and_kept(self):
        self.make_real_current(resources=1)
        self.f.rebuild()
        stray = next(self.f.state.glob("current.stray-*"))
        with sqlite3.connect(stray / "memu.sqlite3") as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM memu_resources").fetchone()[0], 1)
        for body in ("one", "two", "three"):
            self.f.write("fig", body)
            self.f.rebuild()
        self.assertTrue(stray.is_dir())
        self.assertEqual(len(list(self.f.state.glob("current.stray-*"))), 1)

    def test_real_directory_with_recall_files_is_refused(self):
        self.make_real_current(recall_files=1)
        with self.assertRaises(MemsyncError) as caught:
            self.f.rebuild()
        self.assertEqual(caught.exception.code, EXIT_INDEX)
        self.assertIn("real directory with data", str(caught.exception))
        self.assertTrue((self.f.state / "current").is_dir())
        self.assertFalse((self.f.state / "current").is_symlink())
        self.assertEqual(list(self.f.state.glob("current.stray-*")), [])
        self.assertFalse((self.f.state / "gen").exists())


class StatusTest(unittest.TestCase):
    def setUp(self):
        self.f = Fixture()
        self.addCleanup(self.f.close)
        self.f.commit()

    def test_status_reports_and_never_writes(self):
        self.f.rebuild()
        self.f.write("fig", "two")
        self.f.rebuild()
        stray = self.f.state / "current.stray-20260101T000000Z"
        stray.mkdir()
        (stray / "memu.sqlite3").write_bytes(b"x" * 10)
        before = {p: (p.stat().st_mtime_ns, p.stat().st_size) for p in self.f.state.rglob("*")}
        info = index.status(self.f.state)
        after = {p: (p.stat().st_mtime_ns, p.stat().st_size) for p in self.f.state.rglob("*")}
        self.assertEqual(before, after)
        self.assertEqual(Path(info["current"]), self.f.state / current_target(self.f.state))
        self.assertEqual(info["generations"], 2)
        self.assertGreater(info["bytes"], 0)
        self.assertEqual(len(info["strays"]), 1)
        self.assertEqual(info["strays"][0]["bytes"], 10)
        self.assertGreaterEqual(info["strays"][0]["age"], 0)

    def test_status_without_state(self):
        info = index.status(self.f.state / "missing")
        self.assertIsNone(info["current"])
        self.assertEqual((info["generations"], info["bytes"], info["strays"]), (0, 0, []))


class EmptyTest(unittest.TestCase):
    def test_zero_records_builds_an_empty_generation(self):
        f = Fixture(bodies={})
        self.addCleanup(f.close)
        (f.repo / "README.md").write_text("no records yet\n")
        f.commit()
        result = f.rebuild()
        self.assertFalse(result.skipped)
        with sqlite3.connect(result.generation / "memu.sqlite3") as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM memu_recall_files").fetchone()[0], 0)
        self.assertTrue(f.rebuild().skipped)


class GitStateTest(unittest.TestCase):
    def test_mid_merge_exits_3(self):
        f = Fixture()
        self.addCleanup(f.close)
        f.commit()
        git(f.repo, "checkout", "-q", "-b", "other")
        f.write("fig", "from other")
        git(f.repo, "commit", "-qam", "other")
        git(f.repo, "checkout", "-q", "main")
        f.write("fig", "from main")
        git(f.repo, "commit", "-qam", "main")
        self.assertNotEqual(
            subprocess.run(["git", "-C", str(f.repo), "merge", "other"], capture_output=True).returncode, 0
        )
        with self.assertRaises(MemsyncError) as caught:
            f.rebuild()
        self.assertEqual(caught.exception.code, EXIT_CONFLICT)


if __name__ == "__main__":
    unittest.main()
