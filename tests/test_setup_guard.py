import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SETUP = ROOT / "memsync" / "bin" / "setup-machine.sh"
STUB = """#!/bin/bash
echo "$(basename "$0") $*" >> "$STUB_LOG"
case "$(basename "$0") $1" in
  "ollama list") echo "nomic-embed-text:latest  abc  274 MB" ;;
  "uv tool") [ "$2" = dir ] && echo "$STUB_HOME/uv-tools" ;;
esac
exit 0
"""


class TrashGuardTest(unittest.TestCase):
    """A Desktop import copy needs `trash`; its absence must stop setup before any mutation, never as a traceback after it."""

    def run_guard(self, mode, claude_skill=True, copy_text="skill for Codex"):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name) / "home"
        empty_path = Path(tmp.name) / "empty-path"
        empty_path.mkdir()
        copy = home / ".agents" / "skills" / "memu-retrieve"
        copy.mkdir(parents=True)
        (copy / "SKILL.md").write_text(copy_text)
        if claude_skill:
            skill = home / ".claude" / "skills" / "memu-retrieve" / "SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text("skill for claude-code")
        env = {"HOME": str(home), "PATH": str(empty_path)}
        proc = subprocess.run([sys.executable, str(ROOT / "memsync" / "bin" / "codex_setup_guard.py"), mode], env=env, capture_output=True, text=True, timeout=60)
        return proc, copy

    def assert_named_stop(self, proc, copy):
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertIn("trash", proc.stderr)
        self.assertIn("install trash or remove", proc.stderr)
        self.assertTrue(copy.exists())

    def test_guard_stops_on_an_import_copy_when_trash_is_missing(self):
        proc, copy = self.run_guard("guard")
        self.assert_named_stop(proc, copy)

    def test_guard_stops_when_the_claude_skill_is_not_yet_there_to_recognise_the_copy(self):
        proc, copy = self.run_guard("guard", claude_skill=False)
        self.assert_named_stop(proc, copy)

    def test_import_copies_without_trash_is_a_named_stop(self):
        proc, copy = self.run_guard("import-copies")
        self.assert_named_stop(proc, copy)

    def test_an_unreadable_import_copy_is_a_named_stop_to_inspect_by_hand_not_a_traceback(self):
        for mode in ("guard", "import-copies"):
            with self.subTest(mode=mode):
                _, copy = self.run_guard(mode)
                skill = copy / "SKILL.md"
                skill.chmod(0)
                self.addCleanup(skill.chmod, 0o600)
                proc = subprocess.run([sys.executable, str(ROOT / "memsync" / "bin" / "codex_setup_guard.py"), mode], env={"HOME": str(copy.parents[2]), "PATH": str(copy.parents[3] / "empty-path")}, capture_output=True, text=True, timeout=60)
                self.assertNotIn("Traceback", proc.stderr)
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn("inspect and remove it by hand", proc.stderr)
                self.assertTrue(skill.exists())



class DirectUrlTest(unittest.TestCase):
    """A malformed memU direct_url.json makes setup say so and reinstall memU, never print a traceback."""

    def test_malformed_vcs_info_is_named_and_memu_reinstalled(self):
        for label, text in (("vcs_info null", '{"vcs_info": null}'), ("vcs_info a list", '{"vcs_info": []}'), ("a list", "[]"), ("not json", "{not json")):
            with self.subTest(label):
                tmp = tempfile.TemporaryDirectory()
                self.addCleanup(tmp.cleanup)
                home = Path(tmp.name)
                direct_url = home / "uv-tools" / "memu-cli" / "lib" / "python3.12" / "site-packages" / "memu_cli-0.0.dist-info" / "direct_url.json"
                direct_url.parent.mkdir(parents=True)
                direct_url.write_text(text)
                stubs = home / "stubs"
                stubs.mkdir()
                for name in ("uv", "ollama"):
                    (stubs / name).write_text(STUB)
                    (stubs / name).chmod(0o755)
                log = home / "stub.log"
                env = {**os.environ, "HOME": str(home), "PATH": f"{stubs}:{os.environ['PATH']}", "STUB_LOG": str(log), "STUB_HOME": str(home), "MEMSYNC_PYTHON": sys.executable}
                proc = subprocess.run(["bash", str(SETUP)], env=env, capture_output=True, text=True, timeout=60)
                self.assertNotIn("Traceback", proc.stderr)
                self.assertIn(f"setup: {direct_url} records no memU commit", proc.stdout)
                self.assertIn("uv tool install", log.read_text())


