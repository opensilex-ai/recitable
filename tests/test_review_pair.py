"""T4: `memsync review pair` (refused while the listener is loaded, 3 wrong codes stop it, the right code stores the
sender's open_id in a 0600 config without the secret) and `memsync review login` (the judge's own CODEX_HOME)."""

from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from memsync import MemsyncError  # noqa: E402
from memsync.review import pair  # noqa: E402
from reviewfixtures import Review  # noqa: E402

SECRET = "fake-app-secret-value"


def _launchctl(tmp_path: Path, loaded: bool) -> str:
    script = tmp_path / "launchctl"
    script.write_text(f'#!/bin/bash\nprintf "%s\\n" "$*" >> "{tmp_path}/launchctl.log"\nexit {0 if loaded else 113}\n')
    script.chmod(0o755)
    return str(script)


def _message(text: str, *, sender: str = "ou_sender", chat_type: str = "p2p", message_type: str = "text"):
    return SimpleNamespace(event=SimpleNamespace(
        sender=SimpleNamespace(sender_id=SimpleNamespace(open_id=sender)),
        message=SimpleNamespace(chat_type=chat_type, message_type=message_type, content=json.dumps({"text": text}))))


class FakeConnection:
    """Delivers messages on another thread, as the SDK's long connection would."""

    def __init__(self, messages) -> None:
        self.messages = messages
        self.calls = []

    def __call__(self, app_id, secret, domain, on_message) -> None:
        self.calls.append((app_id, secret, domain))
        thread = threading.Thread(target=lambda: [on_message(message) for message in self.messages])
        thread.start()
        thread.join()


def _pair(review: Review, tmp_path: Path, connection, *, loaded: bool = False, seconds: float = 5.0):
    lines = []
    open_id = pair.pair(review.lay, app_id="cli_test", repo=review.repo_path, secret_reader=lambda app_id: SECRET,
                        connect_fn=connection, command=_launchctl(tmp_path, loaded), code="123456", seconds=seconds,
                        out=lines.append, confirm=False, home=tmp_path / "home")
    return open_id, lines


def test_pairing_refuses_while_the_listener_agent_is_loaded(tmp_path):
    review = Review(tmp_path)
    connection = FakeConnection([_message("pair 123456")])
    with pytest.raises(MemsyncError) as caught:
        _pair(review, tmp_path, connection, loaded=True)
    assert "listener is loaded" in str(caught.value)
    assert connection.calls == []
    assert (tmp_path / "launchctl.log").read_text() == f"print gui/{os.getuid()}/ai.opensilex.silex-memory.review-listener\n"
    assert not pair.config_path(review.lay).exists()


def test_pairing_refuses_while_the_evolve_listener_is_installed(tmp_path):
    review = Review(tmp_path)
    connection = FakeConnection([_message("pair 123456")])
    plist = tmp_path / "home" / "Library" / "LaunchAgents" / "ai.opensilex.silex-memory.evolve-listener.plist"
    plist.parent.mkdir(parents=True)
    plist.write_text("x")
    with pytest.raises(MemsyncError) as caught:
        _pair(review, tmp_path, connection)
    assert "evolve Lark listener" in str(caught.value) and "without --lark" in str(caught.value)
    assert connection.calls == []
    assert not pair.config_path(review.lay).exists()


def test_pairing_stops_after_three_wrong_codes(tmp_path):
    review = Review(tmp_path)
    connection = FakeConnection([_message("pair 000000"), _message("pair 111111"), _message("pair abc"),
                                 _message("pair 123456")])
    with pytest.raises(MemsyncError) as caught:
        _pair(review, tmp_path, connection)
    assert "3 wrong codes" in str(caught.value)
    assert "open_id" not in pair.read_config(review.lay)


def test_the_right_code_stores_the_sender_in_a_private_config_without_the_secret(tmp_path):
    review = Review(tmp_path)
    connection = FakeConnection([_message("hello"), _message("pair 123456", chat_type="group", sender="ou_group"),
                                 _message("pair 999999"), _message(" PAIR 123456 ", sender="ou_me"),
                                 _message("pair 123456", sender="ou_late")])
    open_id, lines = _pair(review, tmp_path, connection)
    assert open_id == "ou_me"
    assert connection.calls == [("cli_test", SECRET, "https://open.larksuite.com")]
    assert any("pair 123456" in line for line in lines)
    path = pair.config_path(review.lay)
    assert path.stat().st_mode & 0o777 == 0o600
    config = json.loads(path.read_text())
    assert config["open_id"] == "ou_me" and config["app_id"] == "cli_test" and config["channel"] == "lark"
    assert config["domain"] == "https://open.larksuite.com" and config["hour"] == 9
    assert config["repo"] == str(review.repo_path.resolve())
    assert SECRET not in path.read_text()


def test_pairing_times_out_without_a_message(tmp_path):
    review = Review(tmp_path)
    with pytest.raises(MemsyncError) as caught:
        _pair(review, tmp_path, FakeConnection([]), seconds=0.05)
    assert "no pairing message" in str(caught.value)


def test_pairing_keeps_other_config_fields(tmp_path):
    review = Review(tmp_path)
    pair.update_config(review.lay, hour=7, host="Studio", judge="gpt-6.1-sol")
    _pair(review, tmp_path, FakeConnection([_message("pair 123456")]))
    config = pair.read_config(review.lay)
    assert (config["hour"], config["host"], config["judge"]) == (7, "Studio", "gpt-6.1-sol")


def test_login_runs_codex_with_the_review_codex_home(tmp_path):
    review = Review(tmp_path)
    codex = tmp_path / "codex"
    codex.write_text('#!/bin/bash\nprintf "%s %s\\n" "$CODEX_HOME" "$*" > "$CODEX_HOME/../codex.log"\n'
                     'printf "{}" > "$CODEX_HOME/auth.json"\nchmod 644 "$CODEX_HOME/auth.json"\n')
    codex.chmod(0o755)
    assert pair.login(review.lay, str(codex)) == 0
    assert (review.lay.root / "codex.log").read_text() == f"{review.lay.codex_home} login\n"
    assert review.lay.codex_home.stat().st_mode & 0o777 == 0o700
    assert (review.lay.codex_home / "auth.json").stat().st_mode & 0o777 == 0o600
