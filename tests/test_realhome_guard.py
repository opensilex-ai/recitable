import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import realhome_guard


class OrcaTreeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        patch = mock.patch.dict(os.environ, {"HOME": tmp.name})
        patch.start()
        self.addCleanup(patch.stop)
        orca = self.home / ".memu" / "orca"
        (orca / "gen" / "g1").mkdir(parents=True)
        (orca / "gen" / "g1" / "memu.sqlite3").write_bytes(b"db")
        (orca / "current").symlink_to("gen/g1")
        self.orca = orca

    def assert_detected(self, change):
        guard = realhome_guard.Guard()
        guard.assert_unchanged()
        change()
        with self.assertRaises(AssertionError):
            guard.assert_unchanged()

    def test_a_rewritten_file_in_the_orca_tree_is_detected(self):
        self.assert_detected(lambda: (self.orca / "gen" / "g1" / "memu.sqlite3").write_bytes(b"dc"))

    def test_an_added_file_in_the_orca_tree_is_detected(self):
        self.assert_detected(lambda: (self.orca / "gen" / "stray").write_text("x"))

    def test_a_retargeted_symlink_inside_the_orca_tree_is_detected(self):
        (self.orca / "gen" / "link").symlink_to("g1")
        self.assert_detected(lambda: ((self.orca / "gen" / "link").unlink(), (self.orca / "gen" / "link").symlink_to("elsewhere")))

    def test_the_mirror_directories_are_not_watched(self):
        for name in ("memory", "skill"):
            (self.home / ".memu" / name).mkdir()
        guard = realhome_guard.Guard()
        (self.home / ".memu" / "memory" / "mirror.md").write_text("rewritten by a real Claude session")
        guard.assert_unchanged()


if __name__ == "__main__":
    unittest.main()
