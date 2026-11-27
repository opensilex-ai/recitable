"""`memsync.capture.status`: one case per `capture` line, and proof that reading status changes nothing under `S`.

Every state tree is built by hand in a temporary home, and the `launchctl print` is answered by a fake script through
SILEX_MEMORY_LAUNCHCTL, so no test calls the real launchd, touches the real ~/Library/LaunchAgents, or reads a transcript.
"""

import json
import os
import plistlib
import stat
import tempfile
import time
import unittest
from pathlib import Path

import memsync
from memsync import codex_status
from memsync.capture import state, status

PLIST = Path("Library") / "LaunchAgents" / "ai.opensilex.silex-memory.capture.plist"
LABEL = "ai.opensilex.silex-memory.capture"
NOW = 1_700_000_000.0
SOURCE = {
    "memsync/__init__.py": b"\n",
    "memsync/capture/prompt.txt": b"prompt\n",
    "memsync/bin/capture_run.py": b"run\n",
    "memsync/bin/capture_extract.py": b"extract\n",
    "memsync/bin/capture_server_guard.py": b"guard\n",
}



def _load_runner():
    import importlib.util

    spec = importlib.util.spec_from_file_location("capture_run_for_tests", Path(__file__).resolve().parents[1] / "memsync" / "bin" / "capture_run.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


RUNNER = _load_runner()

class StatusTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(os.path.realpath(tmp.name))
        self.home = self.base / "home"
        self.repo = self.base / "repo"
        self.home.mkdir()
        self.repo.mkdir()
        self.state_dir = self.base / "silex"
        self.root = self.private(self.state_dir / "capture")
        self.uid = os.getuid()
        self.settings = self.settings_with(state=self.state_dir)
        self.lay = state.Layout(self.root)
        self.ctl = self.launchctl(0, record=True)
        os.environ["SILEX_MEMORY_LAUNCHCTL"] = str(self.ctl)
        self.addCleanup(os.environ.pop, "SILEX_MEMORY_LAUNCHCTL", None)

    # builders

    def settings_with(self, **changed) -> state.Settings:
        fields = dict(repo=self.repo, state=self.state_dir, root=self.repo, port=11987, model="qwen2.5:14b",
                      interpreter="/usr/bin/python3", ollama="/bin/false",
                      models_dir=self.home / ".ollama" / "models", ollama_home=self.home / ".ollama", tool=self.repo)
        fields.update(changed)
        return state.Settings(**fields)

    def private(self, path: Path) -> Path:
        """A directory under the temporary base, 0700 like capture makes it, parents included."""
        path.mkdir(parents=True, exist_ok=True)
        probe = path
        while probe != self.base and probe.parent != probe:
            os.chmod(probe, 0o700)
            probe = probe.parent
        return path

    def write(self, path: Path, data: bytes, mode: int = 0o600) -> Path:
        self.private(path.parent)
        path.write_bytes(data)
        os.chmod(path, mode)
        return path

    def json(self, path: Path, value) -> Path:
        return self.write(path, state.dumps(value))

    def source(self, **changed) -> dict[str, str]:
        """The checkout the bundle is compared with: the installer's file set, with digests."""
        files = {rel: data for rel, data in SOURCE.items()}
        files.update(changed)
        for rel, data in files.items():
            self.write(self.repo / rel, data, 0o644)
        return {rel: state.sha256_bytes(data) for rel, data in files.items()}

    def bundle(self, listed=None, files=None, name="a" * 64, mtime=1000.0, interpreter="/usr/bin/python3") -> Path:
        """A bundle signed with the runner's recipe; `name` only salts the signed settings so two bundles differ."""
        files = {"memsync/__init__.py": b"\n", "memsync/bin/capture_run.py": b"run\n"} if files is None else files
        listed = {rel: state.sha256_bytes(data) for rel, data in files.items()} if listed is None else listed
        settings = {"model": name, "interpreter": interpreter, "files": listed}
        digest = RUNNER.bundle_digest(files, settings)
        bundle = (self.root / "agent" / f"v-{digest}")
        self.root.joinpath("agent").mkdir(parents=True, exist_ok=True)
        bundle = bundle.parent.resolve() / bundle.name
        settings.update(digest=digest, root=str(bundle))
        for rel, data in files.items():
            self.write(bundle / rel, data, 0o400)
        self.write(bundle / "settings.json", json.dumps(settings).encode(), 0o400)
        os.utime(bundle, (mtime, mtime))
        return bundle

    def plist(self, arguments: list[str]) -> Path:
        data = {"Label": LABEL, "ProgramArguments": arguments, "StartInterval": 3600}
        return self.write(self.home / PLIST, plistlib.dumps(data), 0o644)

    def install(self, bundle: Path) -> Path:
        return self.plist(["/usr/bin/python3", "-I", "-B", str(bundle / "memsync" / "bin" / "capture_run.py"), "--quiet"])

    def launchctl(self, code: int, record: bool = False) -> Path:
        log = self.base / "launchctl.log"
        lines = ["#!/bin/sh"]
        if record:
            lines.append(f'printf "%s\\n" "$*" >> "{log}"')
        lines.append(f"exit {code}")
        path = self.base / f"launchctl-{code}-{int(record)}"
        path.write_text("\n".join(lines) + "\n")
        os.chmod(path, 0o755)
        return path

    def snapshot(self, skey: str = "s" * 24, tkey: str = "t" * 24, kind: str = "unfinished") -> Path:
        sdir = self.lay.snapshot_dir(tkey, skey)
        self.json(sdir / "snapshot.json", {})
        if kind == "quarantined":
            self.json(sdir / "quarantine.json", {"piece": "0", "reason": "schema"})
        if kind == "done":
            self.json(sdir / "done.json", {"candidates": [], "turns": []})
        return sdir

    def candidate(self, cid: str = "a" * 16) -> Path:
        candidate = state.Candidate(id=cid, key=cid + "0" * 48, name="tea", description="likes tea", body="green tea",
                                    source="capture claude 2026-11-02", host="claude", session8="abcd1234",
                                    date="2026-11-02", skey="s" * 24)
        return self.json(self.lay.candidate(cid), candidate.__dict__)

    def intent(self, cid: str = "b" * 16, age: float = 0.0, relpath: str = "memory/tea.md") -> Path:
        path = self.json(self.lay.intent(cid), {"id": cid, "relpath": relpath, "record_sha256": "c" * 64,
                                                "before": "absent", "overwrite": False})
        os.utime(path, (NOW - age, NOW - age))
        return path

    def cursor(self, tkey: str = "c" * 24, ranges: int = 0) -> Path:
        unreadable = [{"start": 0, "end": 10, "sha256": "d" * 64, "reason": "malformed"}] * ranges
        return self.json(self.lay.cursor(tkey), {"host": "claude", "path": "/x.jsonl", "size_at_end": 10,
                                                 "prefix_sha256": "e" * 64, "done_offset": 10,
                                                 "unreadable": unreadable})

    def everything(self) -> Path:
        """A tree with every line populated: a matching bundle, a run, both snapshot kinds, work in inbox."""
        listed = self.source()
        files = {rel: (self.repo / rel).read_bytes() for rel in listed}
        bundle = self.bundle(listed=listed, files=files)
        self.install(bundle)
        self.json(self.lay.last_run, {"started": NOW - 600, "ended": NOW - 300, "outcome": "ok",
                                      "counts": {"candidates": 1, "snapshots": 1}})
        self.snapshot("s" * 24, kind="unfinished")
        self.snapshot("q" * 24, kind="quarantined")
        self.candidate()
        self.intent(age=601)
        self.cursor(ranges=2)
        return bundle

    # helpers

    def report(self, launchctl: str | None = None, settings: state.Settings | None = None) -> status.Report:
        return status.run(settings or self.settings, self.home, NOW, launchctl)

    def line(self, prefix: str, launchctl: str | None = None) -> tuple[str, status.Report]:
        report = self.report(launchctl)
        matches = [line for line in report.lines if line.startswith(prefix)]
        self.assertEqual(len(matches), 1, report.lines)
        return matches[0], report

    def listing(self) -> list[tuple]:
        rows = []
        for dirpath, dirnames, filenames in os.walk(self.root):
            here = Path(dirpath)
            for name in sorted(dirnames + filenames):
                path = here / name
                info = path.lstat()
                rows.append((path.relative_to(self.root).as_posix(), stat.S_ISDIR(info.st_mode), info.st_size,
                             info.st_mtime_ns, stat.S_IMODE(info.st_mode)))
        return rows


class AgentLineTest(StatusTest):
    def test_loaded(self):
        bundle = self.bundle()
        self.install(bundle)
        line, report = self.line("capture agent:")
        self.assertEqual(line, "capture agent: loaded")
        self.assertFalse(report.failed)
        self.assertEqual((self.base / "launchctl.log").read_text().split(),
                         ["print", f"gui/{self.uid}/{LABEL}"])

    def test_not_installed_without_a_plist_and_launchctl_is_not_asked(self):
        self.bundle()
        self.assertFalse((self.home / PLIST).exists())
        line, report = self.line("capture agent:")
        self.assertEqual(line, "capture agent: not installed")
        self.assertFalse(report.failed)
        self.assertFalse((self.base / "launchctl.log").exists())

    def test_a_plist_naming_a_reused_older_bundle_loads(self):
        old = self.bundle(name="b" * 64, mtime=1000.0)
        self.bundle(name="a" * 64, mtime=2000.0)
        self.install(old)
        line, report = self.line("capture agent:")
        self.assertEqual(line, "capture agent: loaded")
        self.assertFalse(report.failed)

    def test_a_bundle_runner_passed_only_as_an_extra_argument_differs(self):
        bundle = self.bundle()
        self.plist(["/usr/bin/python3", "-I", "-B", "/tmp/other.py", str(bundle / "memsync" / "bin" / "capture_run.py"), "--quiet"])
        line, report = self.line("capture agent:")
        self.assertTrue(line.startswith("capture agent: FAIL plist differs"), line)
        self.assertTrue(report.failed)

    def test_a_plist_running_another_program_with_a_valid_runner_differs(self):
        bundle = self.bundle()
        self.plist(["/bin/false", "-I", "-B", str(bundle / "memsync" / "bin" / "capture_run.py"), "--quiet"])
        line, report = self.line("capture agent:")
        self.assertTrue(line.startswith("capture agent: FAIL plist differs"), line)
        self.assertTrue(report.failed)

    def test_a_missing_interpreter_fails_with_the_command_that_fixes_it(self):
        gone = str(self.base / "venv" / "bin" / "python")
        bundle = self.bundle(interpreter=gone)
        self.plist([gone, "-I", "-B", str(bundle / "memsync" / "bin" / "capture_run.py"), "--quiet"])
        line, report = self.line("capture agent:")
        self.assertTrue(line.startswith("capture agent: FAIL interpreter missing"), line)
        self.assertIn("setup --capture", line)
        self.assertTrue(report.failed)

    def test_a_plist_naming_a_runner_outside_the_agent_directory_differs(self):
        self.bundle()
        self.install(self.repo)
        line, report = self.line("capture agent:")
        self.assertTrue(line.startswith("capture agent: FAIL plist differs"), line)
        self.assertIn(str(self.repo / "memsync" / "bin" / "capture_run.py"), line)
        self.assertTrue(report.failed)

    def test_a_plist_naming_the_newest_bundle_loads_when_an_older_one_exists(self):
        self.bundle(name="a" * 64, mtime=1000.0)
        newest = self.bundle(name="b" * 64, mtime=2000.0)
        self.install(newest)
        line, _report = self.line("capture agent:")
        self.assertEqual(line, "capture agent: loaded")

    def test_an_unreadable_plist_differs(self):
        self.bundle()
        path = self.home / PLIST
        self.private(path.parent)
        path.write_bytes(b"not a plist")
        line, report = self.line("capture agent:")
        self.assertTrue(line.startswith("capture agent: FAIL plist differs: "), line)
        self.assertIn("unreadable", line)
        self.assertTrue(report.failed)

    def test_a_plist_launchd_does_not_have_is_reported_with_the_command_that_adds_it(self):
        self.install(self.bundle())
        line, report = self.line("capture agent:", launchctl=self.launchctl(113))
        self.assertTrue(line.startswith("capture agent: FAIL not loaded"), line)
        self.assertIn("launchctl bootstrap", line)
        self.assertTrue(report.failed)


class BundleLineTest(StatusTest):
    def test_repo_files_skips_a_symlinked_module_as_the_installer_does(self):
        self.source()
        target = self.base / "elsewhere.py"
        target.write_text("x = 1\n")
        (self.repo / "memsync" / "linked.py").symlink_to(target)
        self.assertNotIn("memsync/linked.py", status.repo_files(self.repo))
        self.assertIn("memsync/__init__.py", status.repo_files(self.repo))

    def ok_bundle(self) -> Path:
        listed = self.source()
        files = {rel: (self.repo / rel).read_bytes() for rel in listed}
        bundle = self.bundle(listed=listed, files=files)
        self.install(bundle)
        return bundle

    def test_ok(self):
        bundle = self.ok_bundle()
        line, report = self.line("capture bundle:")
        self.assertEqual(line, f"capture bundle: {bundle.name}")
        self.assertFalse(report.failed)

    def test_a_split_install_compares_the_bundle_against_the_tool(self):
        store = self.base / "store"
        store.mkdir()
        split = self.settings_with(repo=store, root=self.repo)
        bundle = self.ok_bundle()
        lines = [line for line in self.report(settings=split).lines if line.startswith("capture bundle:")]
        self.assertEqual(lines, [f"capture bundle: {bundle.name}"])
        self.write(self.repo / "memsync/__init__.py", b"# changed\n", 0o644)
        lines = [line for line in self.report(settings=split).lines if line.startswith("capture bundle:")]
        self.assertEqual(lines, [f"capture bundle: WARN differs from the tool's source; run: {memsync.command()} setup --capture"])

    def test_a_signed_setting_changed_in_place_is_modified(self):
        bundle = self.ok_bundle()
        path = bundle / "settings.json"
        path.chmod(0o600)
        data = json.loads(path.read_text())
        data["model"] = "qwen2.5:7b"
        path.write_text(json.dumps(data))
        line, report = self.line("capture bundle:")
        self.assertTrue(line.startswith("capture bundle: FAIL modified"), line)
        self.assertTrue(report.failed)

    def test_warn_when_the_repo_source_moved_on(self):
        self.ok_bundle()
        self.write(self.repo / "memsync/__init__.py", b"# changed\n", 0o644)
        line, report = self.line("capture bundle:")
        self.assertEqual(line, f"capture bundle: WARN differs from the tool's source; run: {memsync.command()} setup --capture")
        self.assertFalse(report.failed)

    def test_fail_when_a_bundle_file_was_modified(self):
        bundle = self.ok_bundle()
        path = bundle / "memsync/__init__.py"
        os.chmod(path, 0o600)
        path.write_bytes(b"tampered\n")
        line, report = self.line("capture bundle:")
        self.assertTrue(line.startswith("capture bundle: FAIL modified"), line)
        self.assertIn("memsync/__init__.py", line)
        self.assertTrue(report.failed)

    def test_fail_when_a_listed_file_is_missing(self):
        bundle = self.ok_bundle()
        (bundle / "memsync/bin/capture_extract.py").unlink()
        line, report = self.line("capture bundle:")
        self.assertTrue(line.startswith("capture bundle: FAIL modified"), line)
        self.assertIn("memsync/bin/capture_extract.py", line)
        self.assertTrue(report.failed)

    def test_fail_when_the_bundle_holds_an_unlisted_file(self):
        bundle = self.ok_bundle()
        self.write(bundle / "memsync/extra.py", b"x\n", 0o400)
        line, report = self.line("capture bundle:")
        self.assertTrue(line.startswith("capture bundle: FAIL modified"), line)
        self.assertIn("memsync/extra.py", line)
        self.assertTrue(report.failed)

    def test_the_bundle_line_is_absent_when_the_agent_is_not_installed(self):
        self.ok_bundle()
        (self.home / PLIST).unlink()
        report = self.report()
        self.assertEqual([line for line in report.lines if line.startswith("capture bundle:")], [])


class LastRunLineTest(StatusTest):
    def test_never(self):
        line, report = self.line("capture last run:")
        self.assertEqual(line, "capture last run: never")
        self.assertFalse(report.failed)

    def test_time_outcome_and_counts(self):
        when = 1_690_000_000
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(when))
        self.json(self.lay.last_run, {"started": when, "ended": when + 600, "outcome": "ok",
                                      "counts": {"snapshots": 1, "candidates": 3}})
        line, report = self.line("capture last run:")
        self.assertEqual(line, f"capture last run: {stamp} ok counts: candidates 3, snapshots 1")
        self.assertFalse(report.failed)

    def test_a_run_that_never_recorded_its_end_warns_after_an_hour(self):
        self.json(self.lay.last_run, {"started": time.time() - 7200, "outcome": "running"})
        line, report = self.line("capture last run:")
        self.assertIn("WARN", line)
        self.assertIn("never recorded an end", line)
        self.assertFalse(report.failed)
        self.json(self.lay.last_run, {"started": time.time() - 60, "outcome": "running"})
        line, _ = self.line("capture last run:")
        self.assertNotIn("WARN", line)

    def test_several_new_snapshots_with_no_projected_turn_fail_as_a_format_break(self):
        self.json(self.lay.last_run, {"started": NOW - 60, "outcome": "ok", "counts": {"new_snapshots": 3, "projected_turns": 0}})
        line, report = self.line("capture projection:")
        self.assertIn("projected no turn", line)
        self.assertTrue(report.failed)

    def test_one_empty_snapshot_or_any_projected_turn_is_not_a_format_break(self):
        for counts in ({"new_snapshots": 1, "projected_turns": 0}, {"new_snapshots": 5, "projected_turns": 1}, {}):
            self.json(self.lay.last_run, {"started": NOW - 60, "outcome": "ok", "counts": counts})
            report = self.report(None)
            self.assertFalse(any(l.startswith("capture projection:") for l in report.lines), counts)

    def test_a_failed_outcome_fails_only_when_the_agent_is_installed(self):
        self.json(self.lay.last_run, {"started": NOW - 60, "outcome": "FAIL transport:timeout", "counts": {}})
        line, report = self.line("capture last run:")
        self.assertIn("FAIL transport:timeout", line)
        self.assertFalse(report.failed)
        self.install(self.bundle())
        line, report = self.line("capture last run:")
        self.assertIn("transport:timeout", line)
        self.assertIn("capture last run: FAIL", line)
        self.assertTrue(report.failed)


