"""The record store: `init` makes or adopts one Git repository, refuses and changes nothing otherwise, and writes its
pointer last, so a crash at any step reruns clean. The real CLI runs in a throwaway home with fake memU."""

from __future__ import annotations

import json
import os
import plistlib
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from clirepo import CliRepo, doc  # noqa: E402
from memsync import EXIT_OFFLINE, MemsyncError, store  # noqa: E402

NO_IDENTITY = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
AUTHOR_KEYS = ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "EMAIL")


class Machine(CliRepo):
    """A tool checkout with no pointer and no index yet, and a place for stores outside it."""

    def __init__(self):
        super().__init__(records={}, rebuild=False)
        (self.state / "store.json").unlink()
        self.env = {k: v for k, v in self.env.items() if k not in AUTHOR_KEYS}
        self.pointer = self.state / "store.json"
        self.area = self.base / "area"
        self.area.mkdir()
        self.store = self.area / "store"

    def init(self, *args, env=None):
        return self.memsync("init", *args, env=env)

    def init_store(self, *args, env=None):
        return self.init("--store", str(self.store), *args, env=env)

    def bare(self, name: str = "remote.git") -> Path:
        path = self.area / name
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(path)], check=True, env=self.env)
        return path

    def in_repo(self, path: Path, *args, env=None) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, env={**self.env, **(env or {})})

    def named(self) -> Path | None:
        return Path(json.loads(self.pointer.read_text())["path"]) if self.pointer.exists() else None

    def head(self, path: Path) -> str:
        return self.in_repo(path, "rev-parse", "HEAD").stdout.strip()

    def make_repo(self, path: Path, branch: str = "main", commit: bool = True) -> Path:
        subprocess.run(["git", "init", "-q", "-b", branch, str(path)], check=True, env=self.env)
        if commit:
            (path / "seed.txt").write_text("seed\n")
            self.in_repo(path, "add", "seed.txt")
            self.in_repo(path, "commit", "-q", "-m", "seed")
        return path


@pytest.fixture
def m():
    machine = Machine()
    yield machine
    machine.close()


def refused(result, fragment: str) -> None:
    assert result.returncode == 2, result.stdout + result.stderr
    assert fragment in result.stderr, result.stderr


def test_a_new_store_is_a_committed_repository_on_main_and_the_pointer_is_private(m):
    result = m.init_store()
    assert result.returncode == 0, result.stderr
    assert m.named() == m.store.resolve()
    assert m.in_repo(m.store, "symbolic-ref", "--short", "HEAD").stdout.strip() == "main"
    assert m.head(m.store)
    assert (m.store / ".gitignore").read_text() == ".DS_Store\n"
    assert (m.store / "memory").is_dir() and (m.store / "skill").is_dir()
    assert m.in_repo(m.store, "status", "--porcelain").stdout == ""
    assert stat.S_IMODE(m.pointer.stat().st_mode) == 0o600
    assert m.manifest()["records"] == []


def test_the_default_store_is_in_the_home_directory(m):
    assert m.init().returncode == 0
    assert m.named() == (m.home / ".silex-memory").resolve()


def test_an_empty_directory_becomes_the_store(m):
    m.store.mkdir()
    assert m.init_store().returncode == 0
    assert (m.store / ".git").is_dir()


def test_a_missing_parent_is_created(m):
    m.store = m.area / "deep" / "er" / "store"
    assert m.init_store().returncode == 0
    assert (m.store / ".git").is_dir()


def test_records_go_to_the_store_not_the_tool(m):
    assert m.init_store().returncode == 0
    result = m.memsync("remember", "memory/fruit", "--description", "Fruit", "--source", "t", stdin="Persimmon.")
    assert result.returncode == 0, result.stderr
    assert (m.store / "memory" / "fruit.md").exists()
    assert not (m.repo / "memory").exists()
    assert m.memsync("validate").stdout.strip().startswith("1")


def test_cloning_an_empty_remote_gives_main_with_a_commit(m):
    remote = m.bare()
    assert m.init_store("--remote", str(remote)).returncode == 0
    assert m.in_repo(m.store, "symbolic-ref", "--short", "HEAD").stdout.strip() == "main"
    assert m.in_repo(m.store, "remote", "get-url", "origin").stdout.strip() == str(remote)
    assert m.head(m.store)


