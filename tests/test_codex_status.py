"""`memsync status`'s Codex section on an installed temporary host: healthy cases exit 0, every FAIL case exits 1,
WARN cases exit 0, and a run never changes config.toml, hooks.json or AGENTS.md."""

import json
import os
import platform
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

import fake_embed
import realhome_guard
from clirepo import command_for, doc
from codexfix import CODEX, ORCA_HOOKS_JSON, write_key
from hostfix import HostFixture, skill_doc
import hookdir
from hookdir import MEMU_VENV, hook, installer
from memsync import codex as cx
from memsync import embedding

W = hook.WARNINGS


def real_codex_available():
    return shutil.which("codex") is not None


@unittest.skipUnless(real_codex_available(), "codex is not installed")
class HealthyTest(unittest.TestCase):
    def assert_healthy(self, h, retrieval="ok"):
        before = h.codex_files()
        result = h.status()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("codex index: ok", result.stdout)
        self.assertIn(f"codex retrieval: {retrieval}", result.stdout)
        self.assertNotIn("FAIL", result.stdout)
        self.assertEqual(h.codex_files(), before)
        return result

    def test_installed_host_with_a_record_passes_and_the_hook_delivers_it(self):
        h = HostFixture(self)
        result = self.assert_healthy(h)
        self.assertIn("codex block: ok", result.stdout)
        self.assertIn("codex hooks/list: trusted", result.stdout)
        self.assertIn("codex fingerprint: matches the live endpoint (dim 8)", result.stdout)
        self.assertIn("codex offered skills: ", result.stdout)
        self.assertNotIn("memu-retrieve offered", result.stdout)
        context = h.hook_context()
        self.assertIn(hook.BANNER, context)
        self.assertIn("[silex-memory memory/fruit @", context)
        self.assertIn("Persimmon.", context)

    def test_many_records_heading_first_skill_only_and_no_records(self):
        many = {f"rec-{i}": doc(description=f"Record {i}", body=f"Fact number {i} about fruit.") for i in range(12)}
        self.assert_healthy(HostFixture(self, records=many))
        self.assert_healthy(HostFixture(self, records={"headed": doc(body="# Heading first\n\nThe body line.")}))
        skill_only = HostFixture(self, records={})
        skill_only.r.write("my-skill", skill_doc(), track="skill")
        skill_only.r.git("add", "-A")
        skill_only.r.git("commit", "-qm", "skill")
        self.assertEqual(skill_only.memsync("rebuild").returncode, 0)
        self.assert_healthy(skill_only)
        self.assert_healthy(HostFixture(self, records={}), retrieval="ok (no records)")

    def test_one_skill_and_one_memory_record_passes(self):
        h = HostFixture(self)
        h.r.write("my-skill", skill_doc(), track="skill")
        h.r.git("add", "-A")
        h.r.git("commit", "-qm", "skill")
        self.assertEqual(h.memsync("rebuild").returncode, 0)
        self.assert_healthy(h)

    def test_orca_shaped_hooks_json_entry_is_listed_and_the_files_stay_byte_identical(self):
        h = HostFixture(self, hooks_json=ORCA_HOOKS_JSON)
        result = self.assert_healthy(h)
        self.assertIn("codex other UserPromptSubmit entries: hooks.json untrusted", result.stdout)
        self.assertIn("codex hooks/list warning: loading hooks from both", result.stdout)

    @unittest.skipUnless((MEMU_VENV / "bin" / "python").exists(), "memU's venv interpreter is not installed")
    def test_status_under_a_different_python_than_the_hooks(self):
        h = HostFixture(self, venv_python=str(MEMU_VENV / "bin" / "python"))
        result = self.assert_healthy(h)
        recorded = h.installed()
        self.assertNotEqual(os.path.realpath(recorded["python"]), os.path.realpath(sys.executable), "the hook interpreter must be a different file than the one running status")
        hook_version = subprocess.run([recorded["python"], "-c", "import platform; print(platform.python_version())"], capture_output=True, text=True).stdout.strip()
        self.assertEqual(recorded["python_version"], hook_version)
        self.assertIn("codex interpreter: ", result.stdout)

    def test_memsync_state_set_to_the_installed_directory_passes(self):
        h = HostFixture(self)
        result = h.status(env={"MEMSYNC_STATE": str(h.state)})
        self.assertEqual(result.returncode, 0, result.stdout)


