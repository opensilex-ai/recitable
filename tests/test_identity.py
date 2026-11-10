"""Embedding identity: the manifest fingerprint and memU commit, `rebuild --force`, `--match-identity`, and the
ambient-environment guard that keeps every mutating command from embedding with values config.env does not name."""

import json
import os
import subprocess
import unittest
from pathlib import Path

import fake_embed
from clirepo import CliRepo, doc
from memsync import EXIT_INDEX, EXIT_INVALID, embedding


class ManifestIdentityTest(unittest.TestCase):
    def setUp(self):
        self.r = CliRepo()
        self.addCleanup(self.r.close)

    def test_a_built_generation_records_the_fingerprint_and_the_memu_commit(self):
        manifest = self.r.manifest()
        probe = fake_embed.vector("seed-1", embedding.PROBE_TEXT, 8)
        self.assertEqual(manifest["fingerprint"], {"provider": "openai", "model": "nomic-embed-text", "base_url": fake_embed.base_url(self.r.control), "dim": 8, "probe_sha256": embedding.probe_hash(probe)})
        self.assertEqual(manifest["memu_commit"], "e84b6fa52446d4ca12af9e479e9e86a18235d34b")
        self.assertGreater((self.r.generation() / "memu.sqlite3").stat().st_size, 0)

    def test_rebuild_with_nothing_changed_and_the_endpoint_stopped_is_a_no_op(self):
        self.r.server.shutdown()
        before = self.r.current()
        result = self.r.memsync("rebuild")
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "index up to date"), result.stderr)
        self.assertEqual(self.r.current(), before)

    def test_force_builds_a_new_generation_from_unchanged_records(self):
        before = self.r.current()
        result = self.r.memsync("rebuild", "--force")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotEqual(self.r.current(), before)
        self.assertEqual(self.r.manifest()["digest"], json.loads((self.r.state / before / "manifest.json").read_text())["digest"])

    def test_match_identity_rebuilds_only_when_the_live_model_or_memu_differ(self):
        before = self.r.current()
        same = self.r.memsync("rebuild", "--match-identity")
        self.assertEqual((same.returncode, self.r.current()), (0, before), same.stderr)
        (self.r.control / "seed").write_text("seed-2")
        changed = self.r.memsync("rebuild", "--match-identity")
        self.assertEqual(changed.returncode, 0, changed.stderr)
        self.assertIn("rebuilding: the embedding fingerprint differs from the live endpoint", changed.stdout)
        self.assertNotEqual(self.r.current(), before)
        self.assertEqual(self.r.manifest()["fingerprint"]["probe_sha256"], embedding.probe_hash(fake_embed.vector("seed-2", embedding.PROBE_TEXT, 8)))
        direct_url = next(self.r.repo.glob("tests/fake_memu/lib/python3*/site-packages/memu_cli-*.dist-info/direct_url.json"))
        direct_url.write_text(json.dumps({"vcs_info": {"commit_id": "f" * 40}}))
        after = self.r.current()
        other_memu = self.r.memsync("rebuild", "--match-identity")
        self.assertIn("rebuilding: the index was built by another memU version", other_memu.stdout)
        self.assertNotEqual(self.r.current(), after)
        self.assertEqual(self.r.manifest()["memu_commit"], "f" * 40)

    def test_old_shaped_manifest_is_read_without_raising_and_match_identity_rebuilds(self):
        manifest = self.r.generation() / "manifest.json"
        data = json.loads(manifest.read_text())
        manifest.write_text(json.dumps({key: data[key] for key in ("digest", "built_at", "records")}))
        status = self.r.memsync("status")
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn("records:     1 in repo, 1 in index", status.stdout)
        before = self.r.current()
        result = self.r.memsync("rebuild", "--match-identity")
        self.assertIn("rebuilding: the manifest records no embedding fingerprint or memU commit", result.stdout)
        self.assertNotEqual(self.r.current(), before)
        self.assertIn("fingerprint", self.r.manifest())

    def test_jittering_endpoint_stops_match_identity_with_the_nondeterminism_message(self):
        (self.r.control / "mode").write_text("jitter")
        before = self.r.current()
        result = self.r.memsync("rebuild", "--match-identity")
        self.assertEqual(result.returncode, EXIT_INDEX)
        self.assertIn("nondeterministic", result.stderr)
        self.assertEqual(self.r.current(), before)

    def test_memu_without_a_commit_refuses_to_build(self):
        direct_url = next(self.r.repo.glob("tests/fake_memu/lib/python3*/site-packages/memu_cli-*.dist-info/direct_url.json"))
        direct_url.write_text(json.dumps({"url": "https://pypi.org/x"}))
        self.r.write("fruit", doc(body="Fig."))
        before = self.r.current()
        result = self.r.memsync("rebuild")
        self.assertEqual(result.returncode, EXIT_INDEX)
        self.assertIn("records no git commit", result.stderr)
        self.assertEqual(self.r.current(), before)


