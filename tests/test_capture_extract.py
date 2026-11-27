"""T3: confinement, extraction, and the private model server (plan: Chunks/pieces, The private model server).

Everything here binds 127.0.0.1 only, never touches a real Ollama service, and writes only under a temporary
directory. The fakes are tests/fixtures/capture/fake_ollama_http.py (in-process) and fake_ollama.py (an executable
that runs as the private server's "ollama serve").
"""

import contextlib
import hashlib
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

from memsync.capture import cli, confine, extract, server, state

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "capture"
MEMU = Path.home() / ".local/share/uv/tools/memu-cli/bin/python"

sys.path.insert(0, str(FIXTURES))
from fake_ollama_http import DIGEST, FakeOllama  # noqa: E402

BLOB = "sha256-" + "a" * 64
SESSION = "11111111-1111-1111-1111-111111111111"


def turns(*pairs, tkey="tttttttttttttttttttttttt"):
    return tuple(state.Turn(role, text, state.turn_hash(tkey, role, text)) for role, text in pairs)


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(os.path.realpath(self.tmp.name))
        self.repo = self.base / "repo"
        self.repo.mkdir()
        self.python = str(MEMU) if MEMU.exists() else sys.executable
        self.state_dir = self.base / "state"
        self.state_dir.mkdir()
        self.ollama_home = self.base / "ollama"
        self.blobs = self.ollama_home / "models" / "blobs"
        self.blobs.mkdir(parents=True)
        (self.blobs / BLOB).write_bytes(b"gguf")
        self.fake_dir = self.base / "fake"
        self.fake_dir.mkdir()
        self.lay = state.layout(self.state_dir, self.repo)
        self.client_home = self.base / "client-home"
        self.client_home.mkdir(mode=0o700)
        self.tmp_before = set(Path(tempfile.gettempdir()).glob("silex-capture-*"))

    def tearDown(self):
        self.tmp.cleanup()

    # fakes

    def write_fake_config(self, **over):
        config = {
            "tags": [{"name": "qwen2.5:14b", "model": "qwen2.5:14b", "digest": DIGEST}],
            "show": {"status": 200, "body": {"details": {"format": "gguf"},
                                             "modelfile": f"FROM {self.blobs / BLOB}"}},
            "cloud": {"status": 403, "body": {"error": "ollama cloud is disabled: fake"}},
        }
        config.update(over)
        (self.fake_dir / "fake-ollama.json").write_text(json.dumps(config))

    def fake_exe(self, **config):
        self.write_fake_config(**config)
        exe = self.fake_dir / "ollama"
        exe.write_text(f"#!{sys.executable}\n" + (FIXTURES / "fake_ollama.py").read_text())
        exe.chmod(0o755)
        return str(exe)

    def fake_log(self):
        path = self.fake_dir / "fake-ollama.log"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]

    def events(self, name):
        return [event for event in self.fake_log() if event.get("event") == name]

    # settings and servers

    def settings(self, model="qwen2.5:14b", port=None, **config):
        return state.Settings(
            repo=self.repo, state=self.state_dir, root=ROOT, tool=ROOT, port=port or free_port(), model=model,
            interpreter=self.python,
            ollama=self.fake_exe(**config), models_dir=self.ollama_home / "models", ollama_home=self.ollama_home,
        )

    @contextlib.contextmanager
    def live(self, settings=None, **config):
        settings = settings or self.settings(**config)
        srv = server.start(self.lay, settings)
        try:
            yield srv
        finally:
            server.stop(self.lay, srv)

    def assert_stopped(self, settings, pgid=None):
        self.assertFalse(self.lay.daemon.exists(), "daemon.json was left behind")
        self.assertTrue(server._refuses(settings.port), f"port {settings.port} still listens")
        if pgid is not None:
            self.assertEqual(server._group_stats(pgid), [], "the process group is not empty")
        self.assertEqual(set(Path(tempfile.gettempdir()).glob("silex-capture-*")) - self.tmp_before, set(),
                         "an silex-capture-* directory was left behind")

    # extraction child

    def client_env(self, **extra):
        env = {"PATH": "/usr/bin:/bin", "HOME": str(self.client_home), "TMPDIR": str(self.client_home),
               "LANG": "en_US.UTF-8"}
        env.update(extra)
        return env

    def run_extract(self, envelope, profile=None, script=None):
        argv = ["/usr/bin/sandbox-exec", "-p", profile or confine.client_profile(self.lay.root, (self.repo, ROOT)),
                self.python, "-I", "-B", str(script or ROOT / "memsync" / "bin" / "capture_extract.py")]
        result = confine.run_child(argv, json.dumps(envelope).encode(), self.client_env(), 1 << 20, 60, 65)
        self.assertTrue(result.ok, result.reason)
        return json.loads(result.stdout)

    def extract_settings(self):
        if not hasattr(self, "_extract_settings"):
            self._extract_settings = self.settings()
        return self._extract_settings

    def ask(self, url, piece, model="qwen2.5:14b"):
        return extract.ask(self.extract_settings(), self.lay, url, model, piece)

    def drive(self, url, piece, name="0"):
        """The caller's split loop from the plan, enough to show answer-failure versus quarantine."""
        answer = self.ask(url, piece)
        if answer.kind != "answer-failure":
            return [answer]
        if extract.is_base(piece):
            with state.locked(self.lay):
                state.write_json_exclusive(
                    self.lay, self.lay.snapshot_dir("t" * 24, "s" * 24) / "quarantine.json",
                    {"piece": name, "reason": answer.reason})
            return [answer]
        left, right = extract.split(piece)
        return [answer] + self.drive(url, left, f"{name}.0") + self.drive(url, right, f"{name}.1")

    def quarantine(self):
        return state.read_json(self.lay.snapshot_dir("t" * 24, "s" * 24) / "quarantine.json")

    def make_snapshot_dir(self):
        sdir = self.lay.snapshot_dir("t" * 24, "s" * 24)
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "snapshot.json").write_text("{}")


