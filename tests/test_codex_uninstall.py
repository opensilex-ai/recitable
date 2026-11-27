"""Codex removal (plan logs/2026-11-12_A5_UNINSTALL_PLAN.md, Design "Codex removal", invariant I3), against the real
codex app-server in a throwaway home. Trust is written the way install writes it: hooks/list's currentHash."""

import fcntl
import json
import os
import shutil
import threading
import time
import unittest
from unittest import mock

from codexfix import CODEX, CodexFixture, installer, write_key
from memsync import codex as cx


def group(command: str) -> dict:
    return {"hooks": [{"type": "command", "command": command, "timeout": 3}]}


def user_groups(f: CodexFixture) -> list:
    return ((f.config().get("hooks") or {}).get("UserPromptSubmit")) or []


def set_groups(f: CodexFixture, groups: list) -> None:
    with f.app_server() as server:
        write_key(server, "hooks.UserPromptSubmit", groups, "replace")


def trust_all(f: CodexFixture) -> None:
    """Trust every user hook as install trusts its own: trusted_hash = hooks/list currentHash."""
    with f.app_server() as server:
        for entry in cx.hook_entries(server.request("hooks/list", {"cwds": [str(f.home)]})):
            if entry.get("source") == "user" and entry.get("trustStatus") != "trusted":
                write_key(server, f"hooks.state.{json.dumps(entry['key'])}.trusted_hash", entry["currentHash"])


def others(f: CodexFixture) -> list:
    return [(h.get("command"), h.get("trustStatus")) for h in f.hooks_list() if not cx.is_ours(h.get("command"))]


def remove(f: CodexFixture, checkpoint=None) -> dict:
    return installer.remove(f.home, f.codex_home, CODEX, checkpoint)


class CodexRemoval(unittest.TestCase):
    def test_our_group_alone_is_removed_with_its_trust(self):
        f = CodexFixture(self)
        f.install()
        self.assertEqual(len(f.ours()), 1)
        result = remove(f)
        self.assertTrue(result["removed"])
        self.assertEqual(f.ours(), [])
        self.assertEqual(user_groups(f), [])
        self.assertFalse(any(cx.is_ours(str(v)) for v in cx.flatten(f.config()).values()))
        self.assertEqual((f.config().get("hooks") or {}).get("state") or {}, {})
        self.assertFalse((f.hook_root / installer.PENDING).exists())
        self.assertTrue(result["backup"] and os.path.exists(result["backup"]))

    def test_groups_before_ours_keep_their_trust(self):
        f = CodexFixture(self, config_toml='[hooks]\nUserPromptSubmit = [{ hooks = [{ type = "command", command = "/usr/bin/true A", timeout = 3 }] }]\n')
        trust_all(f)
        f.install()
        before = others(f)
        self.assertEqual(before, [("/usr/bin/true A", "trusted")])
        remove(f)
        self.assertEqual(others(f), before)

    def test_two_trusted_groups_after_ours_move_down_and_stay_trusted(self):
        f = CodexFixture(self)
        f.install()
        set_groups(f, user_groups(f) + [group("/usr/bin/true B"), group("/usr/bin/true C")])
        trust_all(f)
        self.assertEqual(others(f), [("/usr/bin/true B", "trusted"), ("/usr/bin/true C", "trusted")])
        result = remove(f)
        self.assertEqual(result["rekeyed"], 3, "keys 0 and 1 take B's and C's tables, key 2 is deleted")
        self.assertEqual(others(f), [("/usr/bin/true B", "trusted"), ("/usr/bin/true C", "trusted")])
        self.assertEqual([g["hooks"][0]["command"] for g in user_groups(f)], ["/usr/bin/true B", "/usr/bin/true C"])

    def test_a_group_inserted_before_ours_after_install_keeps_its_own_trust(self):
        f = CodexFixture(self)
        f.install()
        stale = f.installed()["trust_key"]
        set_groups(f, [group("/usr/bin/true X")] + user_groups(f))
        trust_all(f)
        [x] = [h for h in f.hooks_list() if h.get("command") == "/usr/bin/true X"]
        self.assertEqual(x["key"], stale, "installed.json's trust key now names the inserted group")
        remove(f)
        self.assertEqual(others(f), [("/usr/bin/true X", "trusted")])

    def test_a_group_sharing_our_entry_with_another_hook_is_refused_unchanged(self):
        f = CodexFixture(self)
        f.install()
        groups = user_groups(f)
        groups[-1]["hooks"].append({"type": "command", "command": "/usr/bin/true other", "timeout": 3})
        set_groups(f, groups)
        before = f.files()
        with self.assertRaises(installer.InstallError):
            remove(f)
        self.assertEqual(f.files(), before)

    def test_a_foreign_layer_is_refused_unchanged(self):
        f = CodexFixture(self)
        f.install()
        before = f.files()
        with mock.patch.object(cx, "foreign_hook_layers", return_value=["project"]):
            with self.assertRaisesRegex(installer.InstallError, "project"):
                remove(f)
        self.assertEqual(f.files(), before)

    def test_nothing_of_ours_is_a_no_op(self):
        f = CodexFixture(self, config_toml='model = "x"\n')
        before = f.files()
        self.assertEqual(remove(f), {"removed": False})
        self.assertEqual(f.files(), before)

    def test_a_crash_after_the_backup_converges_on_rerun(self):
        f = CodexFixture(self)
        f.install()
        set_groups(f, user_groups(f) + [group("/usr/bin/true B")])
        trust_all(f)

        def crash(name):
            if name == "backup":
                raise KeyboardInterrupt(name)

        with self.assertRaises(KeyboardInterrupt):
            remove(f, crash)
        self.assertTrue((f.hook_root / installer.PENDING).exists())
        self.assertEqual(len(f.ours()), 1, "nothing was written before the crash")
        remove(f)
        self.assertEqual(f.ours(), [])
        self.assertEqual(others(f), [("/usr/bin/true B", "trusted")])
        self.assertFalse((f.hook_root / installer.PENDING).exists())

    def test_a_rerun_after_a_crash_past_the_write_verifies_and_catches_damage(self):
        f = CodexFixture(self)
        f.install()
        set_groups(f, user_groups(f) + [group("/usr/bin/true B")])
        trust_all(f)

        def crash(name):
            if name == "write":
                raise KeyboardInterrupt(name)

        with self.assertRaises(KeyboardInterrupt):
            remove(f, crash)
        self.assertEqual(f.ours(), [])
        with f.app_server() as server:
            [b] = [h for h in cx.hook_entries(server.request("hooks/list", {"cwds": [str(f.home)]})) if h.get("command") == "/usr/bin/true B"]
            write_key(server, f"hooks.state.{json.dumps(b['key'])}.trusted_hash", "sha256:" + "0" * 64)
        with self.assertRaisesRegex(installer.InstallError, "trust changed"):
            remove(f)
        self.assertTrue((f.hook_root / installer.PENDING).exists(), "the pending record stays until a rerun verifies")


