import dataclasses
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from memsync.evolve import card, digest
from test_evolve_digest import full_digest

ROOT = Path(__file__).resolve().parents[1]


def tags(node):
    if isinstance(node, dict):
        if "tag" in node:
            yield node["tag"]
        for value in node.values():
            yield from tags(value)
    elif isinstance(node, list):
        for value in node:
            yield from tags(value)


class Card(unittest.TestCase):
    def test_the_card_is_plain_text_read_only_and_leaks_no_local_words(self):
        from test_evolve_accept import rule
        stated = rule(1, "A rule stated once", body="Stated body.", quote="the owner's own words")
        d = dataclasses.replace(full_digest(), stated=(stated,), stated_more=4)
        built = card.card(digest.card_payload(d))
        self.assertEqual(set(tags(built)) - {"hr", "div", "note"}, {"plain_text"})
        text = card.card_json(digest.card_payload(d))
        for item in d.items:
            for secret in (*item.quotes, *(item.paths), *( [item.command] if item.command else [])):
                self.assertNotIn(secret, text)
        for local in (stated.id, stated.description, stated.body, stated.quote, "evolve candidates"):
            self.assertNotIn(local, text)

    def test_fit_drops_whole_items_and_says_so(self):
        payload = {"title": "t", "sections": [{"heading": "Counts", "lines": ["Sessions scanned: 1"]}],
                   "items": [{"key": f"memory/r{i}", "heading": "fact: x", "lines": ["y" * 1000]} for i in range(60)]}
        fitted = card.fit(payload)
        self.assertLessEqual(len(card.card_json(fitted).encode()), card.CARD_LIMIT)
        self.assertEqual(len(fitted["items"]) + fitted["left_out"], 60)
        self.assertIn("more items are left out", card.card_json(fitted))
        self.assertEqual(fitted["sections"], payload["sections"])
        small = card.fit({"title": "t", "sections": [], "items": [{"key": "memory/a", "heading": "h", "lines": ["a"]}]})
        self.assertNotIn("left_out", small)


class SendRunner(unittest.TestCase):
    def test_under_the_base_interpreter_it_warns_and_exits_3(self):
        try:
            import lark_oapi  # noqa: F401
            self.skipTest("lark-oapi is importable here")
        except ImportError:
            pass
        with tempfile.TemporaryDirectory() as tmp:
            payload = Path(tmp) / "p.json"
            payload.write_text(json.dumps({"title": "t", "sections": []}))
            proc = subprocess.run([sys.executable, "-I", str(ROOT / "memsync" / "bin" / "evolve_card_send.py"), tmp, str(payload)],
                                  capture_output=True, text=True)
        self.assertEqual(proc.returncode, 3)
        self.assertIn("WARN lark-oapi is not importable", proc.stderr)


if __name__ == "__main__":
    unittest.main()