class LoopbackTest(Base):
    def test_loopback_url_accepts_only_plain_http_to_loopback(self):
        for good in ("http://127.0.0.1:11434", "http://localhost", "http://localhost:11434/api/chat"):
            self.assertEqual(confine.loopback_url(good), good)
        for bad in ("https://localhost", "http://example.com", "http://[::1]:11434",
                    "http://127.0.0.1.example.com", "ftp://127.0.0.1", "http://10.0.0.1"):
            with self.assertRaises(ValueError, msg=bad):
                confine.loopback_url(bad)

    def test_redirects_to_another_loopback_port_are_refused(self):
        with FakeOllama() as target:
            for code in (307, 308):
                with FakeOllama(redirect=(code, target.url + "/api/chat")) as source:
                    status, _body = confine.post_json(source.url + "/api/chat", {"model": "m"}, 5)
                    self.assertEqual(status, code)
                    self.assertEqual(target.requests, [], f"{code} was followed")

    def test_proxy_environment_is_not_used(self):
        with FakeOllama() as fake, FakeOllama() as proxy:
            env = {"HTTP_PROXY": proxy.url, "http_proxy": proxy.url, "HTTPS_PROXY": proxy.url,
                   "ALL_PROXY": proxy.url}
            with mock.patch.dict(os.environ, env):
                status, _body = confine.post_json(fake.url + "/api/chat", {"model": "m"}, 5)
            self.assertEqual(status, 200)
            self.assertEqual(proxy.requests, [], "the proxy was used")
            self.assertEqual(len(fake.chats()), 1)

    def test_ask_ignores_the_parent_proxy_environment(self):
        content = json.dumps({"memories": []})
        with FakeOllama(chat=[{"content": content}]) as fake, FakeOllama() as proxy:
            with mock.patch.dict(os.environ, {"HTTP_PROXY": proxy.url, "ALL_PROXY": proxy.url}):
                answer = self.ask(fake.url, turns(("user", "hello")))
            self.assertEqual(answer.kind, "ok")
            self.assertEqual(proxy.requests, [])


class ChildTest(Base):
    def test_a_child_that_hangs_is_killed_at_the_deadline(self):
        started = time.monotonic()
        result = confine.run_child(["/bin/sleep", "30"], b"", {"PATH": "/usr/bin:/bin"}, 1024, 1, 5)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "deadline")
        self.assertLess(time.monotonic() - started, 4)

    def test_a_child_that_closes_stdout_before_it_exits_is_not_killed(self):
        script = "import os, sys, time; sys.stdout.write('done'); sys.stdout.flush(); os.close(1); time.sleep(0.5); sys.exit(0)"
        result = confine.run_child([sys.executable, "-I", "-c", script], b"", {"PATH": "/usr/bin:/bin"}, 1024, 10, 15)
        self.assertEqual((result.ok, result.reason, result.stdout), (True, "", b"done"))

    def test_a_child_over_the_cap_is_killed(self):
        result = confine.run_child(["/usr/bin/yes"], b"", {"PATH": "/usr/bin:/bin"}, 1024, 10, 15)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "output-cap")
        self.assertEqual(result.stdout, b"")

    def test_exit_signal_and_spawn_reasons(self):
        ok = confine.run_child(["/bin/cat"], b"hello", {"PATH": "/usr/bin:/bin"}, 64, 10, 15)
        self.assertEqual((ok.ok, ok.stdout, ok.reason), (True, b"hello", ""))
        bad = confine.run_child(["/bin/sh", "-c", "exit 3"], b"", {"PATH": "/usr/bin:/bin"}, 64, 10, 15)
        self.assertEqual((bad.ok, bad.reason), (False, "exit:3"))
        killed = confine.run_child(["/bin/sh", "-c", "kill -9 $$"], b"", {"PATH": "/usr/bin:/bin"}, 64, 10, 15)
        self.assertEqual((killed.ok, killed.reason), (False, "signal:9"))
        missing = confine.run_child([str(self.base / "nope")], b"", {"PATH": "/usr/bin:/bin"}, 64, 10, 15)
        self.assertFalse(missing.ok)
        self.assertTrue(missing.reason.startswith("spawn:"), missing.reason)


