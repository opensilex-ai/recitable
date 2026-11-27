"""T4: the Lark card, the 27 KB fit, send and update through a fake SDK client, press parsing, the keychain read and
`review --check` over REST only. Tests that build real lark-oapi requests skip when lark-oapi is not installed."""

from __future__ import annotations

import json
import os
import random
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import memsync  # noqa: E402
from memsync import MemsyncError  # noqa: E402
from memsync import EXIT_INDEX  # noqa: E402
from memsync.review import channel as channel_mod  # noqa: E402
from memsync.review import check, daily, judge, lark, secret, state  # noqa: E402
from memsync.review.channel import CardItem, CardView, ChannelError, merged_view  # noqa: E402
from reviewfixtures import Clock, Review  # noqa: E402

NOW = 1_800_000_000.0
TEXT_TAGS = ("plain_text", "lark_md", "markdown")


def _elements(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _elements(value)
    elif isinstance(node, list):
        for value in node:
            yield from _elements(value)


def _buttons(card: dict) -> list[dict]:
    return [node for node in _elements(card) if node.get("tag") == "button"]


def _item(number: int, *, wide: bool = False, state_text: str = "") -> CardItem:
    if wide:
        char = chr(0x1F600 + number)
        return CardItem(cid=f"{number:016x}", description=char * 200, body=char * 600, reason=char * 120,
                        state=state_text)
    return CardItem(cid=f"{number:016x}", description=f"Fact {number}.", body=f"The fact number {number}.",
                    reason="the user said it", state=state_text)


def _view(items=(), audit=None, **values) -> CardView:
    return CardView(host="Mac", date="2026-11-09", kept=len(items), dropped=41, items=tuple(items), audit=audit,
                    pending_kept=values.pop("pending_kept", len(items)), **values)


# the card


def test_every_text_on_the_card_is_plain_text():
    audit = CardItem(cid="a" * 16, description="Temp port <b>9</b>", body="**bold** [x](y)", reason="task only",
                     label="task-specific")
    for view in (_view([_item(1), _item(2)], audit, omitted=1, beyond_cap=2),
                 _view([_item(1, state_text="accepted"), _item(2, state_text="needs-terminal")], state="pressed"),
                 merged_view("Mac", "2026-11-08", into="2026-11-09")):
        card = lark.card(view, "2026-11-09-0123abcd")
        text_nodes = [node for node in _elements(card) if node.get("tag") in TEXT_TAGS]
        assert text_nodes and {node["tag"] for node in text_nodes} == {"plain_text"}
        assert "lark_md" not in json.dumps(card) and '"markdown"' not in json.dumps(card)
    assert "**bold** [x](y)" in lark.card_json(_view([], audit), "2026-11-09-0123abcd")


def test_card_header_counts_buttons_and_lookup_key_values():
    audit = CardItem(cid="a" * 16, description="Temp port", body="Port 9.", reason="task only", label="task-specific")
    card = lark.card(_view([_item(1), _item(2), _item(3)], audit), "2026-11-09-0123abcd")
    assert card["config"]["update_multi"] is True
    assert card["header"]["title"]["content"] == "silex-memory · Mac · 11-09"
    labels = [button["text"]["content"] for button in _buttons(card)]
    assert labels == ["丢弃", "丢弃", "丢弃", "保留它", "同意以上 3 条"]
    for button in _buttons(card):
        assert set(button["value"]) <= {"digest_id", "action", "cid"}
        assert button["value"]["digest_id"] == "2026-11-09-0123abcd"
    assert [button["value"].get("cid") for button in _buttons(card)] == [
        _item(1).cid, _item(2).cid, _item(3).cid, "a" * 16, None]
    text = lark.card_json(_view([_item(1)], audit), "d")
    assert "Fact 1." in text and "The fact number 1." in text and "理由：the user said it" in text
    assert "抽查一条被丢弃的（task-specific）：Temp port" in text and "Port 9." in text


def test_audit_only_card_has_no_accept_button():
    audit = CardItem(cid="a" * 16, description="Temp port", body="Port 9.", reason="task only", label="vague")
    labels = [button["text"]["content"] for button in _buttons(lark.card(_view([], audit), "2026-11-09-0123abcd"))]
    assert labels == ["保留它"]


def test_pressed_card_shows_outcomes_and_counts_only_open_items():
    view = _view([_item(1, state_text="rejected"), _item(2), _item(3, state_text="accepted")], state="pressed")
    card = lark.card(view, "2026-11-09-0123abcd")
    text = json.dumps(card, ensure_ascii=False)
    assert "已丢弃" in text and "已写入本机" in text and "发布请在终端运行 memsync publish" in text
    assert [button["text"]["content"] for button in _buttons(card)] == ["丢弃", "同意以上 1 条"]


def test_footer_separates_size_cap_and_terminal_counts_and_is_cumulative():
    view = _view([_item(1), _item(2), _item(3)], pending_kept=12, omitted=2, beyond_cap=5)
    notes = [node for node in _elements(lark.card(view, "d")) if node.get("tag") == "note"][0]
    lines = [element["content"] for element in notes["elements"]]
    assert lines == ["2 条因卡片大小留到下次", "5 条超出每张 8 条，留到下次", "2 条需要在终端处理（memsync inbox）",
                     "待确认共 12 条（含往日）", "发布请在终端运行 memsync publish"]


def test_the_cumulative_pending_line_stays_after_a_press_and_leaves_a_merged_card():
    pressed = _view([_item(1, state_text="accepted"), _item(2)], pending_kept=9, state="pressed")
    notes = [node for node in _elements(lark.card(pressed, "d")) if node.get("tag") == "note"][0]
    assert [element["content"] for element in notes["elements"]] == ["待确认共 9 条（含往日）",
                                                                     "发布请在终端运行 memsync publish"]
    merged = json.dumps(lark.card(merged_view("Mac", "2026-11-09", "11-10"), None), ensure_ascii=False)
    assert "待确认共" not in merged


# the fit


def test_fit_drops_kept_items_from_the_end_then_the_audit_item():
    audit = _item(9, wide=True)
    view = _view([_item(1, wide=True), _item(2, wide=True)], audit)
    audit_only = lark.card_size(_view([], audit, omitted=2, pending_kept=2))
    fitted = lark.fit(view, limit=audit_only)
    assert fitted.items == () and fitted.audit == audit and fitted.omitted == 2
    one_item = lark.card_size(_view([_item(1, wide=True)], audit, omitted=1, pending_kept=2))
    fitted = lark.fit(view, limit=one_item)
    assert [item.cid for item in fitted.items] == [_item(1).cid] and fitted.audit == audit and fitted.omitted == 1
    fitted = lark.fit(view, limit=audit_only - 1)
    assert fitted.items == () and fitted.audit is None
    assert lark.fit(_view([_item(1)]), limit=10**6) == _view([_item(1)])


def test_worst_case_card_is_trimmed_to_27kb_and_shown_equals_the_fitted_items(tmp_path):
    review = Review(tmp_path)
    review.config(channel="lark")
    for number in range(10):
        char = chr(0x1F600 + number)
        candidate = review.candidate(char * 200, char * 600, name=f"record-{number}", mtime=NOW - 1000 + number)
        review.verdict(candidate, keep=True, reason=char * 120)
    char = chr(0x1F680)
    dropped = review.candidate(char * 200, char * 600, name="audit-record", mtime=NOW - 500)
    review.verdict(dropped, keep=False, label="task-specific", reason=char * 120, at=NOW - 100)
    channel = lark.LarkChannel(None, "ou_1", lay=review.lay)
    original: list[CardView] = []
    real_fit = channel.fit
    channel.fit = lambda view: (original.append(view), real_fit(view))[1]
    with state.locked(review.lay):
        view, digest = daily.build(review.lay, channel, repo_path=review.repo_path, host="Mac", now=NOW,
                                   rng=random.Random(0))
    assert len(original[0].items) == 8 and original[0].audit is not None and original[0].beyond_cap == 2
    assert lark.card_size(original[0]) > lark.CARD_LIMIT
    sent = lark.card_json(view, digest.id).encode("utf-8")
    assert len(sent) <= lark.CARD_LIMIT == 27 * 1024
    assert 0 < len(view.items) < 8 and view.omitted == 8 - len(view.items) and view.beyond_cap == 2
    assert digest.shown == tuple(item.cid for item in view.items)
    drops = [button["value"]["cid"] for button in _buttons(json.loads(sent)) if button["value"]["action"] == "drop"]
    assert tuple(drops) == digest.shown
    assert set(state.read_open(review.lay)) == set(digest.shown) | ({digest.audit_cid} if digest.audit_cid else set())


# send, update and notice through a fake SDK client


class FakeResponse:
    def __init__(self, ok: bool = True, message_id: str | None = "om_1", code: int = 0) -> None:
        self.ok, self.code, self.msg = ok, code, "" if ok else "refused"
        self.data = SimpleNamespace(message_id=message_id) if message_id else None

    def success(self) -> bool:
        return self.ok


class FakeMessages:
    def __init__(self, fail_creates: int = 0, raise_creates: int = 0, no_ids: bool = False) -> None:
        self.created, self.patched = [], []
        self.fail_creates, self.raise_creates, self.no_ids = fail_creates, raise_creates, no_ids

    def create(self, request):
        self.created.append(request)
        if self.raise_creates:
            self.raise_creates -= 1
            raise ConnectionError("network down")
        if self.fail_creates:
            self.fail_creates -= 1
            return FakeResponse(ok=False, code=230001)
        return FakeResponse(message_id=None if self.no_ids else f"om_{len(self.created)}")

    def patch(self, request):
        self.patched.append(request)
        return FakeResponse()


class FakeClient:
    def __init__(self, **kwargs) -> None:
        self.messages = FakeMessages(**kwargs)
        self.im = SimpleNamespace(v1=SimpleNamespace(message=self.messages))


def test_send_posts_an_interactive_card_to_the_open_id_with_the_send_uuid():
    pytest.importorskip("lark_oapi")
    client = FakeClient()
    channel = lark.LarkChannel(client, "ou_paired")
    digest = state.new_digest("2026-11-09", (_item(1).cid,), None)
    view = _view([_item(1)])
    assert channel.send(digest, view) == "om_1"
    request = client.messages.created[0]
    assert request.uri == "/open-apis/im/v1/messages" and request.queries == [("receive_id_type", "open_id")]
    body = request.request_body
    assert (body.receive_id, body.msg_type, body.uuid) == ("ou_paired", "interactive", digest.send_uuid)
    assert json.loads(body.content) == lark.card(view, digest.id)


def test_a_retried_send_reuses_the_send_uuid():
    pytest.importorskip("lark_oapi")
    client = FakeClient(fail_creates=1, raise_creates=1)
    channel = lark.LarkChannel(client, "ou_paired")
    digest = state.new_digest("2026-11-09", (_item(1).cid,), None)
    with pytest.raises(ChannelError):
        channel.send(digest, _view([_item(1)]))
    with pytest.raises(ChannelError):
        channel.send(digest, _view([_item(1)]))
    assert channel.send(digest, _view([_item(1)])) == "om_3"
    assert [request.request_body.uuid for request in client.messages.created] == [digest.send_uuid] * 3


def test_daily_send_retries_with_one_uuid(tmp_path):
    pytest.importorskip("lark_oapi")
    review = Review(tmp_path)
    client = FakeClient(fail_creates=2)
    channel = lark.LarkChannel(client, "ou_paired", lay=review.lay)
    digest = review.digest(shown=(_item(1).cid,))
    clock = Clock()
    ref = daily.send(review.lay, channel, digest, _view([_item(1)]), now=NOW, seconds=60, clock=clock,
                     sleep=clock.sleep)
    assert ref == "om_3"
    assert {request.request_body.uuid for request in client.messages.created} == {digest.send_uuid}
    assert state.read_digest(review.lay, digest.id).ref == "om_3"


def test_a_send_that_succeeds_without_a_message_id_is_not_retried(tmp_path):
    pytest.importorskip("lark_oapi")
    sent_without_ref = getattr(channel_mod, "SentWithoutRef", ChannelError)
    review = Review(tmp_path)
    client = FakeClient(no_ids=True)
    channel = lark.LarkChannel(client, "ou_paired", lay=review.lay)
    digest = review.digest(shown=(_item(1).cid,))
    with pytest.raises(sent_without_ref):
        channel.send(digest, _view([_item(1)]))
    clock = Clock()
    ref = daily.send(review.lay, channel, digest, _view([_item(1)]), now=NOW, seconds=600, clock=clock,
                     sleep=clock.sleep)
    assert not ref and len(client.messages.created) == 2
    assert state.read_digest(review.lay, digest.id).ref is None


def test_update_patches_the_message_with_update_multi_and_the_digest_buttons(tmp_path):
    pytest.importorskip("lark_oapi")
    review = Review(tmp_path)
    digest = review.digest(shown=(_item(1).cid,), ref="om_card")
    client = FakeClient()
    lark.LarkChannel(client, "ou_paired", lay=review.lay).update("om_card", _view([_item(1)], state="pressed"))
    request = client.messages.patched[0]
    assert request.uri == "/open-apis/im/v1/messages/:message_id" and request.paths == {"message_id": "om_card"}
    content = json.loads(request.request_body.content)
    assert content["config"]["update_multi"] is True
    assert {button["value"]["digest_id"] for button in _buttons(content)} == {digest.id}


def test_notice_is_a_plain_text_message():
    pytest.importorskip("lark_oapi")
    client = FakeClient()
    lark.LarkChannel(client, "ou_paired").notice("silex-memory：今天判定失败")
    body = client.messages.created[0].request_body
    assert body.msg_type == "text" and json.loads(body.content) == {"text": "silex-memory：今天判定失败"}
    assert body.uuid is None


def test_the_client_targets_lark_international():
    pytest.importorskip("lark_oapi")
    assert lark.client_for("cli_test", "not-a-secret")._config.domain == "https://open.larksuite.com"


# presses


def _trigger(event_id="ev_1", operator="ou_paired", ref="om_card", value=None):
    value = {"digest_id": "2026-11-09-0123abcd", "action": "drop", "cid": "0" * 15 + "1"} if value is None else value
    return SimpleNamespace(header=SimpleNamespace(event_id=event_id),
                           event=SimpleNamespace(operator=SimpleNamespace(open_id=operator),
                                                 context=SimpleNamespace(open_message_id=ref),
                                                 action=SimpleNamespace(value=value)))


def test_press_of_reads_the_event_header_operator_context_and_value():
    press = lark.press_of(_trigger())
    assert press == state.Press("ev_1", "ou_paired", "om_card", "2026-11-09-0123abcd", "drop", "0" * 15 + "1")
    accept = lark.press_of(_trigger(value={"digest_id": "2026-11-09-0123abcd", "action": "accept_shown"}))
    assert accept.action == "accept_shown" and accept.cid is None


@pytest.mark.parametrize("trigger", [
    _trigger(event_id="../../etc/passwd"),
    _trigger(event_id=""),
    _trigger(operator=None),
    _trigger(value={"digest_id": "../x", "action": "drop", "cid": "0" * 16}),
    _trigger(value={"digest_id": "2026-11-09-0123abcd", "action": "publish", "cid": "0" * 16}),
    _trigger(value={"digest_id": "2026-11-09-0123abcd", "action": "drop", "cid": "../../x"}),
    _trigger(value={"digest_id": "2026-11-09-0123abcd", "action": "drop"}),
    _trigger(value={"digest_id": "2026-11-09-0123abcd", "action": "accept_shown", "cid": "0" * 16}),
    _trigger(value="not a dict"),
])
def test_press_of_refuses_malformed_lookup_keys(trigger):
    assert lark.press_of(trigger) is None


def test_presses_yield_queued_presses_oldest_first_and_end_without_a_wake(tmp_path):
    review = Review(tmp_path)
    for number, event in enumerate(("ev_b", "ev_a", "ev_c")):
        state.enqueue(review.lay, state.Press(event, "ou_1", "om", "2026-11-09-0123abcd", "accept_shown"))
        os.utime(review.lay.queue_file(event), (NOW + number, NOW + number))
    state.write_done(review.lay, "ev_a", {"outcome": "noop"})
    seen = []
    for press in lark.LarkChannel(None, "ou_1", lay=review.lay).presses():
        seen.append(press.event_id)
        state.write_done(review.lay, press.event_id, {"outcome": "noop"})
    assert seen == ["ev_b", "ev_c"]


# the keychain


def _fake_security(tmp_path: Path, script: str) -> Path:
    path = tmp_path / "security"
    path.write_text("#!/bin/bash\nprintf '%s\\n' \"$*\" >> \"$(dirname \"$0\")/security.log\"\n" + script)
    path.chmod(0o755)
    return path


def test_secret_is_read_from_the_named_keychain_item(tmp_path, monkeypatch):
    monkeypatch.setattr(secret, "SECURITY", str(_fake_security(tmp_path, "printf 'fake-secret-value\\n'\n")))
    assert secret.app_secret("cli_test") == "fake-secret-value"
    assert (tmp_path / "security.log").read_text() == "find-generic-password -s silex-memory.lark -a cli_test -w\n"


@pytest.mark.parametrize("script,why", [("exit 44\n", "no keychain item silex-memory.lark/cli_test"),
                                        ("exit 51\n", "security exit 51"),
                                        ("exit 0\n", "the keychain item is empty")])
def test_an_unreadable_secret_fails_closed(tmp_path, monkeypatch, capsys, script, why):
    monkeypatch.setattr(secret, "SECURITY", str(_fake_security(tmp_path, script)))
    with pytest.raises(MemsyncError) as caught:
        secret.app_secret("cli_test")
    assert caught.value.code == 2 and why in str(caught.value)
    assert "security add-generic-password -s silex-memory.lark -a cli_test -w" in str(caught.value)
    assert capsys.readouterr() == ("", "")


# review --check


class FakeRestClient:
    def __init__(self, bot: dict | None = None) -> None:
        self.calls = []
        self.bot = {"app_name": "silex-memory", "activate_status": 2} if bot is None else bot
        self.auth = SimpleNamespace(v3=SimpleNamespace(tenant_access_token=SimpleNamespace(internal=self._token)))

    def _token(self, request):
        self.calls.append(("token", request.request_body.app_id))
        return FakeResponse()

    def request(self, request):
        self.calls.append(("request", request.uri))
        response = FakeResponse()
        response.raw = SimpleNamespace(content=json.dumps({"code": 0, "bot": self.bot}).encode())
        return response


def _checkout(tmp_path: Path) -> Path:
    repo = tmp_path / "git-checkout"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (tmp_path / "store.json").write_text(json.dumps({"path": str(repo)}))
    return repo


def test_check_uses_rest_only_and_opens_no_long_connection(tmp_path, monkeypatch):
    lark_oapi = pytest.importorskip("lark_oapi")

    def no_long_connection(*args, **kwargs):
        raise AssertionError("review --check opened a long connection")

    monkeypatch.setattr(lark_oapi.ws, "Client", no_long_connection)
    monkeypatch.setattr(lark_oapi.ws.client.Client, "start", no_long_connection)
    review = Review(tmp_path)
    client = FakeRestClient()
    made = []
    config = {"app_id": "cli_test", "open_id": "ou_paired", "repo": str(_checkout(tmp_path))}
    lines = check.run(review.lay, config, secret_reader=lambda app_id: "fake-secret",
                      client_factory=lambda *args: made.append(args) or client,
                      judge_check=lambda lay: check.Line("judge", True, "fake"),
                      index_check=lambda: check.Line("index", True, "fake"))
    assert [(line.name, line.ok) for line in lines] == [("secret", True), ("app", True), ("paired", True),
                                                        ("judge", True), ("checkout", True), ("index", True)]
    assert made == [("cli_test", "fake-secret", "https://open.larksuite.com")]
    assert client.calls == [("token", "cli_test"), ("request", "/open-apis/bot/v3/info")]
    assert all("fake-secret" not in line.text() for line in lines)


def test_check_reports_each_failure_and_skips_the_app_without_a_secret(tmp_path):
    review = Review(tmp_path)
    repo = _checkout(tmp_path)
    (repo / ".git" / "MERGE_HEAD").write_text("0" * 40)

    def unreadable(app_id):
        raise secret.SecretUnreadable(app_id, "no keychain item")

    def never(*args):
        raise AssertionError("no client without a secret")

    def no_judge_call(*args, **kwargs):
        raise AssertionError("the judge ran without a login")

    lines = {line.name: line for line in check.run(
        review.lay, {"app_id": "cli_test", "repo": str(repo)}, secret_reader=unreadable, client_factory=never,
        judge_check=lambda lay: check.judge_line(lay, runner=no_judge_call),
        index_check=lambda: check.index_line(str(tmp_path / "no-memu")))}
    assert not lines["secret"].ok and "secret unreadable" in lines["secret"].detail
    assert not lines["app"].ok and lines["app"].detail == "skipped: no secret"
    assert not lines["paired"].ok
    assert not lines["judge"].ok and f"run {memsync.command()} review login" in lines["judge"].detail
    assert not lines["checkout"].ok and "a merge is in progress" in lines["checkout"].detail
    assert not lines["index"].ok and "no memu at" in lines["index"].detail


def test_check_fails_when_a_run_would_refuse_the_store(tmp_path):
    review = Review(tmp_path)
    repo = _checkout(tmp_path)

    def checkout() -> check.Line:
        lines = check.run(review.lay, {"app_id": "cli_test", "open_id": "ou_1", "repo": str(repo)},
                          secret_reader=lambda app_id: "fake-secret", client_factory=lambda *args: FakeRestClient(),
                          judge_check=lambda lay: check.Line("judge", True, "fake"),
                          index_check=lambda: check.Line("index", True, "fake"))
        return next(line for line in lines if line.name == "checkout")

    assert checkout().ok
    other = tmp_path / "other"
    (other / ".git").mkdir(parents=True)
    (tmp_path / "store.json").write_text(json.dumps({"path": str(other)}))
    assert not checkout().ok and str(other) in checkout().detail
    (tmp_path / "store.json").unlink()
    assert not checkout().ok and "no record store" in checkout().detail


def test_check_flags_an_app_without_a_bot(tmp_path):
    pytest.importorskip("lark_oapi")
    line = check.app_line("cli_test", "s", lark.LARK_DOMAIN, lambda *args: FakeRestClient(bot={}))
    assert not line.ok and "bot" in line.detail


def test_an_sdk_error_is_reported_by_class_never_by_its_text():
    def leaky(*args):
        raise ConnectionError("POST app_secret=fake-secret-value refused")

    line = check.app_line("cli_test", "fake-secret-value", lark.LARK_DOMAIN, leaky)
    assert not line.ok and line.detail == "https://open.larksuite.com not reachable: ConnectionError"


def _logged_in(review: Review) -> None:
    review.lay.codex_home.mkdir(parents=True)
    (review.lay.codex_home / "auth.json").write_text("{}")


class FakeCodex:
    """The judge's process boundary: answers the synthetic candidate, or raises the given errors in turn."""

    def __init__(self, *errors: Exception, answer: dict | None = None) -> None:
        self.errors = list(errors)
        self.answer = answer
        self.prompts: list[str] = []

    def __call__(self, prompt_text, schema, batch_dir, output_path, **kwargs):
        self.prompts.append(prompt_text)
        if self.errors:
            raise self.errors.pop(0)
        if self.answer is not None:
            return self.answer
        return {"items": [{"id": check.SYNTHETIC.cid, "keep": True, "stated": True, "safety": "safe",
                           "useful": True, "label": None, "reason": "the user said it"}]}


def test_the_judge_check_makes_one_synthetic_call_through_the_codex_judge(tmp_path):
    review = Review(tmp_path)
    _logged_in(review)
    candidate = review.candidate("A private user fact", "Body of a real candidate.", name="private")
    review.snapshot_for(candidate, user="a real user turn")
    codex = FakeCodex()
    line = check.judge_line(review.lay, runner=codex)
    assert line.ok and line.name == "judge", line.text()
    assert len(codex.prompts) == 1 and check.SYNTHETIC.body in codex.prompts[0]
    assert "A private user fact" not in codex.prompts[0] and "a real user turn" not in codex.prompts[0]
    assert not review.lay.verdicts.exists() or list(review.lay.verdicts.iterdir()) == []


@pytest.mark.parametrize("errors,answer,detail", [
    ((judge.JudgeError("judge-process stderr: candidate text"),) * 2, None, "JudgeError"),
    ((judge.JudgeTimeout("judge-timeout"),) * 2, None, "JudgeTimeout"),
    ((judge.JudgeUnavailable("codex-missing"),), None, "JudgeUnavailable"),
    ((), {"items": []}, "unusable answer"),
])
def test_a_failed_judge_call_names_the_error_class(tmp_path, errors, answer, detail):
    review = Review(tmp_path)
    _logged_in(review)
    line = check.judge_line(review.lay, runner=FakeCodex(*errors, answer=answer))
    assert not line.ok and line.detail == f"synthetic call failed: {detail}"
    assert "candidate text" not in line.text()


def _memu(tmp_path: Path, commit: str | None = "e84b6fa52446d4ca12af9e479e9e86a18235d34b") -> str:
    venv = tmp_path / "memu-venv"
    (venv / "bin").mkdir(parents=True)
    memu = venv / "bin" / "memu"
    memu.write_text("#!/bin/sh\nexit 0\n")
    memu.chmod(0o755)
    info = venv / "lib" / "python3.12" / "site-packages" / "memu_cli-1.0.dist-info"
    info.mkdir(parents=True)
    vcs = {"vcs": "git", "commit_id": commit} if commit else {"vcs": "git"}
    (info / "direct_url.json").write_text(json.dumps({"url": "https://github.com/NevaMind-AI/memU", "vcs_info": vcs}))
    return str(memu)


LOCAL = {"MEMU_MEMORY_MODE": "local", "MEMU_EMBED_PROVIDER": "openai", "MEMU_EMBED_MODEL": "nomic-embed-text",
         "MEMU_BASE_URL": "http://localhost:11434/v1"}


def test_the_index_check_probes_memu_and_one_local_embedding(tmp_path):
    probed = []
    line = check.index_line(_memu(tmp_path), read_config=lambda: dict(LOCAL), probe=probed.append)
    assert line.ok, line.text()
    assert probed == [LOCAL]


def _ollama_down(config):
    raise MemsyncError(EXIT_INDEX, "embedding endpoint http://localhost:11434/v1: <urlopen error refused> raw body")


@pytest.mark.parametrize("make_memu,read_config,probe,detail", [
    (lambda tmp: str(tmp / "missing" / "memu"), lambda: dict(LOCAL), None, "no memu at"),
    (lambda tmp: _memu(tmp, commit=None), lambda: dict(LOCAL), None, "records no git commit"),
    (_memu, lambda: {**LOCAL, "MEMU_BASE_URL": "https://api.example.com/v1"}, None, "not an http URL on localhost"),
    (_memu, lambda: dict(LOCAL), _ollama_down,
     "local embedding at http://localhost:11434/v1 (nomic-embed-text) failed: MemsyncError; is Ollama running?"),
])
def test_the_index_check_fails_with_the_reason(tmp_path, make_memu, read_config, probe, detail):
    def never(config):
        raise AssertionError("probed after an earlier failure")

    line = check.index_line(make_memu(tmp_path), read_config=read_config, probe=probe or never)
    assert not line.ok and detail in line.detail, line.text()
    assert "raw body" not in line.text()


def test_the_daily_runs_channel_has_no_presses_and_an_unpaired_config_is_refused(tmp_path):
    pytest.importorskip("lark_oapi")
    review = Review(tmp_path)
    state.enqueue(review.lay, state.Press("ev_1", "ou_1", "om", "2026-11-09-0123abcd", "accept_shown"))
    channel = lark.channel_from_config({"app_id": "cli_test", "open_id": "ou_1"}, secret_reader=lambda app_id: "s")
    assert list(channel.presses()) == [] and channel.client._config.domain == lark.LARK_DOMAIN
    with pytest.raises(MemsyncError) as caught:
        lark.channel_from_config({"app_id": "cli_test"}, secret_reader=lambda app_id: "s")
    assert "run memsync review pair" in str(caught.value)
