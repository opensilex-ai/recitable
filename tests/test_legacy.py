"""memsync/legacy.py: an install made as orca-memory is moved to the current names, and a rerun finishes any crash."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import plistlib
import stat
import sys
from pathlib import Path

import pytest

from memsync import EXIT_INVALID, EXIT_LOCKED, MemsyncError, codex, legacy, records
from memsync.capture import transcripts
from memsync.evolve import usage

FAKE_LAUNCHCTL = """#!{python}
import os, sys
root = os.environ["FAKE_ROOT"]
open(os.path.join(root, "launchctl.log"), "a").write(" ".join(sys.argv[1:]) + "\\n")
if sys.argv[1] == "print":
    label = sys.argv[2].rsplit("/", 1)[1]
    if os.path.exists(os.path.join(root, "still-loaded")):
        sys.exit(0)
    exiting = os.path.join(root, "exiting")
    if os.path.exists(exiting):
        left = int(open(exiting).read())
        open(exiting, "w").write(str(left - 1)) if left > 1 else os.remove(exiting)
        sys.exit(0)
    print(f'Could not find service "{{label}}" in domain for user gui', file=sys.stderr)
    sys.exit(113)
"""

FAKE_SECURITY = """#!{python}
import json, os, shlex, sys
root = os.environ["FAKE_ROOT"]
path = os.path.join(root, "keychain.json")
items = json.load(open(path)) if os.path.exists(path) else {{}}
args = sys.argv[1:]
open(os.path.join(root, "security.log"), "a").write(" ".join(args) + "\\n")
if args == ["-i"]:
    args = shlex.split(sys.stdin.read())
def opt(name):
    return args[args.index(name) + 1] if name in args and args.index(name) + 1 < len(args) else None
service, account = opt("-s"), opt("-a")
keys = [k for k in sorted(items) if k.split("|")[0] == service and (account is None or k.split("|")[1] == account)]
if args[0] == "add-generic-password":
    items[f"{{service}}|{{account}}"] = opt("-w")
elif not keys:
    sys.exit(44)
elif args[0] == "find-generic-password":
    print(items[keys[0]] if "-w" in args else f'    "acct"<blob>="{{keys[0].split("|")[1]}}"')
elif args[0] == "delete-generic-password":
    del items[keys[0]]