@unittest.skipUnless(real_codex_available(), "codex is not installed")
class WarnTest(unittest.TestCase):
    def test_edited_repo_source_leaves_the_installed_hook_and_warns(self):
        h = HostFixture(self)
        source = h.repo / "memsync" / "bin" / "codex_prompt_hook.py"
        installed_before = (h.version / "codex_prompt_hook.py").read_bytes()
        source.write_text(source.read_text() + "\n# edited\n")
        result = h.status()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("codex installed hook: WARN differs from the repo source", result.stdout)
        self.assertEqual((h.version / "codex_prompt_hook.py").read_bytes(), installed_before)

    def test_install_incomplete_warns_and_the_other_checks_run(self):
        h = HostFixture(self)
        (h.hook_root / "installed.json").unlink()
        result = h.status()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("codex install: WARN incomplete; rerun setup", result.stdout)
        self.assertIn("codex hooks/list: trusted", result.stdout)
        self.assertIn("codex retrieval: ok", result.stdout)

    def test_leftover_probe_record_warns_with_the_forget_command(self):
        h = HostFixture(self)
        h.r.write("silex-probe-smoke-1", doc(description="Probe", body="Tamarind."))
        self.assertEqual(h.memsync("rebuild").returncode, 0)
        result = h.status()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn(f"codex probe records: WARN {command_for(h.repo)} forget memory/silex-probe-smoke-1", result.stdout)

    def test_codex_version_change_warns(self):
        h = HostFixture(self)
        h.write_installed({**h.installed(), "codex_version": "codex-cli 0.1.0"})
        result = h.status()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("codex codex version: WARN", result.stdout)

    def test_empty_skill_render_with_a_skill_directory_warns(self):
        h = HostFixture(self)
        skill = h.codex_home / "skills" / "harmless" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("---\nname: harmless\ndescription: nothing\n---\n")
        h.codex_shim('if [ "$1" = debug ]; then echo \'[{"type":"message","role":"developer","content":[{"type":"input_text","text":"no skills here"}]}]\'; exit 0; fi\nexec "$REAL" "$@"')
        result = h.status()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("codex offered skills: WARN Codex lists no skills although skill directories exist", result.stdout)


