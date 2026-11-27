import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from memsync import EXIT_CONFLICT, EXIT_DIRTY, EXIT_INVALID, EXIT_OFFLINE, MemsyncError, gitsync


def doc(description="Favourite fruit", source="machine-a, 2026-10-27", body="Persimmon."):
    return f"---\ndescription: {description}\nsource: {source}\n---\n{body}\n"


def run(repo, *args, check=True):
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr or proc.stdout}")
    return proc


def out(repo, *args):
    return run(repo, *args).stdout


def head(repo):
    return out(repo, "rev-parse", "HEAD").strip()


def status(repo):
    return out(repo, "status", "--porcelain", "--untracked-files=all")


class Repo:
    """A bare remote plus two clones, each with its own identity."""

    def __init__(self, with_records=True):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.remote = root / "remote.git"
        subprocess.run(
            ["git", "-c", "init.defaultBranch=main", "init", "-q", "--bare", str(self.remote)], check=True
        )
        seed = root / "seed"
        subprocess.run(["git", "init", "-q", "-b", "main", str(seed)], check=True)
        self._ident(seed)
        if with_records:
            (seed / "memory").mkdir()
            (seed / "memory" / "fruit.md").write_text(doc())
        (seed / "README.md").write_text("seed\n")
        run(seed, "add", "-A")
        run(seed, "commit", "-qm", "seed")
        run(seed, "remote", "add", "origin", str(self.remote))
        run(seed, "push", "-q", "-u", "origin", "main")
        self.a = root / "a"
        self.b = root / "b"
        subprocess.run(["git", "clone", "-q", str(self.remote), str(self.a)], check=True)
        subprocess.run(["git", "clone", "-q", str(self.remote), str(self.b)], check=True)
        self._ident(self.a)
        self._ident(self.b)

    @staticmethod
    def _ident(repo):
        run(repo, "config", "user.email", "t@example.com")
        run(repo, "config", "user.name", "test")

    def close(self):
        self.tmp.cleanup()

    def remote_head(self):
        return out(self.remote, "rev-parse", "main").strip()

    def remote_file(self, path):
        return out(self.remote, "cat-file", "-p", f"main:{path}")


def setUpModule():
    tmp = tempfile.TemporaryDirectory()
    config = Path(tmp.name) / "gitconfig"
    config.write_text("")
    _saved["tmp"] = tmp
    for name in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM", "GIT_TERMINAL_PROMPT"):
        _saved[name] = os.environ.get(name)
    os.environ["GIT_CONFIG_GLOBAL"] = str(config)
    os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
    os.environ["GIT_TERMINAL_PROMPT"] = "0"


def tearDownModule():
    _saved.pop("tmp").cleanup()
    for name in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM", "GIT_TERMINAL_PROMPT"):
        value = _saved.pop(name, None)
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


_saved: dict = {}


