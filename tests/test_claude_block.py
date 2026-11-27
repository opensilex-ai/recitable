import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("install_block", ROOT / "memsync" / "bin" / "install_block.py")
block = importlib.util.module_from_spec(spec)
spec.loader.exec_module(block)
MEMU_CLAUDE = Path("~/.local/share/uv/tools/memu-cli/bin/memu-claude-code").expanduser()
TEMPLATE = str(ROOT / "memsync" / "config" / "claude-block.md")
COMMAND = "cd /repo && /usr/bin/python3 -m memsync"
ENTRY = "/Users/x/.local/share/uv/tools/recitable/bin/memsync"
CODEX_TEMPLATE = str(ROOT / "memsync" / "config" / "codex-block.md")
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
        block.main(TEMPLATE, str(self.link), COMMAND)
        self.assertTrue(self.link.is_symlink())
        text = self.dotfile.read_text()
        self.assertIn("# mine", text)
        self.assertIn("<!-- silex-memory:begin -->", text)
        self.assertIn(f"run `{COMMAND} remember", text)
        self.assertNotIn("@MEMSYNC@", text)
        self.assertTrue((self.dotfile.parent / "CLAUDE.md.silex-memory.bak").exists())
        self.assertIn("already current", block.main(TEMPLATE, str(self.link), COMMAND))

    def test_block_replaced_in_place(self):
        block.main(TEMPLATE, str(self.link), COMMAND)
        self.dotfile.write_text(self.dotfile.read_text() + "trailing user text\n")
        elsewhere = "cd /elsewhere && /usr/bin/python3 -m memsync"
        block.main(TEMPLATE, str(self.link), elsewhere)
        text = self.dotfile.read_text()
        self.assertEqual(text.count("<!-- silex-memory:begin -->"), 1)
        self.assertIn(f"run `{elsewhere} remember", text)
        self.assertNotIn(COMMAND, text)
        self.assertTrue(text.endswith("trailing user text\n"))

    def test_codex_block_leaves_other_blocks_byte_identical_and_reruns_as_a_no_op(self):
        agents = self.base / "home" / ".codex" / "AGENTS.md"
        agents.parent.mkdir(parents=True)
        agents.write_text(AGENTS_MD)
        block.main(CODEX_TEMPLATE, str(agents), COMMAND)
        text = agents.read_text()
        self.assertTrue(text.startswith(AGENTS_MD))
        self.assertEqual(text.count("<!-- silex-memory:begin -->"), 1)
        self.assertIn(f"`{COMMAND} remember", text)
        self.assertIn("never use a `memu-retrieve` skill", text)
        self.assertNotIn("@MEMSYNC@", text)
        self.assertNotIn("@REPO@", text)
        self.assertIn("already current", block.main(CODEX_TEMPLATE, str(agents), COMMAND))
        self.assertEqual(agents.read_text(), text)

    def test_a_block_names_the_absolute_entry_path_of_a_uv_tool_install(self):
        for template in (TEMPLATE, CODEX_TEMPLATE):
            with self.subTest(template=Path(template).name):
                target = self.base / "home" / Path(template).name / "instructions.md"
                block.main(template, str(target), ENTRY)
                text = target.read_text()
                self.assertIn(f"`{ENTRY} remember", text)
                self.assertNotIn("@MEMSYNC@", text)
                self.assertNotIn("@REPO@", text)

    @unittest.skipUnless(MEMU_CLAUDE.exists(), "memU is not installed")
    def test_both_writers_on_a_linked_file_and_rerun(self):
        env = {**os.environ, "HOME": str(self.base / "home")}
        install = [str(MEMU_CLAUDE), "install-instruction", "--path", str(self.link), "--skills-dir", str(self.base / "skills")]

        def both():
            subprocess.run(install, env=env, check=True, capture_output=True)
            block.main(TEMPLATE, str(self.link), COMMAND)

        both()
        self.assertTrue(self.link.is_symlink())
        first = self.dotfile.read_text()
        for marker in ("# mine", "<!-- memu:begin", "<!-- memu:end -->", "<!-- silex-memory:begin -->", "<!-- silex-memory:end -->"):
            self.assertIn(marker, first)
        both()
        self.assertTrue(self.link.is_symlink())
        self.assertEqual(self.dotfile.read_text(), first)