class SnapshotsLineTest(StatusTest):
    def test_ok(self):
        self.snapshot("s" * 24, kind="unfinished")
        self.snapshot("d" * 24, kind="done")
        line, report = self.line("capture snapshots:")
        self.assertEqual(line, "capture snapshots: 1 unfinished, 0 quarantined")
        self.assertFalse(report.failed)

    def test_a_quarantine_fails_with_both_ways_out(self):
        self.snapshot("s" * 24, kind="unfinished")
        self.snapshot("q" * 24, kind="quarantined")
        line, report = self.line("capture snapshots:")
        self.assertTrue(line.startswith("capture snapshots: FAIL 1 unfinished, 1 quarantined; "), line)
        self.assertIn("memsync capture --retry " + "q" * 24, line)
        self.assertIn("memsync capture --discard " + "q" * 24, line)
        self.assertTrue(report.failed)


class InboxLineTest(StatusTest):
    def test_pending_candidates_are_counted(self):
        line, report = self.line("capture inbox:")
        self.assertEqual(line, "capture inbox: 0 pending")
        self.candidate("a" * 16)
        self.candidate("b" * 16)
        line, report = self.line("capture inbox:")
        self.assertEqual(line, "capture inbox: 2 pending")
        self.assertFalse(report.failed)


class IntentsLineTest(StatusTest):
    def test_none(self):
        self.intent(age=60)
        line, report = self.line("capture intents:")
        self.assertEqual(line, "capture intents: none")
        self.assertFalse(report.failed)

    def test_a_stale_intent_fails_with_the_commands(self):
        self.intent("b" * 16, age=601)
        line, report = self.line("capture intents:")
        m = memsync.command()
        expected = (f"capture intents: FAIL {'b' * 16} older than 10 minutes: {m} inbox accept {'b' * 16} | "
                    f"{m} forget memory/tea, then {m} inbox abandon {'b' * 16}")
        self.assertEqual(line, expected)
        self.assertTrue(report.failed)