class PullTest(unittest.TestCase):
    def setUp(self):
        self.r = Repo()

    def tearDown(self):
        self.r.close()

    def diverge(self):
        """A and B both commit a different body for memory/fruit.md."""
        a, b = self.r.a, self.r.b
        (a / "memory" / "fruit.md").write_text(doc(body="Fig."))
        run(a, "commit", "-qam", "a")
        run(a, "push", "-q", "origin", "main")
        (b / "memory" / "fruit.md").write_text(doc(body="Plum."))
        run(b, "commit", "-qam", "b")

    def test_clean_pull_fast_forwards(self):
        a, b = self.r.a, self.r.b
        (a / "memory" / "tea.md").write_text(doc(description="Tea", body="Oolong."))
        run(a, "add", "-A")
        run(a, "commit", "-qm", "tea")
        run(a, "push", "-q", "origin", "main")
        before = head(b)
        result = gitsync.pull(b)
        self.assertEqual(result.before, before)
        self.assertEqual(result.after, head(b))
        self.assertNotEqual(result.before, result.after)
        self.assertEqual(result.after, head(a))
        self.assertIn("Oolong.", (b / "memory" / "tea.md").read_text())

    def test_pull_with_nothing_new_changes_nothing(self):
        before = head(self.r.b)
        result = gitsync.pull(self.r.b)
        self.assertEqual((result.before, result.after), (before, before))

    def test_dirty_records_refused(self):
        b = self.r.b
        (b / "memory" / "fruit.md").write_text(doc(body="Fig."))
        before = head(b)
        with self.assertRaises(MemsyncError) as caught:
            gitsync.pull(b)
        self.assertEqual(caught.exception.code, EXIT_DIRTY)
        self.assertIn("memory/fruit.md", str(caught.exception))
        self.assertEqual(head(b), before)
        self.assertIn("Fig.", (b / "memory" / "fruit.md").read_text())

    def test_unreachable_remote(self):
        b = self.r.b
        run(b, "remote", "set-url", "origin", "/nonexistent/memsync/nope.git")
        with self.assertRaises(MemsyncError) as caught:
            gitsync.pull(b)
        self.assertEqual(caught.exception.code, EXIT_OFFLINE)
        self.assertIn("OFFLINE", str(caught.exception))

    def test_no_origin(self):
        b = self.r.b
        run(b, "remote", "remove", "origin")
        with self.assertRaises(MemsyncError) as caught:
            gitsync.pull(b)
        self.assertEqual(caught.exception.code, EXIT_OFFLINE)
        self.assertIn("OFFLINE", str(caught.exception))

    def test_edit_edit_conflict_aborts_and_names_the_record(self):
        self.diverge()
        b = self.r.b
        before = head(b)
        remote_before = self.r.remote_head()
        with self.assertRaises(MemsyncError) as caught:
            gitsync.pull(b)
        self.assertEqual(caught.exception.code, EXIT_CONFLICT)
        self.assertIn("memory/fruit", str(caught.exception))
        self.assertEqual(head(b), before)
        self.assertEqual(status(b), "")
        self.assertIn("Plum.", (b / "memory" / "fruit.md").read_text())
        self.assertEqual(run(b, "rev-parse", "-q", "--verify", "MERGE_HEAD", check=False).returncode, 1)
        self.assertEqual(self.r.remote_head(), remote_before)

    def test_edit_delete_conflict_keeps_the_deletion(self):
        a, b = self.r.a, self.r.b
        (a / "memory" / "fruit.md").write_text(doc(body="Fig."))
        run(a, "commit", "-qam", "a")
        run(a, "push", "-q", "origin", "main")
        run(b, "rm", "-q", "memory/fruit.md")
        run(b, "commit", "-qm", "b deletes")
        before = head(b)
        with self.assertRaises(MemsyncError) as caught:
            gitsync.pull(b)
        self.assertEqual(caught.exception.code, EXIT_CONFLICT)
        self.assertIn("memory/fruit", str(caught.exception))
        self.assertEqual(head(b), before)
        self.assertFalse((b / "memory" / "fruit.md").exists())
        self.assertEqual(status(b), "")

    def test_disjoint_changes_merge(self):
        a, b = self.r.a, self.r.b
        (a / "memory" / "fig.md").write_text(doc(description="Fig", body="Black fig."))
        run(a, "add", "-A")
        run(a, "commit", "-qm", "fig")
        run(a, "push", "-q", "origin", "main")
        (b / "memory" / "plum.md").write_text(doc(description="Plum", body="Victoria plum."))
        run(b, "add", "-A")
        run(b, "commit", "-qm", "plum")
        result = gitsync.pull(b)
        self.assertNotEqual(result.before, result.after)
        self.assertTrue((b / "memory" / "fig.md").exists())
        self.assertTrue((b / "memory" / "plum.md").exists())
        self.assertEqual(len(out(b, "rev-list", "--parents", "-n", "1", "HEAD").split()), 3)

    def test_pull_refused_off_main(self):
        a, b = self.r.a, self.r.b
        (a / "memory" / "tea.md").write_text(doc(description="Tea", body="Oolong."))
        run(a, "add", "-A")
        run(a, "commit", "-qm", "tea")
        run(a, "push", "-q", "origin", "main")
        run(b, "switch", "-q", "-c", "feature")
        before = head(b)
        with self.assertRaises(MemsyncError) as caught:
            gitsync.pull(b)
        self.assertEqual(caught.exception.code, EXIT_CONFLICT)
        self.assertIn("branch feature", str(caught.exception))
        self.assertEqual(head(b), before)
        self.assertFalse((b / "memory" / "tea.md").exists())

    def test_pull_and_publish_run_on_main_when_a_tag_is_named_main(self):
        b = self.r.b
        run(b, "tag", "main")
        (b / "memory" / "tea.md").write_text(doc(description="Tea", body="Oolong."))
        gitsync.publish(b, True, "machine-b")
        self.assertEqual(self.r.remote_head(), head(b))
        gitsync.pull(b)

    def test_mid_merge_refused_by_pull_and_publish(self):
        self.diverge()
        b = self.r.b
        run(b, "fetch", "origin")
        merge = run(b, "merge", "origin/main", check=False)
        self.assertNotEqual(merge.returncode, 0)
        before = head(b)
        tree_status = status(b)
        remote_before = self.r.remote_head()
        preview = gitsync.publish(b, False, "machine-b")
        self.assertIn("validate: REFUSED, publish --yes would stop here: a merge is in progress", preview)
        self.assertIn("memory/fruit", preview.split("\n\n")[1])
        for call in (lambda: gitsync.pull(b), lambda: gitsync.publish(b, True, "machine-b")):
            with self.assertRaises(MemsyncError) as caught:
                call()
            self.assertEqual(caught.exception.code, EXIT_CONFLICT)
            self.assertIn("memory/fruit", str(caught.exception))
        self.assertEqual(run(b, "rev-parse", "-q", "--verify", "MERGE_HEAD", check=False).returncode, 0)
        self.assertEqual(head(b), before)
        self.assertEqual(status(b), tree_status)
        self.assertEqual(self.r.remote_head(), remote_before)

    def test_index_lock_refused_and_kept(self):
        b = self.r.b
        lock = b / ".git" / "index.lock"
        lock.write_text("")
        for call in (lambda: gitsync.pull(b), lambda: gitsync.publish(b, True, "machine-b")):
            with self.assertRaises(MemsyncError) as caught:
                call()
            self.assertEqual(caught.exception.code, EXIT_CONFLICT)
            self.assertIn("index.lock", str(caught.exception))
            self.assertTrue(lock.exists())

    def test_merge_refused_for_local_changes_outside_the_tracks(self):
        a, b = self.r.a, self.r.b
        (a / "README.md").write_text("from a\n")
        run(a, "commit", "-qam", "a")
        run(a, "push", "-q", "origin", "main")
        (b / "README.md").write_text("mine\n")
        before = head(b)
        with self.assertRaises(MemsyncError) as caught:
            gitsync.pull(b)
        self.assertEqual(caught.exception.code, EXIT_DIRTY)
        self.assertIn("README.md", str(caught.exception))
        self.assertEqual(head(b), before)
        self.assertEqual((b / "README.md").read_text(), "mine\n")

    def test_pull_before_the_remote_has_main(self):
        b = self.r.b
        empty = Path(self.r.tmp.name) / "empty.git"
        subprocess.run(["git", "-c", "init.defaultBranch=main", "init", "-q", "--bare", str(empty)], check=True)
        run(b, "remote", "set-url", "origin", str(empty))
        before = head(b)
        result = gitsync.pull(b)
        self.assertEqual((result.before, result.after), (before, before))


