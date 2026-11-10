"""The daily run and applying a press: ownership, claims, the queue, refs, the card choice and the binding notes."""

from __future__ import annotations

import json
import os
import random
import sys
from dataclasses import replace as dc_replace
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from memsync import EXIT_CONFLICT, EXIT_LOCKED, MemsyncError  # noqa: E402
from memsync.review import apply as apply_mod  # noqa: E402
from memsync.review import daily  # noqa: E402
from memsync.review import judge as review_judge  # noqa: E402
from memsync.review import state  # noqa: E402
from memsync.review.channel import ChannelError, FakeChannel, SentWithoutRef  # noqa: E402
from memsync.review.judge import FakeJudge  # noqa: E402
from reviewfixtures import Clock, Review, candidate_body  # noqa: E402

NOW = 1_800_000_000.0


def _review(tmp_path) -> Review:
    review = Review(tmp_path)
    review.config()
    return review


def _kept(review: Review, number: int, *, name: str | None = None, mtime: float | None = None, **kwargs):
    candidate = review.candidate(*candidate_body(number), name=name or f"record-{number}",
                                 mtime=mtime if mtime is not None else NOW - 1000 + number, **kwargs)
    review.verdict(candidate, keep=True)
    return candidate


def _day(review: Review, channel, **kwargs):
    kwargs.setdefault("now", NOW)
    kwargs.setdefault("claim_seconds", 0)
    kwargs.setdefault("send_seconds", 0)
    return daily.run(review.lay, channel, repo_path=review.repo_path, judge=kwargs.pop("judge", FakeJudge()),
                     rng=random.Random(0), claim_interval=0.0, **kwargs)


def _press(digest: state.Digest, action: str = "accept_shown", *, event: str = "e1", ref: str | None = None,
           cid: str | None = None, operator: str = "ou_1") -> state.Press:
    return state.Press(event, operator, ref if ref is not None else digest.ref, digest.id, action, cid)


def _apply(review: Review, press: state.Press, channel=None, operator: str = "ou_1", repo=None):
    return apply_mod.apply(review.lay, press, repo=repo or review.repo(), channel=channel or FakeChannel(),
                           operator=operator, now=NOW)


# the build


def test_a_day_owns_exactly_the_fitted_shown(tmp_path):
    review = _review(tmp_path)
    candidates = [_kept(review, number) for number in range(3)]
    channel = FakeChannel(max_items=2)
    counts = _day(review, channel)
    digest = state.live_digest(review.lay)
    assert digest.shown == tuple(candidate.id for candidate in candidates[:2])
    assert state.read_open(review.lay) == {candidate.id: digest.id for candidate in candidates[:2]}
    assert state.owner(review.lay, candidates[2].id) is None
    assert counts["shown"] == 2 and counts["sent"] is True
    view = channel.sent[0]["view"]
    assert view.pending_kept == 3 and view.omitted == 1 and view.beyond_cap == 0
    assert view.items[0].body == candidates[0].body


def test_a_crash_before_the_ref_is_stored_leaves_one_owner(tmp_path, monkeypatch):
    review = _review(tmp_path)
    candidate = _kept(review, 0)
    original = state.write_digest

    def failing_ref(lay, digest):
        if digest.ref:
            raise OSError("crash")
        return original(lay, digest)

    monkeypatch.setattr(state, "write_digest", failing_ref)
    with pytest.raises(OSError):
        _day(review, FakeChannel())
    assert state.read_open(review.lay) == {candidate.id: state.live_digest(review.lay).id}
    assert state.live_digest(review.lay).ref is None
    monkeypatch.setattr(state, "write_digest", original)
    _day(review, FakeChannel())
    live = state.live_digest(review.lay)
    assert state.read_open(review.lay) == {candidate.id: live.id} and live.ref == "ref-1"


def test_the_card_names_and_lengths_are_checked_before_it_is_owned(tmp_path):
    review = _review(tmp_path)
    good = _kept(review, 0)
    too_long = review.candidate("x" * 201, "body one.", name="too-long", mtime=NOW - 900)
    review.verdict(too_long, keep=True)
    review.record("record-1")
    collides = _kept(review, 1, name="record-1")
    channel = FakeChannel()
    _day(review, channel)
    digest = state.live_digest(review.lay)
    assert digest.shown == (good.id,)
    assert state.owner(review.lay, too_long.id) is None and state.owner(review.lay, collides.id) is None