class UnreadableLineTest(StatusTest):
    def test_ranges_and_transcripts_are_counted(self):
        self.cursor("c" * 24, ranges=2)
        self.cursor("d" * 24, ranges=0)
        line, report = self.line("capture unreadable:")
        self.assertEqual(line, "capture unreadable: 2 in 1 transcripts")
        self.assertFalse(report.failed)

    def test_none(self):
        line, _report = self.line("capture unreadable:")
        self.assertEqual(line, "capture unreadable: 0 in 0 transcripts")


class StateModesLineTest(StatusTest):
    def test_ok(self):
        self.cursor(ranges=0)
        line, report = self.line("capture state modes:")
        self.assertEqual(line, "capture state modes: ok")
        self.assertFalse(report.failed)

    def test_a_loose_path_fails(self):
        loose = self.write(self.lay.root / "loose.json", b"{}")
        os.chmod(loose, 0o644)
        line, report = self.line("capture state modes:")
        self.assertEqual(line, "capture state modes: FAIL 1 paths readable by others")
        self.assertTrue(report.failed)


class StateLocationLineTest(StatusTest):
    def test_ok_outside_the_repo(self):
        line, report = self.line("capture state location:")
        self.assertEqual(line, "capture state location: ok")
        self.assertFalse(report.failed)

    def test_inside_the_repo_fails_while_the_other_lines_still_print(self):
        inside = self.repo / ".memu"
        self.private(inside / "capture")
        settings = self.settings_with(state=inside)
        self.install(self.bundle())
        report = self.report(settings=settings)
        self.assertEqual(report.lines[-1], "capture state location: FAIL inside the repo")
        self.assertEqual(len(report.lines), 9, report.lines)
        self.assertTrue(report.failed)