class TruncationLogTest(unittest.TestCase):
    def test_a_truncation_after_the_offset_is_seen_and_an_unreadable_log_counts_as_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = server.Server(settings=None, port=1, pgid=0, token="t", tmpdir=Path(tmp), model="m", model_digest="d")
            log = Path(tmp) / "server.log"
            log.write_bytes(b'level=WARN msg="truncating input prompt" limit=8194\n')
            offset = server.log_size(srv)
            self.assertFalse(server.truncated_since(srv, offset))
            with log.open("ab") as handle:
                handle.write(b"slot release\n")
            self.assertFalse(server.truncated_since(srv, offset))
            with log.open("ab") as handle:
                handle.write(b'level=WARN source=llama_server.go:320 msg="truncating input prompt" limit=8194 prompt=38381\n')
            self.assertTrue(server.truncated_since(srv, offset))
            log.unlink()
            self.assertTrue(server.truncated_since(srv, 0))


class ExtractUnitTest(unittest.TestCase):
    def test_prompt_and_request_carry_the_options_and_schema(self):
        self.assertEqual(len(extract.prompt_sha256()), 64)
        self.assertEqual(extract.prompt_sha256(), hashlib.sha256(extract.prompt().encode()).hexdigest())
        body = extract.request("qwen2.5:14b", turns(("user", "hello"), ("assistant", "hi")))
        self.assertEqual(body["model"], "qwen2.5:14b")
        self.assertIs(body["stream"], False)
        self.assertEqual(body["options"], {"num_ctx": 16384, "temperature": 0, "seed": 20261102, "top_p": 1,
                                           "top_k": 1, "num_predict": 2048})
        self.assertEqual(body["format"]["properties"]["memories"]["type"], "array")
        self.assertEqual([message["role"] for message in body["messages"]], ["system", "user"])
        self.assertIn("user: hello", body["messages"][1]["content"])
        self.assertIn("assistant: hi", body["messages"][1]["content"])

    def test_chunks_pack_in_order_within_the_token_estimate(self):
        # ASCII at 0.75 tokens per character: 12,000 estimated tokens hold about 15,200 characters after the prompt.
        item = turns(("user", "a" * 7000), ("assistant", "b" * 7000), ("user", "c" * 7000))
        packed = extract.chunks(item)
        self.assertEqual([len(chunk) for chunk in packed], [2, 1])
        self.assertTrue(all(extract.estimate(chunk) <= extract.CHUNK_TOKENS for chunk in packed))
        self.assertEqual(extract.chars(item), sum(extract.chars(chunk) for chunk in packed))

    def test_a_dense_turn_is_cut_so_every_chunk_fits_the_estimate(self):
        # Measured (logs/capture-gate/probe/tok_per_char.out): random CJK is 1.6 tokens per character, so an
        # 8,000-character turn is about 12,800 tokens and must not go out in one request.
        dense = "".join(chr(0x4E00 + (i * 7919) % 20000) for i in range(8000))
        source = turns(("user", dense))
        packed = extract.chunks(source)
        self.assertGreater(len(packed), 1)
        self.assertTrue(all(extract.estimate(chunk) <= extract.CHUNK_TOKENS for chunk in packed))
        self.assertEqual("".join(t.text for chunk in packed for t in chunk), dense)
        self.assertEqual({t.hash for chunk in packed for t in chunk}, {source[0].hash})

    def test_estimate_is_at_or_above_the_measured_counts(self):
        # The measured prompt_eval_count of each kind of text (tok_per_char.out) must not exceed the estimate.
        measured = {"json": (7270, 0, 4311), "code": (3900, 0, 1619), "cjk": (0, 3000, 4792), "chinese": (0, 1640, 999)}
        for name, (ascii_chars, other_chars, tokens) in measured.items():
            text = "a" * ascii_chars + "\u4e00" * other_chars
            self.assertGreaterEqual(extract.estimate(turns(("user", text))) - extract.PROMPT_TOKENS, tokens, name)

    def test_split_by_turns_and_a_single_turn_by_characters(self):
        item = turns(("user", "a" * 300), ("assistant", "b" * 200), ("user", "c" * 500))
        left, right = extract.split(item)
        self.assertEqual((extract.chars(left), extract.chars(right)), (500, 500))
        self.assertEqual((len(left), len(right)), (2, 1))
        single = turns(("assistant", "z" * 101))
        left, right = extract.split(single)
        self.assertEqual([len(turn.text) for turn in (*left, *right)], [50, 51])
        self.assertEqual({turn.hash for turn in (*left, *right)}, {single[0].hash})
        self.assertEqual({turn.role for turn in (*left, *right)}, {"assistant"})

    def test_is_base(self):
        self.assertTrue(extract.is_base(turns(("user", "x" * 1000))))
        self.assertFalse(extract.is_base(turns(("user", "x" * 1001))))

    def test_source(self):
        self.assertEqual(extract.source("claude", "2026-11-01"), "capture claude 2026-11-01")

    def test_validate_slugs_bounds_and_counts_drops(self):
        items = [
            {"name": "Prefers Small Commits", "description": "Commits", "body": "Small commits."},
            {"name": "日本語", "description": "d", "body": "b"},
            {"name": "silex-probe-x", "description": "d2", "body": "b2"},
            {"name": "x", "description": "", "body": "b"},
            {"name": "y", "description": "d", "body": "b" * 1201},
            {"name": "z", "description": "d", "body": "line\x01"},
            {"name": "w", "description": "d", "body": "-----BEGIN PRIVATE KEY-----"},
            {"name": "v", "description": "d", "body": "<<<<<<< HEAD"},
            {"name": 5, "description": "d", "body": "b"},
            "not an object",
        ]
        proposals, dropped = extract.validate(items)
        self.assertEqual([p.name for p in proposals],
                         ["prefers-small-commits", "cap-" + state.content_key("d", "b")[:8], "cap-silex-probe-x"])
        self.assertEqual(dropped, {"description": 1, "body": 2, "fields": 2, "type": 1, "not-object": 1})

    def test_validate_drops_c1_controls_in_body_and_description(self):
        _proposals, dropped = extract.validate([{"name": "a", "description": "d", "body": "x\x9b31m"},
                                                {"name": "b", "description": "d\x85", "body": "b"}])
        self.assertEqual(dropped, {"body": 1, "description": 1})

    def test_validate_keeps_at_most_three_items(self):
        items = [{"name": f"n{i}", "description": f"d{i}", "body": f"b{i}"} for i in range(5)]
        proposals, dropped = extract.validate(items)
        self.assertEqual(len(proposals), 3)
        self.assertEqual(dropped, {"max-items": 2})

    def test_validate_can_leave_the_reserved_prefix(self):
        proposals, _dropped = extract.validate([{"name": "silex-probe-x", "description": "d", "body": "b"}],
                                               key_prefix_ok=False)
        self.assertEqual(proposals[0].name, "silex-probe-x")

    def test_answer_json_round_trip(self):
        answer = extract.Answer("ok", "", (state.Proposal("n", "d", "b"),), {"x": 2}, "raw", 10, 5, "stop", 1.5)
        self.assertEqual(extract.Answer.from_json(json.loads(json.dumps(answer.to_json()))), answer)


