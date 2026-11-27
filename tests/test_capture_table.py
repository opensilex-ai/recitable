"""T8: the measurement table in the capture plan holds counts only (plan: T8; carried requirement DeepSeek 15)."""

import re
import unittest
from pathlib import Path

PLAN = Path(__file__).resolve().parents[1] / "logs" / "2026-11-02_CAPTURE_PLAN.md"
HEADING = "### T8 measurement"
COLUMNS = ["host", "eligible", "skipped", "snapshots", "chunks", "pieces", "split", "quarantined", "unreadable", "proposals",
           "dropped", "candidates", "accepted", "rejected", "prompt_tokens", "eval_tokens", "model_seconds", "wall_seconds",
           "server_peak_mb"]
HOSTS = ["claude", "codex", "total"]


def parse(text: str) -> list[list[str]] | None:
    """The table's rows under HEADING, or None when the section is absent; raises ValueError on any other content."""
    if HEADING not in text:
        return None
    section = text.split(HEADING, 1)[1].split("\n#", 1)[0]
    lines = [line.strip() for line in section.splitlines() if line.strip().startswith("|")]
    if len(lines) < 2:
        raise ValueError("no table under the heading")
    cells = [[c.strip() for c in line.strip("|").split("|")] for line in lines]
    if cells[0] != COLUMNS:
        raise ValueError(f"columns {cells[0]} are not {COLUMNS}")
    if not all(re.fullmatch(r":?-+:?", c) for c in cells[1]):
        raise ValueError("second line is not the separator")
    rows = cells[2:]
    if [row[0] for row in rows] != HOSTS:
        raise ValueError(f"rows {[row[0] for row in rows]} are not {HOSTS}")
    for row in rows:
        if len(row) != len(COLUMNS) or not all(re.fullmatch(r"\d+", cell) for cell in row[1:]):
            raise ValueError(f"row {row[0]!r} has a cell that is not a non-negative integer")
    return rows


class TableTest(unittest.TestCase):
    def table(self, *rows):
        head = "| " + " | ".join(COLUMNS) + " |\n|" + "---|" * len(COLUMNS) + "\n"
        return f"{HEADING}\n\n" + head + "".join("| " + " | ".join(r) + " |\n" for r in rows)

    def good(self):
        return [[h] + ["1"] * (len(COLUMNS) - 1) for h in HOSTS]

    @unittest.skipUnless(PLAN.exists(), "the capture plan is a run log the public tree leaves out")
    def test_the_plan_table_if_present_is_counts_only(self):
        parse(PLAN.read_text())

    def test_a_good_table_parses(self):
        self.assertEqual(len(parse(self.table(*self.good()))), 3)

    def test_planted_candidate_text_is_rejected(self):
        for cell in ("prefers-squash-merges", "memory/x", "aaaaaaaa", "1.5", "-1", "user prefers tabs"):
            rows = self.good()
            rows[1][5] = cell
            with self.assertRaises(ValueError, msg=cell):
                parse(self.table(*rows))

    def test_an_extra_row_or_column_is_rejected(self):
        with self.assertRaises(ValueError):
            parse(self.table(*self.good(), ["memory/x"] + ["1"] * (len(COLUMNS) - 1)))
        with self.assertRaises(ValueError):
            parse(self.table(*self.good()).replace("| server_peak_mb |", "| server_peak_mb | note |"))


if __name__ == "__main__":
    unittest.main()
