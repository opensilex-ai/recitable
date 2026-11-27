"""move-store: three target shapes, refusals, a crash at every step, the barrier, agents, and writers that waited."""

from __future__ import annotations

import dataclasses
import json
import os
import plistlib
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from clirepo import CliRepo, doc  # noqa: E402
from memsync import EXIT_LOCKED, StoreMoved  # noqa: E402
from memsync import __main__ as main  # noqa: E402
from memsync.review import listener, state as review_state  # noqa: E402
from reviewfixtures import Review, candidate_body  # noqa: E402
from test_review_install import FakeVenv, installer as review_installer  # noqa: E402
from test_review_listener import RecordingChannel  # noqa: E402

CAPTURE = "ai.opensilex.silex-memory.capture"
DAILY = "ai.opensilex.silex-memory.review-daily"
LISTEN = "ai.opensilex.silex-memory.review-listener"
BEFORE_ASIDE = ["move-after-journal"]
BEFORE_COMMIT = ["move-after-aside", "move-after-stop", "move-after-build", "move-after-reverify"]
AFTER_COMMIT = ["move-after-pointer", "move-after-config", "move-after-rebuild", "move-after-reinstall", "move-after-complete"]
LAUNCHCTL = """#!/bin/bash
printf '%s\\n' "$*" >> "$RECORD"
case "$1" in
  bootstrap) [ -n "${LAUNCHCTL_DROP:-}" ] || touch "$LOADED/$(basename "$3" .plist)" ;;
  bootout) rm -f "$LOADED/${2##*/}" ;;
  print) [ -f "$LOADED/${2##*/}" ] && exit 0; printf 'Could not find service "%s" in domain for user gui: 501\\n' "${2##*/}" >&2; exit 113 ;;
esac
exit 0
"""


class Mac(CliRepo):
    """A legacy Mac by default: the pointer names the tool checkout, which also holds the records."""

    def __init__(self, records=None):
        super().__init__(records=records)
        self.area = self.base / "area"
        self.area.mkdir()
        self.to = self.area / "new-store"
        self.journal = self.state / "move.json"
        self.loaded = self.base / "loaded"
        self.loaded.mkdir()
        fake = self.base / "launchctl"
        fake.write_text(LAUNCHCTL)
        fake.chmod(0o755)
        self.env = {**self.env, "SILEX_MEMORY_LAUNCHCTL": str(fake), "RECORD": str(self.base / "launchctl.log"),
                    "LOADED": str(self.loaded)}
        self.agents_dir = self.home / "Library" / "LaunchAgents"

    def close(self):
        for where, _dirs, files in os.walk(self.base):
            os.chmod(where, 0o700)
            for name in files:
                path = os.path.join(where, name)
                if not os.path.islink(path):
                    os.chmod(path, 0o600)
        super().close()

    def move(self, *args, env=None, to=None):
        return self.memsync("move-store", "--to", str(to or self.to), *args, env=env)

    def named(self) -> Path:
        return Path(json.loads((self.state / "store.json").read_text())["path"])

    def in_git(self, path: Path, *args) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, env=self.env)

    def head(self, path: Path) -> str:
        return self.in_git(path, "rev-parse", "HEAD").stdout.strip()

    def install_capture(self):
        return subprocess.run([sys.executable, str(self.repo / "memsync" / "bin" / "install_capture_agent.py"), "--interpreter", sys.executable],
                              cwd=self.repo, env=self.env, capture_output=True, text=True, check=True)

    def install_review(self):
        Review(self.state).config(channel="lark", app_id="cli_test", open_id="ou_1", repo=str(self.repo))
        review_installer.venv_python(self.repo, self.state, sys.executable, run=FakeVenv())
        return subprocess.run([sys.executable, str(self.repo / "memsync" / "bin" / "install_review_agents.py"), "--interpreter", sys.executable],
                              cwd=self.repo, env=self.env, capture_output=True, text=True, check=True)

    def plists(self) -> list[Path]:
        return sorted(self.agents_dir.glob("*.plist"))

    def plist_store(self, plist: Path) -> str:
        bundle = Path(plistlib.loads(plist.read_bytes())["WorkingDirectory"])
        return json.loads((bundle / "settings.json").read_text())["repo"]

    def make_records_store(self, name="plain") -> Path:
        store = self.area / name
        subprocess.run(["git", "init", "-q", "-b", "main", str(store)], check=True, env=self.env)
        (store / "memory").mkdir()
        (store / "memory" / "fruit.md").write_text(doc())
        self.in_git(store, "add", "memory")
        self.in_git(store, "commit", "-q", "-m", "records")
        (self.state / "store.json").write_text(json.dumps({"path": str(store)}))
        return store

    def bare(self, name="remote.git") -> Path:
        path = self.area / name
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(path)], check=True, env=self.env)
        return path