class MarkerShapeTest(unittest.TestCase):
    """Anything but no markers or one begin followed by one end stops the writer, which then changes nothing."""

    SHAPES = {
        "a lone begin": "# mine\n<!-- silex-memory:begin -->\nleft by a bad merge\n",
        "a lone end": "# mine\n<!-- silex-memory:end -->\nafter\n",
        "two begins": "<!-- silex-memory:begin -->\nold\n<!-- silex-memory:begin -->\nnew\n<!-- silex-memory:end -->\nmine\n",
        "end before begin": "<!-- silex-memory:end -->\nmine\n<!-- silex-memory:begin -->\n",
    }

    def test_each_malformed_shape_is_a_named_stop_that_changes_nothing(self):
        for template in (TEMPLATE, CODEX_TEMPLATE):
            for label, text in self.SHAPES.items():
                with self.subTest(template=Path(template).name, shape=label):
                    tmp = tempfile.TemporaryDirectory()
                    self.addCleanup(tmp.cleanup)
                    target = Path(os.path.realpath(tmp.name)) / "instructions.md"
                    target.write_text(text)
                    proc = subprocess.run([sys.executable, str(ROOT / "memsync" / "bin" / "install_block.py"), template, str(target), COMMAND], capture_output=True, text=True)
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
                proc = subprocess.run([sys.executable, str(ROOT / "memsync" / "bin" / "install_block.py"), CODEX_TEMPLATE, str(target), COMMAND], capture_output=True, text=True)
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertNotIn("Traceback", proc.stderr)
                self.assertIn(f"setup: {target} is unreadable (", proc.stderr)
                self.assertIn("fix it by hand, then rerun setup", proc.stderr)
                target.chmod(0o600)
                self.assertEqual(target.read_bytes(), data)
                self.assertEqual(sorted(target.parent.iterdir()), [target])

