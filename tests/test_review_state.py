"""Review state: digests, the owner index, claims, the queue, done outcomes, pruning and the lock."""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from memsync import EXIT_LOCKED, MemsyncError  # noqa: E402
from memsync.review import state  # noqa: E402
from reviewfixtures import Review, candidate_body  # noqa: E402


def _review(tmp_path) -> Review:
    return Review(tmp_path)


def _digest(review: Review, count: int = 2, **kwargs) -> tuple[state.Digest, list[str]]:
    cids = []
    for number in range(count):
        description, body = candidate_body(number)
        candidate = review.candidate(description, body, name=f"record-{number}")
        review.verdict(candidate, keep=True)
        cids.append(candidate.id)
    digest = review.digest(shown=cids, **kwargs)
    return digest, cids


def test_digest_round_trip_and_uuid_length(tmp_path):
    review = _review(tmp_path)
    digest = state.new_digest("2026-11-01", ("c1", "c2"), "c3")
    assert len(digest.send_uuid) == 36 and digest.id.startswith("2026-11-01-")
    state.write_digest(review.lay, digest)
    assert state.read_digest(review.lay, digest.id) == digest
    assert state.digests(review.lay) == [digest]
    assert stat.S_IMODE(review.lay.digest(digest.id).stat().st_mode) == 0o600


def test_open_index_is_exactly_the_owned_cids_and_replaced_atomically(tmp_path):
    review = _review(tmp_path)
    first, cids = _digest(review, 2)
    assert state.read_open(review.lay) == {cid: first.id for cid in cids}
    second = state.new_digest("2026-11-02", (cids[0],), None)
    state.write_digest(review.lay, second)
    state.write_open(review.lay, {cids[0]: second.id})
    assert state.read_open(review.lay) == {cids[0]: second.id}
    assert state.owner(review.lay, cids[1]) is None
    assert state.live_digest(review.lay).id == second.id
    assert stat.S_IMODE(review.lay.open_index.stat().st_mode) == 0o600


def test_a_claim_lists_every_cid_of_the_press_and_is_reentrant(tmp_path):
    review = _review(tmp_path)
    state.write_claim(review.lay, "e1", ("c1", "c2"))
    state.write_claim(review.lay, "e1", ("c1", "c2"))
    assert state.claimed(review.lay) == {"c1": "e1", "c2": "e1"}
    state.write_claim(review.lay, "e2", ("c3",))
    assert state.claims(review.lay) and state.claimed(review.lay)["c3"] == "e2"
    state.remove_claim(review.lay, "e1")
    assert state.claimed(review.lay) == {"c3": "e2"}


def test_stale_claims_are_cleared_and_live_ones_kept(tmp_path):
    review = _review(tmp_path)
    press = state.Press("e1", "ou_1", "ref-1", "d1", "drop", "c1")
    state.enqueue(review.lay, press)
    state.write_claim(review.lay, "e1", ("c1",))
    state.write_claim(review.lay, "e2", ("c2",))
    state.write_done(review.lay, "e2", {"outcome": "done"})
    assert state.clear_stale_claims(review.lay) == 1
    assert state.claimed(review.lay) == {"c1": "e1"}


def test_queue_is_complete_or_absent(tmp_path, monkeypatch):
    review = _review(tmp_path)
    press = state.Press("e1", "ou_1", "ref-1", "d1", "accept_shown")
    assert state.enqueue(review.lay, press) is True
    assert state.enqueue(review.lay, press) is False
    assert state.read_press(review.lay, "e1") == press
    assert stat.S_IMODE(review.lay.queue_file("e1").stat().st_mode) == 0o600

    def broken_link(source, target):
        raise OSError("link-failed")

    monkeypatch.setattr(state.os, "link", broken_link)
    with pytest.raises(OSError):
        state.enqueue(review.lay, state.Press("e2", "ou_1", "ref-1", "d1", "drop", "c1"))
    assert not review.lay.queue_file("e2").exists()
    assert list(review.lay.queue.glob(".*")) == []


def test_pending_presses_are_oldest_first_and_skip_done(tmp_path):
    review = _review(tmp_path)
    for number, event in enumerate(("e1", "e2", "e3")):
        state.enqueue(review.lay, state.Press(event, "ou_1", "ref-1", "d1", "drop", "c1"))
        path = review.lay.queue_file(event)
        os.utime(path, (1_700_000_000 + number, 1_700_000_000 + number))
    state.write_done(review.lay, "e2", {"outcome": "ok"})
    assert [press.event_id for press in state.pending_presses(review.lay)] == ["e1", "e3"]


def test_queue_and_done_prune_after_thirty_days(tmp_path):
    review = _review(tmp_path)
    now = 1_800_000_000.0
    for event, age in (("old", 31), ("fresh", 29)):
        state.enqueue(review.lay, state.Press(event, "ou_1", "ref-1", "d1", "drop", "c1"))
        state.write_done(review.lay, event, {"outcome": "ok"})
        os.utime(review.lay.queue_file(event), (now - age * state.DAY,) * 2)
        os.utime(review.lay.done_file(event), (now - age * state.DAY,) * 2)
    assert state.prune(review.lay, now) == 2
    assert not review.lay.queue_file("old").exists() and review.lay.queue_file("fresh").exists()
    assert not review.lay.done_file("old").exists() and review.lay.done_file("fresh").exists()