json.dump(items, open(path, "w"))
"""

USER_TEXT = "# Mine\n\nKeep this line.\n"
OLD_BLOCK = "<!-- orca-memory:begin -->\n## Shared memory (orca-memory)\n<!-- orca-memory:end -->\n"
SECRET = 's3 cr"et\\x'


class Home:
    def __init__(self, tmp: Path, monkeypatch) -> None:
        self.root = tmp
        self.home = tmp / "home"
        self.codex = self.home / ".codex"
        self.old, self.new = self.home / ".memu" / "orca", self.home / ".memu" / "silex"
        self.config = self.home / ".memu" / "config.env"
        self.agents = self.home / "Library" / "LaunchAgents"
        for name, body in (("launchctl", FAKE_LAUNCHCTL), ("security", FAKE_SECURITY)):
            tool = tmp / name
            tool.write_text(body.format(python=sys.executable))
            tool.chmod(0o755)
            monkeypatch.setenv(f"SILEX_MEMORY_{name.upper()}", str(tool))
        monkeypatch.setenv("FAKE_ROOT", str(tmp))

    def state(self, where: Path) -> None:
        (where / "gen" / "g1").mkdir(parents=True)
        (where / "gen" / "g1" / "memu.sqlite3").write_bytes(b"index")
        (where / "current").symlink_to("gen/g1")
        (where / "capture").mkdir()
        for name in ("store.json", "setup.lock", "memsync.lock", "capture/run.lock"):
            (where / name).write_text('{"path": "/store"}' if name == "store.json" else "")

    def memu_db(self, value: str) -> None:
        self.config.parent.mkdir(parents=True, exist_ok=True)
        self.config.write_text(f"MEMU_MEMORY_MODE=local\nMEMU_DB={value}\nMEMU_TELEMETRY=0\n")
        self.config.chmod(0o600)

    def blocks(self) -> None:
        for path in (self.home / ".claude" / "CLAUDE.md", self.codex / "AGENTS.md"):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(USER_TEXT + "\n" + OLD_BLOCK)
            path.with_name(path.name + ".orca-memory.bak").write_text(USER_TEXT)
        (self.codex / "config.toml.orca-memory.20261101T000000Z.bak").write_text("old config")

    def agent(self, role: str, evolve_role: str = "host") -> None:
        bundle = self.old / "evolve" / "agent" / f"v-{role}"
        bundle.mkdir(parents=True, exist_ok=True)
        (bundle / "settings.json").write_text(json.dumps({"role": evolve_role}))
        self.agents.mkdir(parents=True, exist_ok=True)
        label = f"ai.opensilex.orca-memory.{role}"
        (self.agents / f"{label}.plist").write_bytes(plistlib.dumps({"Label": label, "WorkingDirectory": str(bundle)}))

    def secret(self, service: str = "orca-memory.lark") -> None:
        (self.root / "keychain.json").write_text(json.dumps({f"{service}|cli_app": SECRET}))

    def keychain(self) -> dict:
        path = self.root / "keychain.json"
        return json.loads(path.read_text()) if path.exists() else {}

    def log(self, name: str) -> list[str]:
        path = self.root / f"{name}.log"
        return path.read_text().splitlines() if path.exists() else []

    def full(self) -> "Home":
        self.state(self.old)
        self.memu_db(str(self.old / "current" / "memu.sqlite3"))
        self.blocks()
        self.agent("evolve")
        self.agent("evolve-listener")
        self.secret()
        return self

    def fingerprint(self) -> str:
        entries = []
        for directory, dirnames, filenames in os.walk(self.home):
            for name in sorted(dirnames + filenames):
                path = Path(directory) / name
                rel = path.relative_to(self.home)
                if path.is_symlink():
                    entries.append(f"{rel} -> {os.readlink(path)}")
                elif path.is_file():
                    content = path.read_bytes().replace(str(self.root).encode(), b"ROOT")
                    entries.append(f"{rel} {stat.S_IMODE(path.stat().st_mode):o} {hashlib.sha256(content).hexdigest()}")
                else:
                    entries.append(f"{rel}/")
        return "\n".join(sorted(entries) + [json.dumps(self.keychain(), sort_keys=True)])

    def migrate(self, *flags: str, say=lambda line: None) -> None:
        legacy.migrate(self.home, self.codex, set(flags), say=say)


@pytest.fixture
def home(tmp_path, monkeypatch) -> Home:
    return Home(tmp_path, monkeypatch)


def test_a_full_legacy_install_is_moved_and_nothing_of_the_user_is_lost(home):
    home.full().migrate("evolve", "lark")

    assert not home.old.exists()
    assert (home.new / "store.json").read_text() == '{"path": "/store"}'
    assert os.readlink(home.new / "current") == "gen/g1"
    assert home.config.read_text() == f"MEMU_MEMORY_MODE=local\nMEMU_DB={home.new}/current/memu.sqlite3\nMEMU_TELEMETRY=0\n"
    assert stat.S_IMODE(home.config.stat().st_mode) == 0o600
    for path in (home.home / ".claude" / "CLAUDE.md", home.codex / "AGENTS.md"):
        text = path.read_text()
        assert text.startswith(USER_TEXT)
        assert "<!-- silex-memory:begin -->" in text and "<!-- silex-memory:end -->" in text
        assert "orca-memory:" not in text
        assert path.with_name(path.name + ".silex-memory.bak").read_text() == USER_TEXT
        assert not path.with_name(path.name + ".orca-memory.bak").exists()
    assert (home.codex / "config.toml.silex-memory.20261101T000000Z.bak").read_text() == "old config"
    assert home.keychain() == {"silex-memory.lark|cli_app": SECRET}
    assert sorted(line.split("/")[-1] for line in home.log("launchctl") if line.startswith("bootout")) == [
        "ai.opensilex.orca-memory.evolve", "ai.opensilex.orca-memory.evolve-listener"]


def test_the_secret_never_appears_in_an_argument_vector(home):
    home.full().migrate("evolve", "lark")
    assert not any(SECRET in line for line in home.log("security"))


def test_legacy_plists_stay_until_setup_finished_and_then_nothing_is_pending(home):
    home.full().migrate("evolve", "lark")
    assert sorted(legacy.legacy_plists(home.home)) == ["evolve", "evolve-listener"]
    with pytest.raises(MemsyncError, match="--evolve host --lark"):
        home.migrate()

    said: list[str] = []
    legacy.finish(home.home, say=said.append)
    assert sorted(legacy.legacy_plists(home.home)) == ["evolve", "evolve-listener"], "no replacement exists yet"
    assert all(line.startswith("kept ") for line in said)

    (home.agents / "ai.opensilex.silex-memory.evolve.plist").write_text("")
    legacy.finish(home.home, say=lambda line: None)
    assert sorted(legacy.legacy_plists(home.home)) == ["evolve-listener"]

    (home.agents / "ai.opensilex.silex-memory.evolve-listener.plist").write_text("")
    legacy.finish(home.home, say=lambda line: None)
    assert legacy.legacy_plists(home.home) == {}
    assert legacy.pending(home.home, home.codex) == []


def test_a_second_run_changes_nothing(home):
    home.full().migrate("evolve", "lark")
    before = home.fingerprint()
    home.migrate("evolve", "lark")
    assert home.fingerprint() == before


class Crash(Exception):
    pass


def test_a_crash_after_any_step_is_finished_by_a_rerun(tmp_path, monkeypatch):
    (tmp_path / "reference").mkdir()
    reference_steps: list[str] = []
    reference = Home(tmp_path / "reference", monkeypatch).full()
    reference.migrate("evolve", "lark", say=reference_steps.append)
    expected = reference.fingerprint()
    assert len(reference_steps) >= 8

    for crash_at in range(len(reference_steps)):
        root = tmp_path / f"crash-{crash_at}"
        root.mkdir()
        home = Home(root, monkeypatch).full()
        seen = []

        def say(line: str) -> None:
            seen.append(line)
            if len(seen) == crash_at + 1:
                raise Crash

        with pytest.raises(Crash):
            home.migrate("evolve", "lark", say=say)
        home.migrate("evolve", "lark")
        assert home.fingerprint() == expected, f"crash after step {crash_at}: {seen[-1]}"


def test_a_retrieval_between_the_rename_and_the_repoint_leaves_a_stub_that_a_rerun_removes(home):
    home.full()
    home.migrate("evolve", "lark")
    home.memu_db(str(home.old / "current" / "memu.sqlite3"))
    (home.old / "current").mkdir(parents=True)
    (home.old / "current" / "memu.sqlite3").write_bytes(b"")

    home.migrate("evolve", "lark")

    assert not home.old.exists()
    assert (home.new / "store.json").exists()
    assert f"MEMU_DB={home.new}/current/memu.sqlite3" in home.config.read_text()


def test_a_stub_at_the_new_name_does_not_block_the_rename(home):
    home.state(home.old)
    (home.new / "current").mkdir(parents=True)
    (home.new / "current" / "memu.sqlite3").write_bytes(b"")

    home.migrate()

    assert not home.old.exists()
    assert (home.new / "gen" / "g1" / "memu.sqlite3").read_bytes() == b"index"


def assert_stops_unchanged(home: Home, code: int, match: str, *flags: str) -> None:
    before = home.fingerprint()
    with pytest.raises(MemsyncError, match=match) as raised:
        home.migrate(*flags)
    assert raised.value.code == code
    assert home.fingerprint() == before
    assert not any(line.startswith("bootout") for line in home.log("launchctl"))


def test_a_missing_agent_flag_stops_before_any_change_and_names_the_command(home):
    home.full()
    assert_stops_unchanged(home, EXIT_INVALID, r"setup --evolve host --lark$")
    assert_stops_unchanged(home, EXIT_INVALID, r"setup --evolve host --lark$", "evolve")


def test_the_named_command_carries_the_scan_role_and_the_other_agents(home):
    home.state(home.old)
    home.agent("evolve", evolve_role="scan")
    home.agent("capture")
    home.agent("review-daily")
    assert_stops_unchanged(home, EXIT_INVALID, r"setup --capture --review --evolve scan$")


def test_two_state_directories_that_both_hold_state_stop_before_any_change(home):
    home.state(home.old)
    home.state(home.new)
    assert_stops_unchanged(home, EXIT_INVALID, "both .* hold state")


def test_a_memu_db_that_is_neither_default_stops_before_any_change(home):
    home.state(home.old)
    home.memu_db("/elsewhere/memu.sqlite3")
    assert_stops_unchanged(home, EXIT_INVALID, "neither")


def test_a_held_lock_stops_before_any_change(home):
    home.full()
    fd = os.open(home.old / "capture" / "run.lock", os.O_WRONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        assert_stops_unchanged(home, EXIT_LOCKED, "run.lock is held", "evolve", "lark")
    finally:
        os.close(fd)


def test_a_running_job_that_takes_a_moment_to_exit_is_waited_for(home, monkeypatch):
    monkeypatch.setattr(legacy, "UNLOAD_PAUSE", 0)
    home.full()
    (home.root / "exiting").write_text("3")
    home.migrate("evolve", "lark")
    assert (home.new / "store.json").exists() and not home.old.exists()


def test_a_job_that_stays_loaded_stops_before_the_state_moves(home, monkeypatch):
    monkeypatch.setattr(legacy, "UNLOAD_PAUSE", 0)
    home.full()
    (home.root / "still-loaded").write_text("")
    with pytest.raises(MemsyncError, match="may still be loaded"):
        home.migrate("evolve", "lark")
    assert (home.old / "store.json").exists() and not home.new.exists()
    assert home.keychain() == {"orca-memory.lark|cli_app": SECRET}


def test_the_keychain_is_left_alone_when_this_home_has_no_agent_that_reads_the_secret(home):
    home.state(home.old)
    home.secret()
    home.migrate()
    assert home.keychain() == {"orca-memory.lark|cli_app": SECRET}
    assert home.log("security") == []


def test_a_home_without_a_legacy_install_is_untouched(home):
    home.state(home.new)
    home.memu_db(str(home.new / "current" / "memu.sqlite3"))
    before = home.fingerprint()
    home.migrate()
    assert home.fingerprint() == before
    assert legacy.pending(home.home, home.codex) == []
    assert home.log("launchctl") == [] and home.log("security") == []


def test_pending_lists_every_step_of_a_full_legacy_install(home):
    lines = legacy.pending(home.full().home, home.codex)
    text = "\n".join(lines)
    for expected in ("boot out ai.opensilex.orca-memory.evolve ", "boot out ai.opensilex.orca-memory.evolve-listener ",
                     f"rename {home.old} to {home.new}", "point MEMU_DB", "CLAUDE.md.orca-memory.bak", "AGENTS.md.orca-memory.bak",
                     "config.toml.orca-memory.20261101T000000Z.bak", "markers in", "keychain service orca-memory.lark"):
        assert expected in text, expected


def test_every_other_command_stops_on_a_legacy_home_before_creating_the_new_state_directory(home, monkeypatch, capsys):
    from memsync.__main__ import main

    home.state(home.old)
    monkeypatch.setenv("HOME", str(home.home))
    monkeypatch.delenv("MEMSYNC_STATE", raising=False)
    before = home.fingerprint()

    assert main(["rebuild"]) == EXIT_INVALID

    assert "still has the orca-memory layout" in capsys.readouterr().err
    assert home.fingerprint() == before


def test_a_codex_entry_installed_before_the_rename_is_still_ours():
    assert codex.is_ours("/py -I /v/codex_prompt_hook.py orca-memory-hook=1")
    assert codex.is_ours("/py -I /v/codex_prompt_hook.py silex-memory-hook=1")
    assert not codex.is_ours("/usr/bin/true orca-shaped-entry")
    assert codex.version_dir_of("/py -I /v/codex_prompt_hook.py orca-memory-hook=1") is None


def test_citations_made_before_the_rename_still_count_as_use():
    text = "see [orca-memory memory/old-one @ abc1234 · source: x] and [silex-memory skill/new-one @ def5678 · source: y]"
    assert usage._TAG.findall(text) == [("memory", "old-one"), ("skill", "new-one")]


@pytest.mark.parametrize("name", ["silex-memory", "orca-memory"])
def test_an_instruction_block_is_cut_from_a_transcript_under_either_name(name):
    counts: dict[str, int] = {}
    text = f"before <!-- {name}:begin -->\nblock\n<!-- {name}:end --> after"
    assert transcripts._harness(text, counts) == "before  after"


@pytest.mark.parametrize("tag", ["[silex-memory", "[orca-memory"])
def test_a_description_holding_a_tag_under_either_name_is_refused(tag):
    with pytest.raises(MemsyncError, match="may not contain"):
        records.parse("memory", "x", f"---\ndescription: copied {tag} memory/y @ abc · source: z]\nsource: here\n---\nBody.\n", "memory/x.md")


def test_the_index_digest_covers_the_tag_name(monkeypatch):
    before = records.digest([])
    monkeypatch.setattr(records, "TAG_OPEN", "[orca-memory")
    assert records.digest([]) != before


def test_a_foreign_home_with_legacy_agents_never_reaches_the_real_launchd_or_keychain(home, monkeypatch):
    home.full()
    monkeypatch.delenv("SILEX_MEMORY_SECURITY")
    assert_stops_unchanged(home, EXIT_INVALID, "is not this user's home", "evolve", "lark")


def test_setup_with_only_codex_home_relocated_stops_before_creating_the_new_state_directory(home, monkeypatch, capsys):
    from memsync import __main__ as cli

    home.state(home.old)
    monkeypatch.setenv("HOME", str(home.home))
    monkeypatch.delenv("MEMSYNC_STATE", raising=False)
    monkeypatch.setenv("CODEX_HOME", str(home.root / "elsewhere"))
    monkeypatch.setattr("memsync.how_installed", lambda *a, **k: "tool")
    before = home.fingerprint()

    assert cli.main(["setup"]) == EXIT_INVALID

    assert "still has the orca-memory layout" in capsys.readouterr().err
    assert home.fingerprint() == before
