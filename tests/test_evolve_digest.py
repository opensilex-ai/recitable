import dataclasses
import difflib
import json
from pathlib import Path
import unittest

from memsync.evolve import digest
from memsync.ontology import METHODS


FIXTURES = Path(__file__).parent / "fixtures" / "evolve" / "digest"

LABELS = {
    "quote": "your words, found verbatim in a session (checked by code)",
    "exit-code": (
        "a command failed, then the same command succeeded after edits "
        "(checked by code)"
    ),
    "model-durable": "judged a lasting rule (local model)",
    "model-match": "judged the same rule as another session (local model)",
    "model-lesson": (
        "lesson wording (local model; that the edit caused the fix "
        "is not established)"
    ),
    "user": "you edited it",
}


def full_digest() -> digest.Digest:
    return digest.Digest(
        week="2026-W46",
        since="2026-11-06",
        today="2026-11-13",
        items=(
            digest.Item(
                key="convention/check-tests",
                action="promoted",
                rule="m1-recurrence",
                description="Check tests before publishing",
                body="Run the tests before publishing.\nKeep the result local.",
                form="convention",
                scope=("alpha",),
                methods=("quote", "model-durable", "model-match"),
                evidence_ids=("session-1:q1", "session-2:q2"),
                quotes=("Always run tests before publishing.",),
            ),
            digest.Item(
                key="lesson/fix-import",
                action="pending",
                rule="m2-repair",
                description="Use the package import",
                body="Import through the package when running tests.",
                form="lesson",
                scope=("alpha",),
                methods=("exit-code", "model-lesson"),
                evidence_ids=("session-3:e1",),
                command="python -m unittest tests.test_import",
                paths=("src/imports.py", "tests/test_import.py"),
            ),
            digest.Item(
                key="manual/old-note",
                action="archived",
                rule="unused-60d",
                description="An old manual note",
                body="Use the legacy setup.",
                form=None,
                scope=(),
                methods=("user",),
                evidence_ids=("record:old-note",),
                note="not retrieved for 60 days",
            ),
            digest.Item(
                key="fact/old-version",
                action="retracted",
                rule="user-retract",
                description="An obsolete version",
                body="The project used version one.",
                form="fact",
                scope=("beta",),
                methods=("user",),
                evidence_ids=("action:retract-1",),
            ),
        ),
        counts=digest.Counts(
            sessions_scanned=8,
            sessions_excluded={"scheduled job": 1, "automated agent": 2},
            candidates=3,
            quotes_dropped=1,
            episodes=4,
            failures=1,
            unpublished_commits=2,
            records_active=11,
        ),
        retirement=digest.Retirement(
            ran=True,
            archived=1,
            window_days=60,
            stale_hosts=(),
            all_retrieved=False,
        ),
        hosts=(
            ("mac-b", "", "2026-11-12"),
            ("mac-a", "Studio", "2026-11-13"),
        ),
        never_cited=(("convention/uncited", 5),),
        command="memsync",
    )


def empty_digest() -> digest.Digest:
    return digest.Digest(
        week="2026-W46",
        since=None,
        today="2026-11-13",
        items=(),
        counts=digest.Counts(
            sessions_scanned=0,
            sessions_excluded={},
            candidates=0,
            quotes_dropped=0,
            episodes=0,
            failures=0,
            unpublished_commits=0,
            records_active=11,
        ),
        retirement=digest.Retirement(
            ran=True,
            archived=0,
            window_days=60,
            stale_hosts=(),
            all_retrieved=True,
        ),
        hosts=(),
        never_cited=(),
        command="memsync",
    )


def stale_digest() -> digest.Digest:
    return dataclasses.replace(
        empty_digest(),
        retirement=digest.Retirement(
            ran=False,
            archived=0,
            window_days=60,
            stale_hosts=(("mac-z", "Travel Mac", "2026-10-01"),),
            all_retrieved=False,
        ),
        hosts=(("mac-z", "Travel Mac", "2026-10-01"),),
    )


