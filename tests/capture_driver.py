"""Run `memsync <args>` with a fake private model server and a scripted extractor (tests/test_capture_cli.py).

The extractor proposes one memory per turn containing `FACT:<name>|<description>|<body>`. A piece asked a second time
gets a reworded body (`... v<n>`), so a repeated model call shows up as a second candidate. `ANSWER-FAIL` in a piece makes
an answer failure (split, then quarantine at the base), `ANSWER-FAIL-BIG` only above the base size, `TRANSPORT-FAIL` a transport failure, `TRUNCATE-ME` above the base size a truncation in the server's log. Every call is appended to
$CAPTURE_FAKE_CALLS as one JSON line with the piece's turn hashes. $CAPTURE_FAKE_DIGEST sets the model digest.
"""

from __future__ import annotations

import json
import os
import re
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path.cwd()))

from memsync import __main__ as main  # noqa: E402
from memsync.capture import extract, server, state  # noqa: E402

FACT = re.compile(r"FACT:([^|]+)\|([^|]+)\|([^\n]+)")


@dataclass
class FakeServer:
    model: str
    model_digest: str
    port: int = 1
    pgid: int = 0

    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


@contextmanager
def running(lay, settings):
    yield FakeServer(settings.model, os.environ.get("CAPTURE_FAKE_DIGEST", "d" * 64))


def _calls() -> list[dict]:
    path = Path(os.environ["CAPTURE_FAKE_CALLS"])
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def ask(settings, lay, url, model, turns, env_extra=None):
    hashes = [t.hash for t in turns]
    text = "\n".join(t.text for t in turns)
    previous = sum(1 for call in _calls() if call["hashes"] == hashes and call["text"] == text)
    with open(os.environ["CAPTURE_FAKE_CALLS"], "a") as handle:
        handle.write(json.dumps({"hashes": hashes, "text": text, "chars": extract.chars(turns)}) + "\n")
    _TRUNCATED[0] = "TRUNCATE-ME" in text and extract.chars(turns) > extract.BASE_CHARS
    if "TRANSPORT-FAIL" in text:
        return extract.Answer("transport-failure", "connect", (), {}, "", 0, 0, "", 0.0)
    if "ANSWER-FAIL-BIG" in text and extract.chars(turns) > extract.BASE_CHARS:
        return extract.Answer("answer-failure", "schema", (), {}, "{bad", 10, 0, "stop", 0.1)
    if "ANSWER-FAIL" in text and "ANSWER-FAIL-BIG" not in text:
        return extract.Answer("answer-failure", "schema", (), {}, "{bad", 10, 0, "stop", 0.1)
    items = []
    for name, description, body in FACT.findall(text):
        items.append({"name": name, "description": description, "body": body + (f" v{previous}" if previous else "")})
    proposals, dropped = extract.validate(items)
    return extract.Answer("ok", "", proposals, dropped, json.dumps({"memories": items}), 100, 20, "stop", 0.1)


_TRUNCATED = [False]
_RAISE = os.environ.get("CAPTURE_FAKE_RAISE")
if _RAISE:
    from memsync.capture import transcripts

    def _raising_snapshot(t, cursor, ledger):
        raise {"vanished": FileNotFoundError, "bug": RuntimeError}[_RAISE](f"injected {_RAISE}")

    transcripts.snapshot = _raising_snapshot

server.running = running
server.log_size = lambda s: 0
server.truncated_since = lambda s, offset: _TRUNCATED[0]
server.check = lambda s: None
server.peak_rss_mb = lambda s: 0
extract.ask = ask

if __name__ == "__main__":
    sys.exit(main.main(sys.argv[1:]))
