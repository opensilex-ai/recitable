"""Exact local repair episodes over synthetic tool events."""

from __future__ import annotations

import unittest

from memsync.capture.transcripts import ToolEvent
from memsync.evolve.episodes import COMMAND_CHARS, OUTPUT_TAIL, Episode, find, normalise


def command(
    call_id: str,
    offset: int,
    outcome: str,
    text: str = "pytest -q",
    output: str = "fake failure",
) -> ToolEvent:
    code = 1 if outcome == "failure" else (0 if outcome == "success" else None)
    return ToolEvent("command", call_id, offset, "2026-11-13", text, outcome, code, output, ())


def edit(offset: int, paths: tuple[str, ...] = ("fake/a.py",)) -> ToolEvent:
    return ToolEvent("edit", f"edit-{offset}", offset, "2026-11-13", None, None, None, "", paths)


def episode(
    failure: str = "f",
    success: str = "s",
    failure_offset: int = 1,
    success_offset: int = 3,
    text: str = "pytest -q",
    output: str = "fake failure",
    paths: tuple[str, ...] = ("fake/a.py",),
    shapes: tuple[str, ...] = (),
) -> Episode:
    return Episode("fake-session", text, failure, success, failure_offset, success_offset,
                   "2026-11-13", output, paths, shapes)


class EpisodesTest(unittest.TestCase):
    def test_fail_edit_success(self) -> None:
        self.assertEqual(
            find("fake-session", [command("f", 1, "failure"), edit(2), command("s", 3, "success")]),
            [episode()],
        )

    def test_different_command_is_not_a_fix(self) -> None:
        self.assertEqual(
            find("fake-session", [
                command("f", 1, "failure"), edit(2),
                command("s", 3, "success", "pytest -x"),
            ]),
            [],
        )

    def test_no_later_success(self) -> None:
        self.assertEqual(find("fake-session", [command("f", 1, "failure"), edit(2)]), [])

    def test_success_without_edit_closes_failure(self) -> None:
        self.assertEqual(find("fake-session", [
            command("f", 1, "failure"), command("s", 2, "success"),
            edit(3), command("s2", 4, "success"),
        ]), [])

    def test_repeated_failures_use_latest(self) -> None:
        self.assertEqual(find("fake-session", [
            command("old", 1, "failure", output="old failure"),
            edit(2, ("fake/old.py",)),
            command("latest", 3, "failure", output="latest failure"),
            edit(4),
            command("s", 5, "success"),
        ]), [episode(failure="latest", failure_offset=3, success_offset=5, output="latest failure")])

    def test_unknown_neither_opens_nor_closes(self) -> None:
        self.assertEqual(find("fake-session", [
            command("f", 1, "failure"), edit(2),
            command("unknown", 3, "unknown"), command("s", 4, "success"),
        ]), [episode(success_offset=4)])
        self.assertEqual(find("fake-session", [
            command("unknown", 1, "unknown"), edit(2), command("s", 3, "success"),
        ]), [])

    def test_two_interleaved_commands_and_distinct_paths(self) -> None:
        self.assertEqual(find("fake-session", [
            command("fa", 1, "failure", "pytest -q"),
            command("fb", 2, "failure", "unittest -q"),
            edit(3, ("fake/a.py", "fake/b.py")),
            command("sb", 4, "success", "unittest -q"),
            edit(5, ("fake/b.py", "fake/c.py")),
            command("sa", 6, "success", "pytest -q"),
        ]), [
            episode("fb", "sb", 2, 4, "unittest -q", paths=("fake/a.py", "fake/b.py")),
            episode("fa", "sa", 1, 6, paths=("fake/a.py", "fake/b.py", "fake/c.py")),
        ])

    def test_normalised_command_matching(self) -> None:
        self.assertEqual(find("fake-session", [
            command("f", 1, "failure", "cd /x && pytest -q"),
            edit(2), command("s", 3, "success", "pytest   -q"),
        ]), [episode()])

    def test_normalise_repeated_prefixes(self) -> None:
        for source in (
            " cd /x && env MODE=test uv run pytest   -q ",
            "env FIRST=one SECOND='two words' cd '/fake path'; uv run pytest\n-q",
            'cd "/fake path"; cd /next && uv run env MODE=test pytest -q',
        ):
            self.assertEqual(normalise(source), "pytest -q")
        self.assertEqual(normalise("pytest -q && echo done"), "pytest -q && echo done")

    def test_output_token_redacted_before_tail(self) -> None:
        source = "x " * 300 + "failed sk-abcdefghijklmnop1234"
        expected = ("x " * 300 + "failed [redacted:secret]")[-OUTPUT_TAIL:]
        self.assertEqual(find("fake-session", [
            command("f", 1, "failure", output=source), edit(2), command("s", 3, "success"),
        ]), [episode(output=expected, shapes=("secret",))])

    def test_command_redacted_before_cut_and_matching_before_redaction(self) -> None:
        raw = "check --token=fake123 " + "z " * 200
        clean = ("check --[redacted:credential-pair] " + "z " * 200).strip()[:COMMAND_CHARS]
        self.assertEqual(find("fake-session", [
            command("f", 1, "failure", raw), edit(2),
            command("s", 3, "success", raw),
        ]), [episode(text=clean, shapes=("credential-pair",))])
        self.assertEqual(find("fake-session", [
            command("f", 1, "failure", "check --token=fake123"), edit(2),
            command("s", 3, "success", "check --token=different"),
        ]), [])

    def test_edit_event_with_no_paths_still_marks_edit(self) -> None:
        self.assertEqual(find("fake-session", [
            command("f", 1, "failure"), edit(2, ()), command("s", 3, "success"),
        ]), [episode(paths=())])

    def test_input_events_are_not_mutated(self) -> None:
        events = [command("f", 1, "failure"), edit(2), command("s", 3, "success")]
        original = list(events)
        self.assertEqual(find("first", events)[0].session, "first")
        self.assertEqual(find("second", events)[0].session, "second")
        self.assertEqual(events, original)