class DigestTests(unittest.TestCase):
    def assert_golden(self, actual: str, name: str) -> None:
        expected = (FIXTURES / name).read_text(encoding="utf-8")
        if actual != expected:
            difference = "".join(difflib.unified_diff(
                expected.splitlines(keepends=True),
                actual.splitlines(keepends=True),
                fromfile=name,
                tofile="actual",
            ))
            self.fail("\n" + difference)

    def test_full_markdown(self) -> None:
        self.assert_golden(digest.markdown(full_digest()), "full.md")

    def test_full_terminal(self) -> None:
        output = digest.terminal(full_digest())
        self.assert_golden(output, "full.txt")
        for markup in ("#", "**", "`"):
            self.assertNotIn(markup, output)

    def test_empty_markdown(self) -> None:
        output = digest.markdown(empty_digest())
        self.assert_golden(output, "empty.md")
        self.assertIn(
            "0 archived; 11 records, all retrieved in the last 60 days",
            output.splitlines(),
        )

    def test_stale_markdown(self) -> None:
        output = digest.markdown(stale_digest())
        self.assert_golden(output, "stale.md")
        for command in ("memsync publish --yes", "memsync pull"):
            self.assertIn(command, output)
            self.assertIn(command, digest.terminal(stale_digest()))
            self.assertIn(command, json.dumps(digest.card_payload(stale_digest())))

    def test_card_allow_list(self) -> None:
        source = full_digest()
        visible = dataclasses.replace(
            source.items[0],
            quotes=("PRIVATE_QUOTE_SENTINEL",),
            command="PRIVATE_COMMAND_SENTINEL",
            paths=("PRIVATE_PATH_SENTINEL",),
            note="PRIVATE_NOTE_SENTINEL",
            evidence_ids=("PRIVATE_EVIDENCE_ID_SENTINEL",),
        )
        pending = dataclasses.replace(
            source.items[1],
            key="lesson/PRIVATE_PENDING_KEY",
            body="PRIVATE_PENDING_BODY",
        )
        source = dataclasses.replace(
            source,
            items=(visible, pending, *source.items[2:]),
            since="PRIVATE_SINCE",
            today="PRIVATE_TODAY",
        )
        payload = digest.card_payload(source)
        remote = json.dumps(payload)
        self.assertEqual(set(payload), {"title", "sections", "items"})
        for item in payload["items"]:
            self.assertEqual(set(item), {"key", "heading", "lines"})
        self.assertEqual(payload["title"], "silex-memory weekly digest 2026-W46")
        for section in payload["sections"]:
            self.assertEqual(set(section), {"heading", "lines"})
            self.assertIsInstance(section["heading"], str)
            self.assertIsInstance(section["lines"], list)
            self.assertTrue(all(isinstance(line, str) for line in section["lines"]))
        private = (
            "PRIVATE_QUOTE_SENTINEL",
            "PRIVATE_COMMAND_SENTINEL",
            "PRIVATE_PATH_SENTINEL",
            "PRIVATE_NOTE_SENTINEL",
            "PRIVATE_EVIDENCE_ID_SENTINEL",
            "PRIVATE_PENDING_KEY",
            "PRIVATE_PENDING_BODY",
            "PRIVATE_SINCE",
            "PRIVATE_TODAY",
        )
        for sentinel in private:
            with self.subTest(sentinel=sentinel):
                self.assertNotIn(sentinel, remote)
                self.assertIn(sentinel, digest.markdown(source))
                self.assertIn(sentinel, digest.terminal(source))
        for text in (
            visible.key,
            visible.description,
            visible.body,
            visible.rule,
            LABELS["quote"],
            "memsync retract convention/check-tests",
            "memsync restore manual/old-note",
        ):
            self.assertIn(text, "\n".join(
                line for section in payload["sections"]
                for line in section["lines"]
            ))
        self.assertNotIn("Pending lessons (not active)", remote)
        self.assertIn("1 lesson(s) wait for your review, as of this digest", remote)
        self.assertNotIn("button", remote.lower())

    def test_card_does_not_read_private_fields(self) -> None:
        class UnreadableItem:
            def __init__(self, item: digest.Item) -> None:
                self.item = item

            def __getattr__(self, name: str) -> object:
                if name in {"quotes", "command", "paths", "note", "evidence_ids"}:
                    raise AssertionError(f"Remote renderer read {name}")
                return getattr(self.item, name)

        source = full_digest()
        guarded = dataclasses.replace(
            source,
            items=tuple(UnreadableItem(item) for item in source.items),
        )
        self.assertEqual(
            digest.card_payload(guarded),
            digest.card_payload(source),
        )

    def test_grouping_order(self) -> None:
        base = full_digest().items[0]
        specifications = (
            ("manual/z", None, ()),
            ("reference/z", "reference", ()),
            ("lesson/z", "lesson", ("zeta",)),
            ("fact/z", "fact", ("beta",)),
            ("convention/z", "convention", ("zeta",)),
            ("preference/z", "preference", ()),
            ("fact/a", "fact", ("alpha", "beta")),
            ("convention/a", "convention", ("alpha",)),
        )
        items = tuple(
            dataclasses.replace(base, key=key, form=form, scope=scope)
            for key, form, scope in specifications
        )
        source = dataclasses.replace(empty_digest(), items=items)
        expected_keys = (
            "convention/a", "convention/z", "fact/a", "fact/z",
            "lesson/z", "preference/z", "reference/z", "manual/z",
        )
        for render in (digest.markdown, digest.terminal):
            output = render(source)
            positions = [output.index(key) for key in expected_keys]
            self.assertEqual(positions, sorted(positions))
        headings = [
            section["heading"]
            for section in digest.card_payload(source)["sections"]
            if section["heading"].startswith("What changed")
        ]
        self.assertEqual(headings, [
            "What changed: convention: alpha",
            "What changed: convention: zeta",
            "What changed: fact: alpha, beta",
            "What changed: fact: beta",
            "What changed: lesson: zeta",
            "What changed: preference: global",
            "What changed: reference: global",
            "What changed: manual: global",
        ])

    def test_evidence_labels(self) -> None:
        self.assertEqual(set(LABELS), set(METHODS))
        self.assertEqual(set(digest._EVIDENCE_LABELS), set(METHODS))
        for method, label in LABELS.items():
            with self.subTest(method=method):
                self.assertEqual(digest.evidence_label(method), label)
        with self.assertRaises(ValueError):
            digest.evidence_label("unknown")

    def test_file_name(self) -> None:
        self.assertEqual(digest.file_name("2026-W46"), "2026-W46.md")
        self.assertEqual(digest.file_name("2026-W01"), "2026-W01.md")
        self.assertEqual(digest.file_name("2026-W53"), "2026-W53.md")
        for invalid in (
            "../2026-W46", "2026-W00", "2026-W54", "2026-W6",
            "2026-W46.md", "2026-W46\n",
        ):
            with self.subTest(week=invalid), self.assertRaises(ValueError):
                digest.file_name(invalid)

    def test_input_not_mutated_and_rendering_deterministic(self) -> None:
        source = full_digest()
        before = dataclasses.asdict(source)
        for render in (digest.markdown, digest.terminal, digest.card_payload):
            self.assertEqual(render(source), render(source))
        self.assertEqual(dataclasses.asdict(source), before)

    def test_empty_card(self) -> None:
        payload = digest.card_payload(empty_digest())
        self.assertEqual(
            payload["sections"][0],
            {"heading": "What changed", "lines": ["None."]},
        )
        self.assertIn(
            "0 archived; 11 records, all retrieved in the last 60 days",
            json.dumps(payload),
        )

    def test_local_verbatim_multiline_evidence(self) -> None:
        item = dataclasses.replace(
            full_digest().items[0],
            quotes=("First line\nSecond line",),
            command="python -m unittest",
            paths=("a file.py",),
        )
        source = dataclasses.replace(empty_digest(), items=(item,))
        self.assertIn("> First line\n> Second line", digest.markdown(source))
        self.assertIn("  First line\n  Second line", digest.terminal(source))
        for render in (digest.markdown, digest.terminal):
            self.assertIn("python -m unittest", render(source))
            self.assertIn("a file.py", render(source))