@pytest.fixture
def mac():
    machine = Mac()
    yield machine
    machine.close()


def moved_cleanly(mac: Mac, result) -> None:
    assert result.returncode == 0, result.stdout + result.stderr
    assert "record store: moved to" in result.stdout
    assert not mac.journal.exists()
    assert mac.named() == mac.to.resolve()


def test_a_legacy_checkout_moves_to_a_fresh_store_of_records_only(mac):
    old = mac.head(mac.repo)
    result = mac.move()
    moved_cleanly(mac, result)
    assert (mac.to / "memory" / "fruit.md").read_text() == doc()
    assert not (mac.to / "memsync").exists()
    assert mac.in_git(mac.to, "remote").stdout.strip() == ""
    assert mac.head(mac.repo) == old and mac.in_git(mac.repo, "status", "--porcelain", "--", "memory", "skill").stdout.strip() == ""
    assert "has no remote" in result.stdout
    assert old not in mac.in_git(mac.to, "log", "--format=%H").stdout


def test_after_a_move_new_records_land_in_the_new_store_only(mac):
    moved_cleanly(mac, mac.move())
    old = mac.head(mac.repo)
    added = mac.memsync("remember", "memory/kiwi", "--description", "Kiwi", "--source", "t", stdin="Kiwi.\n")
    assert added.returncode == 0, added.stderr
    assert (mac.to / "memory" / "kiwi.md").exists() and not (mac.repo / "memory" / "kiwi.md").exists()
    assert mac.head(mac.repo) == old
    assert mac.memsync("status").stdout.count("index:       matches the repo") == 1


def test_a_records_only_store_is_copied_with_its_history_and_origin(mac):
    store = mac.make_records_store()
    mac.in_git(store, "remote", "add", "origin", "https://example.invalid/mine.git")
    mac.memsync("rebuild")
    head = mac.head(store)
    moved_cleanly(mac, mac.move())
    assert mac.head(mac.to) == head
    assert mac.in_git(mac.to, "remote", "get-url", "origin").stdout.strip() == "https://example.invalid/mine.git"
    (mac.to / "extra.txt").write_text("x\n")
    mac.in_git(mac.to, "add", "extra.txt")
    mac.in_git(mac.to, "commit", "-q", "-m", "in the target")
    assert mac.head(store) == head and mac.head(mac.to) != head


def publish_from(first: Mac) -> Path:
    moved_cleanly(first, first.move())
    remote = first.bare()
    assert first.memsync("init", "--store", str(first.to), "--remote", str(remote)).returncode == 0
    pushed = first.memsync("publish", "--yes")
    assert pushed.returncode == 0, pushed.stderr
    return remote


def test_a_second_mac_clones_a_published_store_and_keeps_the_remote():
    first, second = Mac(), Mac()
    try:
        remote = publish_from(first)
        result = second.move("--remote", str(remote))
        moved_cleanly(second, result)
        assert second.in_git(second.to, "remote", "get-url", "origin").stdout.strip() == str(remote)
        assert second.head(second.to) == first.head(first.to)
    finally:
        first.close()
        second.close()


def test_a_second_mac_that_has_diverged_is_refused_by_name_and_changes_nothing():
    first, second = Mac(), Mac({"fruit": doc(body="Different.")})
    try:
        remote = publish_from(first)
        second.install_capture()
        plists = second.plists()
        result = second.move("--remote", str(remote))
        assert result.returncode == 2 and "memory/fruit.md" in result.stderr
        assert second.named() == second.repo and not second.to.exists()
        assert not second.journal.exists() and second.plists() == plists and (second.loaded / CAPTURE).exists()
        assert not any(second.state.glob("move-check-*"))
    finally:
        first.close()
        second.close()


def test_an_empty_remote_is_refused_before_anything_changes(mac):
    result = mac.move("--remote", str(mac.bare()))
    assert result.returncode == 2 and "is empty" in result.stderr
    assert not mac.journal.exists() and mac.named() == mac.repo


def refused_untouched(mac: Mac, result, fragment: str, before: Path) -> None:
    assert result.returncode == 2, result.stdout + result.stderr
    assert fragment in result.stderr
    assert mac.named() == before and not mac.journal.exists()


def test_uncommitted_records_are_refused_with_a_remedy_that_is_not_publish(mac):
    (mac.repo / "memory" / "fruit.md").write_text(doc(body="Edited."))
    result = mac.move()
    refused_untouched(mac, result, "uncommitted record changes", mac.repo)
    assert "git -C" in result.stderr and "Do not use publish" in result.stderr
    assert not mac.to.exists()