class PendingBackup(unittest.TestCase):
    def test_a_crash_right_after_the_pending_record_still_backs_up_before_the_write(self):
        f = CodexFixture(self)
        f.install()
        for backup in f.codex_home.glob("config.toml.silex-memory.*.bak"):
            backup.unlink()

        def crash(name):
            if name == "pending":
                raise KeyboardInterrupt(name)

        with self.assertRaises(KeyboardInterrupt):
            remove(f, crash)
        self.assertIsNone(json.loads((f.hook_root / installer.PENDING).read_text())["backup"])
        self.assertEqual(list(f.codex_home.glob("config.toml.silex-memory.*.bak")), [])
        result = remove(f)
        self.assertTrue(result["backup"] and os.path.exists(result["backup"]), result)
        self.assertEqual(f.ours(), [])


class InstallerLock(unittest.TestCase):
    def test_an_installer_waiting_on_the_lock_runs_after_the_hook_root_is_deleted(self):
        f = CodexFixture(self)
        f.install()
        lock_path = f.state / "codex-install.lock"
        inode = lock_path.stat().st_ino
        holder = open(lock_path, "a")
        fcntl.flock(holder, fcntl.LOCK_EX)
        outcome = {}
        worker = threading.Thread(target=lambda: outcome.setdefault("record", f.install()), daemon=True)
        worker.start()
        time.sleep(1.0)
        self.assertTrue(worker.is_alive(), "the installer did not wait on codex-install.lock")
        remove(f)
        for child in f.hook_root.rglob("*"):
            child.chmod(0o700)
        shutil.rmtree(f.hook_root)
        fcntl.flock(holder, fcntl.LOCK_UN)
        holder.close()
        worker.join(60)
        self.assertFalse(worker.is_alive())
        self.assertEqual(lock_path.stat().st_ino, inode, "the lock file was replaced")
        self.assertTrue((f.hook_root / "installed.json").exists(), "the waiter ran as a fresh install")
        self.assertEqual(len(f.ours()), 1)


if __name__ == "__main__":
    unittest.main()