class Regressions(unittest.TestCase):
    """Regressions for defects found after the first implementation."""

    def item(self, key, action, **kw):
        return digest.Item(key, action, "user-retract", "LOCAL_DESCRIPTION " + key, "LOCAL_BODY " + key, "lesson",
                           ("alpha",), ("exit-code",), ("e1",), **kw)

    def test_local_only_items_never_reach_the_card(self):
        d = dataclasses.replace(empty_digest(), items=(self.item("memory/lesson", "retracted", local_only=True),
                                                       self.item("memory/kept", "promoted")))
        card = json.dumps(digest.card_payload(d))
        self.assertNotIn("memory/lesson", card)
        self.assertIn("memory/kept", card)
        self.assertIn("memory/lesson", digest.markdown(d))

    def test_commands_follow_the_action(self):
        d = dataclasses.replace(empty_digest(), items=(self.item("memory/gone", "forgotten"), self.item("memory/dropped", "dropped"),
                                                       self.item("memory/back", "retracted")))
        text = digest.terminal(d)
        self.assertNotIn("retract memory/gone", text)
        self.assertNotIn("restore memory/gone", text)
        self.assertNotIn("retract memory/dropped", text)
        self.assertIn("restore memory/back", text)
        self.assertNotIn("retract memory/back", text)

    def test_unmeasured_counts_say_so_and_problems_are_shown(self):
        counts = digest.Counts(None, None, None, None, None, None, 0, 3)
        d = dataclasses.replace(empty_digest(), counts=counts, problems=("invariant check failed",))
        text = digest.terminal(d)
        self.assertIn("Sessions scanned: not measured yet", text)
        self.assertIn("Candidates: not measured yet", text)
        self.assertIn("FAILED: invariant check failed", text)
        card = json.dumps(digest.card_payload(d))
        self.assertNotIn("invariant check failed", card)
        self.assertIn("see memsync status on the evolve host", card)


if __name__ == "__main__":
    unittest.main()