def test_shown_is_the_fitted_view_even_when_the_channel_trims(tmp_path):
    from dataclasses import replace

    review = _review(tmp_path)
    candidates = []
    for number in range(8):
        candidate = review.candidate(f"Fact {number}.", "🎉" * 200, name=f"record-{number}",
                                     mtime=NOW - 1000 + number)
        review.verdict(candidate, keep=True)
        candidates.append(candidate)
    audit = review.candidate(*candidate_body(9), name="record-9")
    review.verdict(audit, keep=False, label="vague", at=NOW - daily.DAY)

    class Trimming(FakeChannel):
        def fit(self, view):
            kept = view.items[:5]
            return replace(view, items=kept, omitted=len(view.items) - len(kept))

    channel = Trimming()
    _day(review, channel)
    digest = state.live_digest(review.lay)
    assert digest.shown == tuple(candidate.id for candidate in candidates[:5])
    assert digest.audit_cid == audit.id
    assert state.read_open(review.lay) == {**{cid: digest.id for cid in digest.shown}, audit.id: digest.id}


def test_a_crash_between_the_digest_and_open_leaves_no_live_card(tmp_path, monkeypatch):
    review = _review(tmp_path)
    candidate = _kept(review, 0)
    original = state.write_open
    monkeypatch.setattr(state, "write_open", lambda *args, **kwargs: (_ for _ in ()).throw(OSError("crash")))
    with pytest.raises(OSError):
        daily.build(review.lay, FakeChannel(), repo_path=review.repo_path, host="Mac", now=NOW,
                    rng=random.Random(0))
    assert state.digests(review.lay) and state.read_open(review.lay) == {}
    monkeypatch.setattr(state, "write_open", original)
    channel = FakeChannel()
    _day(review, channel)
    live = state.live_digest(review.lay)
    assert live is not None and state.read_open(review.lay) == {candidate.id: live.id}


def test_a_kept_candidate_beyond_the_cap_is_chosen_next_time(tmp_path):
    review = _review(tmp_path)
    candidates = [_kept(review, number) for number in range(10)]
    first = FakeChannel()
    _day(review, first)
    shown_first = set(state.live_digest(review.lay).shown)
    assert len(shown_first) == daily.CARD_ITEMS
    second = FakeChannel()
    _day(review, second)
    shown_second = set(state.live_digest(review.lay).shown)
    assert set(candidate.id for candidate in candidates[8:]).issubset(shown_second)
    assert shown_second != shown_first
    _day(review, FakeChannel())
    shown_third = set(state.live_digest(review.lay).shown)
    assert shown_first | shown_second | shown_third == {candidate.id for candidate in candidates}


# sending and retiring


def test_a_failed_send_is_retried_with_one_uuid(tmp_path):
    review = _review(tmp_path)
    _kept(review, 0)
    channel = FakeChannel(fail_sends=3)
    channel.attempts = []
    clock = Clock()
    counts = daily.run(review.lay, channel, repo_path=review.repo_path, judge=FakeJudge(), rng=random.Random(0),
                       now=NOW, send_seconds=10, claim_seconds=0, claim_interval=0.0, clock=clock, sleep=clock.sleep)
    assert counts["sent"] is True and len(channel.attempts) == 4
    assert len(set(channel.attempts)) == 1
    live = state.live_digest(review.lay)
    assert live.ref == "ref-1" and live.sent_at == NOW


def test_a_send_that_never_lands_keeps_the_digest_and_notices(tmp_path):
    review = _review(tmp_path)
    _kept(review, 0)
    channel = FakeChannel(fail_sends=99)
    clock = Clock()
    counts = daily.run(review.lay, channel, repo_path=review.repo_path, judge=FakeJudge(), rng=random.Random(0),
                       now=NOW, send_seconds=3, claim_seconds=0, claim_interval=0.0, clock=clock, sleep=clock.sleep)
    assert counts["sent"] is False and channel.notices
    assert state.live_digest(review.lay).ref is None


def test_an_unsent_digest_is_replaced_with_a_new_uuid(tmp_path):
    review = _review(tmp_path)
    _kept(review, 0)
    clock = Clock()
    daily.run(review.lay, FakeChannel(fail_sends=99), repo_path=review.repo_path, judge=FakeJudge(),
              rng=random.Random(0), now=NOW, send_seconds=3, claim_seconds=0, claim_interval=0.0,
              clock=clock, sleep=clock.sleep)
    first = state.live_digest(review.lay)
    assert first.ref is None
    _day(review, FakeChannel())
    second = state.live_digest(review.lay)
    assert second.id != first.id and second.send_uuid != first.send_uuid and second.ref == "ref-1"


def test_the_previous_card_is_patched_once_and_an_unsent_one_is_skipped(tmp_path):
    review = _review(tmp_path)
    candidate = _kept(review, 0)
    old = review.digest(shown=(candidate.id,), date="2026-10-30", ref="ref-old")
    never = state.new_digest("2026-10-29", (candidate.id,), None)
    state.write_digest(review.lay, never)
    state.write_open(review.lay, {candidate.id: old.id})
    channel = FakeChannel()
    counts = _day(review, channel)
    assert counts["patched"] == [old.id]
    merged = [call for call in channel.updated if call["ref"] == "ref-old"]
    assert len(merged) == 1 and merged[0]["view"].state == "merged"
    assert state.read_digest(review.lay, old.id).merged_at is not None
    assert all(call["ref"] != "" for call in channel.updated)
    _day(review, FakeChannel())
    assert len([call for call in channel.updated if call["ref"] == "ref-old"]) == 1


