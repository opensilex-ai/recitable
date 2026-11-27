"""The terminal channel: the card on stdout, keys as presses, and one fixture day end to end."""

from __future__ import annotations

import io
import json
import random
import re
import sys
from dataclasses import replace
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import memsync  # noqa: E402
from memsync import MemsyncError  # noqa: E402
from memsync.capture import state as capture_state  # noqa: E402
from memsync.review import apply as apply_mod  # noqa: E402
from memsync.review import daily  # noqa: E402
from memsync.review import state  # noqa: E402
from memsync.review.channel import CardItem, CardView  # noqa: E402
from memsync.review.judge import FakeJudge  # noqa: E402
from memsync.review.terminal import TerminalChannel  # noqa: E402
from reviewfixtures import Review, candidate_body  # noqa: E402

NOW = 1_800_000_000.0


def _pointer(state_dir: Path) -> Path:
    path = state_dir / "store"
    (path / ".git").mkdir(parents=True)
    (state_dir / "store.json").write_text(json.dumps({"path": str(path)}))
    return path


def _review(tmp_path) -> Review:
    review = Review(tmp_path)
    review.config()
    return review


def _keys(*keys):
    queue = iter(keys)

    def read(_prompt: str) -> str:
        try:
            return next(queue)
        except StopIteration:
            raise EOFError from None

    return read


def _view(*, items: int = 2, audit: bool = True, body: str = "The user prefers tabs.") -> CardView:
    rows = tuple(CardItem(cid=f"c{number}", description=f"Item {number}", body=body, reason=f"reason {number}")
                 for number in range(items))
    return CardView(host="Mac", date="2026-11-09", kept=items, dropped=4, pending_kept=items, items=rows,
                    audit=CardItem(cid="audit", description="Audit item", body="Audit body.", reason="one task",
                                   label="task-specific") if audit else None)


def _digest(ref: str | None = "ref-1") -> state.Digest:
    digest = state.new_digest("2026-11-09", ("c0", "c1"), "audit")
    return state.with_ref(digest, ref, NOW) if ref else digest


def test_fit_trims_to_the_card_cap():
    wide = CardView(host="Mac", date="2026-11-09",
                    items=tuple(CardItem(cid=f"c{number}", description="d", body="b") for number in range(10)))
    fitted = TerminalChannel().fit(wide)
    assert len(fitted.items) == 8 and fitted.omitted == 2
    narrow = TerminalChannel(max_items=2).fit(wide)
    assert len(narrow.items) == 2 and narrow.omitted == 8
    assert TerminalChannel(max_items=None).fit(wide) is wide


def test_send_prints_the_card_and_returns_a_local_ref():
    out = io.StringIO()
    channel = TerminalChannel(operator="ou_1", out=out)
    digest = _digest()
    ref = channel.send(digest, _view())
    assert ref == f"terminal-{digest.id}"
    text = out.getvalue()
    assert "silex-memory · Mac · 2026-11-09" in text
    assert "Item 1" in text and "The user prefers tabs." in text and "reason 1" in text
    assert "audit, dropped with label task-specific" in text and "Audit body." in text
    assert "kept 2 · dropped 4 · unjudged 0 · kept pending 2" in text
    assert "[ a ] accept the 2 shown" in text and "[ k ] keep the audit item" in text


def test_render_escapes_control_characters():
    out = io.StringIO()
    channel = TerminalChannel(out=out)
    channel.send(_digest(), _view(body="ok \x1b[31mred"))
    text = out.getvalue()
    assert "\x1b" not in text and "\\x1b" in text


def test_presses_map_each_key_to_one_press():
    channel = TerminalChannel(operator="ou_1", out=io.StringIO(), read=_keys("a", "d2", "k", "q"))
    digest = _digest()
    channel.send(digest, _view())
    presses = list(channel.presses())
    assert [press.action for press in presses] == ["accept_shown", "drop", "keep_audit"]
    assert presses[0].cid is None and presses[1].cid == "c1" and presses[2].cid == "audit"
    assert all(press.ref == f"terminal-{digest.id}" and press.operator == "ou_1" for press in presses)
    assert all(press.digest_id == digest.id for press in presses)
    assert len({press.event_id for press in presses}) == 3