class PublishTest(unittest.TestCase):
    def setUp(self):
        self.r = Repo()

    def tearDown(self):
        self.r.close()

    def test_publish_new_record(self):
        b = self.r.b
        (b / "memory" / "tea.md").write_text(doc(description="Tea", body="Oolong."))
        (b / "scratch.txt").write_text("not a record\n")
        summary = gitsync.publish(b, True, "machine-b")
        self.assertIn("memory/tea", summary)
        self.assertEqual(self.r.remote_head(), head(b))
        self.assertIn("Oolong.", self.r.remote_file("memory/tea.md"))
        self.assertEqual(out(b, "log", "-1", "--format=%s").strip(), "memsync: publish from machine-b: memory/tea")
        self.assertNotIn("scratch.txt", out(self.r.remote, "ls-tree", "-r", "--name-only", "main"))
        self.assertIn("scratch.txt", status(b))

    def test_publish_leaves_other_staged_paths_alone(self):
        b = self.r.b
        (b / "README.md").write_text("staged\n")
        run(b, "add", "README.md")
        (b / "memory" / "tea.md").write_text(doc(description="Tea", body="Oolong."))
        gitsync.publish(b, True, "machine-b")
        self.assertIn("M  README.md", status(b))
        self.assertEqual(self.r.remote_file("README.md").strip(), "seed")

    def test_publish_pushes_local_commits_with_nothing_staged(self):
        b = self.r.b
        (b / "README.md").write_text("changed\n")
        run(b, "commit", "-qam", "docs only")
        committed = head(b)
        gitsync.publish(b, True, "machine-b")
        self.assertEqual(self.r.remote_head(), committed)

    def test_rejected_push_pulls_then_pushes(self):
        a, b = self.r.a, self.r.b
        (a / "memory" / "fig.md").write_text(doc(description="Fig", body="Black fig."))
        run(a, "add", "-A")
        run(a, "commit", "-qm", "fig")
        run(a, "push", "-q", "origin", "main")
        (b / "memory" / "plum.md").write_text(doc(description="Plum", body="Victoria plum."))
        gitsync.publish(b, True, "machine-b")
        self.assertEqual(self.r.remote_head(), head(b))
        self.assertEqual(len(out(b, "log", "-1", "--format=%P").split()), 2)
        self.assertIn("Victoria plum.", self.r.remote_file("memory/plum.md"))
        self.assertIn("Black fig.", self.r.remote_file("memory/fig.md"))

    def test_rejected_push_with_conflict_raises_conflict(self):
        a, b = self.r.a, self.r.b
        (a / "memory" / "fruit.md").write_text(doc(body="Fig."))
        run(a, "commit", "-qam", "a")
        run(a, "push", "-q", "origin", "main")
        (b / "memory" / "fruit.md").write_text(doc(body="Plum."))
        with self.assertRaises(MemsyncError) as caught:
            gitsync.publish(b, True, "machine-b")
        self.assertEqual(caught.exception.code, EXIT_CONFLICT)
        self.assertIn("memory/fruit", str(caught.exception))
        self.assertEqual(status(b), "")
        self.assertIn("Plum.", (b / "memory" / "fruit.md").read_text())

    def test_publish_without_yes_changes_nothing(self):
        b = self.r.b
        (b / "memory" / "fruit.md").write_text(doc(body="Plum."))
        (b / "memory" / "orchid.md").write_text(doc(description="Orchid", body="Water a little."))
        before_head = head(b)
        before_status = status(b)
        text = gitsync.publish(b, False, "machine-b")
        self.assertIn("orchid", text)
        self.assertIn("Water a little.", text)
        self.assertIn("+Plum.", text)
        self.assertEqual(head(b), before_head)
        self.assertEqual(status(b), before_status)
        self.assertEqual(out(b, "log", "-1", "--format=%s").strip(), "seed")
        self.assertEqual(self.r.remote_head(), before_head)

    def test_review_reports_interrupted_git_that_publish_yes_would_refuse(self):
        b = self.r.b
        lock = b / ".git" / "index.lock"
        lock.write_text("")
        text = gitsync.publish(b, False, "machine-b")
        self.assertIn("validate: REFUSED, publish --yes would stop here:", text)
        self.assertIn("index.lock", text)
        self.assertTrue(lock.exists())
        with self.assertRaises(MemsyncError) as caught:
            gitsync.publish(b, True, "machine-b")
        self.assertEqual(caught.exception.code, EXIT_CONFLICT)

    def test_review_without_a_git_checkout_reports_instead_of_raising(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "memory").mkdir()
            text = gitsync.publish(Path(tmp), False, "machine-b")
        self.assertIn("validate: REFUSED, publish --yes would stop here:", text)

    def test_review_reports_what_publish_yes_would_refuse(self):
        b = self.r.b
        self.assertIn("validate: 1 record valid", gitsync.publish(b, False, "machine-b"))
        (b / "memory" / "broken.md").write_text("no front matter\n")
        before_status = status(b)
        text = gitsync.publish(b, False, "machine-b")
        self.assertIn("validate: REFUSED", text)
        self.assertIn("memory/broken.md", text.split("\n\n")[1])
        self.assertEqual(status(b), before_status)

    def test_publish_refused_on_a_feature_branch(self):
        b = self.r.b
        run(b, "switch", "-q", "-c", "feature")
        (b / "README.md").write_text("unreviewed\n")
        run(b, "commit", "-qam", "feature work")
        before = head(b)
        remote_before = self.r.remote_head()
        (b / "memory" / "tea.md").write_text(doc(description="Tea", body="Oolong."))
        text = gitsync.publish(b, False, "machine-b")
        self.assertIn("validate: REFUSED, publish --yes would stop here: HEAD is on branch feature", text)
        with self.assertRaises(MemsyncError) as caught:
            gitsync.publish(b, True, "machine-b")
        self.assertEqual(caught.exception.code, EXIT_CONFLICT)
        self.assertIn("git switch main", str(caught.exception))
        self.assertEqual(head(b), before)
        self.assertEqual(self.r.remote_head(), remote_before)
        self.assertIn("?? memory/tea.md", status(b))

    def test_publish_refused_on_a_detached_head(self):
        b = self.r.b
        run(b, "switch", "-q", "--detach")
        (b / "memory" / "tea.md").write_text(doc(description="Tea", body="Oolong."))
        remote_before = self.r.remote_head()
        with self.assertRaises(MemsyncError) as caught:
            gitsync.publish(b, True, "machine-b")
        self.assertEqual(caught.exception.code, EXIT_CONFLICT)
        self.assertIn("detached HEAD", str(caught.exception))
        self.assertIn("would stop here: HEAD is on a detached HEAD", gitsync.publish(b, False, "machine-b"))
        self.assertEqual(self.r.remote_head(), remote_before)

    def test_publish_invalid_record_refused(self):
        b = self.r.b
        (b / "memory" / "broken.md").write_text("no front matter\n")
        before = head(b)
        with self.assertRaises(MemsyncError) as caught:
            gitsync.publish(b, True, "machine-b")
        self.assertEqual(caught.exception.code, EXIT_INVALID)
        self.assertEqual(head(b), before)

    def test_publish_without_remote_keeps_the_commit_local(self):
        b = self.r.b
        run(b, "remote", "remove", "origin")
        (b / "memory" / "tea.md").write_text(doc(description="Tea", body="Oolong."))
        with self.assertRaises(MemsyncError) as caught:
            gitsync.publish(b, True, "machine-b")
        self.assertEqual(caught.exception.code, EXIT_OFFLINE)
        self.assertIn("memory/tea", out(b, "log", "-1", "--format=%s"))

    def test_publish_stages_deletions_when_the_track_directory_is_gone(self):
        b = self.r.b
        (b / "memory" / "fruit.md").unlink()
        (b / "memory").rmdir()
        gitsync.publish(b, True, "machine-b")
        self.assertNotIn("memory/fruit.md", out(self.r.remote, "ls-tree", "-r", "--name-only", "main"))