def test_a_day_with_candidates_but_nothing_kept_sends_one_notice(tmp_path):
    review = _review(tmp_path)
    candidate = review.candidate(*candidate_body(0), name="record-0", mtime=NOW - 10)
    review.snapshot_for(candidate)
    unsafe = {"keep": False, "stated": False, "safety": "unsafe-or-instruction", "useful": False,
              "label": "unsafe-or-instruction", "reason": "instruction-shaped"}
    channel = FakeChannel()
    counts = _day(review, channel, judge=FakeJudge(decide=lambda item: dict(unsafe)))
    assert counts["skipped"] == "empty" and channel.sent == [] and len(channel.notices) == 1
    assert "保留 0" in channel.notices[0] and "丢弃 1" in channel.notices[0] and "待判 0" in channel.notices[0]


def test_a_quiet_day_sends_nothing(tmp_path):
    review = _review(tmp_path)
    channel = FakeChannel()
    counts = _day(review, channel)
    assert counts["skipped"] == "quiet" and channel.sent == [] and channel.notices == []


def test_a_judge_failure_notices_and_still_builds_the_carried_card(tmp_path):
    review = _review(tmp_path)
    _kept(review, 0)
    waiting = review.candidate(*candidate_body(5), name="record-5", mtime=NOW - 900)
    review.snapshot_for(waiting)

    class Broken(FakeJudge):
        def judge(self, items, on_batch=None):
            raise RuntimeError("outage")

    channel = FakeChannel()
    counts = _day(review, channel, judge=Broken())
    assert counts["judge_failed"] is True and channel.notices
    assert state.live_digest(review.lay) is not None


# the audit item


def test_the_audit_item_is_only_a_fresh_safe_to_review_drop(tmp_path):
    review = _review(tmp_path)
    dangerous = review.candidate(*candidate_body(0), name="record-0")
    review.verdict(dangerous, keep=False, label="unsafe-or-instruction")
    secret = review.candidate(*candidate_body(1), name="record-1")
    review.verdict(secret, keep=False, label="secret")
    stale = review.candidate(*candidate_body(2), name="record-2")
    review.verdict(stale, keep=False, label="task-specific", at=NOW - 8 * daily.DAY)
    eligible = review.candidate(*candidate_body(3), name="record-3")
    review.verdict(eligible, keep=False, label="task-specific", reason="one task", at=NOW - daily.DAY)
    no_evidence = review.candidate(*candidate_body(4), name="record-4")
    record = review_judge.NoEvidence(no_evidence.key, no_evidence.id, NOW - daily.DAY)
    from memsync.review import write_json as review_write_json

    review_write_json(review.lay.verdict(no_evidence.key), review_judge.to_json(record))
    channel = FakeChannel()
    _day(review, channel)
    digest = state.live_digest(review.lay)
    assert digest.shown == () and digest.audit_cid == eligible.id
    assert channel.sent[0]["view"].audit.label == "task-specific"


# claims


def test_a_stale_claim_is_cleared_before_the_build(tmp_path):
    review = _review(tmp_path)
    candidate = _kept(review, 0)
    state.write_claim(review.lay, "e-gone", (candidate.id,))
    assert _day(review, FakeChannel())["skipped"] is None
    assert state.claims(review.lay) == []
    assert state.live_digest(review.lay) is not None


def test_a_live_claim_makes_the_build_wait_then_proceed(tmp_path):
    review = _review(tmp_path)
    candidate = _kept(review, 0)
    state.enqueue(review.lay, state.Press("e9", "ou_1", "ref-1", "d1", "drop", candidate.id))
    os.utime(review.lay.queue_file("e9"), (NOW, NOW))
    state.write_claim(review.lay, "e9", (candidate.id,))
    clock = Clock()

    def sleep(seconds):
        clock.sleep(seconds)
        state.remove_claim(review.lay, "e9")

    counts = daily.run(review.lay, FakeChannel(), repo_path=review.repo_path, judge=FakeJudge(),
                       rng=random.Random(0), now=NOW, send_seconds=0, claim_seconds=60, claim_interval=10.0,
                       clock=clock, sleep=sleep)
    assert counts["skipped"] is None and state.live_digest(review.lay) is not None


