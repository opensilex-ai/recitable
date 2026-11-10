"""T4: the listener's press handler (queue before the toast, no lock), the real lark-oapi dispatcher, and the worker
that replays the queue, removes stale claims, applies presses oldest first and marks unknown digests."""

from __future__ import annotations

import fcntl
import json
import os
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from memsync.review import apply as apply_mod  # noqa: E402
from memsync.review import listener, state  # noqa: E402
from memsync.review.lark import LarkChannel  # noqa: E402
from reviewfixtures import Review, candidate_body  # noqa: E402

NOW = 1_800_000_000.0


def _trigger(event_id="ev_1", operator="ou_1", digest_id="2026-11-09-0123abcd", action="accept_shown", cid=None,
             ref="om_card"):
    value = {"digest_id": digest_id, "action": action, **({"cid": cid} if cid else {})}
    return SimpleNamespace(header=SimpleNamespace(event_id=event_id),
                           event=SimpleNamespace(operator=SimpleNamespace(open_id=operator),
                                                 context=SimpleNamespace(open_message_id=ref),
                                                 action=SimpleNamespace(value=value)))


@contextmanager
def _held(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def test_handler_writes_the_queue_file_before_the_toast_and_takes_no_lock(tmp_path, monkeypatch):
    review = Review(tmp_path)
    seen_at_toast = []
    real_toast = listener.toast

    def watching_toast(content, kind="info"):
        path = review.lay.queue_file("ev_1")
        seen_at_toast.append(state.read_press(review.lay, "ev_1") if path.exists() else None)
        return real_toast(content, kind)

    def no_lock(*args, **kwargs):
        raise AssertionError("the handler took review.lock")

    def no_apply(*args, **kwargs):
        raise AssertionError("the handler applied a press")

    monkeypatch.setattr(listener, "toast", watching_toast)
    monkeypatch.setattr(state, "locked", no_lock)
    monkeypatch.setattr(apply_mod, "apply", no_apply)
    wake = threading.Event()
    with _held(review.lay.lock), _held(review.root / "memsync.lock"), _held(review.lay.capture / "state.lock"):
        started = time.monotonic()
        answer = listener.handle(review.lay, "ou_1", _trigger(), wake)
        elapsed = time.monotonic() - started
    assert answer == {"toast": {"type": "info", "content": "处理中"}}
    assert seen_at_toast == [state.Press("ev_1", "ou_1", "om_card", "2026-11-09-0123abcd", "accept_shown")]
    assert wake.is_set() and elapsed < 1.0
    assert [path.name for path in review.lay.queue.iterdir()] == ["ev_1.json"]
    assert review.lay.queue_file("ev_1").stat().st_mode & 0o777 == 0o600


def test_handler_refuses_a_foreign_operator_and_a_malformed_value_without_queueing(tmp_path):
    review = Review(tmp_path)
    assert listener.handle(review.lay, "ou_1", _trigger(operator="ou_other"))["toast"]["type"] == "error"
    assert listener.handle(review.lay, "ou_1", _trigger(event_id="../escape"))["toast"]["type"] == "error"
    assert not review.lay.queue.exists() or list(review.lay.queue.iterdir()) == []


def test_the_same_event_twice_is_one_queue_file(tmp_path):
    review = Review(tmp_path)
    first = listener.handle(review.lay, "ou_1", _trigger())
    second = listener.handle(review.lay, "ou_1", _trigger(action="drop", cid="0" * 16))
    assert first == second == listener.toast("处理中")
    assert [path.name for path in review.lay.queue.iterdir()] == ["ev_1.json"]
    assert state.read_press(review.lay, "ev_1").action == "accept_shown"


def test_the_real_dispatcher_queues_a_card_action_and_answers_with_the_toast(tmp_path):
    pytest.importorskip("lark_oapi")
    review = Review(tmp_path)
    wake = threading.Event()
    payload = {
        "schema": "2.0",
        "header": {"event_id": "f7984f25108f8137722bb63cee927e66", "event_type": "card.action.trigger",
                   "token": "", "create_time": "1700000000000", "app_id": "cli_test", "tenant_key": "t"},
        "event": {"operator": {"open_id": "ou_1"},
                  "action": {"tag": "button", "value": {"digest_id": "2026-11-09-0123abcd", "action": "drop",
                                                        "cid": "0" * 16}},
                  "context": {"open_message_id": "om_card", "open_chat_id": "oc_1"}},
    }
    handler = listener.dispatcher(review.lay, "ou_1", wake)
    response = handler._do_without_validation(json.dumps(payload).encode())
    assert response.toast.content == "处理中" and response.toast.type == "info"
    press = state.read_press(review.lay, "f7984f25108f8137722bb63cee927e66")
    assert press == state.Press("f7984f25108f8137722bb63cee927e66", "ou_1", "om_card", "2026-11-09-0123abcd",
                                "drop", "0" * 16)
    assert wake.is_set()


class RecordingChannel(LarkChannel):
    def __init__(self, lay):
        super().__init__(None, "ou_1", lay=lay)
        self.updates = []

    def update(self, ref, view):
        self.updates.append((ref, view))


def _kept(review: Review, number: int):
    candidate = review.candidate(*candidate_body(number), name=f"record-{number}", mtime=NOW - 1000 + number)
    review.verdict(candidate, keep=True)
    return candidate


def test_worker_removes_stale_claims_replays_the_queue_oldest_first_and_applies_each_press(tmp_path):
    review = Review(tmp_path)
    review.config()
    first, second, third = (_kept(review, number) for number in (1, 2, 3))
    digest = review.digest(shown=(first.id, second.id, third.id), ref="om_card")
    state.write_claim(review.lay, "ev_stale", (first.id,))
    order = [("ev_drop", "drop", second.id), ("ev_accept", "accept_shown", None)]
    for number, (event, action, cid) in enumerate(order):
        state.enqueue(review.lay, state.Press(event, "ou_1", "om_card", digest.id, action, cid))
        os.utime(review.lay.queue_file(event), (NOW + number, NOW + number))
    channel = RecordingChannel(review.lay)
    applied = listener.work(review.lay, channel, repo=review.repo(), host="Mac")
    assert applied == 2
    assert state.claims(review.lay) == []
    assert state.read_done(review.lay, "ev_drop")["outcome"] == "rejected"
    accept = state.read_done(review.lay, "ev_accept")
    assert [item["outcome"] for item in accept["items"]] == ["accepted", "already-decided", "accepted"]
    assert review.records_on_disk() == ["memory/record-1.md", "memory/record-3.md"]
    assert [ref for ref, _view in channel.updates] == ["om_card", "om_card"]
    assert listener.work(review.lay, channel, repo=review.repo(), host="Mac") == 0


def test_worker_marks_a_press_for_a_digest_this_mac_never_built(tmp_path):
    review = Review(tmp_path)
    review.config()
    state.enqueue(review.lay, state.Press("ev_far", "ou_1", "om_x", "2026-11-09-deadbeef", "accept_shown"))
    assert listener.work(review.lay, RecordingChannel(review.lay), repo=review.repo()) == 1
    marker = json.loads(listener.unknown_marker(review.lay).read_text())
    assert (marker["event_id"], marker["digest_id"], marker["count"]) == ("ev_far", "2026-11-09-deadbeef", 1)
    assert state.read_done(review.lay, "ev_far")["outcome"] == "expired"
    assert "candidate" not in (review.lay.root / "listener.log").read_text()


class QueueChannel(RecordingChannel):
    """A woken channel whose press stream ends when the queue has no press left without an outcome."""

    def __init__(self, lay):
        super().__init__(lay)
        self.wake = threading.Event()

    def presses(self):
        while pending := state.pending_presses(self.lay):
            yield pending[0]


def test_a_press_that_keeps_raising_is_closed_after_three_retries_and_the_queue_moves_on(tmp_path, monkeypatch):
    review = Review(tmp_path)
    review.config()
    first, second = _kept(review, 1), _kept(review, 2)
    digest = review.digest(shown=(first.id, second.id), ref="om_card")
    for number, (event, cid) in enumerate((("ev_poison", first.id), ("ev_next", second.id))):
        state.enqueue(review.lay, state.Press(event, "ou_1", "om_card", digest.id, "drop", cid))
        os.utime(review.lay.queue_file(event), (NOW + number, NOW + number))
    real_apply = apply_mod.apply
    attempts = []

    def flaky(lay, press, **kwargs):
        attempts.append(press.event_id)
        if press.event_id == "ev_poison":
            state.write_claim(lay, press.event_id, (press.cid,))
            raise RuntimeError(f"boom on {first.body}")
        return real_apply(lay, press, **kwargs)

    monkeypatch.setattr(apply_mod, "apply", flaky)
    applied = listener.work(review.lay, QueueChannel(review.lay), repo=review.repo(), host="Mac", retry=0)
    assert attempts == ["ev_poison"] * 4 + ["ev_next"] and applied == 1
    done = state.read_done(review.lay, "ev_poison")
    assert (done["outcome"], done["detail"], done["items"]) == ("needs-terminal", "internal error", [])
    assert state.read_done(review.lay, "ev_next")["outcome"] == "rejected"
    assert state.claims(review.lay) == []
    poison = json.loads(listener.poison_marker(review.lay).read_text())
    assert {key: poison[key] for key in ("event_id", "digest_id", "error", "attempts", "count")} == {
        "event_id": "ev_poison", "digest_id": digest.id, "error": "RuntimeError", "attempts": 4, "count": 1}
    for path in (review.lay.done_file("ev_poison"), listener.poison_marker(review.lay), review.lay.root / "listener.log"):
        assert first.body not in path.read_text() and "boom" not in path.read_text()


def test_a_press_that_fails_once_is_retried_and_applied_without_a_poison_marker(tmp_path, monkeypatch):
    review = Review(tmp_path)
    review.config()
    first = _kept(review, 1)
    digest = review.digest(shown=(first.id,), ref="om_card")
    state.enqueue(review.lay, state.Press("ev_once", "ou_1", "om_card", digest.id, "drop", first.id))
    real_apply = apply_mod.apply
    attempts = []

    def once(lay, press, **kwargs):
        attempts.append(press.event_id)
        if len(attempts) == 1:
            raise OSError("disk hiccup")
        return real_apply(lay, press, **kwargs)

    monkeypatch.setattr(apply_mod, "apply", once)
    assert listener.work(review.lay, QueueChannel(review.lay), repo=review.repo(), retry=0) == 1
    assert attempts == ["ev_once", "ev_once"]
    assert state.read_done(review.lay, "ev_once")["outcome"] == "rejected"
    assert not listener.poison_marker(review.lay).exists()
