"""The footprint registry (plan logs/2026-11-12_A5_UNINSTALL_PLAN.md, task T1): its shape, its coverage of the setup
code's paths, the receipt's validation, and inspect's three outcomes."""

import json
import os
import re
import tempfile
import unittest
from pathlib import Path

from memsync import footprint as fp
from memsync import uninstall

ROOT = Path(__file__).resolve().parents[1]
SETUP_CODE = [ROOT / "memsync/bin/setup-machine.sh", ROOT / "memsync/bin/codex_setup_guard.py", ROOT / "memsync/bin/install_codex_hook.py",
              ROOT / "memsync/bin/install_capture_agent.py", ROOT / "memsync/bin/install_review_agents.py"]


class Home:
    """A throwaway home whose tmp path is spelt /var/... while its realpath is /private/var/... on macOS."""

    def __init__(self, test: unittest.TestCase):
        self.tmp = tempfile.TemporaryDirectory()
        test.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.home = self.base / "home"
        self.venv = self.base / "uv" / "memu-cli"
        (self.venv / "lib" / "python3.12" / "site-packages").mkdir(parents=True)
        (self.venv / "bin").mkdir()
        self.bin_dir = self.base / "bin"
        self.bin_dir.mkdir()
        (self.home / ".memu" / "silex").mkdir(parents=True)
        self.store = self.base / "store"
        self.store.mkdir()

    def ctx(self, store: Path | None = None, bin_dir: Path | None = None) -> fp.Context:
        return fp.Context(home=self.home, venv=fp.canonical(self.venv), uv_bin=fp.canonical(self.base / "uvbin"),
                          bin_dir=fp.canonical(bin_dir or self.bin_dir), store=fp.canonical(store or self.store))


class RegistryShape(unittest.TestCase):
    def test_every_entry_is_complete(self):
        ids = [e.id for e in fp.ENTRIES]
        self.assertEqual(len(ids), len(set(ids)))
        for e in fp.ENTRIES:
            self.assertIn(e.kind, ("file", "dir", "link", "span", "toml-key", "launchd", "keychain", "effect"), e.id)
            self.assertIn(e.disposition, ("remove", "keep"), e.id)
            self.assertIn(e.flag, ("base", "codex", "capture", "review", "evolve"), e.id)
            self.assertTrue(e.created_by, e.id)
            if e.disposition == "remove":
                self.assertIn(e.step, range(1, 7), e.id)

    def test_every_removable_entry_has_a_remover(self):
        removable = {e.id for e in fp.ENTRIES if e.disposition == "remove"}
        self.assertEqual(set(uninstall.REMOVERS), removable)

    def test_after_names_entries_and_is_acyclic_and_ordered(self):
        for e in fp.ENTRIES:
            for dep in e.after:
                self.assertIn(dep, fp.BY_ID, e.id)
                self.assertLessEqual(fp.BY_ID[dep].step, e.step, f"{e.id} runs before its dependency {dep}")
        seen, done = set(), set()

        def visit(name):
            self.assertNotIn(name, seen - done, f"cycle through {name}")
            if name in done:
                return
            seen.add(name)
            for dep in fp.BY_ID[name].after:
                visit(dep)
            done.add(name)

        for e in fp.ENTRIES:
            visit(e.id)
        self.assertEqual(fp.BY_ID["store-pointer"].after[-1], "receipt")
        self.assertNotIn("store-pointer", fp.BY_ID["receipt"].after)

    def test_whole_path_entries_never_share_a_path(self):
        h = Home(self)
        (h.home / ".memu" / "silex" / "current.tmp-1").symlink_to("gen/x")
        ctx = h.ctx()
        owner = {}
        for e in fp.ENTRIES:
            if e.kind not in ("file", "dir", "link"):
                continue
            for p in fp.paths(e, ctx):
                self.assertNotIn(p, owner, f"{p} is in both {owner.get(p)} and {e.id}")
                owner[p] = e.id

    def test_outbound_lines_per_flag(self):
        base = fp.outbound(set())
        self.assertTrue(any("GitHub" in line for line in base))
        self.assertFalse(any("pip" in line or "Lark" in line or "Ollama model server" in line for line in base))
        review = fp.outbound({"review"})
        for needle in ("pip", "Codex judge", "Lark"):
            self.assertTrue(any(needle in line for line in review), needle)
        self.assertTrue(any("cloud models refused" in line for line in fp.outbound({"capture"})))


