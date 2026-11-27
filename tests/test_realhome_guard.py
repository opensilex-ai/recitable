import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import realhome_guard


class SilexTreeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        patch = mock.patch.dict(os.environ, {"HOME": tmp.name})
        patch.start()
        self.addCleanup(patch.stop)
        silex = self.home / ".memu" / "silex"
        (silex / "gen" / "g1").mkdir(parents=True)
        (silex / "gen" / "g1" / "memu.sqlite3").write_bytes(b"db")
        (silex / "current").symlink_to("gen/g1")
        self.silex = silex

    def assert_detected(self, change):
        guard = realhome_guard.Guard()
        guard.assert_unchanged()
        change()
        with self.assertRaises(AssertionError):
            guard.assert_unchanged()

    def test_a_rewritten_file_in_the_silex_tree_is_detected(self):
        self.assert_detected(lambda: (self.silex / "gen" / "g1" / "memu.sqlite3").write_bytes(b"dc"))

    def test_an_added_file_in_the_silex_tree_is_detected(self):
        self.assert_detected(lambda: (self.silex / "gen" / "stray").write_text("x"))

    def test_a_retargeted_symlink_inside_the_silex_tree_is_detected(self):
        (self.silex / "gen" / "link").symlink_to("g1")
        self.assert_detected(lambda: ((self.silex / "gen" / "link").unlink(), (self.silex / "gen" / "link").symlink_to("elsewhere")))

    def test_the_mirror_directories_are_not_watched(self):
        for name in ("memory", "skill"):
            (self.home / ".memu" / name).mkdir()
        guard = realhome_guard.Guard()
        (self.home / ".memu" / "memory" / "mirror.md").write_text("rewritten by a real Claude session")
        guard.assert_unchanged()


if __name__ == "__main__":
    unittest.main()
