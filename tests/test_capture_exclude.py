import os
import tempfile
import unittest
from pathlib import Path

from memsync import EXIT_INVALID, MemsyncError
from memsync.capture import exclude


class ExcludeCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(os.path.realpath(tmp.name)) / "home"
        self.home.mkdir()
        self.file = self.home / "capture-exclude"

    def load(self, text):
        self.file.write_text(text)
        return exclude.load(self.file, self.home)

    def test_missing_file_excludes_nothing(self):
        ex = exclude.load(self.file, self.home)
        self.assertFalse(ex)
        self.assertFalse(ex.matches("/work/client"))

    def test_exact_parent_and_glob(self):
        ex = self.load("# clients\n\n/work/client\n/work/secret-*\n")
        self.assertTrue(ex.matches("/work/client"))
        self.assertTrue(ex.matches("/work/client/src/deep"))
        self.assertTrue(ex.matches("/work/secret-a/src"))
        self.assertFalse(ex.matches("/work/client-b"))
        self.assertFalse(ex.matches("/work"))
        self.assertFalse(ex.matches("/other/work/client"))

    def test_trailing_slash_and_letter_case(self):
        ex = self.load("/Work/Client/\n")
        self.assertTrue(ex.matches("/work/client/src"))
        self.assertTrue(ex.matches("/WORK/CLIENT"))

    def test_pattern_through_a_symlinked_directory(self):
        real = self.home / "real" / "client"
        real.mkdir(parents=True)
        (self.home / "link").symlink_to(self.home / "real")
        ex = self.load(f"{self.home}/link/client\n")
        self.assertTrue(ex.matches(str(real / "src")))

    def test_tilde_expands_against_the_passed_home(self):
        ex = self.load("~/client\n")
        self.assertTrue(ex.matches(str(self.home / "client" / "x")))

    def test_relative_pattern_names_the_line(self):
        with self.assertRaises(MemsyncError) as caught:
            self.load("/ok\nclient\n")
        self.assertEqual(caught.exception.code, EXIT_INVALID)
        self.assertIn("line 2", str(caught.exception))

    def test_negated_class_is_refused(self):
        with self.assertRaises(MemsyncError) as caught:
            self.load("/work/[!a]x\n")
        self.assertIn("line 1", str(caught.exception))

    def test_unreadable_file_names_the_file(self):
        self.file.mkdir()
        with self.assertRaises(MemsyncError) as caught:
            exclude.load(self.file, self.home)
        self.assertEqual(caught.exception.code, EXIT_INVALID)
        self.assertIn(str(self.file), str(caught.exception))

    def test_a_link_to_nothing_is_refused_not_treated_as_no_file(self):
        self.file.symlink_to(self.home / "gone")
        with self.assertRaises(MemsyncError) as caught:
            exclude.load(self.file, self.home)
        self.assertEqual(caught.exception.code, EXIT_INVALID)
        self.assertIn(str(self.file), str(caught.exception))

    def test_project_dir_of_a_non_ascii_path(self):
        ex = self.load("/work/Straße\n/work/客户\n")
        self.assertTrue(ex.matches_project_dir("-work-Stra-e"))
        self.assertTrue(ex.matches_project_dir("-work-Stra-e-api"))
        self.assertTrue(ex.matches_project_dir("-work---"))
        self.assertTrue(ex.matches("/work/strasse/api"))

    def test_project_dir_literal_parent_and_glob(self):
        ex = self.load("/Users/x/work/client\n/Users/x/.orca/sec*\n")
        self.assertTrue(ex.matches_project_dir("-Users-x-work-client"))
        self.assertTrue(ex.matches_project_dir("-Users-x-work-client-src"))
        self.assertTrue(ex.matches_project_dir("-Users-x--orca-secret"))
        self.assertTrue(ex.matches_project_dir("-Users-x--orca-secret-sub"))
        self.assertFalse(ex.matches_project_dir("-Users-x-work"))
        self.assertFalse(ex.matches_project_dir("-Users-x-work-other"))
        self.assertFalse(exclude.Exclusions().matches_project_dir("-Users-x-work-client"))

    def test_missing_lists_literal_patterns_not_on_disk(self):
        (self.home / "here").mkdir()
        ex = self.load(f"{self.home}/here\n{self.home}/typo\n{self.home}/glob-*\n")
        self.assertEqual(ex.missing(), (f"{self.home}/typo",))


if __name__ == "__main__":
    unittest.main()