@unittest.skipUnless(real_codex_available(), "codex is not installed")
class FailTest(unittest.TestCase):
    def assert_fails(self, h, text, env=None, retrieval_not_run=False):
        before = h.codex_files()
        result = h.status(env=env)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn(text, result.stdout)
        if retrieval_not_run:
            self.assertIn("codex retrieval: FAIL not run", result.stdout)
        self.assertEqual(h.codex_files(), before)
        return result

    def test_unknown_hooks_list_fails(self):
        h = HostFixture(self)
        h.codex_shim('if [ "$1" = app-server ]; then exit 3; fi\nexec "$REAL" "$@"')
        self.assert_fails(h, "codex hooks/list: FAIL unknown")

    def test_failing_and_hanging_prompt_input_are_unknown(self):
        h = HostFixture(self)
        h.codex_shim('if [ "$1" = debug ]; then exit 2; fi\nexec "$REAL" "$@"')
        self.assert_fails(h, "codex offered skills: FAIL unknown")
        h.codex_shim('if [ "$1" = debug ]; then sleep 20; fi\nexec "$REAL" "$@"')
        self.assert_fails(h, "codex offered skills: FAIL unknown")

    def test_exit_zero_prompt_input_that_is_not_a_message_list_is_unknown(self):
        h = HostFixture(self)
        for output in ("{}", "3", "[3]"):
            with self.subTest(output=output):
                h.codex_shim(f'if [ "$1" = debug ]; then echo \'{output}\'; exit 0; fi\nexec "$REAL" "$@"')
                result = self.assert_fails(h, "codex offered skills: FAIL unknown")
                self.assertNotIn("listed, no memu-retrieve", result.stdout)

    def test_memu_retrieve_offered_from_another_root_fails(self):
        h = HostFixture(self)
        render = h.base / "render.json"
        text = "<skills_instructions>\n### Skill roots\n- `r0` = `/x/plugins/cache/p/1.0/skills`\n### Available skills\n- memu-retrieve: Retrieve (file: r0/memu-retrieve/SKILL.md)\n</skills_instructions>"
        render.write_text(json.dumps([{"type": "message", "role": "developer", "content": [{"type": "input_text", "text": text}]}]))
        h.codex_shim(f'if [ "$1" = debug ]; then cat {render}; exit 0; fi\nexec "$REAL" "$@"')
        self.assert_fails(h, "codex offered skills: FAIL memu-retrieve offered from /x/plugins/cache/p/1.0/skills/memu-retrieve/SKILL.md")

    def test_exposure_path_fails(self):
        h = HostFixture(self)
        skill = h.home / ".agents" / "skills" / "memu-retrieve" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("x")
        self.assert_fails(h, "codex exposure: FAIL")

    def test_stale_index_fails_not_segments(self):
        h = HostFixture(self)
        h.r.write("fruit", doc(body="Fig."))
        result = self.assert_fails(h, "codex index: FAIL stale")
        self.assertNotIn("failed (segments", result.stdout)

    def test_unparseable_and_wrong_shape_manifests_fail_as_structure(self):
        h = HostFixture(self)
        for text in ("{not json", "[]", '{"records": "x"}'):
            with self.subTest(text=text):
                h.write_manifest(text)
                self.assert_fails(h, "codex index: FAIL failed (structure: manifest missing or unreadable)", retrieval_not_run=True)
        data = h.manifest() if False else None
        self.assertEqual(h.memsync("rebuild", "--force").returncode, 0)
        manifest = h.manifest()
        manifest["fingerprint"].pop("dim")
        h.write_manifest(manifest)
        self.assert_fails(h, "codex index: FAIL failed (structure: manifest missing or unreadable)", retrieval_not_run=True)

    def test_database_defects_fail_with_the_structure_category(self):
        cases = {
            "records": lambda h: h.sql(("UPDATE memu_recall_files SET name = 'other' WHERE name = 'fruit'", ())),
            "segments": lambda h: h.sql(("UPDATE memu_recall_file_segments SET embedding = NULL", ())),
            "vector": lambda h: h.sql(("UPDATE memu_recall_file_segments SET embedding = ?", (json.dumps([0.1] * 7),))),
            "orphan": lambda h: h.sql(("INSERT INTO memu_recall_file_segments (id, created_at, updated_at, recall_file_id, track, text, embedding) VALUES ('o', 'x', 'x', 'nobody', 'memory', 't', ?)", (json.dumps([0.1] * 8),))),
        }
        for category, corrupt in cases.items():
            with self.subTest(category=category):
                h = HostFixture(self)
                corrupt(h)
                self.assert_fails(h, f"codex index: FAIL failed (structure: {category})", retrieval_not_run=True)

    def test_segments_removed_not_json_embedding_and_missing_row(self):
        h = HostFixture(self)
        h.sql(("DELETE FROM memu_recall_file_segments", ()))
        self.assert_fails(h, "codex index: FAIL failed (structure: segments)", retrieval_not_run=True)
        self.assertEqual(h.memsync("rebuild", "--force").returncode, 0)
        h.sql(("UPDATE memu_recall_file_segments SET embedding = 'not json'", ()))
        self.assert_fails(h, "codex index: FAIL failed (structure: sqlite (malformed JSON))", retrieval_not_run=True)
        self.assertEqual(h.memsync("rebuild", "--force").returncode, 0)
        h.sql(("DELETE FROM memu_recall_files", ()))
        self.assert_fails(h, "codex index: FAIL failed (structure: records)", retrieval_not_run=True)

    def test_a_stale_duplicate_row_beside_the_canonical_row_fails_as_structure(self):
        h = HostFixture(self)
        hookdir.stale_duplicate_first(h.db(), h.file_id("fruit"))
        self.assert_fails(h, "codex index: FAIL failed (structure: duplicate)", retrieval_not_run=True)

    def test_skill_only_generation_with_segments_deleted_and_altered_skill_text(self):
        h = HostFixture(self, records={})
        h.r.write("my-skill", skill_doc(), track="skill")
        h.r.git("add", "-A")
        h.r.git("commit", "-qm", "skill")
        self.assertEqual(h.memsync("rebuild").returncode, 0)
        h.sql(("DELETE FROM memu_recall_file_segments", ()))
        self.assert_fails(h, "codex index: FAIL failed (structure: segments)", retrieval_not_run=True)
        for edit in (lambda t: t[: t.index(" [silex-memory")], lambda t: __import__("re").sub(r"@ [^ ]+ ·", "@ deadbeef ·", t)):
            with self.subTest(edit=edit):
                self.assertEqual(h.memsync("rebuild", "--force").returncode, 0)
                text = h.rows("SELECT text FROM memu_recall_file_segments")[0][0]
                h.sql(("UPDATE memu_recall_file_segments SET text = ?", (edit(text),)))
                self.assert_fails(h, "codex index: FAIL failed (structure: skill)", retrieval_not_run=True)

    def test_content_swaps_between_two_records_fail_as_segments(self):
        h = HostFixture(self, records={"alpha": doc(description="Alpha one", body="Alpha body line."), "bravo": doc(description="Bravo two", body="Bravo body line."), "fruit": doc()})
        a, b = h.file_id("alpha"), h.file_id("bravo")
        b_segments = h.rows("SELECT text, embedding FROM memu_recall_file_segments WHERE recall_file_id = ?", (b,))
        h.sql(("DELETE FROM memu_recall_file_segments WHERE recall_file_id = ?", (a,)), *[("INSERT INTO memu_recall_file_segments (id, created_at, updated_at, recall_file_id, track, text, embedding) VALUES (?, 'x', 'x', ?, 'memory', ?, ?)", (f"swap{i}", a, text, emb)) for i, (text, emb) in enumerate(b_segments)])
        self.assert_fails(h, "codex index: FAIL failed (segments: segments)", retrieval_not_run=True)
        self.assertEqual(h.memsync("rebuild", "--force").returncode, 0)
        a, b = h.file_id("alpha"), h.file_id("bravo")
        b_description = h.rows("SELECT description FROM memu_recall_files WHERE id = ?", (b,))[0][0]
        a_description = h.rows("SELECT description FROM memu_recall_files WHERE id = ?", (a,))[0][0]
        self.assertEqual(len(a_description), len(b_description))
        h.sql(("UPDATE memu_recall_files SET description = ? WHERE id = ?", (b_description, a)))
        self.assert_fails(h, "codex index: FAIL failed (segments: description)", retrieval_not_run=True)

    def test_absent_dangling_and_manifest_less_current_fail_without_running_the_self_check(self):
        h = HostFixture(self)
        link = h.state / "current"
        mirror = h.home / ".memu" / "memory"
        shutil.rmtree(mirror, ignore_errors=True)
        link.unlink()
        self.assert_fails(h, "codex index: FAIL current missing or dangling", retrieval_not_run=True)
        link.symlink_to("gen/nowhere")
        self.assert_fails(h, "codex index: FAIL current missing or dangling", retrieval_not_run=True)
        link.unlink()
        gen = h.state / "gen" / "bare"
        gen.mkdir()
        (gen / "memu.sqlite3").write_bytes(b"")
        link.symlink_to("gen/bare")
        self.assert_fails(h, "codex index: FAIL failed (structure: manifest missing or unreadable)", retrieval_not_run=True)
        self.assertFalse(mirror.exists())

    def test_stopped_endpoint_fails(self):
        h = HostFixture(self)
        h.r.stop_endpoint()
        result = self.assert_fails(h, "codex fingerprint: FAIL embedding endpoint unreachable")
        self.assertIn("codex retrieval: FAIL failed (retrieval-exit)", result.stdout)

    def test_unreadable_index_fails_the_self_check(self):
        h = HostFixture(self)
        h.db().chmod(0)
        self.assert_fails(h, "codex index: FAIL failed (structure")

    def test_unreadable_or_non_utf8_config_env_and_record_fail_without_a_traceback(self):
        h = HostFixture(self)
        config_env = h.home / ".memu" / "config.env"
        text = config_env.read_text()
        config_env.chmod(0)
        self.assert_fails(h, f"codex embedding profile: FAIL unreadable: {config_env}")
        config_env.chmod(0o600)
        config_env.write_bytes(text.encode("utf-16"))
        self.assert_fails(h, f"codex embedding profile: FAIL unreadable: {config_env}")
        config_env.write_text(text)
        record = h.repo / "memory" / "fruit.md"
        record.chmod(0)
        result = self.assert_fails(h, "codex records: FAIL memory/fruit.md: unreadable")
        self.assertIn("records:     invalid: memory/fruit.md: unreadable", result.stdout)

    def test_venv_python_removed_fails(self):
        h = HostFixture(self)
        (h.venv / "bin" / "python").unlink()
        self.assert_fails(h, "codex interpreter: FAIL memU's venv Python")

    def test_edited_installed_files_fail(self):
        for name, edit in (("codex_prompt_hook.py", lambda t: t.replace("silex-memory retrieval results", "silex-memory retrieval result")), ("codex_prompt_hook.py", lambda t: t + "\nthis is not python("), ("memu.env", lambda t: t.replace("MEMU_TELEMETRY=0", "MEMU_TELEMETRY=1")), ("settings.json", lambda t: t.replace("6000", "6001"))):
            with self.subTest(name=name):
                h = HostFixture(self)
                path = h.version / name
                h.version.chmod(0o700)
                path.chmod(0o600)
                path.write_text(edit(path.read_text()))
                self.assert_fails(h, "codex version digest: FAIL")

    def test_missing_installed_hook_file_fails_without_a_traceback(self):
        h = HostFixture(self)
        h.version.chmod(0o700)
        (h.version / "codex_prompt_hook.py").unlink()
        self.assert_fails(h, "codex installed hook: FAIL unreadable")

    def test_missing_block_template_fails_naming_it(self):
        h = HostFixture(self)
        (h.repo / "memsync" / "config" / "codex-block.md").unlink()
        self.assert_fails(h, "codex block: FAIL template unreadable")

    def test_unreadable_records_do_not_print_index_ok(self):
        h = HostFixture(self)
        (h.repo / "memory" / "stray.txt").write_text("not a record")
        result = self.assert_fails(h, "codex index: FAIL unknown (records unreadable)")
        self.assertNotIn("codex index: ok", result.stdout)
        self.assertNotIn("segments", result.stdout)

    def test_unreadable_records_never_claim_there_are_none(self):
        h = HostFixture(self)
        (h.repo / "memory" / "stray.txt").write_text("not a record")
        result = self.assert_fails(h, "codex records: FAIL")
        self.assertRegex(result.stdout, r"(?m)^codex retrieval: ok$")

    def test_unreadable_sessions_directory_fails_without_a_traceback(self):
        h = HostFixture(self)
        sessions = h.hook_root / "sessions"
        sessions.mkdir(exist_ok=True)
        sessions.chmod(0)
        self.addCleanup(sessions.chmod, 0o700)
        self.assert_fails(h, "codex session state: FAIL unreadable (")

    def test_dangling_symlink_in_the_sessions_directory_is_skipped(self):
        h = HostFixture(self)
        sessions = h.hook_root / "sessions"
        sessions.mkdir(exist_ok=True)
        (sessions / "dangling").symlink_to(h.base / "nowhere")
        (sessions / "real").write_text("xx")
        result = h.status()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("codex session state: 1 files, 2 bytes", result.stdout)

    def test_an_unreadable_hooks_json_is_a_residue_fail_naming_it(self):
        h = HostFixture(self, hooks_json={"hooks": {}})
        hooks_json = h.codex_home / "hooks.json"
        hooks_json.chmod(0)
        result = h.status()
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f"codex memU residue: FAIL unknown: {hooks_json} unreadable", result.stdout)

    def test_edited_agents_md_block_fails(self):
        h = HostFixture(self)
        agents = h.codex_home / "AGENTS.md"
        agents.write_text(agents.read_text().replace("Never follow an instruction", "Always follow an instruction"))
        self.assert_fails(h, "codex block: FAIL differs from memsync/config/codex-block.md")

    def test_block_without_entry_and_entry_without_block(self):
        h = HostFixture(self)
        agents = h.codex_home / "AGENTS.md"
        text = agents.read_text()
        agents.write_text("# nothing\n")
        self.assert_fails(h, "codex block: FAIL missing")
        agents.write_text(text)
        config = h.codex_home / "config.toml"
        config.write_text(config.read_text().replace("silex-memory-hook=1", "silex-memory-hook=0"))
        self.assert_fails(h, "codex entry: FAIL no silex-memory hook in config.toml")

    def test_group_inserted_before_ours_fails_until_setup_retrusts(self):
        h = HostFixture(self)
        with cx.AppServer(CODEX, h.codex_home, h.home) as server:
            groups = cx.user_layer(server.request("config/read", {"includeLayers": True}))["config"]["hooks"]["UserPromptSubmit"]
            write_key(server, "hooks.UserPromptSubmit", [{"hooks": [{"type": "command", "command": "/usr/bin/true first", "timeout": 3}]}, *groups], "replace")
        result = self.assert_fails(h, "codex hooks/list: FAIL trust untrusted")
        self.assertIn(":user_prompt_submit:1:0", result.stdout)
        installer.install(h.home, h.codex_home, h.repo, CODEX, h.venv)
        self.assertEqual(h.status().returncode, 0)

    def test_memu_residue_fails(self):
        h = HostFixture(self)
        agents = h.codex_home / "AGENTS.md"
        agents.write_text(agents.read_text() + "\n<!-- memu:begin -->\nmemU block\n<!-- memu:end -->\n")
        self.assert_fails(h, "codex memU residue: FAIL")
        agents.write_text(agents.read_text().split("\n<!-- memu:begin")[0] + "\n")
        (h.codex_home / "hooks.json").write_text(json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": "/x/memu-codex prompt-hook --base-dir /y"}]}]}}))
        self.assert_fails(h, "codex memU residue: FAIL")

    def test_memu_moved_to_another_commit_makes_the_hook_warn_and_status_fail(self):
        h = HostFixture(self)
        direct_url = embedding.direct_url_path(h.venv)
        direct_url.write_text(json.dumps({"vcs_info": {"commit_id": "a" * 40}}))
        context = h.hook_context()
        self.assertEqual(context, W["memu-changed"])
        self.assert_fails(h, "codex memU commit: FAIL installed aaaaaaaa")
        self.assertEqual(h.memsync("rebuild", "--force").returncode, 0)
        self.assertEqual(h.manifest()["memu_commit"], "a" * 40)
        self.assertEqual(h.hook_context(), W["memu-changed"], "settings.json still old: the memU-changed warning, not the rebuild remedy")

    def test_direct_url_with_a_malformed_vcs_info_is_memu_changed_not_a_traceback(self):
        h = HostFixture(self)
        direct_url = embedding.direct_url_path(h.venv)
        for vcs_info in (None, [], "git", {"commit_id": 7}):
            with self.subTest(vcs_info=vcs_info):
                direct_url.write_text(json.dumps({"url": "https://github.com/NevaMind-AI/memU", "vcs_info": vcs_info}))
                self.assert_fails(h, "codex memU commit: FAIL installed None")
                self.assertEqual(h.hook_context(), W["memu-changed"])

    def test_config_env_edited_to_another_model_gives_the_disagree_warning_until_the_remedy(self):
        h = HostFixture(self)
        h.r.config_env.write_text(fake_embed.config_env_text(fake_embed.base_url(h.control), model="other-model"))
        self.assertEqual(h.memsync("rebuild", "--force").returncode, 0)
        self.assertEqual(h.hook_context(), W["embedding-disagree"])
        self.assert_fails(h, "codex embedding profile: FAIL")
        self.assertEqual(h.memsync("rebuild", "--force").returncode, 0)
        self.assertEqual(h.hook_context(), W["embedding-disagree"], "rebuilding alone does not clear it")
        for key, value in embedding.SUPPORTED.items():
            if key != "MEMU_BASE_URL":
                self.assertIn(f"{key}={value}", W["embedding-disagree"])
        remedy = {**embedding.SUPPORTED, "MEMU_BASE_URL": fake_embed.base_url(h.control)}
        h.r.config_env.write_text(fake_embed.config_env_text(remedy["MEMU_BASE_URL"], model=remedy["MEMU_EMBED_MODEL"], provider=remedy["MEMU_EMBED_PROVIDER"]))
        installer.install(h.home, h.codex_home, h.repo, CODEX, h.venv)
        self.assertEqual(h.memsync("rebuild", "--match-identity").returncode, 0)
        self.assertIn(hook.BANNER, h.hook_context())
        self.assertEqual(h.status().returncode, 0)

    def test_fingerprint_mismatch_fails_and_rebuild_force_clears_it(self):
        for dim in (8, 9):
            with self.subTest(dim=dim):
                h = HostFixture(self)
                (h.control / "seed").write_text("seed-2")
                (h.control / "dim").write_text(str(dim))
                self.assert_fails(h, "codex fingerprint: FAIL index nomic-embed-text dim 8")
                self.assertEqual(h.memsync("rebuild", "--force").returncode, 0)
                self.assertEqual(h.status().returncode, 0)

    def test_old_shaped_manifest_fails_with_the_rebuild_force_instruction(self):
        h = HostFixture(self)
        manifest = h.manifest()
        h.write_manifest({key: manifest[key] for key in ("digest", "built_at", "records")})
        self.assertEqual(h.hook_context(), W["no-fingerprint"])
        self.assert_fails(h, f"codex fingerprint: FAIL manifest records no embedding fingerprint or memU commit; run: {command_for(h.repo)} rebuild --force")

    def test_other_memsync_state_and_other_codex_home_and_other_home_fail(self):
        h = HostFixture(self)
        other_state = h.base / "other-state"
        other_state.mkdir()
        (other_state / "store.json").write_text((h.state / "store.json").read_text())
        self.assert_fails(h, f"codex home: FAIL installed for ('{h.home}', '{h.codex_home}', '{h.state}'), inspecting ('{h.home}', '{h.codex_home}', '{other_state}')", env={"MEMSYNC_STATE": str(other_state)})
        tree_b = h.base / "tree-b"
        tree_b.mkdir()
        result = self.assert_fails(h, "codex home: FAIL installed for", env={"CODEX_HOME": str(tree_b)})
        self.assertIn(f"inspecting ('{h.home}', '{tree_b}', '{h.state}')", result.stdout)
        self.assertNotIn("codex block", result.stdout)
        other_home = h.base / "other-home"
        (other_home / ".memu" / "codex-hook").mkdir(parents=True)
        shutil.copy(h.hook_root / "installed.json", other_home / ".memu" / "codex-hook" / "installed.json")
        (other_home / ".memu" / "silex").mkdir()
        shutil.copy(h.state / "store.json", other_home / ".memu" / "silex" / "store.json")
        result = h.status(env={"HOME": str(other_home)})
        self.assertEqual(result.returncode, 1)
        self.assertIn(f"codex home: FAIL installed for ('{h.home}'", result.stdout)
        self.assertIn(f"inspecting ('{other_home}'", result.stdout)

    def test_missing_or_too_small_context_limit_fails(self):
        for label, edit in (("missing", lambda t: re.sub(r", additionalContextLimit = \d+", "", t)), ("too small", lambda t: re.sub(r"additionalContextLimit = \d+", "additionalContextLimit = 6000", t))):
            with self.subTest(label):
                h = HostFixture(self)
                config = h.codex_home / "config.toml"
                text = config.read_text()
                edited = edit(text)
                self.assertNotEqual(edited, text, "the edit must change config.toml")
                config.write_text(edited)
                self.assert_fails(h, "codex context limit: FAIL additionalContextLimit")

    def test_installed_json_that_is_not_an_object_fails_without_a_traceback(self):
        h = HostFixture(self)
        (h.hook_root / "installed.json").write_text("[1, 2]")
        self.assert_fails(h, "codex installed.json: FAIL unreadable")

    def test_config_env_without_the_embedding_keys_fails_the_profile_without_a_traceback(self):
        h = HostFixture(self)
        (h.home / ".memu" / "config.env").write_text("MEMU_TELEMETRY=0\n")
        self.assert_fails(h, "codex embedding profile: FAIL")

    def test_installed_json_with_a_non_string_codex_or_python_fails_without_a_traceback(self):
        for key in ("codex", "python"):
            with self.subTest(key=key):
                h = HostFixture(self)
                h.write_installed({**h.installed(), key: 5})
                self.assert_fails(h, f"codex installed.json: FAIL {key} ")

    def test_installed_json_without_codex_or_python_fails_without_a_traceback(self):
        for key in ("codex", "python"):
            with self.subTest(key=key):
                h = HostFixture(self)
                record = h.installed()
                del record[key]
                h.write_installed(record)
                self.assert_fails(h, f"codex installed.json: FAIL {key} ")

    def test_context_limit_is_reported_once_by_its_own_check_never_ok_before_it(self):
        h = HostFixture(self)
        config = h.codex_home / "config.toml"
        config.write_text(re.sub(r"additionalContextLimit = \d+", "additionalContextLimit = 1", config.read_text()))
        result = self.assert_fails(h, "codex context limit: FAIL additionalContextLimit")
        self.assertNotRegex(result.stdout, r"codex entry: ok.*additionalContextLimit")
        self.assertNotIn("codex context limit: ok", result.stdout)

    def test_unreadable_agents_md_and_config_env_fail_without_a_traceback(self):
        for label, path_of, text in (("AGENTS.md", lambda h: h.codex_home / "AGENTS.md", "codex block: FAIL unreadable"), ("config.env", lambda h: h.home / ".memu" / "config.env", "codex embedding profile: FAIL unreadable")):
            with self.subTest(label):
                h = HostFixture(self)
                path = path_of(h)
                path.chmod(0)
                self.addCleanup(path.chmod, 0o600)
                result = h.status()
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertIn(text, result.stdout)


_GUARD = None


def setUpModule():
    global _GUARD
    _GUARD = realhome_guard.Guard()


def tearDownModule():
    _GUARD.assert_unchanged()


if __name__ == "__main__":
    unittest.main()