class LinearTime(unittest.TestCase):
    def test_normalise_is_fast_on_a_long_word(self) -> None:
        import time
        from memsync.evolve.episodes import normalise
        started = time.monotonic()
        normalise("cd " + "a" * 100_000 + " x")
        normalise("A=" + "b" * 100_000 + " pytest")
        self.assertLess(time.monotonic() - started, 2.0)


class BashEdits(unittest.TestCase):
    """User decision 2026-11-14: a successful Bash command that writes a file counts as an edit."""

    CASES = [
        ('sed -i "" "s/a/b/" memsync/x.py', ("memsync/x.py",)),
        ("sed -i.bak -e s/a/b/ src/y.c", ("src/y.c",)),
        ("cd /x && perl -pi -e s/a/b/ lib/z.pl", ("lib/z.pl",)),
        ("echo hi > notes.md", ("notes.md",)),
        ("cat > config.toml <<EOF\na = 1 > 2\nEOF", ("config.toml",)),
        ("make 2>&1 | tee build.log", ("build.log",)),
        ("mv a.txt b/a.txt", ("b/a.txt",)),
        ("git apply fix.diff", ("(patch)",)),
        ('python3 - <<EOF\nfrom pathlib import Path\np=Path("memsync/o.py"); s=p.read_text(); p.write_text(s)\nEOF', ("memsync/o.py",)),
        ("pytest -q > /tmp/out.txt 2>&1", ()),
        ("ls > /dev/null", ()),
        ("grep -n x file.py | head", ()),
        ("pytest -q", ()),
        ('python3 -c "print(open(\'a.txt\').read())"', ()),
    ]

    def test_paths_a_command_writes(self):
        from memsync.evolve.episodes import bash_edit_paths
        for command, expected in self.CASES:
            with self.subTest(command=command):
                self.assertEqual(bash_edit_paths(command), expected)

    def event(self, call, command, outcome, offset):
        from memsync.capture.transcripts import ToolEvent
        return ToolEvent("command", call, offset, "2026-11-13", command, outcome, 0 if outcome == "success" else 1, "boom", ())

    def test_a_bash_edit_between_failure_and_success_makes_an_episode(self):
        from memsync.evolve import episodes
        found = episodes.find("claude:s1", [self.event("c1", "pytest -q", "failure", 1),
                                            self.event("c2", "sed -i '' 's/a/b/' pkg/m.py", "success", 2),
                                            self.event("c3", "pytest -q", "success", 3)])
        self.assertEqual([(e.failure_call, e.success_call, e.paths) for e in found], [("c1", "c3", ("pkg/m.py",))])

    def test_a_failed_bash_edit_or_a_command_writing_its_own_log_is_not_an_edit(self):
        from memsync.evolve import episodes
        self.assertEqual(episodes.find("claude:s1", [self.event("c1", "pytest -q", "failure", 1),
                                                     self.event("c2", "sed -i '' 's/a/b/' pkg/m.py", "failure", 2),
                                                     self.event("c3", "pytest -q", "success", 3)]), [])
        self.assertEqual(episodes.find("claude:s1", [self.event("c1", "pytest -q > log.txt", "failure", 1),
                                                     self.event("c2", "pytest -q > log.txt", "success", 2)]), [])


if __name__ == "__main__":
    unittest.main()