class ExtractAskTest(Base):
    def test_a_good_answer_is_parsed(self):
        content = json.dumps({"memories": [{"name": "Prefers Small Commits", "description": "Commits stay small",
                                            "body": "The user prefers small commits."}]})
        with FakeOllama(chat=[{"content": content, "prompt_eval_count": 100, "eval_count": 20}]) as fake:
            answer = self.ask(fake.url, turns(("user", "hello")))
            sent = fake.chats()
        self.assertEqual(answer.kind, "ok")
        self.assertEqual([p.name for p in answer.proposals], ["prefers-small-commits"])
        self.assertEqual(answer.dropped, {})
        self.assertEqual(answer.raw, content)
        self.assertEqual((answer.prompt_eval_count, answer.eval_count, answer.done_reason), (100, 20, "stop"))
        self.assertGreaterEqual(answer.seconds, 0)
        self.assertEqual(sent[0]["options"], extract.OPTIONS)
        self.assertEqual(sent[0]["format"], extract.SCHEMA)

    def test_an_unfinished_answer_is_a_transport_failure_not_the_inputs_fault(self):
        # Measured: a private server out of GPU memory answers 200 with done false and a partial message.
        with FakeOllama(chat=[{"content": '{"memories": [{"name": "x"', "done": False, "done_reason": ""}]) as fake:
            answer = self.ask(fake.url, turns(("user", "x" * 2000)))
        self.assertEqual((answer.kind, answer.reason), ("transport-failure", "incomplete"))

    def test_length_with_a_fitting_prompt_is_an_answer_failure(self):
        with FakeOllama(chat=[{"content": "", "done_reason": "length"}]) as fake:
            answer = self.ask(fake.url, turns(("user", "x" * 2000)))
        self.assertEqual((answer.kind, answer.reason), ("answer-failure", "length"))

    def test_a_prompt_at_the_window_is_a_fit_failure(self):
        with FakeOllama(chat=[{"content": '{"memories": []}', "prompt_eval_count": 16384 - 2048}]) as fake:
            answer = self.ask(fake.url, turns(("user", "x" * 100)))
        self.assertEqual((answer.kind, answer.reason), ("answer-failure", "fit"))

    def test_a_prompt_plus_answer_at_the_window_is_a_fit_failure(self):
        with FakeOllama(chat=[{"content": '{"memories": []}', "prompt_eval_count": 10000,
                              "eval_count": 7000}]) as fake:
            answer = self.ask(fake.url, turns(("user", "x" * 100)))
        self.assertEqual((answer.kind, answer.reason), ("answer-failure", "fit"))

    def test_non_json_and_schema_mismatch_are_answer_failures(self):
        for content, reason in (("this is not json", "not-json"), ('{"memories": 3}', "schema"),
                                ('{"items": []}', "schema")):
            with FakeOllama(chat=[{"content": content}]) as fake:
                answer = self.ask(fake.url, turns(("user", "x")))
            self.assertEqual((answer.kind, answer.reason), ("answer-failure", reason), content)

    def test_a_non_200_is_an_answer_failure(self):
        with FakeOllama(chat=[{"status": 500, "error": "boom"}]) as fake:
            answer = self.ask(fake.url, turns(("user", "x")))
        self.assertEqual((answer.kind, answer.reason), ("answer-failure", "http:500"))
        self.assertEqual(answer.raw, "boom")

    def test_connection_refused_is_a_transport_failure(self):
        answer = self.ask(f"http://127.0.0.1:{free_port()}", turns(("user", "x")))
        self.assertEqual(answer.kind, "transport-failure")
        self.assertEqual(answer.reason, "connect")
        self.assertFalse(list(self.lay.snapshots.rglob("*.json")))

    def test_a_non_loopback_url_is_refused(self):
        with self.assertRaises(ValueError):
            self.ask("http://example.com/api/chat", turns(("user", "x")))
        self.assertEqual(self.run_extract({"url": "http://example.com/api/chat", "body": {}, "timeout": 1}),
                         {"error": "url"})
        self.assertEqual(self.run_extract({"url": "http://[::1]:11434/api/chat", "body": {}, "timeout": 1}),
                         {"error": "url"})

    def test_output_over_the_cap_is_a_transport_failure(self):
        with FakeOllama(chat=[{"content": "x" * 2_000_000}]) as fake:
            answer = self.ask(fake.url, turns(("user", "x")))
        self.assertEqual((answer.kind, answer.reason), ("transport-failure", "output-cap"))

    def test_length_splits_to_the_base_and_a_base_failure_quarantines(self):
        self.make_snapshot_dir()
        piece = turns(("user", "x" * 2000))
        with FakeOllama(chat=[{"content": "", "done_reason": "length"}]) as fake:
            answers = self.drive(fake.url, piece)
            self.assertEqual(len(fake.chats()), 3)
        self.assertEqual([(a.kind, a.reason) for a in answers],
                         [("answer-failure", "length"), ("answer-failure", "length"),
                          ("answer-failure", "length")])
        self.assertEqual(self.quarantine(), {"piece": "0.0", "reason": "length"})

    def test_a_length_answer_splits_and_the_halves_succeed(self):
        self.make_snapshot_dir()
        piece = turns(("user", "x" * 4000))
        with FakeOllama(chat=[{"content": "", "done_reason": "length"},
                             {"content": '{"memories": []}'}, {"content": '{"memories": []}'}]) as fake:
            answers = self.drive(fake.url, piece)
            self.assertEqual(len(fake.chats()), 3)
        self.assertEqual([(a.kind, a.reason) for a in answers],
                         [("answer-failure", "length"), ("ok", ""), ("ok", "")])
        self.assertIsNone(self.quarantine())

    def test_the_real_child_runs_from_a_bundle_copy_with_I_and_B(self):
        if not MEMU.exists():
            self.skipTest("the real memU interpreter is not installed")
        bundle = self.base / "bundle"
        (bundle / "memsync" / "bin").mkdir(parents=True)
        (bundle / "memsync" / "capture").mkdir(parents=True)
        shutil.copy2(ROOT / "memsync" / "bin" / "capture_extract.py", bundle / "memsync" / "bin")
        for rel in ("memsync/__init__.py", "memsync/capture/__init__.py", "memsync/capture/confine.py"):
            shutil.copy2(ROOT / rel, bundle / rel)
        with FakeOllama(chat=[{"content": '{"memories": []}'}]) as fake:
            envelope = {"url": fake.url + "/api/chat", "timeout": 10,
                        "body": {"model": "m", "stream": False, "messages": []}}
            answer = self.run_extract(envelope, profile=confine.client_profile(self.lay.root, (self.repo, ROOT)),
                                      script=bundle / "memsync" / "bin" / "capture_extract.py")
        self.assertEqual(answer["status"], 200)
        self.assertEqual(list(bundle.rglob("__pycache__")), [], "the child wrote bytecode despite -B")