READ_ONLY_LITERALS = {
    ".codex/skills/memu-retrieve": "the guard stops when it exists; setup never writes it",
}


def home_literals() -> set[str]:
    """Every `$HOME/...` literal in the setup script and every `home / "..."` chain in the setup Python files."""
    found = set()
    for path in SETUP_CODE:
        text = path.read_text()
        found |= {m.rstrip("/") for m in re.findall(r"\$HOME/([A-Za-z0-9._/-]+)", text)}
        for base, chain in re.findall(r"\b(home|codex_home|self\.home|self\.codex_home)((?:\s*/\s*\"[^\"{}]+\")+)", text):
            parts = re.findall(r"\"([^\"]+)\"", chain)
            prefix = [".codex"] if "codex_home" in base else []
            found.add("/".join(prefix + parts))
        for chain in re.findall(r"Path\(\"Library\"\)((?:\s*/\s*\"[^\"{}]+\")+)", text):
            found.add("/".join(["Library"] + re.findall(r"\"([^\"]+)\"", chain)))
    return found


class SetupCodeCoverage(unittest.TestCase):
    def test_every_home_path_literal_maps_to_an_entry(self):
        h = Home(self)
        ctx = h.ctx()
        home = fp.canonical(h.home)
        registered = [p for e in fp.ENTRIES for p in fp.paths(e, ctx)]
        literals = home_literals()
        self.assertIn(".claude/CLAUDE.md", literals)
        self.assertIn(".memu/codex-hook", literals)
        for literal in literals - set(READ_ONLY_LITERALS):
            where = fp.canonical(home / literal)
            mapped = any(where == p or p in where.parents or where in p.parents for p in registered)
            self.assertTrue(mapped, f"{literal} (from the setup code) maps to no registry entry")


class ReceiptValidation(unittest.TestCase):
    def test_both_spellings_of_one_directory_match(self):
        h = Home(self)
        ctx = h.ctx()
        link = h.bin_dir / "memu"
        self.assertNotEqual(str(link), str(fp.canonical(link)) if os.path.realpath(h.base) != str(h.base) else "")
        fp.record(ctx, "bin-links", link, "created", str(h.venv / "bin" / "memu"))
        receipt = fp.read_receipt(ctx)
        self.assertEqual(len(receipt.valid(ctx)), 1)
        self.assertEqual(receipt.valid(ctx)[0].path, str(fp.canonical(link)))

    def test_a_link_record_keeps_its_leaf_unresolved(self):
        h = Home(self)
        ctx = h.ctx()
        link = h.bin_dir / "memu"
        link.symlink_to(h.venv / "bin" / "memu")
        fp.record(ctx, "bin-links", link, "created", os.readlink(link))
        self.assertEqual(fp.read_receipt(ctx).find("bin-links", fp.canonical(link), ctx).path, str(fp.canonical(link)))

    def test_records_outside_the_entry_are_foreign(self):
        h = Home(self)
        ctx = h.ctx()
        other = h.base / "elsewhere"
        other.mkdir()
        fp.store.write_private_json(ctx.receipt_path, {"version": 1, "records": [
            {"id": "bin-links", "path": str(fp.canonical(other / "memu")), "action": "created", "content": "x"},
            {"id": "bin-links", "path": str(fp.canonical(h.home / ".claude" / "settings.json")), "action": "created", "content": "x"},
            {"id": "claude-block", "path": str(fp.canonical(h.home / ".claude" / "CLAUDE.md")), "action": "created", "content": "x"},
        ]})
        receipt = fp.read_receipt(ctx)
        self.assertEqual(receipt.valid(ctx), [])
        self.assertEqual(len(receipt.foreign(ctx)), 3)

    def test_a_later_run_keeps_the_first_action(self):
        h = Home(self)
        ctx = h.ctx()
        pth = ctx.purelib() / "memu_offline.pth"
        fp.record(ctx, "offline-pth", pth, "created", "sha256:a")
        fp.record(ctx, "offline-pth", pth, "replaced", "sha256:b")
        [rec] = fp.read_receipt(ctx).records
        self.assertEqual((rec.action, rec.content), ("created", "sha256:b"))

    def test_an_unreadable_receipt_reads_as_no_records(self):
        h = Home(self)
        ctx = h.ctx()
        ctx.receipt_path.write_text("{not json")
        receipt = fp.read_receipt(ctx)
        self.assertEqual(receipt.records, [])
        self.assertIn("unreadable", receipt.unreadable)