class RemoveTest(unittest.TestCase):
    """`remove()` is the exact inverse of `main()`'s measured format (plan I2)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(os.path.realpath(self.tmp.name))

    def case(self, name: str) -> Path:
        target = self.base / name / "instructions.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        return target

    def installed(self, name: str, text: str | None) -> Path:
        target = self.case(name)
        if text is not None:
            target.write_text(text)
        block.main(TEMPLATE, str(target), COMMAND)
        return target

    def test_remove_is_the_exact_inverse_for_user_text_that_ends_in_a_newline_or_not(self):
        for name, before, after in (("empty", None, None), ("x", "x", "x\n"), ("x-nl", "x\n", "x\n"),
                                    ("x-2nl", "x\n\n", "x\n\n"), ("two-paragraphs", "a\n\nb\n", "a\n\nb\n")):
            with self.subTest(before=before):
                target = self.installed(name, before)
                self.assertIn(block.BEGIN, target.read_text())
                message = block.remove(str(target))
                if after is None:
                    self.assertFalse(target.exists(), "a file setup created was kept")
                    self.assertIn("deleted the file setup created", message)
                else:
                    self.assertEqual(target.read_text(), after)
                    self.assertIn(f"removed the silex-memory block from {target}", message)

    def test_text_the_user_added_after_the_block_survives(self):
        target = self.installed("appended", "x\n")
        with target.open("a") as handle:
            handle.write("a note of mine\n")
        block.remove(str(target))
        self.assertEqual(target.read_text(), "x\na note of mine\n")
        target = self.installed("appended-no-newline", "a\n\nb\n")
        with target.open("a") as handle:
            handle.write("mine")
        block.remove(str(target))
        self.assertEqual(target.read_text(), "a\n\nb\nmine")

    def test_a_preexisting_file_that_ends_empty_is_kept_empty(self):
        target = self.case("preexisting-empty")
        target.write_text("")
        block.main(TEMPLATE, str(target), COMMAND)
        self.assertTrue(target.with_name("instructions.md.silex-memory.bak").exists())
        message = block.remove(str(target))
        self.assertTrue(target.exists())
        self.assertEqual(target.read_text(), "")
        self.assertIn("left the file empty", message)

    def test_a_symlinked_target_survives_and_its_real_file_keeps_the_user_text(self):
        dotfile = self.base / "dotfiles" / "CLAUDE.md"
        dotfile.parent.mkdir(parents=True)
        mine = "<!-- dotfiles:claude-global start -->\n# mine\n<!-- dotfiles:claude-global end -->\n"
        dotfile.write_text(mine)
        link = self.base / "home" / ".claude" / "CLAUDE.md"
        link.parent.mkdir(parents=True)
        link.symlink_to(dotfile)
        block.main(TEMPLATE, str(link), COMMAND)
        block.remove(str(link))
        self.assertTrue(link.is_symlink())
        self.assertEqual(dotfile.read_text(), mine)
        self.assertNotIn(block.BEGIN, dotfile.read_text())

    def test_a_symlink_to_a_missing_file_is_deleted_and_the_message_names_the_dangling_link(self):
        real = self.base / "real" / "CLAUDE.md"
        real.parent.mkdir(parents=True)
        link = self.base / "home" / ".claude" / "CLAUDE.md"
        link.parent.mkdir(parents=True)
        link.symlink_to(real)
        block.main(TEMPLATE, str(link), COMMAND)
        self.assertTrue(real.exists())
        self.assertFalse(real.with_name("CLAUDE.md.silex-memory.bak").exists())
        message = block.remove(str(link))
        self.assertFalse(real.exists())
        self.assertTrue(link.is_symlink())
        self.assertFalse(link.exists(), "the link should dangle now")
        self.assertIn(f"the symlink {link} now dangles", message)

    def test_malformed_markers_are_refused_and_the_file_is_unchanged(self):
        shapes = ("<!-- silex-memory:begin -->\nold\n<!-- silex-memory:begin -->\nnew\n<!-- silex-memory:end -->\nmine\n",
                  "<!-- silex-memory:end -->\nmine\n<!-- silex-memory:begin -->\n")
        for index, text in enumerate(shapes):
            with self.subTest(shape=index):
                target = self.case(f"malformed-{index}")
                target.write_text(text)
                with self.assertRaises(block.MarkerError) as caught:
                    block.remove(str(target))
                self.assertIn(f"{target} has", str(caught.exception))
                self.assertIn("expected none, or one begin followed by one end", str(caught.exception))
                self.assertEqual(target.read_text(), text)
                self.assertEqual(sorted(target.parent.iterdir()), [target])

    def test_a_missing_file_and_a_file_without_markers_are_no_ops(self):
        target = self.case("missing")
        self.assertEqual(block.remove(str(target)), f"no silex-memory block in {target}")
        self.assertFalse(target.exists())
        target = self.case("markerless")
        text = "# mine\n\nnothing about silex-memory here.\n"
        target.write_text(text)
        self.assertEqual(block.remove(str(target)), f"no silex-memory block in {target}")
        self.assertEqual(target.read_text(), text)
        self.assertFalse(target.with_name("instructions.md.silex-memory.bak").exists())
        self.assertEqual(sorted(target.parent.iterdir()), [target])

    def test_checkpoint_names_the_read_and_then_the_write(self):
        seen: list[str] = []
        target = self.installed("checkpoint", "x\n")
        block.remove(str(target), checkpoint=seen.append)
        self.assertEqual(seen, ["read", "written"])
        seen.clear()
        markerless = self.case("checkpoint-noop")
        markerless.write_text("# mine\n")
        block.remove(str(markerless), checkpoint=seen.append)
        self.assertEqual(seen, ["read"])
        seen.clear()
        block.remove(str(self.case("checkpoint-missing")), checkpoint=seen.append)
        self.assertEqual(seen, [])

    def test_remove_leaves_temp_files_to_uninstall_which_inspects_them(self):
        target = self.installed("stale", "x\n")
        stale = target.with_name(".instructions.md.tmp-4242")
        stale.write_text("half a write")
        block.remove(str(target))
        self.assertTrue(stale.exists(), "temp files are the interrupted-writes entry's, not remove's")

    def test_an_unreadable_or_non_utf8_target_is_a_named_stop_that_changes_nothing(self):
        for label, data in (("non-UTF-8", b"# mine\n\xff\xfe not utf-8\n"), ("unreadable", b"# mine\n")):
            with self.subTest(label):
                target = self.case(f"unreadable-{label}")
                target.write_bytes(data)
                target.chmod(0 if label == "unreadable" else 0o600)
                self.addCleanup(target.chmod, 0o600)
                with self.assertRaises(block.MarkerError) as caught:
                    block.remove(str(target))
                self.assertIn(f"{target} is unreadable (", str(caught.exception))
                self.assertIn("fix it by hand, then rerun setup", str(caught.exception))
                target.chmod(0o600)
                self.assertEqual(target.read_bytes(), data)

    def test_the_remove_cli_prints_an_uninstall_line_and_fails_on_malformed_markers(self):
        target = self.installed("cli", "x\n")
        proc = subprocess.run([sys.executable, str(ROOT / "memsync" / "bin" / "install_block.py"), "--remove", str(target)],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, f"uninstall: removed the silex-memory block from {target}\n")
        self.assertEqual(target.read_text(), "x\n")
        malformed = self.case("cli-malformed")
        malformed.write_text("<!-- silex-memory:begin -->\nx\n")
        proc = subprocess.run([sys.executable, str(ROOT / "memsync" / "bin" / "install_block.py"), "--remove", str(malformed)],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 1)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertIn(f"uninstall: {malformed} has", proc.stderr)
        self.assertEqual(malformed.read_text(), "<!-- silex-memory:begin -->\nx\n")
        proc = subprocess.run([sys.executable, str(ROOT / "memsync" / "bin" / "install_block.py"), "--remove"],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("install_block.py --remove <instruction-file>", proc.stderr)


if __name__ == "__main__":
    unittest.main()
