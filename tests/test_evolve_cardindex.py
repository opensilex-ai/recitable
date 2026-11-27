import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from memsync import StoreBusy
from memsync.evolve import cardindex as ci


class CardIndex(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_write_read_round_trip_is_private(self):
        index = ci.CardIndex("2026-W47", "om_1", ("memory/a", "memory/b"), {"memory/a": "x", "memory/b": "y"}, 1.0)
        path = ci.write_index(self.root, index)
        self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")
        self.assertEqual(ci.read_index(self.root, "2026-W47"), index)
        self.assertIsNone(ci.read_index(self.root, "2026-W01"))
        with self.assertRaises(ValueError):
            ci.index_path(self.root, "../../etc")

    def test_prune_removes_settled_state_older_than_30_days_and_keeps_open_presses_and_their_cards(self):
        old = ci.write_index(self.root, ci.CardIndex("2026-W40", "om_o", (), {}, 1.0))
        pressed = ci.write_index(self.root, ci.CardIndex("2026-W41", "om_p", (), {}, 1.0))
        new = ci.write_index(self.root, ci.CardIndex("2026-W47", "om_n", (), {}, 1.0))
        root = ci.lark_root(self.root)
        (root / "queue").mkdir(parents=True)
        (root / "done").mkdir()
        settled, settled_done = root / "queue" / "e1.json", root / "done" / "e1.json"
        settled.write_text(json.dumps({"press": {"week": "2026-W40"}}))
        settled_done.write_text("{}")
        waiting = root / "queue" / "e2.json"
        waiting.write_text(json.dumps({"press": {"week": "2026-W41"}}))
        unreadable = root / "queue" / "e3.json"
        unreadable.write_text("not json")
        stamp = time.time() - 31 * 86400
        for path in (old, pressed, settled, settled_done, waiting, unreadable):
            os.utime(path, (stamp, stamp))
        self.assertEqual(ci.prune(self.root), 3)
        self.assertEqual([p.exists() for p in (old, settled, settled_done)], [False] * 3)
        self.assertEqual([p.exists() for p in (pressed, waiting, unreadable, new)], [True] * 4)

    def test_an_outcome_whose_press_is_still_queued_is_kept_so_the_press_never_reopens(self):
        root = ci.lark_root(self.root)
        (root / "queue").mkdir(parents=True)
        (root / "done").mkdir()
        queued, done = root / "queue" / "e1.json", root / "done" / "e1.json"
        queued.write_text(json.dumps({"press": {"week": "2026-W40"}}))
        done.write_text("{}")
        stamp = time.time() - 31 * 86400
        os.utime(done, (stamp, stamp))
        self.assertEqual(ci.prune(self.root), 0)
        self.assertTrue(done.exists())

    def test_listener_ready_needs_the_plist_and_a_loaded_job(self):
        home = self.root / "home"
        self.assertFalse(ci.listener_ready(home))
        plist = ci.listener_plist(home)
        plist.parent.mkdir(parents=True)
        plist.write_text("<plist/>")
        fake = self.root / "launchctl"
        for code, ready in (("0", True), ("113", False)):
            fake.write_text(f"#!/bin/sh\nexit {code}\n")
            fake.chmod(0o755)
            with mock.patch.dict(os.environ, {"SILEX_MEMORY_LAUNCHCTL": str(fake)}):
                self.assertEqual(ci.listener_ready(home), ready)


class NoWaitLock(unittest.TestCase):
    def test_a_held_lock_raises_store_busy_at_once(self):
        from memsync import __main__ as cli
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"MEMSYNC_STATE": tmp}):
            holder = subprocess.Popen([sys.executable, "-c",
                                       "import fcntl,os,sys,time; f=open(os.path.join(sys.argv[1],'memsync.lock'),'a'); "
                                       "fcntl.flock(f, fcntl.LOCK_EX); print('held', flush=True); time.sleep(30)", tmp],
                                      stdout=subprocess.PIPE, text=True)
            self.addCleanup(holder.kill)
            self.assertEqual(holder.stdout.readline().strip(), "held")
            started = time.monotonic()
            with self.assertRaises(StoreBusy):
                with cli.held_lock(wait=False):
                    pass
            self.assertLess(time.monotonic() - started, 2)


if __name__ == "__main__":
    unittest.main()