class NoRecordsTest(unittest.TestCase):
    """A repo whose seed has no memory/ or skill/ must not trip over git pathspecs."""

    def setUp(self):
        self.r = Repo(with_records=False)

    def tearDown(self):
        self.r.close()

    def test_pull_review_and_publish_without_record_directories(self):
        b = self.r.b
        before = head(b)
        self.assertEqual(gitsync.pull(b).after, before)
        self.assertIn("review only", gitsync.publish(b, False, "machine-b"))
        gitsync.publish(b, True, "machine-b")
        self.assertEqual(head(b), before)

    def test_publish_after_creating_and_deleting_the_only_record(self):
        b = self.r.b
        (b / "memory").mkdir()
        (b / "memory" / "tea.md").write_text(doc(description="Tea", body="Oolong."))
        gitsync.publish(b, True, "machine-b")
        self.assertIn("Oolong.", self.r.remote_file("memory/tea.md"))
        (b / "memory" / "tea.md").unlink()
        (b / "memory").rmdir()
        gitsync.publish(b, True, "machine-b")
        self.assertNotIn("memory/tea.md", out(self.r.remote, "ls-tree", "-r", "--name-only", "main"))



class UnvalidatedPathsTest(unittest.TestCase):
    """publish must never push a file that records.scan did not validate."""

    TOKEN = "ghp_" + "a" * 36

    def setUp(self):
        self.r = Repo()

    def tearDown(self):
        self.r.close()

    def assert_refused(self, path):
        b = self.r.b
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(doc(body=self.TOKEN))
        before = self.r.remote_head()
        with self.assertRaises(MemsyncError) as caught:
            gitsync.publish(b, True, "machine-b")
        self.assertEqual(caught.exception.code, EXIT_INVALID)
        self.assertEqual(self.r.remote_head(), before)
        self.assertEqual(out(b, "diff", "--cached", "--name-only"), "")

    def test_hidden_file_with_a_token_is_refused(self):
        self.assert_refused(self.r.b / "memory" / ".hidden.md")

    def test_nested_file_with_a_token_is_refused(self):
        self.assert_refused(self.r.b / "memory" / "sub" / "x.md")

    def test_ds_store_is_ignored_and_never_published(self):
        b = self.r.b
        (b / "memory" / ".DS_Store").write_text("finder")
        (b / "memory" / "tea.md").write_text(doc(description="Tea", body="Oolong."))
        gitsync.publish(b, True, "machine-b")
        self.assertNotIn(".DS_Store", out(self.r.remote, "ls-tree", "-r", "--name-only", "main"))

    def test_rename_publishes_both_endpoints_and_converges(self):
        b = self.r.b
        (b / "memory" / "fruit.md").rename(b / "memory" / "new-fruit.md")
        run(b, "add", "-A")  # a staged rename, the case git reports as R100
        gitsync.publish(b, True, "machine-b")
        names = out(self.r.remote, "ls-tree", "-r", "--name-only", "main").split()
        self.assertIn("memory/new-fruit.md", names)
        self.assertNotIn("memory/fruit.md", names)
        self.assertEqual(out(b, "diff", "--cached", "--name-only"), "")
        self.assertEqual(status(b), "")
        before = head(b)
        gitsync.publish(b, True, "machine-b")
        self.assertEqual(head(b), before)