class AmbientGuardTest(unittest.TestCase):
    """An offending environment changes nothing: no file written, deleted, merged, staged or committed."""

    def setUp(self):
        self.r = CliRepo()
        self.addCleanup(self.r.close)
        self.offending = {"MEMU_EMBED_MODEL": "other-model"}

    def snapshot(self):
        tree = {p.relative_to(self.r.repo): p.read_bytes() for p in (self.r.repo / "memory").iterdir()}
        return tree, self.r.current(), self.r.git("rev-parse", "HEAD").stdout, self.r.git("diff", "--cached", "--name-only").stdout

    def assert_refused(self, result):
        self.assertEqual(result.returncode, EXIT_INVALID, result.stderr)
        self.assertIn("MEMU_EMBED_MODEL='other-model' in the environment differs from", result.stderr)

    def test_remember_writes_no_file(self):
        before = self.snapshot()
        self.assert_refused(self.r.memsync("remember", "memory/tea", "--description", "Tea", "--source", "s", stdin="Oolong.", env=self.offending))
        self.assertFalse((self.r.repo / "memory" / "tea.md").exists())
        self.assertEqual(self.snapshot(), before)

    def test_forget_leaves_the_record_the_index_and_the_tree(self):
        before = self.snapshot()
        self.assert_refused(self.r.memsync("forget", "memory/fruit", env=self.offending))
        self.assertTrue((self.r.repo / "memory" / "fruit.md").exists())
        self.assertEqual(self.snapshot(), before)

    def test_control_without_the_early_forget_check_deletes_the_record(self):
        main = self.r.repo / "memsync" / "__main__.py"
        text = main.read_text()
        patched = text.replace("def cmd_forget(args: argparse.Namespace) -> int:\n    embedding.check_local_only(embedding.check_ambient(), \"memsync\")\n", "def cmd_forget(args: argparse.Namespace) -> int:\n")
        self.assertNotEqual(patched, text)
        main.write_text(patched)
        self.r.memsync("forget", "memory/fruit", env=self.offending)
        self.assertFalse((self.r.repo / "memory" / "fruit.md").exists(), "the control deletes the file; the guard is what prevents it")

    def test_pull_leaves_head_tree_and_pull_metadata(self):
        before = self.snapshot()
        self.assert_refused(self.r.memsync("pull", env=self.offending))
        self.assertEqual(self.snapshot(), before)
        self.assertFalse((self.r.state / "last-pull.json").exists())

    def test_publish_yes_stages_nothing(self):
        self.r.write("tea", doc(description="Tea", body="Oolong."))
        before = self.snapshot()
        self.assert_refused(self.r.memsync("publish", "--yes", env=self.offending))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.r.git("status", "--porcelain", "--", "memory").stdout.strip(), "?? memory/tea.md")

    def test_config_env_named_elsewhere_is_refused_and_both_files_are_unchanged(self):
        other = self.r.base / "other.env"
        other.write_text(fake_embed.config_env_text(fake_embed.base_url(self.r.control), model="other-model"))
        files = (other.read_bytes(), self.r.config_env.read_bytes())
        self.r.write("fruit", doc(body="Fig."))
        before = self.r.current()
        result = self.r.memsync("rebuild", env={"MEMU_CONFIG_ENV": str(other)})
        self.assertEqual(result.returncode, EXIT_INVALID)
        self.assertIn("MEMU_CONFIG_ENV names", result.stderr)
        self.assertEqual((other.read_bytes(), self.r.config_env.read_bytes()), files)
        self.assertEqual(self.r.current(), before)

    def test_config_env_naming_the_same_file_is_accepted(self):
        self.r.write("fruit", doc(body="Fig."))
        result = self.r.memsync("rebuild", env={"MEMU_CONFIG_ENV": str(self.r.config_env)})
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_ambient_proxy_is_refused(self):
        result = self.r.memsync("rebuild", "--force", env={"MEMU_HTTP_PROXY": "http://127.0.0.1:1"})
        self.assertEqual(result.returncode, EXIT_INVALID)
        self.assertIn("MEMU_HTTP_PROXY", result.stderr)

    def test_memu_child_gets_config_env_pinned_and_the_offline_switches(self):
        self.r.write("fruit", doc(body="Fig."))
        env_dump = self.r.repo / "tests" / "fake_memu" / "bin" / "memu"
        text = env_dump.read_text().replace("def commit(path: Path, payload_path: str) -> None:\n", "def commit(path: Path, payload_path: str) -> None:\n    Path(os.environ['FAKE_MEMU_ENV_DUMP']).write_text(json.dumps(dict(os.environ)))\n")
        env_dump.write_text(text)
        dump = self.r.base / "env.json"
        result = self.r.memsync("rebuild", env={"FAKE_MEMU_ENV_DUMP": str(dump)})
        self.assertEqual(result.returncode, 0, result.stderr)
        seen = json.loads(dump.read_text())
        self.assertEqual(seen["MEMU_CONFIG_ENV"], str(self.r.config_env))
        for key, value in embedding.OFFLINE.items():
            self.assertEqual(seen[key], value)


