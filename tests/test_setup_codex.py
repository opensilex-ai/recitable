"""memsync/bin/setup-machine.sh end to end on a temporary HOME: uv, ollama, zsh and trash are stubs, the uv tool directory is a
pre-seeded fixture memU venv, the embedding endpoint is a loopback fake, and codex is the real one on the temporary
Codex home. No case reaches the network or the real ~/.codex, ~/.memu or ~/.agents."""

import json
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

import fake_embed
import realhome_guard
from clirepo import CliRepo, doc
from codexfix import CODEX, make_venv
from hookdir import hook
from memsync import embedding

W = hook.WARNINGS
STUB = """#!/bin/bash
echo "$(basename "$0") $*" >> "$STUB_LOG"
case "$(basename "$0") $1" in
  "ollama list") echo "nomic-embed-text:latest  abc  274 MB" ;;
  "uv tool") [ "$2" = dir ] && echo "$STUB_HOME/uv-tools"
             [ "$2" = install ] && python3 - "$STUB_HOME" <<'EOF'
import json, sys
from pathlib import Path
for path in Path(sys.argv[1]).glob("uv-tools/memu-cli/lib/python3*/site-packages/memu_cli-*.dist-info/direct_url.json"):
    path.write_text(json.dumps({"url": "https://github.com/NevaMind-AI/memU", "vcs_info": {"vcs": "git", "commit_id": "e84b6fa52446d4ca12af9e479e9e86a18235d34b"}}))
EOF
             ;;
  "trash "*) mkdir -p "$STUB_HOME/Trash" && mv "$1" "$STUB_HOME/Trash/" ;;
esac
exit 0
"""


class Setup:
    """One hermetic setup run environment."""

    def __init__(self, test, records=None, embed_url=None):
        self.r = CliRepo(records, rebuild=False)
        test.addCleanup(self.r.close)
        self.home, self.repo, self.base = self.r.home, self.r.repo, self.r.base
        self.control = self.r.control
        self.r.config_env.unlink()
        self.venv = make_venv(self.base / "uv-tools" / "memu-cli")
        self.stubs = self.base / "stubs"
        self.stubs.mkdir()
        for name in ("uv", "ollama", "trash"):
            (self.stubs / name).write_text(STUB)
            (self.stubs / name).chmod(0o755)
        (self.stubs / "zsh").write_text("#!/bin/sh\nexit 0\n")
        (self.stubs / "zsh").chmod(0o755)
        (self.stubs / "python3").symlink_to(sys.executable)
        self.log = self.base / "stub.log"
        self.embed_url = embed_url or fake_embed.base_url(self.control)
        self.env = {
            **{k: v for k, v in self.r.env.items() if k != "MEMSYNC_MEMU"},
            "PATH": f"{self.stubs}:{os.environ['PATH']}",
            "MEMSYNC_PYTHON": sys.executable,
            "STUB_LOG": str(self.log),
            "STUB_HOME": str(self.base),
            "STUB_EMBED_URL": self.embed_url,
        }
        test.addCleanup(self.unlock)

    def unlock(self):
        for path in self.base.rglob("*"):
            if not path.is_symlink():
                try:
                    path.chmod(0o700 if path.is_dir() else 0o600)
                except OSError:
                    pass

    def run(self, env=None, timeout=300):
        return subprocess.run(["bash", str(self.repo / "memsync" / "bin" / "setup-machine.sh")], env={**self.env, **(env or {})}, capture_output=True, text=True, timeout=timeout)

    def calls(self):
        return self.log.read_text() if self.log.exists() else ""

    def status(self):
        return self.r.memsync("status", env={"MEMSYNC_MEMU": str(self.venv / "bin" / "memu")})

    def hook_context(self, prompt="persimmon", session="s1"):
        version = Path(json.loads((self.home / ".memu" / "codex-hook" / "installed.json").read_text())["version_dir"])
        event = {"cwd": "/", "hook_event_name": "UserPromptSubmit", "model": "gpt", "permission_mode": "default", "prompt": prompt, "session_id": session, "transcript_path": "/t", "turn_id": "t"}
        proc = subprocess.run([str(self.venv / "bin" / "python"), "-I", str(version / "codex_prompt_hook.py"), "silex-memory-hook=1"], input=json.dumps(event).encode(), capture_output=True, env={"HOME": str(self.home), "PATH": "/usr/bin:/bin"}, timeout=60)
        assert proc.returncode == 0, proc.stderr
        return json.loads(proc.stdout.decode("utf-8"))["hookSpecificOutput"]["additionalContext"] if proc.stdout else ""

    def untouched(self):
        memu = self.home / ".memu"
        return all(p.is_dir() or p.name == "store.json" for p in memu.rglob("*")) and not (self.home / ".codex").exists() and not (self.home / ".claude").exists() and "uv tool install" not in self.calls()