def test_the_lock_is_reentrant_only_through_the_same_process_guard(tmp_path):
    review = _review(tmp_path)
    with state.locked(review.lay, wait=0):
        with pytest.raises(state.ReviewLockReentered):
            with state.locked(review.lay, wait=0):
                pass
    with state.locked(review.lay, wait=0):
        pass


def test_the_lock_refuses_when_another_holder_has_it(tmp_path):
    review = _review(tmp_path)
    review.lay.root.mkdir(parents=True, exist_ok=True)
    fd = os.open(review.lay.lock, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX)
        with pytest.raises(MemsyncError) as error:
            with state.locked(review.lay, wait=0):
                pass
        assert error.value.code == EXIT_LOCKED
    finally:
        os.close(fd)


def test_digest_finished_is_derived_from_decisions(tmp_path):
    review = _review(tmp_path)
    digest, cids = _digest(review, 2)
    assert state.digest_finished(review.lay, digest) is False
    candidate = review.candidate(*candidate_body(0), name="record-0")
    review.decision(candidate, "accepted")
    assert state.digest_finished(review.lay, digest) is False
    candidate = review.candidate(*candidate_body(1), name="record-1")
    review.decision(candidate, "rejected")
    assert state.digest_finished(review.lay, digest) is True


def test_ref_adoption_keeps_a_stored_ref_and_marks_merged(tmp_path):
    review = _review(tmp_path)
    digest = state.new_digest("2026-11-01", ("c1",), None)
    state.write_digest(review.lay, digest)
    adopted = state.adopt_ref(review.lay, digest, "ref-9", 5.0)
    assert adopted.ref == "ref-9" and adopted.sent_at == 5.0
    assert state.read_digest(review.lay, digest.id).ref == "ref-9"
    assert state.adopt_ref(review.lay, adopted, "ref-10", 6.0).ref == "ref-9"
    merged = state.mark_merged(adopted, 7.0)
    assert merged.merged_at == 7.0 and merged.ref == "ref-9"


def test_open_cids_lists_only_what_this_digest_still_owns(tmp_path):
    review = _review(tmp_path)
    digest, cids = _digest(review, 2)
    assert state.open_cids(review.lay, digest) == cids
    newer = state.new_digest("2026-11-02", (cids[0],), None)
    state.write_digest(review.lay, newer)
    state.write_open(review.lay, {cids[0]: newer.id})
    assert state.open_cids(review.lay, digest) == []
    assert state.shown_ever(review.lay) == {cids[0], cids[1]}


def test_a_press_json_survives_a_bad_file(tmp_path):
    review = _review(tmp_path)
    review.lay.queue.mkdir(parents=True, exist_ok=True)
    (review.lay.queue / "e1.json").write_text("{", encoding="utf-8")
    assert state.read_press(review.lay, "e1") is None
    (review.lay.queue / "e1.json").write_text(json.dumps({"event_id": "e1"}), encoding="utf-8")
    assert state.read_press(review.lay, "e1") is None


def test_a_short_write_still_writes_every_byte(tmp_path, monkeypatch):
    from memsync.review import write_json as review_write_json

    review = _review(tmp_path)
    real = os.write
    calls = {"n": 0}

    def short(fd, data):
        calls["n"] += 1
        return real(fd, bytes(data)[:3])

    with monkeypatch.context() as patch:
        patch.setattr(os, "write", short)
        review_write_json(review.lay.open_index, {"a" * 16: "2026-11-01-deadbeef"})
        state.enqueue(review.lay, state.Press("e1", "ou_1", "ref-1", "d1", "drop", "c1"))
    assert calls["n"] > 2
    assert state.read_open(review.lay) == {"a" * 16: "2026-11-01-deadbeef"}
    assert state.read_press(review.lay, "e1").action == "drop"


def test_the_daily_lock_admits_one_run(tmp_path):
    review = _review(tmp_path)
    with state.locked_daily(review.lay):
        with pytest.raises(MemsyncError) as error:
            with state.locked_daily(review.lay):
                pass
    assert error.value.code == EXIT_LOCKED


def test_the_rebuild_marker_round_trips(tmp_path):
    review = _review(tmp_path)
    state.mark_rebuild_failed(review.lay, "RuntimeError", 5.0)
    assert state.read_rebuild_failed(review.lay) == {"at": 5.0, "error": "RuntimeError"}
    state.clear_rebuild_failed(review.lay)
    assert state.read_rebuild_failed(review.lay) is None


def test_a_press_landing_between_the_snapshot_reads_keeps_its_mark(tmp_path, monkeypatch):
    review = _review(tmp_path)
    lay = review.lay
    real_claims, real_marks = state.claims, state.rebuild_pending

    def land_a_press():
        with state.locked(lay):
            state.write_claim(lay, "e9", ("c9",))
            state.mark_rebuild_pending(lay, "e9")

    def claims_then_press(lay_):
        found = real_claims(lay_)
        land_a_press()
        return found

    def marks_then_press(lay_):
        found = real_marks(lay_)
        land_a_press()
        return found

    monkeypatch.setattr(state, "claims", claims_then_press)
    assert "e9" not in state.settled_rebuild_pending(lay)
    state.remove_claim(lay, "e9")
    state.clear_rebuild_pending(lay, ["e9"])
    monkeypatch.setattr(state, "claims", real_claims)
    monkeypatch.setattr(state, "rebuild_pending", marks_then_press)
    assert "e9" not in state.settled_rebuild_pending(lay)