def test_an_empty_remote_with_a_non_main_head_still_gives_main(m):
    remote = m.area / "master.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "master", str(remote)], check=True, env=m.env)
    assert m.init_store("--remote", str(remote)).returncode == 0
    assert m.in_repo(m.store, "symbolic-ref", "--short", "HEAD").stdout.strip() == "main"


def test_cloning_a_remote_with_records_indexes_them(m):
    source = m.make_repo(m.area / "other")
    (source / "memory").mkdir()
    (source / "memory" / "fruit.md").write_text(doc())
    m.in_repo(source, "add", "memory")
    m.in_repo(source, "commit", "-q", "-m", "record")
    remote = m.area / "with-records.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(source), str(remote)], check=True, env=m.env)
    assert m.init_store("--remote", str(remote)).returncode == 0
    assert m.manifest()["records"] == [["memory", "fruit"]]


def test_a_remote_holding_only_a_tag_is_refused_and_changes_nothing(m):
    source = m.area / "tagged"
    subprocess.run(["git", "init", "-q", "-b", "main", str(source)], check=True, env=m.env)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(source), "commit", "-q", "--allow-empty", "-m", "c"],
                   check=True, env=m.env)
    subprocess.run(["git", "-C", str(source), "tag", "v1"], check=True, env=m.env)
    remote = m.area / "tag-only.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True, env=m.env)
    subprocess.run(["git", "-C", str(source), "push", "-q", str(remote), "refs/tags/v1"], check=True, env=m.env)
    refused(m.init_store("--remote", str(remote)), "no main")
    assert not m.store.exists() and not m.pointer.exists()


def test_a_failed_remote_query_after_the_clone_is_offline(m, monkeypatch):
    remote = m.bare()
    real = store._git

    def failing(cwd, *args):
        if args[0] == "ls-remote":
            return subprocess.CompletedProcess(args, 128, "", "fatal: could not read from remote")
        return real(cwd, *args)

    monkeypatch.setattr(store, "_git", failing)
    for key, value in NO_IDENTITY.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(MemsyncError) as caught:
        store._stage_clone(m.area / "staging", str(remote))
    assert caught.value.code == EXIT_OFFLINE and "could not read" in str(caught.value)


def test_a_remote_with_no_main_is_refused(m):
    source = m.make_repo(m.area / "other", branch="trunk")
    remote = m.area / "trunk.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(source), str(remote)], check=True, env=m.env)
    refused(m.init_store("--remote", str(remote)), "no main")
    assert not m.store.exists() and m.named() is None
    assert list(m.area.glob("store.tmp-*")) == []


def test_a_valid_repository_is_adopted(m):
    m.make_repo(m.store)
    before = m.head(m.store)
    assert m.init_store().returncode == 0
    assert m.named() == m.store.resolve() and m.head(m.store) == before


def test_adopting_adds_a_missing_origin(m):
    m.make_repo(m.store)
    remote = m.bare()
    assert m.init_store("--remote", str(remote)).returncode == 0
    assert m.in_repo(m.store, "remote", "get-url", "origin").stdout.strip() == str(remote)


def test_adopting_refuses_a_different_origin(m):
    m.make_repo(m.store)
    m.in_repo(m.store, "remote", "add", "origin", "https://example.invalid/a.git")
    refused(m.init_store("--remote", str(m.bare())), "already has origin")
    assert m.named() is None


@pytest.mark.parametrize("build,fragment", [
    (lambda m: m.make_repo(m.store, branch="feature"), "is on feature"),
    (lambda m: m.make_repo(m.store, commit=False), "no commit"),
    (lambda m: subprocess.run(["git", "init", "-q", "--bare", str(m.store)], check=True, env=m.env), "bare"),
    (lambda m: (m.store.mkdir(), (m.store / "notes.txt").write_text("mine\n")), "not empty"),
])
def test_what_cannot_be_a_store_is_refused_and_left_alone(m, build, fragment):
    build(m)
    before = sorted(str(p) for p in m.store.rglob("*"))
    refused(m.init_store(), fragment)
    assert sorted(str(p) for p in m.store.rglob("*")) == before and m.named() is None


@pytest.mark.parametrize("state", ["absent", "empty", "full"])
def test_a_path_inside_another_repository_is_refused(m, state):
    outer = m.make_repo(m.area / "outer")
    m.store = outer / "sub"
    if state != "absent":
        m.store.mkdir()
    if state == "full":
        (m.store / "x.txt").write_text("x\n")
    refused(m.init_store(), "inside another Git repository")
    assert m.named() is None