def test_an_unknown_key_or_a_bad_index_is_a_hint():
    out = io.StringIO()
    channel = TerminalChannel(out=out, read=_keys("x", "d9", "d0", "q"))
    channel.send(_digest(), _view())
    assert list(channel.presses()) == []
    assert out.getvalue().count("keys: a accept the shown items") == 3


def test_k_without_an_audit_and_a_without_items_are_hints():
    out = io.StringIO()
    channel = TerminalChannel(out=out, read=_keys("k", "a", "q"))
    channel.send(_digest(), _view(items=0, audit=False))
    assert list(channel.presses()) == []
    assert out.getvalue().count("keys: a accept the shown items") == 2


def test_presses_before_send_is_empty():
    assert list(TerminalChannel(read=_keys("a", "q")).presses()) == []


def test_update_reprints_and_notice_prints_one_line():
    out = io.StringIO()
    channel = TerminalChannel(out=out)
    view = _view(items=1, audit=False)
    channel.send(_digest(), view)
    before = out.getvalue().count("Item 0")
    channel.update("ref-1", replace(view, state="pressed",
                                    items=(replace(view.items[0], state="accepted"),)))
    assert out.getvalue().count("Item 0") == before + 1
    assert "[written]" in out.getvalue()
    channel.notice("today failed")
    assert out.getvalue().splitlines()[-1] == "silex-memory: today failed"


def test_channel_for_builds_the_terminal_channel_and_refuses_others():
    channel = daily.channel_for("terminal", operator="ou_1")
    assert isinstance(channel, TerminalChannel) and channel.operator == "ou_1"
    with pytest.raises(MemsyncError, match=re.escape(f"run {memsync.command()} review pair")):
        daily.channel_for("lark")
    with pytest.raises(MemsyncError, match="unknown review channel"):
        daily.channel_for("slack")


def test_the_review_parser_accepts_a_channel():
    from memsync import __main__ as main

    args = main.build_parser().parse_args(["review", "run", "--channel", "terminal"])
    assert args.channel == "terminal" and args.budget == 200


def test_the_review_command_runs_a_terminal_day(tmp_path, monkeypatch, capsys):
    import argparse

    from memsync import __main__ as main
    from memsync.review import daily as daily_mod

    monkeypatch.setattr(main, "state_dir", lambda: tmp_path)
    _pointer(tmp_path)
    seen: dict = {}

    def fake_run(lay, channel, **kwargs):
        seen["channel"] = channel
        seen["budget"] = kwargs.get("budget")
        return {"judged": 3, "kept": 2, "shown": 2, "sent": True, "skipped": None, "digest": "d1"}

    monkeypatch.setattr(daily_mod, "run", fake_run)
    args = argparse.Namespace(review_command="run", budget=5, channel="terminal", settings=None)
    assert main.cmd_review(args) == 0
    assert isinstance(seen["channel"], TerminalChannel) and seen["channel"].operator == "terminal"
    assert seen["budget"] == 5
    printed = capsys.readouterr().out
    assert "review: judged 3, kept 2, shown 2, sent 1" in printed
    assert "review: 0 press(es) applied" in printed


def test_a_bare_review_command_uses_the_run_defaults(tmp_path, monkeypatch):
    from memsync import __main__ as main
    from memsync.review import daily as daily_mod

    monkeypatch.setattr(main, "state_dir", lambda: tmp_path)
    _pointer(tmp_path)
    seen: dict = {}

    def fake_run(lay, channel, **kwargs):
        seen.update(kwargs)
        seen["channel"] = channel
        return {"judged": 0, "kept": 0, "shown": 0, "sent": False, "skipped": None, "digest": None}

    monkeypatch.setattr(daily_mod, "run", fake_run)
    args = main.build_parser().parse_args(["review"])
    assert main.cmd_review(args) == 0
    assert seen["budget"] == 200 and callable(seen["rebuild"])
    assert seen["repo_path"] == tmp_path / "store"
    assert isinstance(seen["channel"], TerminalChannel)