def test_a_claim_that_never_clears_skips_the_day_with_a_notice(tmp_path):
    review = _review(tmp_path)
    candidate = _kept(review, 0)
    old = review.digest(shown=(candidate.id,), ref="ref-1")
    state.enqueue(review.lay, state.Press("e9", "ou_1", "ref-1", old.id, "drop", candidate.id))
    os.utime(review.lay.queue_file("e9"), (NOW, NOW))
    state.write_claim(review.lay, "e9", (candidate.id,))
    channel = FakeChannel()
    counts = _day(review, channel)
    assert counts["skipped"] == "claims" and channel.sent == [] and channel.notices
    assert state.owner(review.lay, candidate.id) == old.id
    assert state.digests(review.lay) == [old]


# applying a press


def test_accept_shown_writes_the_records_and_is_idempotent(tmp_path):
    review = _review(tmp_path)
    candidates = [_kept(review, number) for number in range(2)]
    digest = review.digest(shown=[candidate.id for candidate in candidates], ref="ref-1")
    channel = FakeChannel()
    repo = review.repo()
    first = _apply(review, _press(digest), channel, repo=repo)
    assert first["outcome"] == "accepted" and review.records_on_disk() == ["memory/record-0.md", "memory/record-1.md"]
    assert review.rebuilds == 1
    records_before = review.records_on_disk()
    second = _apply(review, _press(digest), channel, repo=repo)
    assert second["outcome"] == "noop" and review.records_on_disk() == records_before
    assert review.rebuilds == 1
    assert channel.updated and channel.updated[-1]["view"].state == "pressed"


def test_accept_shown_claims_every_cid_before_the_first_item(tmp_path, monkeypatch):
    review = _review(tmp_path)
    candidates = [_kept(review, number) for number in range(2)]
    digest = review.digest(shown=[candidate.id for candidate in candidates], ref="ref-1")
    observed = []
    original = apply_mod.capture_cli.inbox_accept

    def recording(*args, **kwargs):
        observed.append([claim.cids for claim in state.claims(review.lay)])
        return original(*args, **kwargs)

    monkeypatch.setattr(apply_mod.capture_cli, "inbox_accept", recording)
    _apply(review, _press(digest))
    assert observed and observed[0] == [tuple(candidate.id for candidate in candidates)]
    assert state.claims(review.lay) == []


def test_accept_shown_never_touches_an_unshown_cid(tmp_path):
    review = _review(tmp_path)
    candidates = [_kept(review, number) for number in range(11)]
    digest = review.digest(shown=[candidate.id for candidate in candidates[:8]], ref="ref-1")
    _apply(review, _press(digest))
    assert len(review.records_on_disk()) == 8
    remaining = capture_state_pending(review)
    assert len(remaining) == 3


def capture_state_pending(review: Review):
    from memsync.capture import state as capture_state

    return capture_state.pending(capture_state.Layout(root=review.lay.capture))


def test_a_press_that_has_no_ref_supplies_it(tmp_path):
    review = _review(tmp_path)
    candidate = _kept(review, 0)
    digest = review.digest(shown=(candidate.id,), ref=None)
    result = _apply(review, state.Press("e1", "ou_1", "ref-late", digest.id, "accept_shown"))
    assert result["outcome"] == "accepted"
    assert state.read_digest(review.lay, digest.id).ref == "ref-late"


def test_a_foreign_operator_a_stale_ref_and_a_retired_card_are_refused(tmp_path):
    review = _review(tmp_path)
    candidate = _kept(review, 0)
    digest = review.digest(shown=(candidate.id,), ref="ref-1")
    assert _apply(review, _press(digest), operator="ou_2")["outcome"] == "foreign"
    stale = state.Press("e2", "ou_1", "ref-2", digest.id, "accept_shown")
    assert _apply(review, stale)["outcome"] == "expired"
    newer = review.digest(shown=(candidate.id,), ref="ref-9")
    retired = state.Press("e3", "ou_1", "ref-1", digest.id, "accept_shown")
    channel = FakeChannel()
    assert _apply(review, retired, channel)["outcome"] == "merged"
    assert channel.updated == []
    assert state.owner(review.lay, candidate.id) == newer.id
    assert review.records_on_disk() == []


def test_drop_needs_a_shown_cid_and_keep_audit_the_audit_cid(tmp_path):
    review = _review(tmp_path)
    shown = _kept(review, 0)
    unshown = _kept(review, 1)
    audit = review.candidate(*candidate_body(2), name="record-2")
    review.verdict(audit, keep=False, label="vague", reason="not durable")
    digest = review.digest(shown=(shown.id,), audit_cid=audit.id, ref="ref-1")
    assert _apply(review, _press(digest, "drop", cid=unshown.id))["outcome"] == "refused"
    assert _apply(review, _press(digest, "keep_audit", cid=shown.id))["outcome"] == "refused"
    kept = _apply(review, _press(digest, "keep_audit", cid=audit.id, event="e2"))
    assert kept["outcome"] == "accepted" and "memory/record-2.md" in review.records_on_disk()