def test_a_source_off_main_or_mid_merge_is_refused(mac):
    mac.git("switch", "-q", "-c", "other")
    refused_untouched(mac, mac.move(), "not main", mac.repo)
    mac.git("switch", "-q", "main")
    git_dir = mac.repo / ".git"
    (git_dir / "MERGE_HEAD").write_text("0" * 40 + "\n")
    refused_untouched(mac, mac.move(), "a merge is in progress", mac.repo)


@pytest.mark.parametrize("kind", ["contains-source", "inside-source", "non-empty", "state"])
def test_a_bad_target_is_refused(mac, kind):
    target = {"contains-source": mac.repo.parent, "inside-source": mac.repo / "sub", "state": mac.state / "s"}.get(kind, mac.area / "busy")
    if kind == "non-empty":
        target.mkdir()
        (target / "a").write_text("a")
    result = mac.move(to=target)
    assert result.returncode == 2, result.stdout + result.stderr
    assert not mac.journal.exists() and mac.named() == mac.repo


def corrupt_git(mac: Mac, store: Path, how: str) -> None:
    git = store / ".git"
    if how == "symlink":
        real = mac.area / "real-git"
        git.rename(real)
        git.symlink_to(real)
    elif how == "gitfile":
        real = mac.area / "real-git"
        git.rename(real)
        git.write_text(f"gitdir: {real}\n")
    elif how == "commondir":
        (git / "commondir").write_text("../other\n")
    elif how == "alternates":
        (git / "objects" / "info").mkdir(exist_ok=True)
        (git / "objects" / "info" / "alternates").write_text("/elsewhere/objects\n")
    else:
        (mac.area / "shared-refs").mkdir()
        (git / "refs" / "shared").symlink_to(mac.area / "shared-refs")


@pytest.mark.parametrize("how", ["symlink", "gitfile", "commondir", "alternates", "nested-symlink"])
def test_a_store_that_depends_on_another_repository_is_refused(mac, how):
    store = mac.make_records_store()
    mac.memsync("rebuild")
    corrupt_git(mac, store, how)
    result = mac.move()
    assert result.returncode == 2, result.stdout + result.stderr
    assert not mac.to.exists() and not mac.journal.exists()


def test_a_symlinked_record_directory_is_refused_for_a_copy(mac):
    store = mac.make_records_store()
    mac.memsync("rebuild")
    (store / "memory").rename(mac.area / "shared-memory")
    (store / "memory").symlink_to(mac.area / "shared-memory")
    mac.in_git(store, "add", "-A")
    mac.in_git(store, "commit", "-q", "-m", "linked")
    result = mac.move()
    assert result.returncode == 2 and "symlink" in result.stderr
    assert not mac.to.exists() and not mac.journal.exists()


def test_a_custom_worktree_setting_is_refused_for_a_copy(mac):
    store = mac.make_records_store()
    mac.memsync("rebuild")
    mac.in_git(store, "config", "core.worktree", str(store))
    result = mac.move()
    assert result.returncode == 2 and "core.worktree" in result.stderr
    assert not mac.to.exists() and not mac.journal.exists()


def test_a_worktree_set_in_worktree_config_is_refused_for_a_copy(mac):
    store = mac.make_records_store()
    mac.memsync("rebuild")
    mac.in_git(store, "config", "extensions.worktreeConfig", "true")
    (store / ".git" / "config.worktree").write_text(f"[core]\n\tworktree = {store}\n")
    result = mac.move()
    assert result.returncode == 2 and "worktree" in result.stderr
    assert not mac.to.exists() and not mac.journal.exists()


def test_a_preflight_clone_left_by_a_hard_kill_is_reported_and_left_alone(mac):
    leftover = mac.state / "move-check-abc123"
    leftover.mkdir()
    (leftover / "clone").write_text("records")
    result = mac.move()
    moved_cleanly(mac, result)
    assert str(leftover) in result.stderr and (leftover / "clone").read_text() == "records"


def test_an_earlier_staging_directory_is_reported_and_left_alone(mac):
    leftover = mac.area / "new-store.tmp-000"
    leftover.mkdir()
    (leftover / "keep.txt").write_text("mine")
    result = mac.move()
    moved_cleanly(mac, result)
    assert str(leftover) in result.stderr and (leftover / "keep.txt").read_text() == "mine"