class ModelGateTest(Base):
    def test_a_name_off_the_list_is_refused_before_anything_starts(self):
        settings = self.settings(model="llama3.2:3b")
        with self.assertRaises(server.ServerError) as caught:
            server.start(self.lay, settings)
        self.assertEqual(str(caught.exception), "model")
        self.assertFalse(self.lay.daemon.exists())
        self.assertEqual(self.fake_log(), [])

    def test_a_model_missing_from_tags_is_refused(self):
        settings = self.settings(tags=[])
        with self.assertRaises(server.ServerError) as caught:
            server.start(self.lay, settings)
        self.assertEqual(str(caught.exception), "model")
        self.assert_stopped(settings)

    def test_a_format_other_than_gguf_is_refused(self):
        settings = self.settings(show={"status": 200, "body": {"details": {"format": "safetensors"},
                                                               "modelfile": f"FROM {self.blobs / BLOB}"}})
        with self.assertRaises(server.ServerError) as caught:
            server.start(self.lay, settings)
        self.assertEqual(str(caught.exception), "model")
        self.assert_stopped(settings)

    def test_a_from_outside_the_models_directory_is_refused(self):
        for modelfile in (f"FROM {self.blobs / ('sha256-' + 'b' * 64)}", "FROM /etc/hosts",
                          f"FROM {self.blobs / BLOB}\nFROM {self.blobs / BLOB}"):
            settings = self.settings(show={"status": 200, "body": {"details": {"format": "gguf"},
                                                                   "modelfile": modelfile}})
            with self.assertRaises(server.ServerError) as caught:
                server.start(self.lay, settings)
            self.assertEqual(str(caught.exception), "model", modelfile)
            self.assert_stopped(settings)

    def test_a_cloud_proof_that_is_not_403_is_refused(self):
        for cloud in ({"status": 200, "body": {}}, {"status": 502, "body": {"error": "no such host"}},
                      {"status": 403, "body": {"error": "something else"}}):
            settings = self.settings(cloud=cloud)
            with self.assertRaises(server.ServerError) as caught:
                server.start(self.lay, settings)
            self.assertEqual(str(caught.exception), "cloud")
            self.assert_stopped(settings)

    def test_a_digest_change_before_a_request_is_refused(self):
        content = json.dumps({"memories": []})
        settings = self.settings(chat={"status": 200, "body": {"message": {"content": content},
                                                              "done": True, "done_reason": "stop", "prompt_eval_count": 5,
                                                              "eval_count": 5}})
        with self.live(settings) as srv:
            server.check(srv)
            self.write_fake_config(**{"tags": [{"name": "qwen2.5:14b", "digest": "sha256:" + "1" * 64}]})
            with self.assertRaises(server.ServerError) as caught:
                server.check(srv)
            self.assertEqual(str(caught.exception), "digest")
        self.assertEqual(self.events("chat"), [], "a chat request was sent after the digest changed")