def test_drop_writes_a_rejection_and_a_second_press_changes_nothing(tmp_path):
    review = _review(tmp_path)
    candidate = _kept(review, 0)
    digest = review.digest(shown=(candidate.id,), ref="ref-1")
    repo = review.repo()
    first = _apply(review, _press(digest, "drop", cid=candidate.id), repo=repo)
    assert first["outcome"] == "rejected" and review.records_on_disk() == []
    assert review.rebuilds == 0
    second = _apply(review, _press(digest, "drop", cid=candidate.id, event="e2"), repo=repo)
    assert second["outcome"] == "noop"


def test_the_card_after_a_second_press_keeps_the_first_press_result(tmp_path):
    review = _review(tmp_path)
    first, second = _kept(review, 0), _kept(review, 1)
    digest = review.digest(shown=(first.id, second.id), ref="ref-1")
    repo = review.repo()
    _apply(review, _press(digest, "drop", cid=first.id), repo=repo)
    _apply(review, _press(digest, "drop", cid=second.id, event="e2"), repo=repo)
    view = daily.post_press_view(review.lay, digest, {second.id: ("rejected", "")}, host="Mac")
    assert [item.state for item in view.items] == ["rejected", "rejected"]


def test_a_claim_left_by_a_crash_is_resumed_and_removed(tmp_path):
    review = _review(tmp_path)
    candidate = _kept(review, 0)
    digest = review.digest(shown=(candidate.id,), ref="ref-1")
    state.enqueue(review.lay, _press(digest))
    state.write_claim(review.lay, "e1", (candidate.id,))
    _apply(review, _press(digest))
    assert state.claims(review.lay) == [] and state.read_done(review.lay, "e1")["outcome"] == "accepted"


def test_a_stale_intent_is_replayed_and_removed(tmp_path):
    review = _review(tmp_path)
    candidate = _kept(review, 0)
    digest = review.digest(shown=(candidate.id,), ref="ref-1")
    review.intent(candidate)
    review.decision(candidate)
    review.store_candidate(candidate)
    result = _apply(review, _press(digest))
    assert result["items"][0]["outcome"] == "accepted"
    assert not (review.lay.capture / "intents" / f"{candidate.id}.json").exists()


def test_an_existing_record_gives_needs_the_terminal(tmp_path):
    review = _review(tmp_path)
    candidate = _kept(review, 0)
    digest = review.digest(shown=(candidate.id,), ref="ref-1")
    review.record("record-0", body="Other content.", description="Other")
    result = _apply(review, _press(digest))
    assert result["items"][0]["outcome"] == "needs-terminal"
    assert result["items"][0]["detail"] == apply_mod.SAFE_ERRORS[EXIT_CONFLICT]
    assert "memory/record-0.md" in review.records_on_disk()


def test_a_conflict_never_persists_or_shows_record_text(tmp_path, monkeypatch):
    review = _review(tmp_path)
    candidate = _kept(review, 0)
    digest = review.digest(shown=(candidate.id,), ref="ref-1")
    channel = FakeChannel()

    def leaking(*args, **kwargs):
        raise MemsyncError(EXIT_CONFLICT, "memory/x.md: body line 2 says the secret plan about quinces")

    monkeypatch.setattr(apply_mod.capture_cli, "inbox_accept", leaking)
    result = _apply(review, _press(digest), channel)
    assert result["items"][0]["detail"] == apply_mod.SAFE_ERRORS[EXIT_CONFLICT]
    done = state.read_done(review.lay, "e1")
    assert "quinces" not in json.dumps(done)
    assert all("quinces" not in json.dumps(item.detail) for item in channel.updated[-1]["view"].items)


def test_a_late_update_never_overwrites_a_retired_card(tmp_path):
    review = _review(tmp_path)
    candidate = _kept(review, 0)
    old = review.digest(shown=(candidate.id,), ref="ref-old")
    newer = review.digest(shown=(candidate.id,), ref="ref-new")
    channel = FakeChannel()
    result = _apply(review, state.Press("e1", "ou_1", "ref-old", old.id, "accept_shown"), channel)
    assert result["outcome"] == "merged" and result["card_updated"] is False
    assert channel.updated == []
    assert state.owner(review.lay, candidate.id) == newer.id


def test_a_press_on_a_card_without_any_shown_item_is_refused(tmp_path):
    review = _review(tmp_path)
    candidate = review.candidate(*candidate_body(0), name="record-0")
    review.verdict(candidate, keep=False, label="vague")
    digest = review.digest(shown=(), audit_cid=candidate.id, ref="ref-1")
    assert _apply(review, _press(digest))["outcome"] == "refused"