class ExcludeLineTest(StatusTest):
    def exclude(self, text):
        (self.state_dir / "capture-exclude").write_text(text)

    def lines(self):
        return [line for line in self.report().lines if line.startswith("capture exclude:")]

    def test_no_file_prints_no_line(self):
        self.assertEqual(self.lines(), [])

    def test_patterns_are_counted(self):
        (self.home / "client").mkdir()
        self.exclude(f"# two\n{self.home}/client\n/work/secret-*\n")
        self.assertEqual(self.lines(), ["capture exclude: 2 pattern(s)"])
        self.assertFalse(self.report().failed)

    def test_a_literal_pattern_that_is_not_on_disk_warns(self):
        self.exclude(f"{self.home}/typo\n")
        self.assertEqual(self.lines(), [f"capture exclude: WARN 1 pattern(s); not on disk: {self.home}/typo"])

    def test_a_malformed_file_fails_and_names_the_line(self):
        self.exclude("/ok\nrelative/path\n")
        report = self.report()
        self.assertTrue(report.failed)
        self.assertIn("capture exclude: FAIL", self.lines()[0])
        self.assertIn("line 2", self.lines()[0])

    def test_a_link_to_nothing_fails(self):
        (self.state_dir / "capture-exclude").symlink_to(self.base / "gone")
        self.assertTrue(self.report().failed)
        self.assertIn("capture exclude: FAIL", self.lines()[0])

    def test_the_line_is_printed_on_a_mac_without_capture_state(self):
        import shutil

        shutil.rmtree(self.root)
        self.exclude("/work/secret-*\n")
        self.assertEqual(self.report().lines, ["capture exclude: 1 pattern(s)", "capture: not set up"])