def test_a_store_and_the_state_directory_may_not_contain_each_other(m):
    m.store = m.state / "records"
    refused(m.init_store(), "must not contain each other")
    assert not m.store.exists()
    m.store = m.state.parent
    refused(m.init_store(), "must not contain each other")


def test_a_second_store_is_refused_and_a_rerun_changes_nothing(m):
    assert m.init_store().returncode == 0
    head, stamp = m.head(m.store), m.pointer.stat().st_mtime_ns
    assert m.init_store().returncode == 0
    assert m.head(m.store) == head and m.pointer.stat().st_mtime_ns == stamp
    other = m.area / "other"
    refused(m.init("--store", str(other)), "this machine's store is")
    assert not other.exists() and m.named() == m.store.resolve()


def test_a_rerun_does_not_require_main_but_still_refuses_another_origin(m):
    assert m.init_store().returncode == 0
    m.in_repo(m.store, "checkout", "-q", "-b", "feature")
    assert m.init_store().returncode == 0
    m.in_repo(m.store, "remote", "add", "origin", "https://example.invalid/a.git")
    refused(m.init_store("--remote", "https://example.invalid/b.git"), "already has origin")


def test_no_git_identity_still_makes_the_first_commit_and_a_publish_commit(m):
    assert m.init_store(env=NO_IDENTITY).returncode == 0
    result = m.memsync("remember", "memory/fruit", "--description", "Fruit", "--source", "t", stdin="Persimmon.", env=NO_IDENTITY)
    assert result.returncode == 0, result.stderr
    published = m.memsync("publish", "--yes", env=NO_IDENTITY)
    assert published.returncode == 4, published.stdout + published.stderr
    authors = m.in_repo(m.store, "log", "--format=%an", env=NO_IDENTITY).stdout.split()
    assert len(authors) == 2 and set(authors) == {"silex-memory"}
    assert m.in_repo(m.store, "status", "--porcelain", env=NO_IDENTITY).stdout == ""


def test_an_identity_field_the_user_set_is_kept(m):
    config = m.area / "gitconfig"
    config.write_text("[user]\n\tname = Someone\n")
    env = {"GIT_CONFIG_GLOBAL": str(config), "GIT_CONFIG_NOSYSTEM": "1"}
    assert m.init_store(env=env).returncode == 0
    local = m.in_repo(m.store, "config", "--local", "--list", env=env).stdout
    assert "user.email=silex-memory@localhost" in local and "user.name" not in local
    assert m.in_repo(m.store, "log", "-1", "--format=%an", env=env).stdout.strip() == "Someone"


def test_a_failed_rebuild_leaves_no_pointer_and_the_rerun_converges(m):
    m.stop_endpoint()
    assert m.init_store().returncode == 5
    assert m.named() is None and (m.store / ".git").is_dir()
    m.server, m.control = _restart(m)
    assert m.init_store().returncode == 0
    assert m.named() == m.store.resolve()


def _restart(m):
    import fake_embed

    server = fake_embed.serve(m.control)
    m.config_env.write_text(fake_embed.config_env_text(fake_embed.base_url(m.control), db=str(m.state / "current" / "memu.sqlite3")))
    return server, m.control


@pytest.mark.parametrize("point", ["init-after-stage", "init-after-rename", "init-after-origin", "after-manifest", "init-after-rebuild"])
def test_a_crash_at_each_step_reruns_clean(m, point):
    remote = m.bare()
    crashed = m.init_store("--remote", str(remote), env={"MEMSYNC_CRASH_AT": point})
    assert crashed.returncode == 137, crashed.stderr
    assert m.named() is None
    if point == "init-after-stage":
        assert not m.store.exists() and len(list(m.area.glob("store.tmp-*"))) == 1
    rerun = m.init_store("--remote", str(remote))
    assert rerun.returncode == 0, rerun.stderr
    assert m.named() == m.store.resolve() and m.head(m.store)
    assert m.in_repo(m.store, "remote", "get-url", "origin").stdout.strip() == str(remote)
    if point == "init-after-stage":
        assert "leftover store.tmp-" in rerun.stdout