class EvolveScopeTest(unittest.TestCase):
    """archive/ and evolve/ are reviewed, validated and published like records (auto-evolve plan T1)."""

    def setUp(self):
        self.r = Repo()

    def tearDown(self):
        self.r.close()

    def evolve_commit(self, repo):
        from memsync import ontology as on
        unit = on.Unit("preference", ("silex-memory",), None, "active",
                       (on.Evidence("aaaa:s1", "r1", "2026-11-01", "silex-memory", "quote"),
                        on.Evidence("aaaa:s2", "r2", "2026-11-02", "silex-memory", "quote"),
                        on.Evidence("aaaa:s1", "r1", "2026-11-01", "silex-memory", "model-durable")), "2026-11-14")
        state = Path(self.r.tmp.name) / "state"
        state.mkdir(exist_ok=True)
        store = on.Store(repo, state, "aaaaaaaaaaaa", today="2026-11-14")
        out = store.apply({repo / "memory/uv.md": doc("Prefer uv", body="Use uv.").encode(),
                           repo / on.unit_path("memory/uv"): on.dump_unit(unit)}, rule="m1-recurrence")
        self.assertTrue(out.applied)

    def test_evolve_commit_is_shown_before_yes_with_origin_main(self):
        b = self.r.b
        self.evolve_commit(b)
        self.assertEqual(status(b), "")
        text = gitsync.publish(b, False, "machine-b")
        self.assertIn("commits not on origin/main, which --yes pushes:", text)
        self.assertIn("memsync evolve: m1-recurrence: memory/uv", text)
        self.assertIn("+++ b/evolve/units/memory/uv.json", text)
        self.assertIn("+++ b/memory/uv.md", text)
        gitsync.publish(b, True, "machine-b")
        self.assertIn('"form": "preference"', self.r.remote_file("evolve/units/memory/uv.json"))
        self.assertIn("commits not on origin/main: none", gitsync.publish(b, False, "machine-b"))

    def test_evolve_commit_is_shown_before_yes_without_origin_main(self):
        root = Path(self.r.tmp.name) / "lonely"
        subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
        Repo._ident(root)
        (root / "README.md").write_text("x\n")
        run(root, "add", "-A")
        run(root, "commit", "-qm", "seed")
        self.evolve_commit(root)
        text = gitsync.publish(root, False, "machine-b")
        self.assertIn("every commit (no origin/main yet), which --yes pushes:", text)
        self.assertIn("+++ b/evolve/units/memory/uv.json", text)

    def test_uncommitted_archive_and_evolve_changes_are_reviewed_and_published(self):
        b = self.r.b
        (b / "archive" / "memory").mkdir(parents=True)
        run(b, "mv", "memory/fruit.md", "archive/memory/fruit.md")
        log = b / "evolve" / "aaaaaaaaaaaa" / "usage.jsonl"
        log.parent.mkdir(parents=True)
        log.write_text('{"type": "use", "id": "0123456789abcdef", "key": "memory/fruit", "kind": "retrieved", "date": "2026-11-13", "session": "claude:abcd1234"}\n')
        text = gitsync.publish(b, False, "machine-b")
        self.assertIn("archive/memory/fruit.md", text)
        self.assertIn("untracked file evolve/aaaaaaaaaaaa/usage.jsonl", text)
        gitsync.publish(b, True, "machine-b")
        self.assertEqual(status(b), "")
        self.assertIn("Persimmon.", self.r.remote_file("archive/memory/fruit.md"))
        self.assertIn('"kind": "retrieved"', self.r.remote_file("evolve/aaaaaaaaaaaa/usage.jsonl"))

    def test_publish_refuses_an_evolve_file_outside_the_schema(self):
        b = self.r.b
        unit = b / "evolve" / "units" / "memory" / "fruit.json"
        unit.parent.mkdir(parents=True)
        unit.write_text('{"quote": "the user said so"}\n')
        before = self.r.remote_head()
        with self.assertRaises(MemsyncError) as caught:
            gitsync.publish(b, True, "machine-b")
        self.assertEqual(caught.exception.code, EXIT_INVALID)
        self.assertIn("evolve/units/memory/fruit.json", str(caught.exception))
        self.assertIn("would stop here", gitsync.publish(b, False, "machine-b"))
        self.assertEqual(self.r.remote_head(), before)

    def test_publish_refuses_a_secret_in_an_action_log_and_an_unknown_file(self):
        b = self.r.b
        log = b / "evolve" / "aaaaaaaaaaaa" / "actions.jsonl"
        log.parent.mkdir(parents=True)
        log.write_text('{"rule": "x", "note": "ghp_' + "a" * 24 + '"}\n')
        with self.assertRaisesRegex(MemsyncError, "secret"):
            gitsync.publish(b, True, "machine-b")
        log.unlink()
        (b / "evolve" / "notes.txt").write_text("free text\n")
        with self.assertRaisesRegex(MemsyncError, "not a file evolve defines"):
            gitsync.publish(b, True, "machine-b")

    def test_pull_refuses_uncommitted_evolve_changes(self):
        b = self.r.b
        log = b / "evolve" / "aaaaaaaaaaaa" / "usage.jsonl"
        log.parent.mkdir(parents=True)
        log.write_text("{}\n")
        with self.assertRaises(MemsyncError) as caught:
            gitsync.pull(b)
        self.assertEqual(caught.exception.code, EXIT_DIRTY)

if __name__ == "__main__":
    unittest.main()