def test_inbox_hides_judged_candidates_and_shows_the_drops(tmp_path):
    from memsync.capture import cli as capture_cli
    from memsync.capture import state as capture_state

    review = _review(tmp_path)
    kept = _kept(review, 0)
    drop = review.candidate(*candidate_body(1), name="record-1")
    review.verdict(drop, keep=False, label="task-specific", reason="one task")
    capture_lay = capture_state.Layout(root=review.lay.capture)
    listed: list[str] = []
    capture_cli.inbox_list(capture_lay, review.repo_path, listed.append)
    assert all(candidate.id not in line for line in listed for candidate in (kept, drop))
    assert any("have a judge verdict" in line for line in listed)
    dropped: list[str] = []
    capture_cli.inbox_list(capture_lay, review.repo_path, dropped.append, dropped=True)
    assert any("drop task-specific: one task" in line for line in dropped)
    shown: list[str] = []
    capture_cli.inbox_show(capture_lay, review.repo_path, drop.id, shown.append)
    assert any(line.startswith("judge: drop task-specific") for line in shown)


def test_inbox_accept_defers_the_rebuild_only_when_asked(tmp_path):
    from memsync.capture import cli as capture_cli
    from memsync.capture import state as capture_state

    review = _review(tmp_path)
    candidate = review.candidate(*candidate_body(0), name="record-0")
    lay = capture_state.Layout(root=review.lay.capture)
    capture_cli.inbox_accept(lay, review.repo(), candidate.id, None, False, lambda line: None, rebuild=False)
    assert review.rebuilds == 0 and review.records_on_disk() == ["memory/record-0.md"]
    other = review.candidate(*candidate_body(1), name="record-1")
    capture_cli.inbox_accept(lay, review.repo(), other.id, None, False, lambda line: None)
    assert review.rebuilds == 1 and "memory/record-1.md" in review.records_on_disk()


def test_the_review_command_is_self_locking():
    from memsync import __main__ as main

    assert "review" in main.COMMANDS and main.COMMANDS["review"][1] is False
    assert "review" in main.SELF_LOCKING


def test_status_lines_report_the_live_digest_and_backlog(tmp_path):
    review = _review(tmp_path)
    candidate = _kept(review, 0)
    review.digest(shown=(candidate.id,), ref="ref-1")
    lines = daily.status_lines(review.lay)
    assert any(line.startswith("review:      digest ") for line in lines)
    assert any("kept pending" in line for line in lines)
    assert any("paired yes" in line for line in lines)


def _view_for(digest: state.Digest) -> daily.CardView:
    return daily.card_view("Mac", digest.date, (), None, kept=1, dropped=0, pending=0, pending_kept_count=1)


# C: the rebuild marker and its retry


def test_a_failed_rebuild_is_retried_by_the_next_daily_run(tmp_path):
    review = _review(tmp_path)
    candidate = _kept(review, 0)
    digest = review.digest(shown=(candidate.id,), ref="ref-1")

    def broken() -> None:
        raise RuntimeError("index down")

    result = _apply(review, _press(digest), repo=dc_replace(review.repo(), rebuild=broken))
    assert result["rebuild_failed"] is True
    marker = state.read_rebuild_failed(review.lay)
    assert marker is not None and marker["error"] == "RuntimeError"
    failed = _day(review, FakeChannel(), rebuild=broken)
    assert failed["rebuild"] == "failed" and state.read_rebuild_failed(review.lay) is not None
    rebuilt: list[str] = []
    counts = _day(review, FakeChannel(), rebuild=lambda: rebuilt.append("ok"))
    assert counts["rebuild"] == "ok" and rebuilt == ["ok"]
    assert state.read_rebuild_failed(review.lay) is None


def test_a_replayed_press_repairs_a_rebuild_lost_to_a_crash(tmp_path):
    review = _review(tmp_path)
    candidate = _kept(review, 0)
    digest = review.digest(shown=(candidate.id,), ref="ref-1")

    def broken() -> None:
        raise RuntimeError("index down")

    _apply(review, _press(digest), repo=dc_replace(review.repo(), rebuild=broken))
    assert state.read_rebuild_failed(review.lay) is not None
    replay = _apply(review, _press(digest), repo=review.repo())
    assert replay["items"][0]["outcome"] == "already-decided"
    assert review.rebuilds == 1
    assert state.read_rebuild_failed(review.lay) is None


# E: audit eligibility


def test_the_audit_requires_a_safe_verdict_and_an_undecided_candidate(tmp_path):
    review = _review(tmp_path)
    _kept(review, 0)
    unsafe = review.candidate(*candidate_body(1), name="record-1", mtime=NOW - 50)
    review.verdict(unsafe, keep=False, safety="unsafe-or-instruction", label="other", at=NOW - daily.DAY)
    decided = review.candidate(*candidate_body(2), name="record-2", mtime=NOW - 60)
    review.verdict(decided, keep=False, label="vague", at=NOW - daily.DAY)
    review.decision(decided, "rejected")
    channel = FakeChannel()
    _day(review, channel)
    assert state.live_digest(review.lay).audit_cid is None
    assert channel.sent[0]["view"].audit is None