def real_codex_available():
    return shutil.which("codex") is not None


@unittest.skipUnless(real_codex_available(), "codex is not installed")
class SetupTest(unittest.TestCase):
    def assert_setup_ok(self, s, env=None):
        result = s.run(env=env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("codex hook installed and trusted", result.stdout)
        self.assertIn("setup: done", result.stdout)
        return result

    def test_new_mac_without_config_env_succeeds_and_the_hook_delivers(self):
        s = Setup(self)
        (s.home / ".codex").mkdir()
        self.assertFalse((s.home / ".memu" / "config.env").exists())
        result = self.assert_setup_ok(s)
        self.assertEqual(embedding.read_config_env(s.home / ".memu" / "config.env")["MEMU_BASE_URL"], s.embed_url)
        self.assertIn("codex retrieval: ok", result.stdout)
        self.assertEqual(s.status().returncode, 0)
        context = s.hook_context()
        self.assertIn(hook.BANNER, context)
        self.assertIn("[silex-memory memory/fruit @", context)
        self.assertEqual(len(list((s.home / ".memu" / "codex-hook").glob("v-*"))), 1)
        again = self.assert_setup_ok(s)
        self.assertIn("already current", again.stdout)
        self.assertEqual(len(list((s.home / ".memu" / "codex-hook").glob("v-*"))), 1)

    def test_no_codex_home_skips_the_codex_host(self):
        s = Setup(self)
        result = s.run()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Codex is not installed here, skipping", result.stdout)
        self.assertFalse((s.home / ".codex").exists())

    def test_codex_home_and_memsync_state_set_are_refused_before_any_mutation(self):
        for name in ("CODEX_HOME", "MEMSYNC_STATE"):
            with self.subTest(name=name):
                s = Setup(self)
                result = s.run(env={name: str(s.base / "elsewhere"), "SILEX_MEMORY_SKIP_CODEX": "1"})
                self.assertEqual(result.returncode, 1)
                self.assertIn(f"{name} is set", result.stderr)
                self.assertTrue(s.untouched())

    def test_ambient_model_and_foreign_config_env_are_refused(self):
        s = Setup(self)
        result = s.run(env={"MEMU_EMBED_MODEL": "other-model"})
        self.assertEqual(result.returncode, 1)
        self.assertIn("MEMU_EMBED_MODEL='other-model' in the environment differs", result.stderr)
        self.assertTrue(s.untouched())
        other = s.base / "other.env"
        other.write_text(fake_embed.config_env_text(s.embed_url, model="other-model"))
        before = other.read_bytes()
        result = s.run(env={"MEMU_CONFIG_ENV": str(other)})
        self.assertEqual(result.returncode, 1)
        self.assertIn("MEMU_CONFIG_ENV names", result.stderr)
        self.assertEqual(other.read_bytes(), before)
        self.assertTrue(s.untouched())

    def test_config_env_with_another_model_or_unsupported_url_stops_with_the_explanation(self):
        for text, expected in (
            (fake_embed.config_env_text("http://localhost:11434/v1", model="mxbai-embed-large"), "supported embedding configuration is provider openai with model nomic-embed-text"),
            (fake_embed.config_env_text("https://api.openai.com/v1"), "not an http URL on localhost"),
            (fake_embed.config_env_text("http://[::1]:11434/v1"), "not an http URL on localhost"),
            (fake_embed.config_env_text(""), "MEMU_BASE_URL is not set"),
            (fake_embed.config_env_text("http://localhost:11434/v1").replace("MODE=local", "MODE=cloud"), "not local"),
            (fake_embed.config_env_text("http://localhost:11434/v1") + "MEMU_HTTP_PROXY=http://127.0.0.1:1\n", "MEMU_HTTP_PROXY is set"),
        ):
            with self.subTest(expected=expected):
                s = Setup(self)
                (s.home / ".memu" / "config.env").write_text(text)
                result = s.run()
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn(expected, result.stderr)
                self.assertNotIn("uv tool install", s.calls())
                self.assertFalse((s.home / ".codex").exists())

    def test_memu_residue_and_codex_skill_stop_setup(self):
        s = Setup(self)
        (s.home / ".codex").mkdir()
        (s.home / ".codex" / "AGENTS.md").write_text("<!-- memu:begin -->\nx\n<!-- memu:end -->\n")
        result = s.run()
        self.assertEqual(result.returncode, 1)
        self.assertIn("AGENTS.md: memU instruction block", result.stderr)
        (s.home / ".codex" / "AGENTS.md").unlink()
        (s.home / ".codex" / "hooks.json").write_text(json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": "/x/memu-codex memorize-hook --agent codex"}]}]}}))
        result = s.run()
        self.assertEqual(result.returncode, 1)
        self.assertIn("hooks.json: memu-codex memorize-hook", result.stderr)
        (s.home / ".codex" / "hooks.json").unlink()
        (s.home / ".codex" / "skills" / "memu-retrieve").mkdir(parents=True)
        result = s.run()
        self.assertEqual(result.returncode, 1)
        self.assertIn("skills/memu-retrieve exists; remove it first", result.stderr)
        self.assertNotIn("uv tool install", s.calls())

    def test_recognised_import_copy_is_trashed_and_other_content_stops_setup(self):
        s = Setup(self)
        (s.home / ".codex").mkdir()
        self.assert_setup_ok(s)
        claude_skill = (s.home / ".claude" / "skills" / "memu-retrieve" / "SKILL.md").read_text()
        copy = s.home / ".agents" / "skills" / "memu-retrieve"
        copy.mkdir(parents=True)
        (copy / "SKILL.md").write_text(claude_skill.replace("claude-code", "Codex"))
        result = self.assert_setup_ok(s)
        self.assertIn("moved the Desktop import copy", result.stdout)
        self.assertIn("external-agent-import-sync-enabled) is unset (default behaviour: on)", result.stdout)
        self.assertFalse(copy.exists())
        self.assertTrue((s.base / "Trash" / "memu-retrieve" / "SKILL.md").exists())
        copy.mkdir(parents=True)
        (copy / "SKILL.md").write_text("something else")
        result = s.run()
        self.assertEqual(result.returncode, 1)
        self.assertIn("not a recognised Desktop import copy", result.stderr)
        self.assertTrue(copy.exists())

    def test_jittering_endpoint_stops_setup_with_the_nondeterminism_message(self):
        s = Setup(self)
        (s.home / ".codex").mkdir()
        (s.control / "mode").write_text("jitter")
        result = s.run()
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("nondeterministic", result.stderr)
        self.assertNotIn("setup: done", result.stdout)

    def test_weight_change_makes_setup_rebuild_and_end_healthy(self):
        s = Setup(self)
        (s.home / ".codex").mkdir()
        self.assert_setup_ok(s)
        before = s.r.current()
        (s.control / "seed").write_text("seed-2")
        self.assertEqual(s.status().returncode, 1, "without the live fingerprint, status would not see the change")
        result = self.assert_setup_ok(s)
        self.assertIn("rebuilding: the embedding fingerprint differs from the live endpoint", result.stdout)
        self.assertNotEqual(s.r.current(), before)
        self.assertEqual(s.status().returncode, 0)
        self.assertIn("[silex-memory memory/fruit @", s.hook_context())

    def test_memu_moved_to_another_commit_is_fixed_by_rerunning_setup(self):
        s = Setup(self)
        (s.home / ".codex").mkdir()
        self.assert_setup_ok(s)
        direct_url = embedding.direct_url_path(s.venv)
        direct_url.write_text(json.dumps({"vcs_info": {"commit_id": "b" * 40}}))
        self.assertEqual(s.hook_context(), W["memu-changed"])
        self.assertEqual(s.status().returncode, 1)
        result = self.assert_setup_ok(s)
        self.assertIn("uv tool install", s.calls())
        self.assertIn("installing memU", result.stdout)
        self.assertEqual(s.status().returncode, 0)
        self.assertIn(hook.BANNER, s.hook_context())

    def test_old_shaped_manifest_and_settings_only_commit_change_make_setup_rebuild(self):
        s = Setup(self)
        (s.home / ".codex").mkdir()
        self.assert_setup_ok(s)
        manifest = s.r.generation() / "manifest.json"
        data = json.loads(manifest.read_text())
        manifest.write_text(json.dumps({k: data[k] for k in ("digest", "built_at", "records")}))
        self.assertEqual(s.hook_context(), W["no-fingerprint"])
        self.assertEqual(s.status().returncode, 1)
        result = self.assert_setup_ok(s)
        self.assertIn("rebuilding: the manifest records no embedding fingerprint or memU commit", result.stdout)
        self.assertIn("fingerprint", json.loads((s.r.generation() / "manifest.json").read_text()))
        self.assertIn("[silex-memory memory/fruit @", s.hook_context())
        manifest = s.r.generation() / "manifest.json"
        data = json.loads(manifest.read_text())
        manifest.write_text(json.dumps({**data, "memu_commit": "c" * 40}))
        result = self.assert_setup_ok(s)
        self.assertIn("rebuilding: the index was built by another memU version", result.stdout)


_GUARD = None


def setUpModule():
    global _GUARD
    _GUARD = realhome_guard.Guard()


def tearDownModule():
    _GUARD.assert_unchanged()


if __name__ == "__main__":
    unittest.main()