def test_only_one_review_agent_is_refused_before_anything_changes(mac):
    mac.install_review()
    (mac.agents_dir / f"{LISTEN}.plist").unlink()
    result = mac.move()
    assert result.returncode == 2 and "only one of the two review agents" in result.stderr
    assert not mac.journal.exists() and (mac.agents_dir / f"{DAILY}.plist").exists()


def test_an_unrecognised_agent_is_refused_before_anything_changes(mac):
    mac.agents_dir.mkdir(parents=True, exist_ok=True)
    (mac.agents_dir / "ai.opensilex.silex-memory.other.plist").write_bytes(plistlib.dumps({"Label": "x"}))
    result = mac.move()
    assert result.returncode == 2 and "unrecognised" in result.stderr
    assert not mac.journal.exists()


def test_no_pointer_is_refused(mac):
    (mac.state / "store.json").unlink()
    assert mac.move().returncode == 2


def test_a_custom_state_directory_is_refused(mac):
    assert mac.move(env={"MEMSYNC_STATE": str(mac.base / "elsewhere")}).returncode == 2


def test_a_journal_for_another_move_is_refused(mac):
    assert mac.move(env={"MEMSYNC_CRASH_AT": "move-after-journal"}).returncode == 137
    other = mac.move(to=mac.area / "elsewhere")
    assert other.returncode == 2 and "an unfinished move goes to" in other.stderr


def test_a_held_capture_lock_refuses_before_anything_changes(mac):
    Review(mac.state)
    holder = subprocess.Popen([sys.executable, "-c", (
        "import fcntl, os, sys, time\n"
        "fd = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT, 0o600)\n"
        "fcntl.flock(fd, fcntl.LOCK_EX)\n"
        "print('held', flush=True)\n"
        "time.sleep(60)\n"), str(mac.state / "capture" / "run.lock")], stdout=subprocess.PIPE, text=True)
    try:
        holder.stdout.readline()
        result = mac.move()
        assert result.returncode == EXIT_LOCKED, result.stderr
        assert not mac.journal.exists() and mac.named() == mac.repo
    finally:
        holder.kill()
        holder.wait()


def crashed(mac: Mac, point: str):
    result = mac.move(env={"MEMSYNC_CRASH_AT": point})
    assert result.returncode == 137, result.stdout + result.stderr
    assert mac.journal.exists()


def assert_barrier(mac: Mac) -> None:
    remembered = mac.memsync("remember", "memory/late", "--description", "Late", "--source", "t", stdin="Late.\n")
    assert remembered.returncode == EXIT_LOCKED and "move is unfinished" in remembered.stderr
    assert mac.memsync("init").returncode == EXIT_LOCKED
    status = mac.memsync("status")
    assert status.returncode == 1 and "move is unfinished" in status.stdout


def assert_finished(mac: Mac) -> None:
    assert not mac.journal.exists() and mac.named() == mac.to.resolve()
    assert not (mac.state / "move-plists").exists()
    for plist in mac.plists():
        assert mac.plist_store(plist) == str(mac.to.resolve())
        assert (mac.loaded / plist.stem).exists()


@pytest.mark.parametrize("point", BEFORE_ASIDE + BEFORE_COMMIT + AFTER_COMMIT)
def test_a_crash_at_any_step_blocks_writers_and_a_rerun_finishes(mac, point):
    mac.install_capture()
    crashed(mac, point)
    assert_barrier(mac)
    if point in AFTER_COMMIT:
        assert mac.named() == mac.to.resolve()
    else:
        assert mac.named() == mac.repo
    if point in BEFORE_COMMIT:
        assert mac.plists() == []
    moved_cleanly(mac, mac.move())
    assert_finished(mac)
    assert len(mac.plists()) == 1
    assert (mac.to / "memory" / "fruit.md").read_text() == doc()


@pytest.mark.parametrize("point", BEFORE_ASIDE + BEFORE_COMMIT)
def test_abort_before_the_commit_restores_the_agents_and_keeps_both_stores(mac, point):
    mac.install_capture()
    crashed(mac, point)
    result = mac.memsync("move-store", "--abort")
    assert result.returncode == 0, result.stderr
    assert not mac.journal.exists() and mac.named() == mac.repo
    assert [p.stem for p in mac.plists()] == [CAPTURE] and (mac.loaded / CAPTURE).exists()
    assert mac.plist_store(mac.plists()[0]) == str(mac.repo)
    assert not (mac.state / "move-plists").exists()
    if point in ("move-after-build", "move-after-reverify"):
        assert mac.to.exists() and str(mac.to) in result.stdout
    added = mac.memsync("remember", "memory/kiwi", "--description", "Kiwi", "--source", "t", stdin="Kiwi.\n")
    assert added.returncode == 0 and (mac.repo / "memory" / "kiwi.md").exists()


