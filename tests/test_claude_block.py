import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("install_block", ROOT / "bin" / "install_block.py")
block = importlib.util.module_from_spec(spec)
spec.loader.exec_module(block)
MEMU_CLAUDE = Path("~/.local/share/uv/tools/memu-cli/bin/memu-claude-code").expanduser()
TEMPLATE = str(ROOT / "config" / "claude-block.md")
CODEX_TEMPLATE = str(ROOT / "config" / "codex-block.md")
AGENTS_MD = """# Review rule

Every diff gets a second reviewer before it ships.

<!-- dotfiles:codex-agents start -->
@~/workplace/dotfiles/agent-instructions/pstack-method.md
<!-- dotfiles:codex-agents end -->

<!-- pstack-models start -->
feature, refactoring: sonnet
<!-- pstack-models end -->
"""


class ClaudeBlockTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.dotfile = base / "dotfiles" / "CLAUDE.md"
        self.dotfile.parent.mkdir()
        self.dotfile.write_text("<!-- dotfiles:claude-global start -->\n# mine\n<!-- dotfiles:claude-global end -->\n")
        self.link = base / "home" / ".claude" / "CLAUDE.md"
        self.link.parent.mkdir(parents=True)
        self.link.symlink_to(self.dotfile)
        self.base = base

    def tearDown(self):
        self.tmp.cleanup()

    def test_symlink_kept_and_target_edited(self):
        block.main(TEMPLATE, str(self.link), "/repo")
        self.assertTrue(self.link.is_symlink())
        text = self.dotfile.read_text()
        self.assertIn("# mine", text)
        self.assertIn("<!-- orca-memory:begin -->", text)
        self.assertIn("checkout at `/repo`", text)
        self.assertTrue((self.dotfile.parent / "CLAUDE.md.orca-memory.bak").exists())
        self.assertIn("already current", block.main(TEMPLATE, str(self.link), "/repo"))

    def test_block_replaced_in_place(self):
        block.main(TEMPLATE, str(self.link), "/repo")
        self.dotfile.write_text(self.dotfile.read_text() + "trailing user text\n")
        block.main(TEMPLATE, str(self.link), "/elsewhere")
        text = self.dotfile.read_text()
        self.assertEqual(text.count("<!-- orca-memory:begin -->"), 1)
        self.assertIn("checkout at `/elsewhere`", text)
        self.assertTrue(text.endswith("trailing user text\n"))

    def test_codex_block_leaves_other_blocks_byte_identical_and_reruns_as_a_no_op(self):
        agents = self.base / "home" / ".codex" / "AGENTS.md"
        agents.parent.mkdir(parents=True)
        agents.write_text(AGENTS_MD)
        block.main(CODEX_TEMPLATE, str(agents), "/repo")
        text = agents.read_text()
        self.assertTrue(text.startswith(AGENTS_MD))
        self.assertEqual(text.count("<!-- orca-memory:begin -->"), 1)
        self.assertIn("checkout at `/repo`", text)
        self.assertIn("never use a `memu-retrieve` skill", text)
        self.assertNotIn("@REPO@", text)
        self.assertIn("already current", block.main(CODEX_TEMPLATE, str(agents), "/repo"))
        self.assertEqual(agents.read_text(), text)

    @unittest.skipUnless(MEMU_CLAUDE.exists(), "memU is not installed")
    def test_both_writers_on_a_linked_file_and_rerun(self):
        env = {**os.environ, "HOME": str(self.base / "home")}
        install = [str(MEMU_CLAUDE), "install-instruction", "--path", str(self.link), "--skills-dir", str(self.base / "skills")]

        def both():
            subprocess.run(install, env=env, check=True, capture_output=True)
            block.main(TEMPLATE, str(self.link), "/repo")

        both()
        self.assertTrue(self.link.is_symlink())
        first = self.dotfile.read_text()
        for marker in ("# mine", "<!-- memu:begin", "<!-- memu:end -->", "<!-- orca-memory:begin -->", "<!-- orca-memory:end -->"):
            self.assertIn(marker, first)
        both()
        self.assertTrue(self.link.is_symlink())
        self.assertEqual(self.dotfile.read_text(), first)


class MarkerShapeTest(unittest.TestCase):
    """Anything but no markers or one begin followed by one end stops the writer, which then changes nothing."""

    SHAPES = {
        "a lone begin": "# mine\n<!-- orca-memory:begin -->\nleft by a bad merge\n",
        "a lone end": "# mine\n<!-- orca-memory:end -->\nafter\n",
        "two begins": "<!-- orca-memory:begin -->\nold\n<!-- orca-memory:begin -->\nnew\n<!-- orca-memory:end -->\nmine\n",
        "end before begin": "<!-- orca-memory:end -->\nmine\n<!-- orca-memory:begin -->\n",
    }

    def test_each_malformed_shape_is_a_named_stop_that_changes_nothing(self):
        for template in (TEMPLATE, CODEX_TEMPLATE):
            for label, text in self.SHAPES.items():
                with self.subTest(template=Path(template).name, shape=label):
                    tmp = tempfile.TemporaryDirectory()
                    self.addCleanup(tmp.cleanup)
                    target = Path(os.path.realpath(tmp.name)) / "instructions.md"
                    target.write_text(text)
                    proc = subprocess.run([sys.executable, str(ROOT / "bin" / "install_block.py"), template, str(target), "/repo"], capture_output=True, text=True)
                    self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                    self.assertNotIn("Traceback", proc.stderr)
                    self.assertIn(f"setup: {target} has", proc.stderr)
                    self.assertEqual(target.read_text(), text)
                    self.assertEqual(sorted(target.parent.iterdir()), [target])

    def test_an_unreadable_or_non_utf8_target_is_a_named_stop_that_changes_nothing(self):
        for label, data, mode in (("non-UTF-8", b"# mine\n\xff\xfe not utf-8\n", 0o600), ("unreadable", b"# mine\n", 0)):
            with self.subTest(label):
                tmp = tempfile.TemporaryDirectory()
                self.addCleanup(tmp.cleanup)
                target = Path(os.path.realpath(tmp.name)) / "instructions.md"
                target.write_bytes(data)
                target.chmod(mode)
                self.addCleanup(target.chmod, 0o600)
                proc = subprocess.run([sys.executable, str(ROOT / "bin" / "install_block.py"), CODEX_TEMPLATE, str(target), "/repo"], capture_output=True, text=True)
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertNotIn("Traceback", proc.stderr)
                self.assertIn(f"setup: {target} is unreadable (", proc.stderr)
                self.assertIn("fix it by hand, then rerun setup", proc.stderr)
                target.chmod(0o600)
                self.assertEqual(target.read_bytes(), data)
                self.assertEqual(sorted(target.parent.iterdir()), [target])

if __name__ == "__main__":
    unittest.main()
