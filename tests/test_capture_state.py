import json
import os
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

from memsync import EXIT_INVALID, EXIT_LOCKED, MemsyncError
from memsync.capture import state

ROOT = Path(__file__).resolve().parents[1]


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


class StateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(os.path.realpath(self.tmp.name))
        self.repo = self.base / "repo"
        self.repo.mkdir()
        self.lay = state.layout(self.base / "silex", self.repo)

    def tearDown(self):
        self.tmp.cleanup()

    def test_layout_inside_the_repo_is_refused(self):
        with self.assertRaises(MemsyncError) as caught:
            state.layout(self.repo / ".memu", self.repo)
        self.assertEqual(caught.exception.code, EXIT_INVALID)

    def test_a_write_without_the_lock_raises_at_once(self):
        started = time.monotonic()
        for call in (
            lambda: state.write_exclusive(self.lay, self.lay.candidate("a"), b"x"),
            lambda: state.replace(self.lay, self.lay.last_run, b"x"),
            lambda: state.remove(self.lay, self.lay.daemon),
            lambda: state.append_line(self.lay, self.lay.runs, {"a": 1}),
        ):
            with self.assertRaises(state.StateLockNotHeld):
                call()
        self.assertLess(time.monotonic() - started, 1)
        self.assertFalse(self.lay.candidate("a").exists())

    def test_append_line_appends_and_tightens_a_loose_file(self):
        with state.locked(self.lay):
            state.append_line(self.lay, self.lay.runs, {"n": 1})
            os.chmod(self.lay.runs, 0o644)
            state.append_line(self.lay, self.lay.runs, {"n": 2})
        self.assertEqual([json.loads(line) for line in self.lay.runs.read_text().splitlines()], [{"n": 1}, {"n": 2}])
        self.assertEqual(mode(self.lay.runs), 0o600)

    def test_writes_inside_the_lock_are_private_and_exclusive(self):
        with state.locked(self.lay):
            self.assertTrue(state.write_exclusive(self.lay, self.lay.candidate("a"), b"first"))
            self.assertFalse(state.write_exclusive(self.lay, self.lay.candidate("a"), b"second"))
            state.replace(self.lay, self.lay.last_run, b"one")
            state.replace(self.lay, self.lay.last_run, b"two")
            state.remove(self.lay, self.lay.intent("missing"))
        self.assertEqual(self.lay.candidate("a").read_bytes(), b"first")
        self.assertEqual(self.lay.last_run.read_bytes(), b"two")
        for path in (self.lay.root, self.lay.candidates):
            self.assertEqual(mode(path), 0o700, path)
        for path in (self.lay.candidate("a"), self.lay.last_run, self.lay.state_lock):
            self.assertEqual(mode(path), 0o600, path)
        self.assertEqual([p.name for p in self.lay.candidates.iterdir()], ["a.json"])

    def test_a_nested_lock_raises_at_once(self):
        with state.locked(self.lay):
            started = time.monotonic()
            with self.assertRaises(state.StateLockReentered):
                with state.locked(self.lay):
                    pass
            self.assertLess(time.monotonic() - started, 1)
            self.assertTrue(state.holds(self.lay))
        self.assertFalse(state.holds(self.lay))

    def test_existing_loose_modes_are_tightened_under_the_lock(self):
        self.lay.candidates.mkdir(parents=True)
        os.chmod(self.lay.root, 0o755)
        os.chmod(self.lay.candidates, 0o755)
        loose = self.lay.candidate("b")
        loose.write_bytes(b"{}")
        os.chmod(loose, 0o644)
        self.assertEqual(len(state.loose_modes(self.lay)), 3)
        with state.locked(self.lay):
            pass
        self.assertEqual(mode(self.lay.root), 0o700)
        self.assertEqual(mode(self.lay.candidates), 0o700)
        self.assertEqual(mode(loose), 0o600)
        self.assertEqual(state.loose_modes(self.lay), [])

    def test_a_dead_writers_temp_and_a_debris_snapshot_are_swept(self):
        self.lay.candidates.mkdir(parents=True)
        dead = self.lay.candidates / ".x.json.tmp-99999-dead"
        dead.write_bytes(b"partial")
        debris = self.lay.snapshot_dir("t" * 24, "s" * 24)
        debris.mkdir(parents=True)
        (debris / "input-0.json").write_bytes(b"[]")
        kept = self.lay.snapshot_dir("t" * 24, "k" * 24)
        kept.mkdir(parents=True)
        (kept / "snapshot.json").write_bytes(b"{}")
        with state.locked(self.lay):
            pass
        self.assertFalse(dead.exists())
        self.assertFalse(debris.exists())
        self.assertTrue(kept.exists())

    def test_a_second_process_waits_while_a_writer_holds_the_lock_and_never_sees_its_temp(self):
        script = textwrap.dedent(f"""
            import sys
            sys.path.insert(0, {str(ROOT)!r})
            from pathlib import Path
            from memsync import MemsyncError
            from memsync.capture import state
            lay = state.Layout(Path({str(self.lay.root)!r}))
            try:
                with state.locked(lay, wait=0.5):
                    print("acquired")
            except MemsyncError as error:
                print("locked", error.code)
        """)
        with state.locked(self.lay):
            live = self.lay.candidates / ".c.json.tmp-1-live"
            self.lay.candidates.mkdir(parents=True, exist_ok=True)
            live.write_bytes(b"in flight")
            other = subprocess.run([sys.executable, "-I", "-c", script], capture_output=True, text=True, timeout=30)
            self.assertEqual(other.stdout.split(), ["locked", str(EXIT_LOCKED)], other.stderr)
            self.assertTrue(live.exists())
            live.unlink()

    def test_run_lock_refuses_a_second_run(self):
        with state.run_lock(self.lay):
            script = textwrap.dedent(f"""
                import sys
                sys.path.insert(0, {str(ROOT)!r})
                from pathlib import Path
                from memsync import MemsyncError
                from memsync.capture import state
                try:
                    with state.run_lock(state.Layout(Path({str(self.lay.root)!r}))):
                        print("ran")
                except MemsyncError as error:
                    print("refused", error.code)
            """)
            other = subprocess.run([sys.executable, "-I", "-c", script], capture_output=True, text=True, timeout=30)
        self.assertEqual(other.stdout.split(), ["refused", str(EXIT_LOCKED)], other.stderr)

    def test_the_ledger_is_the_union_of_done_turns(self):
        tk = state.tkey("claude", "/x/session.jsonl")
        with state.locked(self.lay):
            for skey, turns in (("a" * 24, ["h1", "h2"]), ("b" * 24, ["h3"])):
                sdir = self.lay.snapshot_dir(tk, skey)
                state.write_json_exclusive(self.lay, sdir / "snapshot.json", {})
                state.write_json_exclusive(self.lay, sdir / "done.json", {"candidates": [], "turns": turns})
            unfinished = self.lay.snapshot_dir(tk, "c" * 24)
            state.write_json_exclusive(self.lay, unfinished / "snapshot.json", {})
        self.assertEqual(state.ledger(self.lay, tk), {"h1", "h2", "h3"})
        self.assertEqual(state.ledger(self.lay, state.tkey("claude", "/other")), set())
        self.assertTrue(state.has_open_snapshot(self.lay, tk))

    def test_keys(self):
        self.assertEqual(state.content_key("Likes  TEA", "Green\ntea."), state.content_key("likes tea", "green tea."))
        self.assertNotEqual(state.content_key("likes tea", "green tea."), state.content_key("likes tea", "black tea."))
        self.assertEqual(len(state.candidate_id(state.content_key("a", "b"))), 16)
        tk = state.tkey("codex", "/r.jsonl")
        self.assertNotEqual(state.turn_hash(tk, "user", "yes"), state.turn_hash(state.tkey("codex", "/s.jsonl"), "user", "yes"))


class HeldLockModesTest(unittest.TestCase):
    def test_memsync_lock_and_state_dir_are_tightened(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "silex"
            state_dir.mkdir(mode=0o755)
            os.chmod(state_dir, 0o755)
            lock = state_dir / "memsync.lock"
            lock.write_text("")
            os.chmod(lock, 0o644)
            script = textwrap.dedent(f"""
                import os, sys
                sys.path.insert(0, {str(ROOT)!r})
                os.environ["MEMSYNC_STATE"] = {str(state_dir)!r}
                from memsync import __main__ as m
                with m.held_lock():
                    pass
            """)
            subprocess.run([sys.executable, "-I", "-c", script], check=True, timeout=30)
            self.assertEqual(mode(state_dir), 0o700)
            self.assertEqual(mode(lock), 0o600)


if __name__ == "__main__":
    unittest.main()
