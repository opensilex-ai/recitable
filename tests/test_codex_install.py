"""The Codex hook installer against the real `codex app-server` on temporary homes, and the AGENTS.md block writer."""

import fcntl
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import tomllib
import unittest
from unittest import mock
from pathlib import Path

import codexfix
import realhome_guard
import hookdir
from codexfix import CODEX, ORCA_HOOKS_JSON, CodexFixture, user_version, write_key
from hookdir import hook, installer
from memsync import codex as cx

ROOT = Path(__file__).resolve().parents[1]
INSTALL_BLOCK = hookdir.load_module("install_block", ROOT / "memsync" / "bin" / "install_block.py")
REAL_SHAPED = """model = "gpt-6.1-sol"
model_reasoning_effort = "high"
approvals_reviewer = "user"
notify = ["/usr/bin/true", "notify"]

[features]
hooks = true
multi_agent = true

[shell_environment_policy]
inherit = "all"

[shell_environment_policy.set]
LANG = "en_US.UTF-8"

[tui]
notifications = true

[mcp_servers.example]
command = "/usr/local/bin/example"
args = ["mcp"]
enabled = true

[projects."/Users/someone/workplace/alpha"]
trust_level = "trusted"

[projects."/Users/someone/workplace/beta"]
trust_level = "trusted"

[hooks.state."/Users/someone/.codex/hooks.json:user_prompt_submit:0:0"]
trusted_hash = "sha256:aaaa"

[hooks.state."/Users/someone/.codex/hooks.json:pre_tool_use:0:0"]
trusted_hash = "sha256:bbbb"
"""
STALLED_SERVER = """import json, os, sys, time
open(@PIDFILE@, "w").write(str(os.getpid()))
big = {"hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": "/usr/bin/true " + "x" * 1048576}]}]}}
for line in sys.stdin:
    message = json.loads(line)
    if "id" not in message:
        continue
    result = {"layers": [{"name": {"type": "user"}, "version": "v1", "config": big}], "origins": {}} if message["method"] == "config/read" else {}
    sys.stdout.write(json.dumps({"id": message["id"], "result": result}) + "\\n")
    sys.stdout.flush()
    if message["method"] == "config/read":
        time.sleep(120)
"""
FLOOD_SERVER = """import json, os, select, sys, time
open(@PIDFILE@, "w").write(str(os.getpid()))
out = sys.stdout.buffer
for line in sys.stdin:
    message = json.loads(line)
    if "id" not in message:
        continue
    if message["method"] == "initialize":
        out.write((json.dumps({"id": message["id"], "result": {}}) + "\\n").encode())
        out.flush()
        continue
    burst = (json.dumps({"method": "codex/event", "params": {}}) + "\\n" + json.dumps({"id": message["id"] + 1000, "result": {}}) + "\\n").encode() * 512
    stop = time.monotonic() + @FLOOD_SECONDS@
    while time.monotonic() < stop and not select.select([sys.stdin], [], [], 0)[0]:
        out.write(burst)
    out.flush()
    time.sleep(120)
"""


def real_codex_available():
    return shutil.which("codex") is not None