class InspectOutcomes(unittest.TestCase):
    def outcome(self, ctx, entry_id, path):
        [state] = [s for s in fp.inspect(fp.BY_ID[entry_id], ctx) if s.path == fp.canonical(path)]
        return state

    def test_a_legacy_pth_without_a_record_is_kept_with_its_rm(self):
        h = Home(self)
        ctx = h.ctx()
        pth = ctx.purelib() / "memu_offline.pth"
        pth.write_bytes((ROOT / "memsync/config/memu_offline.pth").read_bytes())
        state = self.outcome(ctx, "offline-pth", pth)
        self.assertEqual(state.outcome, "kept")
        self.assertIn(f"rm {fp.canonical(pth)}", state.reason)

    def test_a_recorded_pth_is_removable_until_it_changes(self):
        h = Home(self)
        ctx = h.ctx()
        pth = ctx.purelib() / "memu_offline.pth"
        data = (ROOT / "memsync/config/memu_offline.pth").read_bytes()
        fp.record(ctx, "offline-pth", pth, "created", fp.digest(data))
        pth.write_bytes(data)
        self.assertEqual(self.outcome(ctx, "offline-pth", pth).outcome, "removable")
        pth.write_bytes(data + b"# edited\n")
        self.assertEqual(self.outcome(ctx, "offline-pth", pth).outcome, "kept")

    def test_a_dangling_recorded_link_is_still_removable(self):
        h = Home(self)
        ctx = h.ctx()
        link = h.bin_dir / "memu"
        link.symlink_to(h.venv / "bin" / "memu")
        fp.record(ctx, "bin-links", link, "created", os.readlink(link))
        self.assertFalse(link.exists())
        self.assertEqual(self.outcome(ctx, "bin-links", link).outcome, "removable")

    def test_a_link_inside_the_store_is_kept_though_its_target_is_outside(self):
        h = Home(self)
        bin_dir = h.store / "bin"
        bin_dir.mkdir()
        ctx = h.ctx(bin_dir=bin_dir)
        link = bin_dir / "memu"
        link.symlink_to(h.venv / "bin" / "memu")
        fp.record(ctx, "bin-links", link, "created", os.readlink(link))
        state = self.outcome(ctx, "bin-links", link)
        self.assertEqual(state.outcome, "kept")
        self.assertIn("overlaps the store", state.reason)

    def test_a_block_symlinked_into_the_store_is_kept(self):
        h = Home(self)
        ctx = h.ctx()
        real = h.store / "CLAUDE.md"
        real.write_text(f"x\n\n\n{fp.BEGIN}\nbody\n{fp.END}\n")
        (h.home / ".claude").mkdir()
        (h.home / ".claude" / "CLAUDE.md").symlink_to(real)
        self.assertEqual(self.outcome(ctx, "claude-block", h.home / ".claude" / "CLAUDE.md").outcome, "kept")

    def test_block_shapes(self):
        h = Home(self)
        ctx = h.ctx()
        target = h.home / ".claude" / "CLAUDE.md"
        target.parent.mkdir()
        for text, want in (("plain\n", "absent"), (f"{fp.BEGIN}\nb\n{fp.END}\n", "removable"), (f"{fp.BEGIN}\n{fp.BEGIN}\n{fp.END}\n", "kept")):
            target.write_text(text)
            self.assertEqual(self.outcome(ctx, "claude-block", target).outcome, want, text)

    def test_namespace_children_are_removable_and_foreign_names_kept(self):
        h = Home(self)
        ctx = h.ctx()
        root = h.home / ".memu" / "codex-hook"
        (root / "v-abc").mkdir(parents=True)
        (root / "installed.json").write_text("{}")
        (root / "notes.txt").write_text("mine")
        states = {s.path.name: s.outcome for s in fp.inspect(fp.BY_ID["codex-hook-root"], ctx)}
        self.assertEqual(states, {"installed.json": "removable", "notes.txt": "kept", "v-abc": "removable"})

    def test_a_same_label_plist_naming_a_foreign_program_is_kept(self):
        h = Home(self)
        ctx = h.ctx()
        plist = h.home / "Library" / "LaunchAgents" / f"{fp.CAPTURE_LABEL}.plist"
        plist.parent.mkdir(parents=True)
        plist.write_bytes(fp.plistlib.dumps({"Label": fp.CAPTURE_LABEL, "ProgramArguments": ["/usr/bin/python3", "/tmp/other.py"]}))
        self.assertEqual(self.outcome(ctx, "capture-agent", plist).outcome, "kept")
        agent = ctx.state / "capture" / "agent"
        for program, want in ((agent / "v-1" / "memsync" / "bin" / "capture_run.py", "removable"),
                              (agent / "v-1" / "bin" / "capture_run.py", "removable"),
                              (agent / "v-1" / "memsync" / "bin" / "other.py", "kept"),
                              (agent / "notes.py", "kept")):
            plist.write_bytes(fp.plistlib.dumps({"Label": fp.CAPTURE_LABEL, "ProgramArguments": ["/usr/bin/python3", "-I", "-B", str(program), "--quiet"],
                                                 "WorkingDirectory": str(agent / "v-1")}))
            self.assertEqual(self.outcome(ctx, "capture-agent", plist).outcome, want, program)
        plist.write_bytes(fp.plistlib.dumps({"Label": fp.CAPTURE_LABEL, "ProgramArguments": ["/usr/bin/python3", str(agent / "v-1" / "memsync" / "bin" / "capture_run.py")],
                                             "WorkingDirectory": str(agent / "v-1")}))
        self.assertEqual(self.outcome(ctx, "capture-agent", plist).outcome, "kept", "the runner at the wrong position")

    def test_a_runner_linked_into_another_bundle_is_kept(self):
        h = Home(self)
        ctx = h.ctx()
        agent = ctx.state / "capture" / "agent"
        old, new = (agent / v / "memsync" / "bin" / "capture_run.py" for v in ("v-old", "v-new"))
        for runner in (old, new):
            runner.parent.mkdir(parents=True)
        old.write_text("# old runner\n")
        new.symlink_to(old)
        plist = h.home / "Library" / "LaunchAgents" / f"{fp.CAPTURE_LABEL}.plist"
        plist.parent.mkdir(parents=True)
        plist.write_bytes(fp.plistlib.dumps({"Label": fp.CAPTURE_LABEL, "ProgramArguments": ["/usr/bin/python3", "-I", "-B", str(new), "--quiet"],
                                             "WorkingDirectory": str(agent / "v-new")}))
        self.assertEqual(self.outcome(ctx, "capture-agent", plist).outcome, "kept")
        new.unlink()
        new.write_text("# new runner\n")
        self.assertEqual(self.outcome(ctx, "capture-agent", plist).outcome, "removable")

    def test_temp_files_in_our_state_dir_are_removable_and_elsewhere_kept(self):
        h = Home(self)
        ctx = h.ctx()
        (h.home / ".claude").mkdir()
        ours = ctx.state / ".store.json.tmp-123"
        elsewhere = h.home / ".claude" / ".CLAUDE.md.tmp-77"
        for path in (ours, elsewhere, ctx.state / ".store.json.tmp-mine", h.home / ".claude" / "notes.tmp-1"):
            path.write_text("half")
        self.assertEqual({s.path: s.outcome for s in fp.inspect(fp.BY_ID["interrupted-writes"], ctx)}, {fp.canonical(ours): "removable"})
        self.assertEqual({s.path: s.outcome for s in fp.inspect(fp.BY_ID["interrupted-writes-elsewhere"], ctx)}, {fp.canonical(elsewhere): "kept"})
    def test_a_temp_file_inside_the_store_is_kept(self):
        h = Home(self)
        ctx = fp.Context(home=h.store, venv=fp.canonical(h.venv), uv_bin=fp.canonical(h.base / "uvbin"), bin_dir=fp.canonical(h.bin_dir), store=fp.canonical(h.store))
        ctx.state.mkdir(parents=True)
        (ctx.state / ".store.json.tmp-5").write_text("half")
        [state] = fp.inspect(fp.BY_ID["interrupted-writes"], ctx)
        self.assertEqual((state.outcome, state.fails), ("kept", True))
    def test_doctor_mirrors_in_memus_directory_are_kept(self):
        h = Home(self)
        ctx = h.ctx()
        mirrors = h.home / ".memu" / "memory"
        mirrors.mkdir(parents=True)
        (mirrors / "silex-probe-doctor-abc.md").write_text("x")
        self.assertEqual([(s.path.name, s.outcome) for s in fp.inspect(fp.BY_ID["doctor-mirrors"], ctx)], [("silex-probe-doctor-abc.md", "kept")])

    def test_a_symlinked_claude_md_has_its_backup_and_temps_beside_the_target(self):
        h = Home(self)
        dotfiles = h.base / "dotfiles"
        dotfiles.mkdir()
        (dotfiles / "claude.md").write_text("mine\n")
        (h.home / ".claude").mkdir()
        (h.home / ".claude" / "CLAUDE.md").symlink_to(dotfiles / "claude.md")
        (dotfiles / ".claude.md.tmp-42").write_text("half")
        ctx = h.ctx()
        self.assertEqual(fp.paths(fp.BY_ID["claude-block-backup"], ctx), [fp.canonical(dotfiles / "claude.md.silex-memory.bak")])
        self.assertIn(fp.canonical(dotfiles / ".claude.md.tmp-42"), fp.paths(fp.BY_ID["interrupted-writes-elsewhere"], ctx))

    def test_codex_entry_is_inspected_without_config_toml(self):
        h = Home(self)
        ctx = h.ctx()
        (h.home / ".codex").mkdir()
        hook = h.home / ".memu" / "codex-hook"
        hook.mkdir(parents=True)
        (hook / "uninstall-pending.json").write_text("{}")
        self.assertEqual([s.outcome for s in fp.inspect(fp.BY_ID["codex-entry"], ctx)], ["removable"])
        (hook / "uninstall-pending.json").unlink()
        hooks_json = h.home / ".codex" / "hooks.json"
        hooks_json.write_text(json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": "/x/python -I /y/codex_prompt_hook.py silex-memory-hook=1"}]}]}}))
        [state] = [s for s in fp.inspect(fp.BY_ID["codex-entry"], ctx) if s.path == fp.canonical(hooks_json)]
        self.assertEqual((state.outcome, state.fails), ("kept", True))
        hooks_json.write_text(json.dumps({"note": "silex-memory-hook=1 is mentioned here, not run"}))
        self.assertEqual([s.outcome for s in fp.inspect(fp.BY_ID["codex-entry"], ctx)], ["absent"])
        hooks_json.write_text("{broken")
        [state] = [s for s in fp.inspect(fp.BY_ID["codex-entry"], ctx) if s.path == fp.canonical(hooks_json)]
        self.assertEqual((state.outcome, state.fails), ("kept", True))

    def test_shared_names_match_their_owners(self):
        from memsync import codex as cx
        from memsync import doctor
        self.assertEqual(fp.DOCTOR_PREFIX, doctor.PREFIX)
        capture = cx.load_bin("install_capture_agent")
        review = cx.load_bin("install_review_agents")
        self.assertEqual(Path(capture.plist_for(Path("/b"), "/py")["ProgramArguments"][3]).name, fp.RUNNERS[fp.CAPTURE_LABEL])
        plists = review.plists(Path("/b"), Path("/py"), 9, "/usr/bin")
        for label in (fp.DAILY_LABEL, fp.LISTENER_LABEL):
            self.assertEqual(Path(plists[label]["ProgramArguments"][3]).name, fp.RUNNERS[label])
    def test_an_unreadable_receipt_is_never_rewritten(self):
        h = Home(self)
        ctx = h.ctx()
        ctx.receipt_path.write_text("{not json")
        with self.assertRaises(fp.MemsyncError):
            fp.record(ctx, "bin-links", h.bin_dir / "memu", "created", "x")
        self.assertEqual(ctx.receipt_path.read_text(), "{not json")

    def test_keep_entries_are_never_removable(self):
        h = Home(self)
        ctx = h.ctx()
        for state in fp.inspect_all(ctx, {"capture", "review", "codex"}):
            if fp.BY_ID[state.entry].disposition == "keep":
                self.assertNotEqual(state.outcome, "removable", state)


if __name__ == "__main__":
    unittest.main()