class RemoteEndpointTest(unittest.TestCase):
    """A config.env naming a non-loopback endpoint is refused before memsync or memU embeds anything with it."""

    def setUp(self):
        self.r = CliRepo()
        self.addCleanup(self.r.close)
        self.r.config_env.write_text(fake_embed.config_env_text("https://api.openai.com/v1", db=str(self.r.state / "current" / "memu.sqlite3")))
        self.generations = sorted((self.r.state / "gen").iterdir())
        self.current = self.r.current()

    def assert_refused(self, result):
        self.assertEqual(result.returncode, EXIT_INVALID, result.stderr)
        self.assertIn("MEMU_BASE_URL 'https://api.openai.com/v1' is not an http URL on localhost or 127.0.0.1", result.stderr)
        self.assertEqual(sorted((self.r.state / "gen").iterdir()), self.generations)
        self.assertEqual(self.r.current(), self.current)

    def test_rebuild_force_and_match_identity_refuse(self):
        for args in (("rebuild", "--force"), ("rebuild", "--match-identity")):
            with self.subTest(args=args):
                self.assert_refused(self.r.memsync(*args))

    def test_remember_refuses_to_index_the_record(self):
        self.assert_refused(self.r.memsync("remember", "memory/tea", "--description", "Tea", "--source", "s", stdin="Oolong."))

    def test_commands_that_change_the_tree_refuse_before_changing_it(self):
        self.assert_refused(self.r.memsync("remember", "memory/tea", "--description", "Tea", "--source", "s", stdin="Oolong."))
        self.assertFalse((self.r.repo / "memory" / "tea.md").exists())
        self.assert_refused(self.r.memsync("forget", "memory/fruit"))
        self.assertTrue((self.r.repo / "memory" / "fruit.md").exists())

class LocalOnlyTest(unittest.TestCase):
    def test_supported_configuration_passes(self):
        self.assertIsNone(embedding.local_only_problem(dict(embedding.SUPPORTED, MEMU_MEMORY_MODE="local")))
        self.assertIsNone(embedding.local_only_problem(dict(embedding.SUPPORTED, MEMU_BASE_URL="http://127.0.0.1:11434/v1")))

    def test_each_unsupported_setting_is_named(self):
        base = dict(embedding.SUPPORTED, MEMU_MEMORY_MODE="local")
        for patch, expected in (
            ({"MEMU_BASE_URL": ""}, "MEMU_BASE_URL is not set"),
            ({"MEMU_BASE_URL": "https://api.openai.com/v1"}, "not an http URL on localhost"),
            ({"MEMU_BASE_URL": "http://[::1]:11434/v1"}, "not an http URL on localhost"),
            ({"MEMU_BASE_URL": "http://10.0.0.5:11434/v1"}, "not an http URL on localhost"),
            ({"MEMU_MEMORY_MODE": "cloud"}, "not local"),
            ({"MEMU_HTTP_PROXY": "http://127.0.0.1:8080"}, "MEMU_HTTP_PROXY is set"),
            ({"MEMU_EMBED_MODEL": ""}, "MEMU_EMBED_MODEL is not set"),
        ):
            with self.subTest(patch=patch):
                self.assertIn(expected, embedding.local_only_problem({**base, **patch}))


if __name__ == "__main__":
    unittest.main()