@unittest.skipUnless(real_codex_available(), "codex is not installed")
class InstallTest(unittest.TestCase):
    def test_install_writes_one_user_group_trusts_it_and_a_second_run_changes_nothing(self):
        f = CodexFixture(self, hooks_json=ORCA_HOOKS_JSON)
        before_hooks_json = (f.codex_home / "hooks.json").read_bytes()
        reached = []
        record = f.install(checkpoint=reached.append)
        self.assertEqual(reached, ["built", "read-entry", "backed-up", "written-entry", "listed", "read-trust", "written-trust", "verified", "installed"])
        groups = f.config()["hooks"]["UserPromptSubmit"]
        self.assertEqual(len(groups), 1)
        entry = groups[0]["hooks"][0]
        version = Path(record["version_dir"])
        self.assertEqual(entry["command"], f"{f.venv}/bin/python -I {version}/codex_prompt_hook.py silex-memory-hook=1")
        self.assertEqual((entry["type"], entry["timeout"], entry["statusMessage"]), ("command", 10, "Retrieving silex-memory"))
        installed_hook = hookdir.load_module("installed_hook", version / "codex_prompt_hook.py")
        self.assertEqual(entry["additionalContextLimit"], 6000 + installed_hook.warning_allowance() + 512)
        self.assertEqual(entry["additionalContextLimit"] * 4, 4 * (6000 + installed_hook.warning_allowance()) + 2048)
        self.assertNotIn("async", entry)
        ours = f.ours()
        self.assertEqual(len(ours), 1)
        self.assertEqual((ours[0]["source"], ours[0]["async"], ours[0]["trustStatus"]), ("user", False, "trusted"))
        self.assertEqual(f.config()["hooks"]["state"][ours[0]["key"]]["trusted_hash"], ours[0]["currentHash"])
        self.assertEqual(record["repo"], str(ROOT))
        self.assertEqual(f.installed()["version_dir"], str(version))
        self.assertEqual(f.installed()["trust_key"], ours[0]["key"])
        self.assertTrue(hook.files_match(version))
        self.assertEqual(oct(version.stat().st_mode & 0o777), "0o500")
        self.assertEqual((f.codex_home / "hooks.json").read_bytes(), before_hooks_json)
        others = [h for h in f.hooks_list() if not cx.is_ours(h.get("command"))]
        self.assertEqual(len(others), 1)
        self.assertEqual((others[0]["command"], others[0]["source"], others[0]["trustStatus"]), ("/usr/bin/true orca-shaped-entry", "user", "untrusted"))
        self.assertTrue(others[0]["key"].startswith(str(f.codex_home / "hooks.json")))
        parsed = f.config()
        f.install()
        self.assertEqual(f.config(), parsed)
        self.assertEqual(f.versions(), [version])
        self.assertEqual(len(f.ours()), 1)

    def test_another_user_group_is_kept_and_a_group_before_ours_changes_the_key(self):
        f = CodexFixture(self, config_toml='[hooks]\nUserPromptSubmit = [{ hooks = [{ type = "command", command = "/usr/bin/true other", timeout = 3 }] }]\n')
        f.install()
        groups = f.config()["hooks"]["UserPromptSubmit"]
        self.assertEqual([g["hooks"][0]["command"] for g in groups][0], "/usr/bin/true other")
        self.assertTrue(cx.is_ours(groups[1]["hooks"][0]["command"]))
        ours = f.ours()[0]
        self.assertTrue(ours["key"].endswith(":user_prompt_submit:1:0"))
        self.assertEqual(ours["trustStatus"], "trusted")

    def test_a_group_holding_our_entry_and_another_hook_is_refused_and_nothing_changes(self):
        shared = '[hooks]\nUserPromptSubmit = [{ hooks = [{ type = "command", command = "/usr/bin/true other-tool", timeout = 3 }, { type = "command", command = "/usr/bin/python3 -I /old/v-0/codex_prompt_hook.py silex-memory-hook=1", timeout = 10 }] }]\n'
        f = CodexFixture(self, config_toml=shared)
        before = f.files()
        with self.assertRaises(installer.InstallError) as caught:
            f.install()
        self.assertIn("group 0", str(caught.exception))
        self.assertIn("/usr/bin/true other-tool", str(caught.exception))
        self.assertEqual(f.files(), before)
        self.assertFalse((f.hook_root / "installed.json").exists())
        self.assertEqual(sorted(f.codex_home.glob("config.toml.silex-memory.*.bak")), [])

    def test_layer_decision_names_a_foreign_layer(self):
        read = {
            "layers": [{"name": {"type": "user", "file": "/u/config.toml", "profile": None}, "version": "sha256:1", "config": {}}],
            "origins": {"hooks.UserPromptSubmit.0.hooks.0.command": {"name": {"type": "system", "file": "/etc/codex/config.toml"}, "version": "sha256:2"}},
        }
        with self.assertRaises(installer.InstallError) as caught:
            installer.layer_decision(read)
        self.assertIn("system (/etc/codex/config.toml)", str(caught.exception))
        self.assertEqual(installer.layer_decision({"layers": read["layers"], "origins": {}}), ("sha256:1", []))

    def test_conflict_between_read_and_write_is_retried_and_the_other_change_is_kept(self):
        f = CodexFixture(self)
        seen = []

        def checkpoint(name):
            seen.append(name)
            if name == "read-entry" and seen.count("read-entry") == 1:
                with f.app_server() as other:
                    write_key(other, "model_reasoning_effort", "high")

        f.install(checkpoint=checkpoint)
        self.assertIn("conflict", seen)
        self.assertEqual(seen.count("read-entry"), 2)
        self.assertEqual(f.config()["model_reasoning_effort"], "high")
        self.assertEqual(f.ours()[0]["trustStatus"], "trusted")

    def test_lost_entry_after_the_entry_write_is_detected(self):
        f = CodexFixture(self)

        def checkpoint(name):
            if name == "written-entry":
                with f.app_server() as other:
                    write_key(other, "hooks.UserPromptSubmit", [], "replace")

        with self.assertRaises(installer.InstallError) as caught:
            f.install(checkpoint=checkpoint)
        self.assertIn("lost key: hooks.UserPromptSubmit", str(caught.exception))
        self.assertFalse((f.hook_root / "installed.json").exists())

    def test_lost_trust_entry_after_the_trust_write_is_detected(self):
        f = CodexFixture(self)

        def checkpoint(name):
            if name == "written-trust":
                with f.app_server() as other:
                    write_key(other, "hooks.state", {}, "replace")

        with self.assertRaises(installer.InstallError) as caught:
            f.install(checkpoint=checkpoint)
        self.assertIn("lost key: hooks.state.", str(caught.exception))

    def test_real_shaped_config_keeps_every_key_and_trust_entry(self):
        f = CodexFixture(self, config_toml=REAL_SHAPED)
        before = cx.flatten(tomllib.loads(REAL_SHAPED))
        f.install()
        after = cx.flatten(f.config())
        for key, value in before.items():
            self.assertEqual(after.get(key), value, key)
        self.assertEqual(len(f.config()["hooks"]["state"]), 3)
        backups = list(f.codex_home.glob("config.toml.silex-memory.*.bak"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(), REAL_SHAPED)
        self.assertEqual(oct(backups[0].stat().st_mode & 0o777), "0o600")

    def test_a_second_install_with_nothing_to_change_writes_no_new_backup_and_leaves_config_toml_untouched(self):
        f = CodexFixture(self, config_toml=REAL_SHAPED)
        f.install()
        backups = sorted(f.codex_home.glob("config.toml.silex-memory.*.bak"))
        self.assertEqual(len(backups), 1)
        config_bytes = (f.codex_home / "config.toml").read_bytes()
        f.install()
        self.assertEqual(sorted(f.codex_home.glob("config.toml.silex-memory.*.bak")), backups)
        self.assertEqual((f.codex_home / "config.toml").read_bytes(), config_bytes)

    def test_codex_home_without_config_installs_cleanly_and_writes_no_backup(self):
        f = CodexFixture(self, config_toml=None)
        f.install()
        self.assertEqual(list(f.codex_home.glob("*.bak")), [])
        self.assertEqual(f.ours()[0]["trustStatus"], "trusted")

    def test_two_installers_serialize_on_the_lock(self):
        f = CodexFixture(self)
        events = []
        lock = threading.Lock()
        first_built = threading.Event()

        def mark(label):
            def checkpoint(name):
                with lock:
                    events.append((label, name))
                if label == "A" and name == "built":
                    first_built.set()
                    time.sleep(1.0)

            return checkpoint

        a = threading.Thread(target=f.install, kwargs={"checkpoint": mark("A")})
        a.start()
        first_built.wait(30)
        b = threading.Thread(target=f.install, kwargs={"checkpoint": mark("B")})
        b.start()
        a.join(60)
        b.join(60)
        self.assertEqual(events.index(("B", "built")) > events.index(("A", "installed")), True, events)
        self.assertEqual(len(f.ours()), 1)

    def test_crash_after_each_step_matches_the_activation_table_and_a_rerun_converges(self):
        for point in ("built", "backed-up", "read-entry", "written-entry", "listed", "read-trust", "written-trust", "verified"):
            with self.subTest(point=point):
                f = CodexFixture(self, hooks_json=ORCA_HOOKS_JSON)
                reached = []

                def checkpoint(name, point=point, reached=reached):
                    reached.append(name)
                    if name == point:
                        raise RuntimeError(f"crash at {point}")

                with self.assertRaises(RuntimeError):
                    f.install(checkpoint=checkpoint)
                self.assertEqual(reached[-1], point)
                self.assertFalse((f.hook_root / "installed.json").exists())
                ours = f.ours()
                if point in ("built", "backed-up", "read-entry"):
                    self.assertEqual(ours, [], "nothing of ours on a first install")
                elif point in ("written-entry", "listed", "read-trust"):
                    self.assertEqual([h["trustStatus"] for h in ours], ["untrusted"], "the new command is untrusted (C5)")
                else:
                    self.assertEqual([h["trustStatus"] for h in ours], ["trusted"])
                self.assertEqual(len(f.versions()), 1)
                record = f.install()
                self.assertEqual(f.ours()[0]["trustStatus"], "trusted")
                self.assertEqual(len(f.config()["hooks"]["UserPromptSubmit"]), 1)
                self.assertEqual(f.installed()["version_dir"], record["version_dir"])
                self.assertEqual(len(f.versions()), 1)

    def test_c19_race_records_which_write_survives_and_that_the_loser_returned_ok(self):
        """Kept as a measurement: each round removes our group so the installer must write it, and both clients
        release their batchWrite on the same config version; no detection is asserted. The other client adds a new
        key in one kind of round and changes a preseeded key in the other."""
        f = CodexFixture(self)
        f.install()
        kinds = ("new-key", "existing-key")
        outcomes = {kind: {"theirs-lost": 0, "ours-lost": 0, "ours-lost-installer-ok": 0, "both-kept": 0, "conflict-reported": 0} for kind in kinds}
        for round_number in range(40):
            for kind in kinds:
                key = f"race_{kind.replace('-', '_')}_{round_number}"
                with f.app_server() as server:
                    write_key(server, "hooks.UserPromptSubmit", [], "replace")
                    if kind == "existing-key":
                        write_key(server, f"features.{key}", False)
                barrier = threading.Barrier(2)
                theirs = {}
                ours = []

                def other_writer():
                    with f.app_server() as other:
                        version = user_version(other)
                        barrier.wait(10)
                        theirs["issued"] = True
                        try:
                            theirs["result"] = other.request("config/batchWrite", {"edits": [{"keyPath": f"features.{key}", "value": True, "mergeStrategy": "upsert"}], "expectedVersion": version})
                        except cx.AppServerError as error:
                            theirs["error"] = error

                def checkpoint(name):
                    ours.append(name)
                    if name == "read-entry" and ours.count("read-entry") == 1:
                        barrier.wait(10)

                thread = threading.Thread(target=other_writer)
                thread.start()
                try:
                    f.install(checkpoint=checkpoint)
                    ours_ok = True
                except installer.InstallError:
                    ours_ok = False
                thread.join(30)
                first_read = ours.index("read-entry")
                self.assertEqual(ours[first_read + 1], "backed-up", f"our batchWrite was not issued in {kind} round {round_number}: {ours}")
                self.assertTrue(theirs.get("issued") and ("result" in theirs or "error" in theirs), f"their batchWrite did not return in {kind} round {round_number}")
                config = f.config()
                theirs_kept = config.get("features", {}).get(key) is True
                ours_kept = any(cx.is_ours(h["command"]) for g in config.get("hooks", {}).get("UserPromptSubmit", []) for h in g["hooks"])
                tally = outcomes[kind]
                if "conflict" in ours or "error" in theirs:
                    tally["conflict-reported"] += 1
                elif theirs_kept and ours_kept:
                    tally["both-kept"] += 1
                elif ours_kept:
                    tally["theirs-lost"] += 1
                    self.assertEqual(theirs["result"].get("status"), "ok", "the losing batchWrite did not return ok")
                else:
                    tally["ours-lost"] += 1
                    tally["ours-lost-installer-ok"] += ours_ok
            if all(o["theirs-lost"] and o["ours-lost"] for o in outcomes.values()):
                break
        print(f"\nC19 race outcomes over {round_number + 1} rounds of each kind: {outcomes}")
        missing = [kind for kind, o in outcomes.items() if not (o["theirs-lost"] and o["ours-lost"])]
        if missing:
            self.skipTest(f"inconclusive: both apply orders did not occur for {', '.join(missing)} in {round_number + 1} rounds: {outcomes}")


@unittest.skipUnless(real_codex_available(), "codex is not installed")
class GuardTest(unittest.TestCase):
    def assert_untouched(self, f, exception_text):
        before = f.files()
        with self.assertRaises(installer.InstallError) as caught:
            f.install()
        self.assertIn(exception_text, str(caught.exception))
        self.assertEqual(f.files(), before)
        self.assertFalse(f.hook_root.exists() and any(f.hook_root.iterdir()), list(f.hook_root.iterdir()) if f.hook_root.exists() else None)
        self.assertEqual(list(f.codex_home.glob("*.bak")), [])

    def test_hook_and_installer_share_one_safe_path_rule(self):
        self.assertEqual(hook.SAFE_PATH_RE.pattern, installer.SAFE_PATH_RE.pattern)
        self.assertEqual(hook.SAFE_PATH_RE.flags, installer.SAFE_PATH_RE.flags)

    def test_unsafe_characters_in_a_path_are_refused(self):
        for bad in ("with space", 'quo"te', "dol$lar", "semi;colon", "back`tick"):
            with self.subTest(bad=bad):
                f = CodexFixture(self, home_name=bad)
                self.assert_untouched(f, "paths may only contain")

    def test_missing_config_env_is_refused(self):
        f = CodexFixture(self, config_env="")
        self.assert_untouched(f, "config.env is missing")

    def test_unreadable_or_non_utf8_config_env_is_refused_naming_it(self):
        for kind in ("mode 000", "UTF-16"):
            with self.subTest(kind=kind):
                f = CodexFixture(self)
                if kind == "mode 000":
                    f.config_env.chmod(0)
                    self.addCleanup(f.config_env.chmod, 0o600)
                else:
                    f.config_env.write_bytes(f.config_env.read_text().encode("utf-16"))
                self.assert_untouched(f, str(f.config_env))

    def test_unsupported_embedding_settings_are_refused(self):
        import fake_embed

        for text, expected in (
            (fake_embed.config_env_text(""), "MEMU_BASE_URL is not set"),
            (fake_embed.config_env_text("https://api.openai.com/v1"), "not an http URL on localhost"),
            (fake_embed.config_env_text("http://[::1]:11434/v1"), "not an http URL on localhost"),
            (fake_embed.config_env_text("http://localhost:11434/v1").replace("MEMU_MEMORY_MODE=local", "MEMU_MEMORY_MODE=cloud"), "not local"),
            (fake_embed.config_env_text("http://localhost:11434/v1") + "MEMU_HTTP_PROXY=http://127.0.0.1:8080\n", "MEMU_HTTP_PROXY is set"),
        ):
            with self.subTest(expected=expected):
                self.assert_untouched(CodexFixture(self, config_env=text), expected)

    def test_memu_without_a_commit_is_refused(self):
        f = CodexFixture(self, commit=None)
        self.assert_untouched(f, "no direct_url.json with a vcs_info.commit_id")

    def test_cli_wrapper_refuses_codex_home_and_memsync_state_whatever_else_is_set(self):
        for name in ("CODEX_HOME", "MEMSYNC_STATE"):
            for args in ([], ["--find-codex"]):
                with self.subTest(name=name, args=args):
                    env = {**os.environ, name: "/tmp/x", "SILEX_MEMORY_ALLOW_CODEX_HOME": "1", "SILEX_MEMORY_SKIP_GUARDS": "1"}
                    proc = subprocess.run([sys.executable, str(ROOT / "memsync" / "bin" / "install_codex_hook.py"), *args], env=env, capture_output=True, text=True)
                    self.assertEqual(proc.returncode, 1)
                    self.assertEqual(proc.stdout, "")
                    self.assertIn(f"{name} is set", proc.stderr)

    def test_cli_wrapper_names_a_failing_uv_tool_dir(self):
        f = CodexFixture(self)
        fake_bin = f.base / "fake-bin"
        fake_bin.mkdir()
        (fake_bin / "uv").write_text("#!/bin/sh\necho 'uv: broken' >&2\nexit 2\n")
        (fake_bin / "uv").chmod(0o755)
        env = {k: v for k, v in os.environ.items() if k not in ("CODEX_HOME", "MEMSYNC_STATE")}
        env.update(HOME=str(f.home), PATH=f"{fake_bin}:/usr/bin:/bin")
        before = f.files()
        proc = subprocess.run([sys.executable, str(ROOT / "memsync" / "bin" / "install_codex_hook.py"), "--codex", CODEX], env=env, cwd=f.base, capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertIn("uv tool dir failed (exit 2): uv: broken", proc.stderr)
        self.assertEqual(f.files(), before)
        self.assertFalse(f.hook_root.exists())

    def test_uv_tool_dir_that_cannot_run_or_hangs_is_an_install_error(self):
        for failure in (subprocess.TimeoutExpired("uv", 30), OSError("no such file")):
            with self.subTest(failure=type(failure).__name__), mock.patch.object(installer.subprocess, "run", side_effect=failure):
                with self.assertRaises(installer.InstallError) as caught:
                    installer.uv_tool_venv()
                self.assertIn("cannot run uv tool dir", str(caught.exception))

    def test_app_server_that_never_answers_is_a_named_failure_that_releases_the_lock(self):
        f = CodexFixture(self)
        shim = f.base / "shims" / "codex"
        shim.parent.mkdir()
        shim.write_text(f'#!/bin/sh\nif [ "$1" = app-server ]; then sleep 30; fi\nexec {CODEX} "$@"\n')
        shim.chmod(0o755)
        started = time.monotonic()
        with self.assertRaises(cx.AppServerError) as caught:
            installer.install(f.home, f.codex_home, f.repo, str(shim), f.venv)
        self.assertIn("no answer within 10 s", str(caught.exception))
        self.assertLess(time.monotonic() - started, 20)
        self.assertFalse((f.hook_root / "installed.json").exists())
        self.assertEqual(len(f.versions()), 1, "the version directory from step 1 stays")
        self.assertEqual(f.ours(), [], "nothing was written to config.toml")
        f.install()
        self.assertEqual(f.ours()[0]["trustStatus"], "trusted")

    def test_app_server_that_stops_reading_fails_a_request_larger_than_the_pipe_within_the_deadline(self):
        f = CodexFixture(self)
        pidfile = f.base / "server.pid"
        shim = f.base / "shims" / "codex"
        shim.parent.mkdir()
        shim.write_text(f"#!{sys.executable}\n" + STALLED_SERVER.replace("@PIDFILE@", repr(str(pidfile))))
        shim.chmod(0o755)
        outcome = {}

        def install():
            try:
                installer.install(f.home, f.codex_home, f.repo, str(shim), f.venv)
            except BaseException as error:
                outcome["error"] = error

        def kill_server():
            try:
                os.kill(int(pidfile.read_text()), 9)
            except (OSError, ValueError):
                pass

        self.addCleanup(kill_server)
        started = time.monotonic()
        worker = threading.Thread(target=install, daemon=True)
        worker.start()
        worker.join(30)
        self.assertFalse(worker.is_alive(), "install still blocked 30 s after the app-server stopped reading")
        self.assertLess(time.monotonic() - started, 20)
        self.assertIsInstance(outcome.get("error"), installer.InstallError)
        self.assertIn("no answer within 10 s", str(outcome["error"]))
        with open(f.state / "codex-install.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with self.assertRaises(ProcessLookupError, msg="the stalled app-server outlived the failed install"):
            os.kill(int(pidfile.read_text()), 0)

    def test_a_flood_of_notifications_and_mismatched_ids_does_not_extend_the_deadline(self):
        f = CodexFixture(self)
        deadline, flood_seconds = 0.5, 6
        pidfile = f.base / "server.pid"
        shim = f.base / "shims" / "codex"
        shim.parent.mkdir()
        shim.write_text(f"#!{sys.executable}\n" + FLOOD_SERVER.replace("@PIDFILE@", repr(str(pidfile))).replace("@FLOOD_SECONDS@", str(flood_seconds)))
        shim.chmod(0o755)

        class ShortDeadline(cx.AppServer):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, deadline=deadline, **kwargs)

        def kill_server():
            try:
                os.kill(int(pidfile.read_text()), 9)
            except (OSError, ValueError):
                pass

        self.addCleanup(kill_server)
        outcome = {}

        def install():
            started = time.monotonic()
            try:
                installer.install(f.home, f.codex_home, f.repo, str(shim), f.venv)
            except BaseException as error:
                outcome["error"] = error
            outcome["seconds"] = time.monotonic() - started

        with mock.patch.object(cx, "AppServer", ShortDeadline):
            worker = threading.Thread(target=install, daemon=True)
            worker.start()
            worker.join(60)
        self.assertFalse(worker.is_alive(), "install still running 60 s into the flood")
        self.assertLess(outcome["seconds"], deadline + cx.CLOSE_GRACE + 1.5, f"the flood held the request open for {outcome['seconds']:.1f} s")
        self.assertIsInstance(outcome.get("error"), (installer.InstallError, cx.AppServerError))
        self.assertIn("config/read: no answer within 0.5 s", str(outcome["error"]))
        with open(f.state / "codex-install.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with self.assertRaises(ProcessLookupError, msg="the flooding app-server outlived the failed install"):
            os.kill(int(pidfile.read_text()), 0)

    def test_app_server_closes_its_child_when_initialize_fails(self):
        f = CodexFixture(self)
        pidfile = f.base / "child.pid"
        shim = f.base / "shims" / "codex"
        shim.parent.mkdir()
        shim.write_text(f'#!/bin/sh\necho $$ > {pidfile}\nexec sleep 60\n')
        shim.chmod(0o755)
        with self.assertRaises(cx.AppServerError):
            cx.AppServer(str(shim), f.codex_home, f.home, deadline=1)
        pid = int(pidfile.read_text())
        deadline = time.monotonic() + 10
        alive = True
        while alive and time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
                time.sleep(0.1)
            except ProcessLookupError:
                alive = False
        self.assertFalse(alive, f"app-server child {pid} outlived the failed initialize")

    def bad_codex(self, f):
        shim = f.base / "shims" / "codex"
        shim.parent.mkdir()
        shim.write_text("#!/nonexistent/interpreter\n")
        shim.chmod(0o755)
        return shim

    def test_codex_that_cannot_exec_is_an_install_error_naming_it(self):
        f = CodexFixture(self)
        shim = self.bad_codex(f)
        with self.assertRaises(installer.InstallError) as caught:
            installer.install(f.home, f.codex_home, f.repo, str(shim), f.venv)
        self.assertIn(str(shim), str(caught.exception))
        self.assertFalse((f.hook_root / "installed.json").exists())

    def test_cli_wrapper_reports_a_codex_that_cannot_exec_without_a_traceback(self):
        f = CodexFixture(self)
        shim = self.bad_codex(f)
        env = {k: v for k, v in os.environ.items() if k not in ("CODEX_HOME", "MEMSYNC_STATE")}
        proc = subprocess.run([sys.executable, str(ROOT / "memsync" / "bin" / "install_codex_hook.py"), "--codex", str(shim), "--venv", str(f.venv)], env={**env, "HOME": str(f.home)}, capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertIn(str(shim), proc.stderr)

    def test_python_version_probe_that_cannot_run_is_an_install_error(self):
        for failure in (subprocess.TimeoutExpired("python", 30), OSError("exec format error")):
            with self.subTest(failure=type(failure).__name__), mock.patch.object(installer.subprocess, "run", side_effect=failure):
                with self.assertRaises(installer.InstallError) as caught:
                    installer.python_version("/venv/bin/python")
                self.assertIn("cannot run /venv/bin/python", str(caught.exception))

    def test_verification_diff_ignores_an_emptied_container_that_gained_children_and_reports_lost_leaves(self):
        before = {"tui": "{}", "mcp.a": '"x"', "mcp.b": '"y"', "empty": "{}", "gone": "1"}
        after = {"tui.notifications": "true", "mcp.a": '"x"', "empty": "{}"}
        self.assertEqual(installer.changed_keys(before, after, ()), ["mcp.b", "gone"])

    def test_find_codex_prints_a_path(self):
        proc = subprocess.run([sys.executable, str(ROOT / "memsync" / "bin" / "install_codex_hook.py"), "--find-codex"], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0)
        self.assertTrue(os.access(proc.stdout.strip(), os.X_OK))


class LayoutTest(unittest.TestCase):
    def test_production_settings_carry_no_test_only_key(self):
        layout = installer.Layout(Path("/h"), Path("/h/.codex"), Path("/r"), "/usr/bin/true", Path("/v"))
        settings = layout.settings(Path("/v/direct_url.json"), "c" * 40)
        self.assertEqual(set(settings) & set(hook.TEST_ONLY_KEYS), set())
        parsed = hook.parse_settings(settings)
        self.assertEqual((parsed.sync_dir, parsed.emit_all_warnings), (None, False))


class BlockWriterTest(unittest.TestCase):
    """install_block.py with a fake dotfiles writer driving the two AGENTS.md orders (R8)."""

    def setUp(self):
        self.tmp = __import__("tempfile").TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.agents = Path(self.tmp.name) / "AGENTS.md"
        self.agents.write_text("# Review rule\n\n<!-- dotfiles:codex-agents start -->\nold dotfiles text\n<!-- dotfiles:codex-agents end -->\n")
        self.template = str(ROOT / "memsync" / "config" / "codex-block.md")

    def dotfiles_write(self, text):
        self.agents.write_text(text.replace("old dotfiles text", "new dotfiles text"))

    def test_ours_landing_last_loses_their_change_undetected(self):
        def checkpoint(name):
            if name == "read":
                self.dotfiles_write(self.agents.read_text())

        INSTALL_BLOCK.main(self.template, str(self.agents), "memsync", checkpoint)
        text = self.agents.read_text()
        self.assertIn("<!-- silex-memory:begin -->", text)
        self.assertIn("old dotfiles text", text)
        self.assertNotIn("new dotfiles text", text)

    def test_theirs_landing_last_loses_our_block_which_status_detects(self):
        theirs = {}

        def checkpoint(name):
            if name == "read":
                theirs["text"] = self.agents.read_text()
            if name == "written":
                self.dotfiles_write(theirs["text"])

        INSTALL_BLOCK.main(self.template, str(self.agents), "memsync", checkpoint)
        text = self.agents.read_text()
        self.assertNotIn("<!-- silex-memory:begin -->", text)
        self.assertIn("new dotfiles text", text)
        self.assertIsNone(INSTALL_BLOCK.current_block(text))


_GUARD = None


def setUpModule():
    global _GUARD
    _GUARD = realhome_guard.Guard()


def tearDownModule():
    _GUARD.assert_unchanged()


if __name__ == "__main__":
    unittest.main()