# F: one daily run at a time, retirement and send ownership


def test_a_second_daily_run_exits_at_once(tmp_path):
    review = _review(tmp_path)
    _kept(review, 0)
    channel = FakeChannel()
    with state.locked_daily(review.lay):
        with pytest.raises(MemsyncError) as error:
            _day(review, channel)
    assert error.value.code == EXIT_LOCKED
    assert channel.sent == [] and channel.notices == []


def test_patch_previous_skips_digests_newer_than_the_live_one(tmp_path):
    review = _review(tmp_path)
    candidate = _kept(review, 0)
    old = review.digest(shown=(candidate.id,), date="2026-10-30", ref="ref-old")
    live = review.digest(shown=(candidate.id,), date="2026-10-31", ref="ref-live")
    review.digest(shown=(candidate.id,), date="2026-11-01", ref="ref-newer")
    channel = FakeChannel()
    assert daily.patch_previous(review.lay, channel, live, host="Mac") == [old.id]
    assert [call["ref"] for call in channel.updated] == ["ref-old"]


def test_send_stops_when_a_retry_no_longer_owns_the_digest(tmp_path):
    review = _review(tmp_path)
    candidate = _kept(review, 0)
    digest = review.digest(shown=(candidate.id,), ref="ref-1")
    other = state.new_digest("2026-11-02", (candidate.id,), None)
    state.write_digest(review.lay, other)
    clock = Clock()

    class Retiring(FakeChannel):
        def send(self, sent_digest, view):
            self.attempts.append(sent_digest.send_uuid)
            state.write_open(review.lay, {candidate.id: other.id})
            raise ChannelError("down")

    channel = Retiring()
    assert daily.send(review.lay, channel, digest, _view_for(digest), now=NOW, seconds=30,
                      clock=clock, sleep=clock.sleep) is None
    assert len(channel.attempts) == 1


# J: status lines


def test_status_reports_the_agents_and_the_secret_without_printing_it(tmp_path):
    review = _review(tmp_path)
    review.config(channel="lark", app_id="cli_test")
    state.mark_rebuild_failed(review.lay, "RuntimeError", NOW)
    text = "\n".join(daily.status_lines(review.lay, agents=lambda label: label.endswith("review-listener"),
                                         secret_reader=lambda app_id: "hunter2"))
    assert "agents daily missing, listener loaded" in text
    assert "secret readable" in text and "hunter2" not in text
    assert "rebuild failed at" in text and "RuntimeError" in text
    unreadable = "\n".join(daily.status_lines(
        review.lay, agents=lambda label: True,
        secret_reader=lambda app_id: (_ for _ in ()).throw(MemsyncError(EXIT_CONFLICT, "no keychain item"))))
    assert "secret unreadable" in unreadable and "no keychain item" not in unreadable


# K: the card retired while the remote update was in flight


def test_a_card_retired_during_the_update_is_reconciled(tmp_path):
    review = _review(tmp_path)
    candidate = _kept(review, 0)
    digest = review.digest(shown=(candidate.id,), ref="ref-1")
    other = state.new_digest("2026-11-02", (candidate.id,), None)
    state.write_digest(review.lay, other)

    class Retiring(FakeChannel):
        def update(self, ref, view):
            super().update(ref, view)
            if len(self.updated) == 1:
                state.write_open(review.lay, {candidate.id: other.id})

    channel = Retiring()
    assert _apply(review, _press(digest), channel)["outcome"] == "accepted"
    assert [call["view"].state for call in channel.updated] == ["pressed", "merged"]


# L: sent without a ref


def test_a_send_without_a_ref_is_not_retried(tmp_path):
    review = _review(tmp_path)
    _kept(review, 0)
    clock = Clock()

    class NoRef(FakeChannel):
        def send(self, digest, view):
            self.attempts.append(digest.send_uuid)
            raise SentWithoutRef("no-ref")

    channel = NoRef()
    counts = _day(review, channel, send_seconds=60, clock=clock, sleep=clock.sleep)
    assert counts["sent"] is True and len(channel.attempts) == 1
    assert state.live_digest(review.lay).ref is None and channel.notices == []


# M: the two notes


def test_skipped_candidates_are_their_own_count(tmp_path):
    review = _review(tmp_path)
    good = _kept(review, 0)
    bad = review.candidate("Fact one.", "The fact one.", name="Bad Name", mtime=NOW - 900)
    review.verdict(bad, keep=True)
    channel = FakeChannel()
    _day(review, channel)
    view = channel.sent[0]["view"]
    assert [item.cid for item in view.items] == [good.id]
    assert view.skipped == 1 and view.beyond_cap == 0