class NotSetUpTest(StatusTest):
    def test_only_one_line_and_nothing_fails(self):
        report = self.report(settings=self.settings_with(state=self.base / "never"))
        self.assertEqual(report.lines, ["capture: not set up"])
        self.assertFalse(report.failed)


class ReportTypeTest(StatusTest):
    def test_the_report_is_a_codex_report_whose_lines_all_carry_the_capture_prefix(self):
        report = self.report()
        self.assertIsInstance(report, codex_status.Report)
        self.assertTrue(all(line.startswith("capture") for line in report.lines), report.lines)


class OrderTest(StatusTest):
    def test_the_lines_come_in_the_documented_order(self):
        self.everything()
        report = self.report()
        self.assertEqual([line.split(":")[0] for line in report.lines],
                         ["capture agent", "capture bundle", "capture last run", "capture snapshots",
                          "capture inbox", "capture intents", "capture unreadable", "capture state modes",
                          "capture state location"])


class NoWritesTest(StatusTest):
    def test_reading_status_changes_nothing_under_the_state_directory(self):
        self.everything()
        loose = self.write(self.lay.root / "loose.json", b"{}")
        os.chmod(loose, 0o644)
        before = self.listing()
        report = self.report()
        self.assertEqual(len(report.lines), 9, report.lines)
        self.assertTrue(report.failed)
        self.assertEqual(before, self.listing())

    def test_reading_status_creates_no_lock_in_a_state_tree_that_has_none(self):
        self.cursor(ranges=1)
        before = self.listing()
        self.report()
        self.assertEqual(before, self.listing())
        self.assertFalse(self.lay.state_lock.exists())