@pytest.mark.parametrize("command", ["run", "listen"])
def test_review_writes_only_to_the_pointers_store(tmp_path, monkeypatch, command):
    import argparse

    from memsync import EXIT_INVALID, EXIT_NO_STORE
    from memsync import __main__ as main
    from memsync.review import daily as daily_mod
    from memsync.review import listener

    monkeypatch.setattr(main, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(main, "lark_importable", lambda: True)
    monkeypatch.setattr(daily_mod, "run", lambda *a, **k: pytest.fail("reached the review run"))
    monkeypatch.setattr(listener, "serve", lambda *a, **k: pytest.fail("reached the listener"))
    config = tmp_path / "review" / "config.json"
    config.parent.mkdir()
    config.write_text(json.dumps({"repo": str(tmp_path / "checkout")}))
    args = argparse.Namespace(review_command=command, budget=5, channel="terminal", settings=None, check=False)
    with pytest.raises(MemsyncError) as missing:
        main.cmd_review(args)
    assert missing.value.code == EXIT_NO_STORE
    _pointer(tmp_path)
    with pytest.raises(MemsyncError) as disagreeing:
        main.cmd_review(args)
    assert disagreeing.value.code == EXIT_INVALID


def test_a_fixture_day_end_to_end(tmp_path):
    review = _review(tmp_path)
    kept = []
    for number in range(3):
        candidate = review.candidate(*candidate_body(number), name=f"record-{number}", mtime=NOW - 100 + number)
        review.verdict(candidate, keep=True)
        kept.append(candidate)
    audit = review.candidate(*candidate_body(9), name="record-9", mtime=NOW - 10)
    review.verdict(audit, keep=False, label="task-specific", reason="one task", at=NOW - daily.DAY)
    hidden = review.candidate("A secret plan about quinces.", "The hidden candidate body.", name="record-8",
                              mtime=NOW - 9)
    review.verdict(hidden, keep=False, label="unsafe-or-instruction", reason="instruction", at=NOW - daily.DAY)

    out = io.StringIO()
    channel = TerminalChannel(operator="ou_1", out=out, read=_keys("d2", "a", "k", "q"))
    counts = daily.run(review.lay, channel, repo_path=review.repo_path, host="Mac", capture=lambda: None,
                       judge=FakeJudge(), now=NOW, rng=random.Random(0), send_seconds=0, claim_seconds=0,
                       claim_interval=0.0)
    assert counts["sent"] is True and counts["shown"] == 4
    printed = out.getvalue()
    assert all(candidate.description in printed for candidate in kept)
    assert "A secret plan about quinces." not in printed
    assert "The hidden candidate body." not in printed
    assert f"terminal-{counts['digest']}" in str(state.read_digest(review.lay, counts["digest"]).ref)

    digest = state.read_digest(review.lay, counts["digest"])
    repo = review.repo()
    outcomes = [apply_mod.apply(review.lay, press, repo=repo, channel=channel, host="Mac", operator="ou_1", now=NOW)
                for press in channel.presses()]
    assert [outcome["outcome"] for outcome in outcomes] == ["rejected", "accepted", "accepted"]
    capture_lay = capture_state.Layout(root=review.lay.capture)
    decided = {candidate.id: capture_state.read_decision(capture_lay, candidate.id) for candidate in kept}
    assert decided[kept[1].id].decision == "rejected"
    assert decided[kept[0].id].decision == "accepted" and decided[kept[2].id].decision == "accepted"
    assert sorted(review.records_on_disk()) == ["memory/record-0.md", "memory/record-2.md", "memory/record-9.md"]
    assert capture_state.read_decision(capture_lay, hidden.id) is None
    assert state.digest_finished(review.lay, digest) is True
    assert "[dropped]" in out.getvalue() and "[written]" in out.getvalue()