class ImportSwitchWordingTest(unittest.TestCase):
    """import-copies reports Codex Desktop's import switch as set true, set false, or unset with Codex's default."""

    def report(self, config_toml):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name) / "home"
        (home / ".codex").mkdir(parents=True)
        if config_toml is not None:
            (home / ".codex" / "config.toml").write_text(config_toml)
        proc = subprocess.run([sys.executable, str(ROOT / "memsync" / "bin" / "codex_setup_guard.py"), "import-copies"], env={"HOME": str(home), "PATH": "/usr/bin:/bin"}, capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("is None", proc.stdout)
        return proc.stdout

    def test_true_false_and_unset(self):
        key = "external-agent-import-sync-enabled"
        self.assertIn(f"([desktop] {key}) is true (on)", self.report(f"[desktop]\n{key} = true\n"))
        self.assertIn(f"([desktop] {key}) is false (off)", self.report(f"[desktop]\n{key} = false\n"))
        for label, text in (("no config.toml", None), ("no [desktop] table", 'model = "x"\n'), ("table without the key", "[desktop]\n")):
            with self.subTest(label):
                self.assertIn(f"([desktop] {key}) is unset (default behaviour: on)", self.report(text))


class ResidueGuardTest(unittest.TestCase):
    """A Codex file the residue check cannot read stops the guard naming it, instead of passing unchecked."""

    def test_an_unreadable_codex_file_stops_the_guard_naming_it(self):
        for name in ("hooks.json", "config.toml", "AGENTS.md"):
            with self.subTest(name):
                tmp = tempfile.TemporaryDirectory()
                self.addCleanup(tmp.cleanup)
                home = Path(tmp.name) / "home"
                path = home / ".codex" / name
                path.parent.mkdir(parents=True)
                path.write_text("")
                path.chmod(0)
                self.addCleanup(path.chmod, 0o600)
                proc = subprocess.run([sys.executable, str(ROOT / "memsync" / "bin" / "codex_setup_guard.py"), "guard"], env={"HOME": str(home), "PATH": "/usr/bin:/bin"}, capture_output=True, text=True, timeout=60)
                self.assertNotIn("Traceback", proc.stderr)
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn(f"cannot read {path}", proc.stderr)


class ConfigEnvGuardTest(unittest.TestCase):
    """An unreadable or non-UTF-8 ~/.memu/config.env stops the guard with a message naming it, never a traceback."""

    def test_unreadable_and_utf16_config_env_are_named_stops(self):
        for kind in ("mode 000", "UTF-16"):
            with self.subTest(kind=kind):
                tmp = tempfile.TemporaryDirectory()
                self.addCleanup(tmp.cleanup)
                home = Path(tmp.name) / "home"
                config_env = home / ".memu" / "config.env"
                config_env.parent.mkdir(parents=True)
                config_env.write_text("MEMU_EMBED_PROVIDER=openai\n")
                if kind == "mode 000":
                    config_env.chmod(0)
                    self.addCleanup(config_env.chmod, 0o600)
                else:
                    config_env.write_bytes(config_env.read_text().encode("utf-16"))
                env = {"HOME": str(home), "PATH": "/usr/bin:/bin"}
                proc = subprocess.run([sys.executable, str(ROOT / "memsync" / "bin" / "codex_setup_guard.py"), "guard"], env=env, capture_output=True, text=True, timeout=60)
                self.assertNotIn("Traceback", proc.stderr)
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn(f"setup: {config_env}", proc.stderr)


if __name__ == "__main__":
    unittest.main()