def live_index(m: Machine) -> str:
    (m.state / "store.json").write_text(json.dumps({"path": str(m.repo)}))
    m.write("fruit", doc())
    m.git("add", "memory")
    m.git("commit", "-q", "-m", "record")
    assert m.memsync("rebuild").returncode == 0
    m.pointer.unlink()
    return m.current()


def test_a_live_index_of_other_records_is_refused_and_stays(m):
    generation = live_index(m)
    refused(m.init_store(), "already has an index of other records")
    assert m.current() == generation and m.named() is None and not m.store.exists()
    assert list(m.area.glob("store.tmp-*")) == []


def test_the_tool_checkout_is_adopted_with_a_stale_index(m):
    live_index(m)
    m.write("second", doc())
    assert m.init("--store", str(m.repo)).returncode == 0
    assert m.named() == m.repo.resolve()
    assert ["memory", "second"] in m.manifest()["records"]


def test_a_matching_index_is_adopted_without_a_rebuild(m):
    generation = live_index(m)
    assert m.init("--store", str(m.repo)).returncode == 0
    assert m.current() == generation


def test_commit_offline_exit_then_remote_on_the_same_store(m):
    assert m.init_store().returncode == 0
    m.memsync("remember", "memory/fruit", "--description", "Fruit", "--source", "t", stdin="Persimmon.")
    assert m.memsync("publish", "--yes").returncode == 4
    remote = m.bare()
    added = m.init_store("--remote", str(remote))
    assert added.returncode == 0, added.stderr
    assert m.memsync("publish", "--yes").returncode == 0
    assert "memory/fruit.md" in m.in_repo(remote, "ls-tree", "-r", "--name-only", "main").stdout
    assert m.manifest()["digest"]


def write_agent(m: Machine, name: str, repo: Path) -> None:
    bundle = m.state / "capture" / "agent" / f"v-{name}"
    bundle.mkdir(parents=True)
    (bundle / "settings.json").write_text(json.dumps({"repo": str(repo)}))
    agents = m.home / "Library" / "LaunchAgents"
    agents.mkdir(parents=True, exist_ok=True)
    (agents / f"ai.opensilex.silex-memory.{name}.plist").write_bytes(plistlib.dumps({"WorkingDirectory": str(bundle)}))


def test_a_review_config_naming_another_store_is_refused(m):
    config = m.state / "review" / "config.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"repo": str(m.repo)}))
    refused(m.init_store(), "already names the store")
    assert m.named() is None and not m.store.exists()


def test_an_installed_bundle_naming_another_store_is_refused(m):
    write_agent(m, "capture", m.repo)
    refused(m.init_store(), "already names the store")


def test_a_bundle_with_no_plist_does_not_count(m):
    bundle = m.state / "capture" / "agent" / "v-old"
    bundle.mkdir(parents=True)
    (bundle / "settings.json").write_text(json.dumps({"repo": str(m.repo)}))
    assert m.init_store().returncode == 0


def test_copies_that_agree_are_accepted(m):
    write_agent(m, "capture", m.store)
    assert m.init_store().returncode == 0


@pytest.mark.parametrize("command", [
    ("rebuild",), ("validate",), ("pull",), ("publish",), ("forget", "memory/fruit"),
])
def test_with_no_store_commands_exit_8_and_say_how(m, command):
    result = m.memsync(*command)
    assert result.returncode == 8, result.stdout + result.stderr
    assert "memsync init" in result.stderr


def test_remember_with_no_store_exits_8(m):
    result = m.memsync("remember", "memory/fruit", "--description", "Fruit", "--source", "t", stdin="x")
    assert result.returncode == 8, result.stderr


def test_status_with_no_store_is_a_fail_line_with_the_remedy(m):
    result = m.memsync("status")
    assert result.returncode == 1
    assert "FAIL" in result.stdout and "memsync init" in result.stdout


def test_a_store_that_vanished_is_reported(m):
    assert m.init_store().returncode == 0
    (m.state / "store.json").write_text(json.dumps({"path": str(m.area / "gone")}))
    assert m.memsync("validate").returncode == 8


def test_a_malformed_pointer_is_reported(m):
    m.pointer.parent.mkdir(parents=True, exist_ok=True)
    m.pointer.write_text("not json")
    assert m.memsync("validate").returncode == 8
    m.pointer.write_text(json.dumps({"path": "relative/path"}))
    assert m.memsync("validate").returncode == 8