class ServerLifetimeTest(Base):
    def test_a_normal_start_check_and_stop_leave_an_empty_group(self):
        settings = self.settings()
        started = time.monotonic()
        with self.live(settings) as srv:
            server.check(srv)
            self.assertGreaterEqual(server.peak_rss_mb(srv), 0)
            self.assertIsInstance(server.peak_rss_mb(srv), int)
            pgid = srv.pgid
        self.assertLess(time.monotonic() - started, 20)
        self.assert_stopped(settings, pgid)
        self.assertTrue(self.events("sigterm"), "the fake server did not exit on SIGTERM")
        self.assertEqual(self.events("start")[0]["term"], "default",
                         "the guard did not reset SIGTERM before exec")

    def test_a_delayed_bind_and_a_forked_runner_are_both_stopped(self):
        settings = self.settings(delay=2, fork=True)
        with self.live(settings) as srv:
            self.assertTrue(self.events("listening"), "the fake server never bound")
            pgid = srv.pgid
            child = next(event["pid"] for event in self.events("child"))
        self.assert_stopped(settings, pgid)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and _alive(child):
            time.sleep(0.1)
        self.assertFalse(_alive(child), "the runner child outlived the group")

    def test_a_crash_at_after_guard_spawn_leaves_nothing_and_the_next_run_starts(self):
        settings = self.settings(delay=2, fork=True)
        script = textwrap.dedent(f"""
            import json, sys
            sys.path.insert(0, {str(ROOT)!r})
            from memsync.capture import server, state
            settings = state.Settings.from_json(json.loads(sys.argv[1]))
            lay = state.layout(settings.state, settings.repo)
            server.start(lay, settings)
        """)
        env = dict(os.environ, MEMSYNC_CRASH_AT="after-guard-spawn")
        proc = subprocess.run([sys.executable, "-c", script, json.dumps(settings.to_json())], env=env,
                              capture_output=True, text=True, timeout=120, cwd=str(ROOT))
        self.assertEqual(proc.returncode, 137, proc.stderr)
        record = json.loads(self.lay.daemon.read_bytes())
        self.assertNotIn("pgid", record)
        token, port = record["token"], record["port"]
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            if server._refuses(port) and not _token_alive(token):
                break
            time.sleep(0.3)
        self.assertTrue(server._refuses(port), "the port was still bound 25 s after the crash")
        self.assertFalse(_token_alive(token), "a process still carries the run's token")
        crashed = set(Path(tempfile.gettempdir()).glob("silex-capture-*")) - self.tmp_before
        self.tmp_before = set(Path(tempfile.gettempdir()).glob("silex-capture-*"))
        with self.live(settings) as srv:
            server.check(srv)
        self.assert_stopped(settings)
        for leftover in crashed:  # a killed run's temporary directory, swept after an hour in real life
            shutil.rmtree(leftover, ignore_errors=True)

    def test_a_guard_killed_alone_is_stopped_by_the_next_run(self):
        settings = self.settings(fork=True)
        srv = server.start(self.lay, settings)
        child = next(event["pid"] for event in self.events("child"))
        os.kill(srv.pgid, signal.SIGKILL)
        time.sleep(0.2)
        srv.proc.poll()
        with self.assertRaises(server.ServerError) as caught:
            server.stop(self.lay, srv)
        self.assertEqual(str(caught.exception), "server-stop")
        self.assertTrue(self.lay.daemon.exists(), "daemon.json must be kept for the next run")
        self.assertFalse(server._refuses(settings.port))
        with self.live(settings) as second:
            server.check(second)
            pgid = second.pgid
        self.assert_stopped(settings, pgid)
        self.assertFalse(_alive(child))

    def test_a_foreign_listener_gives_fail_port_and_is_not_signalled(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(5)
            port = listener.getsockname()[1]
            settings = self.settings(port=port)
            with self.assertRaises(server.ServerError) as caught:
                server.start(self.lay, settings)
            self.assertEqual(str(caught.exception), "port")
            self.assertFalse(server._refuses(port), "the foreign listener was stopped")
            self.assertEqual(self.fake_log(), [])
            self.assertFalse(self.lay.daemon.exists())

    def test_a_foreign_listener_named_by_daemon_json_is_not_signalled(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(5)
            port = listener.getsockname()[1]
            with state.locked(self.lay):
                state.replace_json(self.lay, self.lay.daemon,
                                   {"token": "0123456789abcdef", "pgid": os.getpid(), "port": port,
                                    "started": time.time()})
            with self.assertRaises(server.ServerError) as caught:
                server.start(self.lay, self.settings(port=port))
            self.assertEqual(str(caught.exception), "port")
            self.assertFalse(server._refuses(port), "a foreign listener was signalled")
            self.assertTrue(self.lay.daemon.exists(), "daemon.json must be kept for a listener that is not ours")

    def test_a_stale_daemon_json_without_a_listener_is_removed(self):
        stale = Path(tempfile.mkdtemp(prefix="silex-capture-stale-"))
        self.assertTrue(stale.is_dir())
        settings = self.settings()
        with state.locked(self.lay):
            state.replace_json(self.lay, self.lay.daemon,
                               {"token": "deadbeef", "pgid": os.getpid(), "port": free_port(),
                                "started": time.time(), "tmpdir": str(stale)})
        with self.live(settings) as srv:
            self.assertNotEqual(json.loads(self.lay.daemon.read_bytes())["token"], "deadbeef")
            server.check(srv)
        self.assertFalse(stale.exists(), "a stale silex-capture-* directory was kept")

    def test_a_stale_pgid_whose_process_runs_another_command_is_not_killed(self):
        sleeper = subprocess.Popen(["/bin/sleep", "60"])
        self.addCleanup(_terminate, sleeper)
        settings = self.settings()
        with state.locked(self.lay):
            state.replace_json(self.lay, self.lay.daemon,
                               {"token": "cafebabe", "pgid": sleeper.pid, "port": free_port(),
                                "started": time.time()})
        with self.live(settings) as srv:
            server.check(srv)
        self.assertIsNone(sleeper.poll(), "a process named only by a stale daemon.json was killed")


class LookupClassificationTest(unittest.TestCase):
    """Exit 1 is "nothing found" only when stdout and stderr are both empty (measured for lsof and ps -g)."""

    def classify(self, returncode, stdout, stderr):
        original = subprocess.run
        subprocess.run = lambda *a, **k: subprocess.CompletedProcess(a[0], returncode, stdout, stderr)
        try:
            return server._run(["ps", "-g", "1"])
        finally:
            subprocess.run = original

    def test_classification(self):
        self.assertEqual(self.classify(0, "S\n", ""), "S\n")
        self.assertEqual(self.classify(1, "", ""), "")
        self.assertIsNone(self.classify(1, "", "permission denied"))
        self.assertIsNone(self.classify(1, "partial", ""))
        self.assertIsNone(self.classify(2, "", ""))

    def test_callers_treat_a_diagnostic_as_uncertain(self):
        original = server._run
        server._run = lambda argv, timeout=10.0: None
        try:
            with self.assertRaises(server.ServerError):
                server._listener(1)
            self.assertFalse(server._group_empty(1))
        finally:
            server._run = original


class InspectionFailureTest(Base):
    """A failed lsof or ps is not proof of absence: the ownership record stays (Codex impl r1 item 1)."""

    def test_recovery_keeps_daemon_json_when_lsof_fails(self):
        settings = self.settings()
        with state.locked(self.lay):
            state.replace_json(self.lay, self.lay.daemon, {"token": "feedface", "pgid": 1, "port": settings.port,
                                                           "started": time.time()})
        original = server._run
        server._run = lambda argv, timeout=10.0: None if Path(argv[0]).name == "lsof" else original(argv, timeout)
        try:
            with self.assertRaises(server.ServerError) as caught:
                server.start(self.lay, settings)
        finally:
            server._run = original
        self.assertEqual(str(caught.exception), "port")
        self.assertEqual(json.loads(self.lay.daemon.read_bytes())["token"], "feedface")

    def test_a_failed_ps_gives_no_peak_rather_than_zero(self):
        srv = server.start(self.lay, self.settings())
        original = server._run
        server._run = lambda argv, timeout=10.0: None if argv[:2] == ["ps", "-g"] else original(argv, timeout)
        try:
            self.assertIsNone(server.peak_rss_mb(srv))
        finally:
            server._run = original
            server.stop(self.lay, srv)

    def test_a_stop_that_cannot_inspect_the_group_keeps_daemon_json(self):
        settings = self.settings()
        srv = server.start(self.lay, settings)
        original = server._run
        server._run = lambda argv, timeout=10.0: None if argv[:2] == ["ps", "-g"] else original(argv, timeout)
        try:
            with self.assertRaises(server.ServerError) as caught:
                server.stop(self.lay, srv)
        finally:
            server._run = original
        self.assertEqual(str(caught.exception), "server-stop")
        self.assertTrue(self.lay.daemon.exists())
        server.stop(self.lay, srv)
        self.assertFalse(self.lay.daemon.exists())


class ProbeTest(Base):
    def probe(self, address):
        result = confine.run_child(
            ["/usr/bin/sandbox-exec", "-p", confine.client_profile(self.lay.root, (self.repo, ROOT)),
             self.python, "-I", "-B", str(ROOT / "memsync" / "bin" / "capture_extract.py")],
            json.dumps({"probe_connect": address}).encode(),
            self.client_env(SILEX_CAPTURE_PROBE="1"), 1 << 20, 60, 65)
        self.assertTrue(result.ok, result.reason)
        return json.loads(result.stdout)

    @unittest.skipUnless(MEMU.exists(), "the real memU interpreter is not installed")
    def test_probe_reaches_loopback_and_the_sandbox_refuses_the_internet(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(5)
            port = listener.getsockname()[1]
            self.assertEqual(self.probe(f"127.0.0.1:{port}"), {"probe": "connected"})
        refused = self.probe("1.1.1.1:443")
        self.assertNotEqual(refused, {"probe": "connected"}, "the sandbox allowed a non-loopback connect")
        self.assertTrue(refused["probe"].startswith("E"), refused)


class FullRunTest(Base):
    def test_check_and_a_one_piece_run_end_clean(self):
        content = json.dumps({"memories": [{"name": "Prefers Small Commits", "description": "Commits stay small",
                                            "body": "The user prefers small commits."}]})
        home = self.base / "home"
        project = home / ".claude" / "projects" / "-tmp-proj-a"
        project.mkdir(parents=True)
        records = [
            {"type": "user", "isMeta": False, "isSidechain": False, "entrypoint": "cli", "sessionId": SESSION,
             "timestamp": "2026-11-01T10:00:00.000Z", "uuid": "u1", "cwd": "/tmp/x",
             "message": {"role": "user", "content": "I prefer small commits."}},
            {"type": "assistant", "isMeta": False, "isSidechain": False, "entrypoint": "cli",
             "sessionId": SESSION, "timestamp": "2026-11-01T10:00:05.000Z", "uuid": "u2", "cwd": "/tmp/x",
             "message": {"role": "assistant", "content": [{"type": "text", "text": "Noted."}]}},
        ]
        path = project / f"{SESSION}.jsonl"
        path.write_text("".join(json.dumps(record) + "\n" for record in records))
        stamp = time.time() - 3600
        os.utime(path, (stamp, stamp))
        settings = self.settings(chat={"status": 200, "body": {"message": {"content": content},
                                                              "done": True, "done_reason": "stop", "prompt_eval_count": 100,
                                                              "eval_count": 20}})
        out = []
        self.assertEqual(cli.check(settings, out.append), 0)
        self.assert_stopped(settings)
        self.assertEqual(cli.run_capture(settings, home, 3 * 86400, 1800, 60, out.append), 0, out)
        self.assertEqual(len(self.events("chat")), 1)
        self.assertEqual(len(self.events("start")), 2)
        for event in self.events("start"):
            self.assertFalse(_alive(event["pid"]), "a fake server outlived its run")
        pending = state.pending(self.lay)
        self.assertEqual([c.name for c in pending], ["prefers-small-commits"])
        self.assertEqual(pending[0].source, "capture claude 2026-11-01")
        self.assert_stopped(settings)


def _alive(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:
        status = subprocess.run(["ps", "-p", str(pid), "-o", "stat="], capture_output=True, text=True).stdout
    except OSError:
        return True
    return bool(status.strip()) and not status.strip().startswith("Z")


def _terminate(proc):
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def _token_alive(token):
    output = subprocess.run(["ps", "-Eww", "-A"], capture_output=True, text=True).stdout
    return f"SILEX_CAPTURE_SERVER={token}" in output


class ProfileTest(unittest.TestCase):
    def test_profiles_deny_writes_to_the_store_and_the_tool(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(os.path.realpath(tmp))
            store = base / "store"
            store.mkdir()
            state_root = base / "state" / "capture"
            state_root.mkdir(parents=True)
            models = base / "models"
            models.mkdir()
            profiles = (
                confine.client_profile(state_root, (store, ROOT)),
                confine.server_profile(base / "ollama", state_root, (store, ROOT), models),
            )
            for profile in profiles:
                self.assertIn(f'(deny file-write* (subpath "{store}"))', profile)
                self.assertIn(f'(deny file-write* (subpath "{ROOT}"))', profile)


if __name__ == "__main__":
    unittest.main()