def test_an_unjudgeable_item_says_it_will_retry():
    from memsync.capture import cli as capture_cli
    from memsync.review import judge as review_judge

    once = review_judge.Unjudgeable("k", "c", 1, 1.0)
    twice = review_judge.Unjudgeable("k", "c", 2, 1.0)
    assert "will retry" in capture_cli.describe_verdict(once)
    assert "will retry" not in capture_cli.describe_verdict(twice)


def test_status_names_a_press_the_listener_gave_up_on(tmp_path):
    review = _review(tmp_path)
    (review.lay.root / "listener-poison.json").write_text(
        '{"event_id": "e9", "digest_id": "d1", "error": "RuntimeError", "attempts": 4, "at": 0, "count": 1}')
    lines = daily.status_lines(review.lay, agents=lambda label: True, secret_reader=lambda *a, **k: "x")
    assert any("e9" in line and "gave up" in line for line in lines)


def test_a_crash_between_the_accepts_and_the_rebuild_is_rebuilt_on_replay(tmp_path, monkeypatch):
    review = _review(tmp_path)
    candidate = _kept(review, 0)
    digest = review.digest(shown=(candidate.id,), ref="ref-1")
    real = apply_mod.rebuild
    monkeypatch.setattr(apply_mod, "rebuild", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        _apply(review, _press(digest))
    calls = []
    monkeypatch.setattr(apply_mod, "rebuild", lambda *a, **k: calls.append(1) or real(*a, **k))
    replay = _apply(review, _press(digest))
    assert replay["items"][0]["outcome"] == "already-decided"
    assert calls == [1]


def test_a_failed_merged_repair_lets_the_next_run_patch_the_card_again(tmp_path):
    review = _review(tmp_path)
    candidate = _kept(review, 0)
    digest = review.digest(shown=(candidate.id,), ref="ref-1")
    other = state.new_digest("2026-11-02", (candidate.id,), None)
    state.write_digest(review.lay, other)

    class RetiringThenDown(FakeChannel):
        def update(self, ref, view):
            if self.updated:
                raise ChannelError("down")
            super().update(ref, view)
            state.write_open(review.lay, {candidate.id: other.id})
            state.write_digest(review.lay, state.mark_merged(state.read_digest(review.lay, digest.id), 1.0))

    _apply(review, _press(digest), RetiringThenDown())
    assert state.read_digest(review.lay, digest.id).merged_at is None


def test_a_daily_rebuild_clears_only_the_pending_marks_it_started_with(tmp_path):
    review = _review(tmp_path)
    state.mark_rebuild_pending(review.lay, "e0")

    def rebuild():
        state.mark_rebuild_pending(review.lay, "e1")

    daily._rebuild_once(review.lay, rebuild, NOW)
    assert state.rebuild_pending(review.lay) == ["e1"]


def _card_lock_held(lay) -> bool:
    import fcntl
    fd = os.open(lay.card_lock, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


def test_every_card_patch_holds_the_card_lock(tmp_path):
    review = _review(tmp_path)
    candidate = _kept(review, 0)
    digest = review.digest(shown=(candidate.id,), ref="ref-1")
    held = []

    class Checking(FakeChannel):
        def update(self, ref, view):
            held.append(_card_lock_held(review.lay))
            super().update(ref, view)

    channel = Checking()
    _apply(review, _press(digest), channel)
    newer = state.new_digest("2026-11-03", (), None)
    state.write_digest(review.lay, newer)
    daily.patch_previous(review.lay, channel, newer, host="Mac")
    assert held and all(held)


def test_a_daily_rebuild_before_a_press_accepts_keeps_its_mark_for_the_replay(tmp_path, monkeypatch):
    review = _review(tmp_path)
    candidate = _kept(review, 0)
    digest = review.digest(shown=(candidate.id,), ref="ref-1")
    real_one = apply_mod._one

    def daily_rebuild_then_accept(lay, repo, action, cid):
        daily._rebuild_once(review.lay, lambda: None, NOW)
        return real_one(lay, repo, action, cid)

    monkeypatch.setattr(apply_mod, "_one", daily_rebuild_then_accept)
    real = apply_mod.rebuild
    monkeypatch.setattr(apply_mod, "rebuild", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        _apply(review, _press(digest))
    monkeypatch.setattr(apply_mod, "_one", real_one)
    calls = []
    monkeypatch.setattr(apply_mod, "rebuild", lambda *a, **k: calls.append(1) or real(*a, **k))
    _apply(review, _press(digest))
    assert calls == [1]
    assert state.rebuild_pending(review.lay) == []