@pytest.mark.parametrize("point", AFTER_COMMIT)
def test_abort_after_the_commit_is_refused(mac, point):
    crashed(mac, point)
    result = mac.memsync("move-store", "--abort")
    assert result.returncode == 2 and "passed its commit point" in result.stderr
    assert mac.journal.exists() and mac.named() == mac.to.resolve()


FOREIGN = plistlib.dumps({"Label": CAPTURE, "ProgramArguments": ["/bin/sh", "-c", "true"]})


def _launchctl_calls(mac: Mac) -> list[str]:
    record = Path(mac.env["RECORD"])
    return record.read_text().splitlines() if record.exists() else []


@pytest.mark.parametrize("point", BEFORE_ASIDE + BEFORE_COMMIT)
def test_a_foreign_plist_that_appeared_after_a_crash_stops_the_rerun_and_the_abort(mac, point):
    mac.install_capture()
    crashed(mac, point)
    live = mac.agents_dir / f"{CAPTURE}.plist"
    live.write_bytes(FOREIGN)
    calls = len(_launchctl_calls(mac))
    for result in (mac.move(), mac.memsync("move-store", "--abort")):
        assert result.returncode == 2 and f"{live} is not ours" in result.stderr, result.stderr
    assert live.read_bytes() == FOREIGN and mac.journal.exists()
    assert not any(c.startswith(("bootout", "bootstrap")) for c in _launchctl_calls(mac)[calls:])


def test_a_set_aside_plist_replaced_by_a_foreign_one_is_never_restored(mac):
    mac.install_capture()
    crashed(mac, "move-after-stop")
    aside = mac.state / "move-plists" / f"{CAPTURE}.plist"
    aside.write_bytes(FOREIGN)
    result = mac.memsync("move-store", "--abort")
    assert result.returncode == 2 and f"{aside} is not ours" in result.stderr
    assert not (mac.agents_dir / f"{CAPTURE}.plist").exists() and aside.read_bytes() == FOREIGN


def test_a_label_loaded_with_no_plist_after_a_crash_stops_the_rerun(mac):
    mac.install_capture()
    crashed(mac, "move-after-stop")
    (mac.state / "move-plists" / f"{CAPTURE}.plist").unlink()
    (mac.loaded / CAPTURE).touch()
    calls = len(_launchctl_calls(mac))
    for result in (mac.move(), mac.memsync("move-store", "--abort")):
        assert result.returncode == 2 and "no plist of ours" in result.stderr, result.stderr
    assert not any(c.startswith(("bootout", "bootstrap")) for c in _launchctl_calls(mac)[calls:])


def test_a_reinstalled_plist_given_a_program_override_after_a_crash_is_not_taken_as_moved(mac):
    mac.install_capture()
    crashed(mac, "move-after-reinstall")
    live = mac.agents_dir / f"{CAPTURE}.plist"
    data = plistlib.loads(live.read_bytes())
    data["Program"] = "/bin/sh"
    live.write_bytes(plistlib.dumps(data))
    result = mac.move()
    assert result.returncode == 2 and f"{live} is not ours" in result.stderr, result.stderr
    assert mac.journal.exists() and plistlib.loads(live.read_bytes())["Program"] == "/bin/sh"


def test_a_reinstalled_plist_pointed_back_at_the_old_runner_is_not_taken_as_moved(mac):
    mac.install_capture()
    old = plistlib.loads((mac.agents_dir / f"{CAPTURE}.plist").read_bytes())
    crashed(mac, "move-after-reinstall")
    live = mac.agents_dir / f"{CAPTURE}.plist"
    data = plistlib.loads(live.read_bytes())
    data["ProgramArguments"] = old["ProgramArguments"]
    live.write_bytes(plistlib.dumps(data))
    result = mac.move()
    assert result.returncode == 2 and f"{live} is not ours" in result.stderr, result.stderr
    assert mac.journal.exists()


def test_a_reinstalled_runner_linked_back_to_the_old_bundle_is_not_taken_as_moved(mac):
    mac.install_capture()
    old = Path(plistlib.loads((mac.agents_dir / f"{CAPTURE}.plist").read_bytes())["ProgramArguments"][3])
    crashed(mac, "move-after-reinstall")
    live = mac.agents_dir / f"{CAPTURE}.plist"
    runner = Path(plistlib.loads(live.read_bytes())["ProgramArguments"][3])
    assert runner != old
    runner.parent.chmod(0o700)
    runner.unlink()
    runner.symlink_to(old)
    result = mac.move()
    assert result.returncode == 2 and f"{live} is not ours" in result.stderr, result.stderr
    assert mac.journal.exists()


