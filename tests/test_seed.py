import argparse
import os
import re
import stat
import subprocess
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path

from memsync import EXIT_INVALID, MemsyncError, records, seed
from memsync.capture import state as capture_state
from memsync.capture.cli import Repo

STAMP = 1_700_000_000


def front(*, name=None, description="A note", type_=None, metadata=None, body="Body line."):
    lines = ["---"]
    if name is not None:
        lines.append(f"name: {name}")
    lines.append(f"description: {description}")
    if type_ is not None:
        lines.append(f"type: {type_}")
    if metadata:
        lines.append("metadata:")
        lines.extend(f"  {key}: {value}" for key, value in metadata.items())
    lines += ["---", body]
    return "\n".join(lines) + "\n"


def seed_id(text: str) -> str:
    parsed = seed.parse(text)
    return capture_state.candidate_id(capture_state.content_key(parsed.description, parsed.body))


def encoded(path: Path) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", str(path))


class SeedTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(os.path.realpath(tmp.name))
        self.home = self.base / "home"
        self.state = self.home / ".memu" / "silex"
        self.state.mkdir(parents=True)
        self.repo = self.base / "repo"
        (self.repo / "memory").mkdir(parents=True)
        self.rebuilds = 0
        self.checked = []
        self.git("init", "-q", "-b", "main")
        self.git("commit", "-q", "--allow-empty", "-m", "init")

    def git(self, *args):
        env = {**os.environ, "GIT_CONFIG_GLOBAL": str(self.base / "gitconfig"), "GIT_CONFIG_NOSYSTEM": "1"}
        (self.base / "gitconfig").write_text("[user]\n\tname = t\n\temail = t@example.com\n")
        proc = subprocess.run(["git", "-C", str(self.repo), "-c", "commit.gpgsign=false", *args],
                              capture_output=True, text=True, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc

    def project(self, path: Path) -> Path:
        folder = self.home / ".claude" / "projects" / encoded(path)
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def write(self, path: Path, name: str, text: str) -> Path:
        memory = self.project(path) / "memory"
        memory.mkdir(parents=True, exist_ok=True)
        target = memory / name
        target.write_text(text)
        os.utime(target, (STAMP, STAMP))
        return target

    def store(self, name: str, description: str, body: str) -> Path:
        record = records.validate_fields("memory", name, description, "test", body, f"memory/{name}.md")
        path = self.repo / record.relpath
        path.write_text(records.serialize(record))
        return path

    def repo_obj(self) -> Repo:
        @contextmanager
        def held_lock():
            yield

        def store_record(record):
            path = self.repo / record.relpath
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists() and path.read_text() == records.serialize(record):
                return False
            path.write_text(records.serialize(record))
            return True

        def rebuild():
            self.rebuilds += 1

        return Repo(path=self.repo, held_lock=held_lock, checks=self.checked.append,
                    store_record=store_record, rebuild=rebuild)

    def run_seed(self, args):
        lines = []
        code = seed.seed_command(args, self.home, self.state, self.repo_obj(), lines.append)
        return code, lines

    def seed_list(self, types=None, all_types=False):
        return self.run_seed(argparse.Namespace(seed_command="list", types=types, all_types=all_types))

    def seed_show(self, cid):
        return self.run_seed(argparse.Namespace(seed_command="show", id=cid))

    def seed_accept(self, *ids, name=None):
        return self.run_seed(argparse.Namespace(seed_command="accept", ids=list(ids), name=name))

    def seed_reject(self, *ids):
        return self.run_seed(argparse.Namespace(seed_command="reject", ids=list(ids)))

    def refuse(self, call) -> str:
        with self.assertRaises(MemsyncError) as caught:
            call()
        self.assertEqual(caught.exception.code, EXIT_INVALID)
        return str(caught.exception)

    def test_list_shows_a_valid_file_and_hides_the_rest(self):
        valid = front(name="team-conventions", description="How the team reviews code", type_="feedback",
                      body="Small commits, reviewed once.")
        project = self.home / "work" / "client"
        self.write(project, "team-conventions.md", valid)
        self.write(project, "MEMORY.md", front(name="memory-index", description="Index"))
        self.write(project, "status.md", front(name="status-note", description="Dated status", type_="project"))
        self.write(project, "untyped.md", front(name="untyped-note", description="No type yet"))
        imported = front(name="already-here", description="Already imported", type_="reference", body="Same words.")
        self.write(project, "already-here.md", imported)
        self.store("kept", "Already imported", "Same words.")
        rejected = front(name="no-thanks", type_="user", body="Not wanted.")
        self.write(project, "no-thanks.md", rejected)
        self.assertEqual(self.seed_reject(seed_id(rejected))[0], 0)
        code, lines = self.seed_list()
        listing = "\n".join(lines)
        self.assertEqual(code, 0)
        self.assertIn(seed_id(valid), listing)
        self.assertIn("memory/team-conventions", listing)
        self.assertIn("feedback", listing)
        self.assertIn(encoded(project), listing)
        self.assertIn("How the team reviews code", listing)
        for hidden in ("memory-index", "status-note", "untyped-note", "already-here", "no-thanks"):
            self.assertNotIn(hidden, listing)
        self.assertIn("2 other type", lines[-1])
        self.assertIn("1 already imported", lines[-1])
        self.assertIn("1 rejected", lines[-1])

    def test_all_types_lists_project_notes_and_untyped_files(self):
        project = self.home / "work" / "client"
        self.write(project, "status.md", front(name="status-note", type_="project", body="Shipped it."))
        self.write(project, "loose.md", front(name="loose-note", body="No type."))
        listing = "\n".join(self.seed_list()[1])
        self.assertNotIn("status-note", listing)
        self.assertNotIn("loose-note", listing)
        listing = "\n".join(self.seed_list(all_types=True)[1])
        self.assertIn("status-note", listing)
        self.assertIn("loose-note", listing)
        self.assertIn("project", listing)

    def test_exists_and_invalid_are_flagged_and_refused(self):
        self.store("taken", "The old words", "Old body.")
        taken = front(name="taken", description="New words", type_="user", body="New body.")
        project = self.home / "work" / "client"
        self.write(project, "taken.md", taken)
        secret = front(name="leaky", type_="user", body="token sk-" + "a" * 24)
        self.write(project, "leaky.md", secret)
        listing = "\n".join(self.seed_list()[1])
        self.assertIn("EXISTS", listing)
        self.assertIn("INVALID", listing)
        self.assertIn("secret", listing)
        before = (self.repo / "memory" / "taken.md").read_text()
        self.assertIn("exists with other content", self.refuse(lambda: self.seed_accept(seed_id(taken))))
        self.assertIn("INVALID", self.refuse(lambda: self.seed_accept(seed_id(secret))))
        self.assertEqual((self.repo / "memory" / "taken.md").read_text(), before)
        self.assertFalse((self.repo / "memory" / "leaky.md").exists())
        self.assertEqual(self.rebuilds, 0)

    def test_a_symlinked_memory_file_is_skipped_and_a_symlinked_memory_directory_is_followed(self):
        outside = self.base / "outside.md"
        outside.write_text(front(name="outside-note", type_="user", body="Outside."))
        linked = self.write(self.home / "work" / "a", "linked.md", front(name="linked-note", type_="user"))
        linked.unlink()
        linked.symlink_to(outside)
        shared = self.base / "shared-memory"
        shared.mkdir()
        (shared / "shared.md").write_text(front(name="shared-note", type_="user", body="Shared."))
        (self.project(self.home / "work" / "b") / "memory").symlink_to(shared, target_is_directory=True)
        listing = "\n".join(self.seed_list()[1])
        self.assertIn("memory/shared-note", listing)
        self.assertNotIn("linked-note", listing)
        self.assertNotIn("outside-note", listing)

    def test_excluded_projects_are_hidden_and_refused(self):
        cases = (
            ("literal", self.home / "one" / "client", self.home / "one" / "client"),
            ("glob", self.home / "two" / "client-one", self.home / "two" / "client-*"),
            ("parent", self.home / "three" / "other", self.home / "three"),
        )
        plain = front(name="plain-note", type_="user", body="Kept body.")
        self.write(self.home / "four" / "plain", "plain.md", plain)

        def excluded_text(label):
            return front(name=f"{label}-note", description=f"The {label} note", type_="user", body=f"Excluded {label}.")

        for label, project, _ in cases:
            self.write(project, f"{label}.md", excluded_text(label))
        (self.state / "capture-exclude").write_text("".join(f"{pattern}\n" for _, _, pattern in cases))
        listing = "\n".join(self.seed_list()[1])
        self.assertIn("memory/plain-note", listing)
        for label, _, _ in cases:
            self.assertNotIn(f"memory/{label}-note", listing)
            text = excluded_text(label)
            self.assertIn("excluded", self.refuse(lambda text=text: self.seed_show(seed_id(text))))
            self.assertIn("excluded", self.refuse(lambda text=text: self.seed_accept(seed_id(text))))
        self.assertIn("3 excluded-project", listing)
        self.assertEqual(sorted(p.name for p in (self.repo / "memory").glob("*.md")), [])

    def test_a_file_reached_through_two_project_directories_is_listed_once(self):
        shared = self.base / "shared-memory"
        shared.mkdir()
        text = front(name="shared-note", type_="user", body="One body.")
        (shared / "shared.md").write_text(text)
        for label in ("a", "b"):
            (self.project(self.home / "work" / label) / "memory").symlink_to(shared, target_is_directory=True)
        cid = seed_id(text)
        lines = self.seed_list()[1]
        self.assertEqual(sum(1 for line in lines if line.startswith(cid)), 1)
        for label in ("a", "b"):
            (self.state / "capture-exclude").write_text(f"{self.home / 'work' / label}\n")
            listing = "\n".join(self.seed_list()[1])
            self.assertNotIn(cid, listing)
            self.assertIn("excluded-project", listing)

    def test_show_prints_path_type_and_body_with_control_characters_escaped(self):
        text = front(name="notes", description="A note", type_="user", body="first \x01 line\nsecond line")
        path = self.write(self.home / "work" / "client", "notes.md", text)
        shown = "\n".join(self.seed_show(seed_id(text))[1])
        self.assertIn(f"path: {path}", shown)
        self.assertIn("type: user", shown)
        self.assertIn("source: claude auto-memory notes", shown)
        self.assertIn("second line", shown)
        self.assertIn("\\x01", shown)
        self.assertNotIn("\x01", shown)

    def test_accept_of_two_ids_writes_nothing_when_the_second_is_refused(self):
        project = self.home / "work" / "client"
        good = front(name="fine", type_="user", body="Fine body.")
        bad = front(name="leaky", type_="user", body="token sk-" + "b" * 24)
        self.write(project, "fine.md", good)
        self.write(project, "leaky.md", bad)
        self.assertIn("INVALID", self.refuse(lambda: self.seed_accept(seed_id(good), seed_id(bad))))
        self.assertEqual(list((self.repo / "memory").glob("*.md")), [])
        self.assertEqual(self.rebuilds, 0)

    def test_accept_refuses_two_ids_that_would_write_the_same_name(self):
        project = self.home / "work" / "client"
        first = front(name="same-name", description="One", type_="user", body="First body.")
        second = front(name="same-name", description="Two", type_="user", body="Second body.")
        self.write(project, "same-a.md", first)
        self.write(project, "same-b.md", second)
        self.assertIn("same record", self.refuse(lambda: self.seed_accept(seed_id(first), seed_id(second))))
        self.assertEqual(list((self.repo / "memory").glob("*.md")), [])

    def test_a_quoted_front_matter_value_loses_its_quotes(self):
        text = '---\nname: "quoted-name"\ndescription: "A quoted description"\ntype: "user"\n---\nQuoted body.\n'
        self.write(self.home / "work" / "client", "quoted.md", text)
        listing = "\n".join(self.seed_list()[1])
        self.assertIn("memory/quoted-name", listing)
        self.assertIn("A quoted description", listing)
        self.assertNotIn('"A quoted description"', listing)

    def test_type_under_metadata_is_read(self):
        self.write(self.home / "work" / "client", "nested.md",
                   front(name="nested-note", metadata={"type": "user"}, body="Nested type."))
        self.write(self.home / "work" / "client", "hidden.md",
                   front(name="hidden-note", metadata={"type": "project"}, body="Nested project."))
        listing = "\n".join(self.seed_list()[1])
        self.assertIn("memory/nested-note", listing)
        self.assertNotIn("hidden-note", listing)

    def test_name_and_description_under_metadata_are_read_and_accepted(self):
        text = "---\nmetadata:\n  name: deep-note\n  description: Nested description\n  type: feedback\n---\nNested body.\n"
        self.write(self.home / "work" / "client", "deep.md", text)
        listing = "\n".join(self.seed_list()[1])
        self.assertIn("memory/deep-note", listing)
        self.assertIn("Nested description", listing)
        self.seed_accept(seed_id(text))
        record = (self.repo / "memory" / "deep-note.md").read_text()
        self.assertIn("Nested description", record)
        self.assertIn("Nested body.", record)

    def test_accept_writes_the_record_with_its_source_and_a_second_accept_writes_nothing(self):
        text = front(name="team-tone", type_="user", body="Prefer small steps.")
        self.write(self.home / "work" / "client", "team-tone.md", text)
        cid = seed_id(text)
        code, _ = self.seed_accept(cid)
        self.assertEqual(code, 0)
        record = self.repo / "memory" / "team-tone.md"
        written = record.read_text()
        date = time.strftime("%Y-%m-%d", time.localtime(STAMP))
        self.assertIn(f"source: claude auto-memory team-tone {date}", written)
        self.assertIn("Prefer small steps.", written)
        self.assertEqual(self.rebuilds, 1)
        before = record.stat().st_mtime_ns
        code, lines = self.seed_accept(cid)
        self.assertEqual(code, 0)
        self.assertIn("already holds", "\n".join(lines))
        self.assertEqual(record.read_text(), written)
        self.assertEqual(record.stat().st_mtime_ns, before)
        self.assertEqual(self.rebuilds, 2)

    def test_accept_with_name(self):
        text = front(name="team-tone", type_="user", body="Named body.")
        self.write(self.home / "work" / "client", "team-tone.md", text)
        self.store("team-tone", "Something else", "Other content.")
        code, _ = self.seed_accept(seed_id(text), name="spoken-tone")
        self.assertEqual(code, 0)
        self.assertIn("Named body.", (self.repo / "memory" / "spoken-tone.md").read_text())
        self.assertIn("Other content.", (self.repo / "memory" / "team-tone.md").read_text())

    def test_accept_checks_each_written_record_once(self):
        project = self.home / "work" / "client"
        held = front(name="held-note", description="Held words", type_="user", body="Held body.")
        texts = [front(name=f"note-{n}", description=f"Note {n}", type_="user", body=f"Body {n}.") for n in (1, 2)]
        for number, text in enumerate([held, *texts]):
            self.write(project, f"file-{number}.md", text)
        self.store("already-here", "Held words", "Held body.")
        code, _ = self.seed_accept(*(seed_id(text) for text in [held, *texts]))
        self.assertEqual(code, 0)
        self.assertEqual(sorted(record.relpath for record in self.checked), ["memory/note-1.md", "memory/note-2.md"])

    def test_accept_with_name_rescues_a_file_whose_only_fault_is_its_name(self):
        text = front(description="Named in another script", type_="user", body="Rescued body.")
        self.write(self.home / "work" / "client", "笔记.md", text)
        cid = seed_id(text)
        self.assertIn("INVALID name must match", "\n".join(self.seed_list()[1]))
        self.assertIn("INVALID name must match", self.refuse(lambda: self.seed_accept(cid)))
        code, _ = self.seed_accept(cid, name="notes")
        self.assertEqual(code, 0)
        self.assertIn("Rescued body.", (self.repo / "memory" / "notes.md").read_text())

    def test_accept_with_name_still_refuses_an_invalid_body(self):
        secret = front(name="leaky", type_="user", body="token sk-" + "a" * 24)
        self.write(self.home / "work" / "client", "leaky.md", secret)
        self.assertIn("INVALID", self.refuse(lambda: self.seed_accept(seed_id(secret), name="renamed")))
        self.assertEqual(list((self.repo / "memory").glob("*.md")), [])

    def test_an_unknown_id_mentions_exclusion_only_when_a_file_was_excluded(self):
        self.write(self.home / "work" / "client", "note.md", front(name="note", type_="user"))
        for call in (lambda: self.seed_show("0" * 12), lambda: self.seed_accept("0" * 12)):
            message = self.refuse(call)
            self.assertIn("no seed " + "0" * 12, message)
            self.assertNotIn("exclude", message)
        (self.state / "capture-exclude").write_text(f"{self.home / 'work' / 'client'}\n")
        for call in (lambda: self.seed_show("0" * 12), lambda: self.seed_accept("0" * 12)):
            self.assertIn("1 file in a project excluded by capture-exclude", self.refuse(call))

    def test_a_folded_or_literal_description_is_joined_into_one_line(self):
        for marker in (">", ">-", "|"):
            text = f"---\nname: folded\ndescription: {marker}\n  First half\n  second: half\n\ntype: user\n---\nBody.\n"
            parsed = seed.parse(text)
            self.assertEqual((parsed.name, parsed.description, parsed.type, parsed.body),
                             ("folded", "First half second: half", "user", "Body."))
        nested = "---\nmetadata:\n  description: >\n    Under\n    metadata\n  type: user\nname: nested\n---\nBody.\n"
        parsed = seed.parse(nested)
        self.assertEqual((parsed.name, parsed.description, parsed.type), ("nested", "Under metadata", "user"))

    def test_a_file_with_crlf_line_endings_is_accepted_without_them(self):
        text = front(name="dos-note", description="From a DOS editor", type_="user", body="Line one.\nLine two.")
        self.write(self.home / "work" / "client", "dos.md", text.replace("\n", "\r\n"))
        code, _ = self.seed_accept(seed_id(text))
        self.assertEqual(code, 0)
        self.assertNotIn("\r", (self.repo / "memory" / "dos-note.md").read_text())

    def test_an_unparsable_file_is_counted_not_listed(self):
        project = self.home / "work" / "client"
        self.write(project, "broken.md", "no front matter here\n")
        self.write(project, "half.md", "---\nname: half\n")
        lines = self.seed_list()[1]
        self.assertIn("2 unparsed", lines[-1])
        self.assertNotIn("broken", "\n".join(lines))
        self.assertNotIn("memory/half", "\n".join(lines))

    def test_reject_hides_the_file_and_leaves_a_private_empty_file(self):
        text = front(name="no-thanks", type_="user", body="Not wanted.")
        self.write(self.home / "work" / "client", "no-thanks.md", text)
        cid = seed_id(text)
        code, _ = self.seed_reject(cid)
        self.assertEqual(code, 0)
        folder = self.state / "seed" / "rejected"
        marker = folder / cid
        self.assertTrue(marker.is_file())
        self.assertEqual(marker.read_bytes(), b"")
        self.assertEqual(stat.S_IMODE(marker.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(folder.parent.stat().st_mode), 0o700)
        listing = "\n".join(self.seed_list()[1])
        self.assertNotIn(cid, listing)
        self.assertIn("1 rejected", listing)


if __name__ == "__main__":
    unittest.main()
