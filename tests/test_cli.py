import unittest

from clirepo import CliRepo, doc
from memsync import EXIT_INVALID


class CliTest(unittest.TestCase):
    """The memsync CLI in a throwaway checkout, indexing through tests/fake_memu."""

    def setUp(self):
        self.r = CliRepo()
        self.addCleanup(self.r.close)
        self.repo, self.state = self.r.repo, self.r.state

    def git(self, *args):
        self.r.git(*args)

    def memsync(self, *args, stdin=""):
        return self.r.memsync(*args, stdin=stdin)

    def current(self):
        return self.r.current()

    def test_config_env_without_the_embedding_keys_is_a_named_error_for_rebuild_and_remember_not_a_traceback(self):
        self.r.config_env.write_text("MEMU_TELEMETRY=0\n")
        for args in (("rebuild", "--force"), ("rebuild", "--match-identity"), ("remember", "memory/tea", "--description", "Tea", "--source", "s")):
            with self.subTest(args=args):
                result = self.memsync(*args, stdin="Oolong.")
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("Traceback", result.stderr)
                self.assertIn("MEMU_", result.stderr)

    def unreadable(self, path, kind):
        if kind == "mode 000":
            path.chmod(0)
            self.addCleanup(path.chmod, 0o600)
        else:
            path.write_bytes(path.read_text().encode("utf-16"))

    def test_unreadable_or_non_utf8_config_env_is_a_named_error_not_a_traceback(self):
        text = self.r.config_env.read_text()
        for kind in ("mode 000", "UTF-16"):
            for args in (("rebuild", "--force"), ("remember", "memory/tea", "--description", "Tea", "--source", "s")):
                with self.subTest(kind=kind, args=args):
                    self.r.config_env.chmod(0o600)
                    self.r.config_env.write_text(text)
                    self.unreadable(self.r.config_env, kind)
                    result = self.memsync(*args, stdin="Oolong.")
                    self.assertNotIn("Traceback", result.stderr)
                    self.assertEqual(result.returncode, EXIT_INVALID, result.stderr)
                    self.assertIn(str(self.r.config_env), result.stderr)
                    self.assertFalse((self.repo / "memory" / "tea.md").exists())

    def test_unreadable_or_non_utf8_record_is_a_named_error_not_a_traceback(self):
        for kind in ("mode 000", "UTF-16"):
            with self.subTest(kind=kind):
                record = self.r.write("fruit", doc())
                self.unreadable(record, kind)
                for args in (("validate",), ("rebuild",)):
                    result = self.memsync(*args)
                    self.assertNotIn("Traceback", result.stderr)
                    self.assertEqual(result.returncode, EXIT_INVALID, result.stderr)
                    self.assertIn("memory/fruit.md", result.stderr)
                status = self.memsync("status")
                self.assertNotIn("Traceback", status.stderr)
                self.assertIn("records:     invalid: memory/fruit.md", status.stdout)
                record.chmod(0o600)

    def test_remember_writes_nothing_when_another_record_is_invalid(self):
        (self.repo / "memory" / "broken.md").write_text("not a record\n")
        before = self.current()
        result = self.memsync("remember", "memory/tea", "--description", "Tea", "--source", "s", stdin="Oolong.")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("memory/broken.md", result.stderr)
        self.assertFalse((self.repo / "memory" / "tea.md").exists())
        self.assertEqual(self.current(), before)

    def test_remember_repairs_its_own_invalid_record(self):
        (self.repo / "memory" / "tea.md").write_text("not a record\n")
        result = self.memsync("remember", "memory/tea", "--description", "Tea", "--source", "s", stdin="Oolong.")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.repo / "memory" / "tea.md").read_text(), doc(description="Tea", source="s", body="Oolong."))

    def test_forget_deletes_nothing_when_another_record_is_invalid(self):
        (self.repo / "memory" / "broken.md").write_text("not a record\n")
        result = self.memsync("forget", "memory/fruit")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertTrue((self.repo / "memory" / "fruit.md").exists())

    def test_status_reports_a_stale_index_with_the_same_record_count(self):
        (self.repo / "memory" / "fruit.md").write_text(doc(body="Fig."))
        self.git("commit", "-q", "-am", "edit without memsync")
        result = self.memsync("status")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("records:     1 in repo, 1 in index", result.stdout)
        self.assertIn("index:       STALE", result.stdout)
        self.assertEqual(self.memsync("rebuild").returncode, 0)
        self.assertIn("index:       matches the repo", self.memsync("status").stdout)

    def test_validate_counts_records(self):
        self.assertEqual(self.memsync("validate").stdout, "1 record valid\n")
        (self.repo / "memory" / "tea.md").write_text(doc(description="Tea", body="Oolong."))
        self.assertEqual(self.memsync("validate").stdout, "2 records valid\n")


if __name__ == "__main__":
    unittest.main()