def test_a_rerun_finds_an_agent_whose_plist_was_written_but_never_bootstrapped(mac):
    mac.install_capture()
    crashed(mac, "move-after-reinstall")
    (mac.loaded / CAPTURE).unlink()
    moved_cleanly(mac, mac.move())
    assert (mac.loaded / CAPTURE).exists()


def test_an_agent_launchd_never_registered_keeps_the_move_open(mac):
    mac.install_capture()
    result = mac.move(env={"LAUNCHCTL_DROP": "1"})
    assert result.returncode == 1 and "is not installed against" in result.stderr
    assert mac.journal.exists()
    moved_cleanly(mac, mac.move())


def test_a_crash_after_reinstall_does_not_stop_the_new_agents_on_rerun(mac):
    mac.install_capture()
    crashed(mac, "move-after-reinstall")
    record = Path(mac.env["RECORD"])
    calls = len(record.read_text().splitlines())
    moved_cleanly(mac, mac.move())
    assert "bootout" not in "".join(record.read_text().splitlines()[calls:])


def test_both_review_agents_and_capture_are_reinstalled_against_the_new_store(mac):
    mac.install_capture()
    mac.install_review()
    assert {p.stem for p in mac.plists()} == {CAPTURE, DAILY, LISTEN}
    moved_cleanly(mac, mac.move())
    assert_finished(mac)
    assert {p.stem for p in mac.plists()} == {CAPTURE, DAILY, LISTEN}
    assert json.loads((mac.state / "review" / "config.json").read_text())["repo"] == str(mac.to.resolve())


def test_the_evolve_agent_is_reinstalled_against_the_new_store_with_its_role(mac):
    subprocess.run([sys.executable, str(mac.repo / "memsync" / "bin" / "install_evolve_agent.py"), "--role", "scan",
                    "--interpreter", sys.executable], cwd=mac.repo, env=mac.env, capture_output=True, text=True, check=True)
    assert {p.stem for p in mac.plists()} == {"ai.opensilex.silex-memory.evolve"}
    moved_cleanly(mac, mac.move())
    assert_finished(mac)
    bundle = Path(plistlib.loads(mac.plists()[0].read_bytes())["WorkingDirectory"])
    settings = json.loads((bundle / "settings.json").read_text())
    assert (settings["role"], settings["repo"]) == ("scan", str(mac.to.resolve()))


def _evolve_listener_beside(mac):
    """A listener plist as the installer writes it: the daily agent's bundle, run in listen mode."""
    daily = next(p for p in mac.plists() if p.stem == "ai.opensilex.silex-memory.evolve")
    data = plistlib.loads(daily.read_bytes())
    data["Label"] = "ai.opensilex.silex-memory.evolve-listener"
    data["ProgramArguments"] = data["ProgramArguments"] + ["listen"]
    listener = daily.with_name("ai.opensilex.silex-memory.evolve-listener.plist")
    listener.write_bytes(plistlib.dumps(data))
    return listener


def test_a_move_reinstalls_the_evolve_listener_with_lark(mac):
    subprocess.run([sys.executable, str(mac.repo / "memsync" / "bin" / "install_evolve_agent.py"), "--role", "scan",
                    "--interpreter", sys.executable], cwd=mac.repo, env=mac.env, capture_output=True, text=True, check=True)
    _evolve_listener_beside(mac)
    result = mac.move()
    # A scan Mac never has a listener, so the forwarded --lark meets the installer's own refusal: proof it was passed.
    assert result.returncode == 1 and "--lark needs --role host" in result.stderr


def test_a_lone_evolve_listener_is_refused_before_anything_changes(mac):
    subprocess.run([sys.executable, str(mac.repo / "memsync" / "bin" / "install_evolve_agent.py"), "--role", "scan",
                    "--interpreter", sys.executable], cwd=mac.repo, env=mac.env, capture_output=True, text=True, check=True)
    listener = _evolve_listener_beside(mac)
    next(p for p in mac.plists() if p.stem == "ai.opensilex.silex-memory.evolve").unlink()
    result = mac.move()
    assert result.returncode == 2 and "listener is installed without the evolve agent" in result.stderr
    assert not mac.journal.exists() and listener.exists()


def test_a_foreign_listener_beside_our_evolve_agent_is_refused_before_anything_changes(mac):
    subprocess.run([sys.executable, str(mac.repo / "memsync" / "bin" / "install_evolve_agent.py"), "--role", "scan",
                    "--interpreter", sys.executable], cwd=mac.repo, env=mac.env, capture_output=True, text=True, check=True)
    listener = _evolve_listener_beside(mac)
    listener.write_bytes(plistlib.dumps({"Label": listener.stem, "ProgramArguments": ["/bin/sh", "-c", "true"]}))
    record = Path(mac.env["RECORD"])
    calls = len(record.read_text().splitlines()) if record.exists() else 0
    result = mac.move()
    assert result.returncode == 2 and f"{listener} is not ours" in result.stderr
    assert not mac.journal.exists() and listener.exists() and not (mac.state / "move-plists").exists()
    assert "bootout" not in "".join(record.read_text().splitlines()[calls:] if record.exists() else [])


def test_the_capture_agent_keeps_its_custom_settings(mac):
    subprocess.run([sys.executable, str(mac.repo / "memsync" / "bin" / "install_capture_agent.py"), "--interpreter", sys.executable,
                    "--port", "12345", "--ollama", "/bin/echo"], cwd=mac.repo, env=mac.env, capture_output=True, text=True, check=True)
    moved_cleanly(mac, mac.move())
    bundle = Path(plistlib.loads(mac.plists()[0].read_bytes())["WorkingDirectory"])
    settings = json.loads((bundle / "settings.json").read_text())
    assert (settings["port"], settings["ollama"], settings["repo"]) == (12345, "/bin/echo", str(mac.to.resolve()))


def test_a_pointer_changed_by_something_else_gets_forward_recovery_only(mac):
    crashed(mac, "move-after-build")
    (mac.state / "store.json").write_text(json.dumps({"path": str(mac.area / "third")}))
    rerun = mac.move()
    assert rerun.returncode == 2 and "Abort is not possible" in rerun.stderr
    assert mac.memsync("move-store", "--abort").returncode == 2


def test_a_hand_repaired_pointer_cannot_finish_a_move_that_never_verified(mac):
    crashed(mac, "move-after-stop")
    subprocess.run(["git", "init", "-q", "-b", "main", str(mac.to)], check=True, env=mac.env)
    (mac.to / "x").write_text("x")
    mac.in_git(mac.to, "add", "x")
    mac.in_git(mac.to, "commit", "-q", "-m", "not the records")
    (mac.state / "store.json").write_text(json.dumps({"path": str(mac.to.resolve())}))
    result = mac.move()
    assert result.returncode == 2 and "memory/fruit.md" in result.stderr
    assert mac.journal.exists()


def test_a_missing_target_after_the_commit_is_refused_with_no_rollback(mac):
    crashed(mac, "move-after-pointer")
    mac.to.rename(mac.area / "gone")
    rerun = mac.move()
    assert rerun.returncode == 2 and "no rollback" in rerun.stderr


def test_a_journal_that_cannot_be_read_is_refused_and_not_deleted(mac):
    mac.journal.write_text("{not json")
    result = mac.memsync("remember", "memory/late", "--description", "L", "--source", "t", stdin="L.\n")
    assert result.returncode == 2 and "do not delete it" in result.stderr
    assert mac.journal.exists()


def test_an_old_pull_record_does_not_survive_the_move(mac):
    (mac.state / "last-pull.json").write_text(json.dumps({"time": 1, "result": "abc1234"}))
    moved_cleanly(mac, mac.move())
    assert not (mac.state / "last-pull.json").exists()


def test_a_stale_pending_intent_does_not_trap_the_move(mac):
    Review(mac.state)
    intent = mac.state / "capture" / "intents" / f"{'b' * 16}.json"
    intent.parent.mkdir(parents=True, exist_ok=True)
    intent.write_text(json.dumps({"id": "b" * 16, "relpath": "memory/tea.md", "record_sha256": "c" * 64, "before": "absent", "overwrite": False}))
    old = time.time() - 900
    os.utime(intent, (old, old))
    result = mac.move()
    moved_cleanly(mac, result)
    assert "capture intents: FAIL" in result.stdout and "separate problem" in result.stdout


def test_a_pending_intent_completes_against_a_fresh_store(mac):
    review = Review(mac.state)
    candidate = review.candidate(*candidate_body(1), name="tea")
    intent = mac.state / "capture" / "intents" / f"{candidate.id}.json"
    intent.parent.mkdir(parents=True, exist_ok=True)
    intent.write_text(json.dumps({"id": candidate.id, "relpath": "memory/tea.md", "record_sha256": "c" * 64,
                                  "before": "absent", "overwrite": False}))
    moved_cleanly(mac, mac.move())
    accepted = mac.memsync("inbox", "accept", candidate.id)
    assert accepted.returncode == 0, accepted.stdout + accepted.stderr
    assert (mac.to / "memory" / "tea.md").exists() and not (mac.repo / "memory" / "tea.md").exists()
    assert not intent.exists()


def point_at(state: Path, path: Path) -> None:
    (path / ".git").mkdir(parents=True, exist_ok=True)
    (state / "store.json").write_text(json.dumps({"path": str(path)}))


def journal_for(state: Path, source: Path, target: Path) -> None:
    (state / "move.json").write_text(json.dumps({"from": str(source), "to": str(target), "remote": None, "shape": "fresh", "agents": []}))


@pytest.mark.parametrize("kind", ["pointer-changed", "journal-present"])
def test_a_rebuild_that_waited_across_a_move_does_not_touch_the_index(tmp_path, monkeypatch, kind):
    monkeypatch.setattr(main, "state_dir", lambda: tmp_path)
    built = []
    monkeypatch.setattr(main, "rebuild", lambda repo, force=False: built.append(repo))
    old, new = tmp_path / "old", tmp_path / "new"
    point_at(tmp_path, old)
    outcome = {}

    def waiter():
        try:
            main.review_rebuild(old)()
        except StoreMoved as error:
            outcome["error"] = error

    with main.held_lock():
        thread = threading.Thread(target=waiter)
        thread.start()
        time.sleep(0.4)
        if kind == "pointer-changed":
            point_at(tmp_path, new)
        else:
            journal_for(tmp_path, old, new)
    thread.join(10)
    assert isinstance(outcome.get("error"), StoreMoved) and built == []


@pytest.mark.parametrize("kind", ["pointer-changed", "journal-present"])
def test_a_press_waiting_at_the_lock_survives_a_move_and_replays(tmp_path, monkeypatch, kind):
    monkeypatch.setattr(main, "state_dir", lambda: tmp_path)
    review = Review(tmp_path)
    review.config()
    old, new = review.repo_path, tmp_path / "new"
    point_at(tmp_path, old)
    candidate = review.candidate(*candidate_body(1), name="record-1")
    review.verdict(candidate, keep=True)
    digest = review.digest(shown=(candidate.id,), ref="om_card")
    review_state.enqueue(review.lay, review_state.Press("ev_1", "ou_1", "om_card", digest.id, "accept_shown"))
    repo = dataclasses.replace(review.repo(), held_lock=lambda: main.store_lock(old))
    moved = []
    results = {}

    def worker():
        results["applied"] = listener.work(review.lay, RecordingChannel(review.lay), repo=repo, on_moved=lambda: moved.append(True))

    with main.held_lock():
        thread = threading.Thread(target=worker)
        thread.start()
        time.sleep(0.4)
        if kind == "pointer-changed":
            point_at(tmp_path, new)
        else:
            journal_for(tmp_path, old, new)
    thread.join(10)
    assert moved == [True] and results["applied"] == 0
    assert review_state.read_done(review.lay, "ev_1") is None
    assert [claim.event_id for claim in review_state.claims(review.lay)] == ["ev_1"]
    log = (review.lay.root / "listener.log").read_text()
    assert "waits" in log and "failed" not in log and "needs-terminal" not in log
    assert not (old / "memory" / "record-1.md").exists()

    (tmp_path / "move.json").unlink(missing_ok=True)
    point_at(tmp_path, new)
    review.repo_path = new
    (new / "memory").mkdir(exist_ok=True)
    fresh = dataclasses.replace(review.repo(), held_lock=lambda: main.store_lock(new))
    assert listener.work(review.lay, RecordingChannel(review.lay), repo=fresh, on_moved=lambda: moved.append("again")) == 1
    assert moved == [True] and review_state.read_done(review.lay, "ev_1")["items"][0]["outcome"] == "accepted"
    assert (new / "memory" / "record-1.md").exists() and not (old / "memory" / "record-1.md").exists()


def test_the_evolve_host_is_not_asked_for_the_capture_check_while_a_move_reinstalls_it(mac):
    """The check reads the store, which refuses every ordinary reader until the move ends (found on a real host,
    2026-11-26: the reinstall failed and left the move unfinished)."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("evolve_installer_in_move", mac.repo / "memsync" / "bin" / "install_evolve_agent.py")
    installer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(installer)
    assert installer.needs_capture_check("host", mac.state)

    crashed = mac.move(env={"MEMSYNC_CRASH_AT": "move-after-rebuild"})
    assert crashed.returncode == 137
    assert not installer.needs_capture_check("host", mac.state)

    moved_cleanly(mac, mac.move())
    assert installer.needs_capture_check("host", mac.state)
    assert not installer.needs_capture_check("scan", mac.state)
