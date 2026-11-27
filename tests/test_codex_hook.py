import json
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import hookdir
from hookdir import DIM, MEMU_COMMIT, HOOK_PYTHON, Rec, Segment, hook, memory_record, skill_record, tagged, write_generation

W = hook.WARNINGS
BANNER = hook.BANNER
ESC = "\x1b"
SANDBOX = "/usr/bin/sandbox-exec"


def serialize(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def hit(name="proto-ro", text="The read-only sandbox test word is tamarind.", rev="b2a3a20", track="memory", **overrides):
    return hookdir.hit_with_tag(track, name, text, rev, **overrides)


def sized_hit(name, size, rev="b2a3a20"):
    """A compact hit (no mirror path or timestamps) whose serialized object is exactly `size` characters."""
    base = {"text": "", "track": "memory", "score": 0.9, "description": tagged("memory", name, "A record", rev)}
    pad = size - len(serialize(base))
    assert pad >= 0, (size, len(serialize(base)))
    base["text"] = "x" * pad
    assert len(serialize(base)) == size
    return base


def rendered(hits, omitted):
    """The documented memory part: banner, newline, one JSON object with the hits and any omitted tags."""
    body = '{"hits":[' + ",".join(serialize(h) for h in hits) + "]" + (',"omitted":' + serialize(omitted) if omitted else "") + "}"
    return BANNER + "\n" + body


def ollama_listening():
    try:
        with socket.create_connection(("127.0.0.1", 11434), timeout=0.5):
            return True
    except OSError:
        return False


class Result:
    def __init__(self, proc, elapsed):
        self.stdout, self.stderr, self.returncode, self.elapsed = proc.stdout, proc.stderr, proc.returncode, elapsed

    @property
    def context(self):
        if not self.stdout:
            return None
        lines = self.stdout.decode("utf-8").splitlines()
        assert len(lines) == 1, self.stdout
        data = json.loads(lines[0])
        assert set(data) == {"hookSpecificOutput"} and data["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
        return data["hookSpecificOutput"]["additionalContext"]

    @property
    def memory(self):
        context = self.context or ""
        return context[context.index(BANNER):] if BANNER in context else ""

    @property
    def warnings(self):
        context = self.context or ""
        head = context[: context.index(BANNER)] if BANNER in context else context
        return head.rstrip("\n").split("\n") if head else []

    @property
    def payload(self):
        return json.loads(self.memory[len(BANNER) + 1 :]) if self.memory else None

    def charge(self):
        payload = self.payload or {}
        return sum(len(serialize(h)) for h in payload.get("hits", [])) + (len(serialize(payload["omitted"])) if payload.get("omitted") else 0)


class Harness:
    def __init__(self, test, budget=6000, cap=24000, exposure=None, sync=False, home_name="home", link_memu=False, home_via_link=False, link_name="memu-real", memu_env=None, script=None, settings_patch=None):
        self.test = test
        self.tmp = tempfile.TemporaryDirectory()
        test.addCleanup(self.cleanup)
        self.root = Path(os.path.realpath(self.tmp.name))
        real_home = self.root / home_name
        real_home.mkdir(parents=True)
        if home_via_link:
            self.home = self.root / "home-link"
            self.home.symlink_to(real_home)
        else:
            self.home = real_home
        if link_memu:
            other = self.root / "other-tree" / link_name
            other.mkdir(parents=True)
            (self.home / ".memu").symlink_to(other)
        self.state = self.home / ".memu" / "silex"
        self.state.mkdir(parents=True, exist_ok=True)
        self.hookroot = self.home / ".memu" / "codex-hook"
        self.control = self.root / "control"
        self.fake = hookdir.fake_memu_codex(self.root / "fake" / "memu-codex", self.control)
        self.shim_log = self.root / "codex-calls.log"
        self.shims = self.root / "shims"
        hookdir.codex_shim(self.shims, self.shim_log)
        self.direct_url = self.root / "dist-info" / "direct_url.json"
        self.write_direct_url(self.direct_url, MEMU_COMMIT)
        self.sync_dir = self.root / "sync"
        if sync:
            self.sync_dir.mkdir()
        self.exposure = [str(p) for p in (exposure or [self.home / ".agents" / "skills" / "memu-retrieve", self.home / ".codex" / "skills" / "memu-retrieve"])]
        self.settings = {
            "memu_commit": MEMU_COMMIT,
            "direct_url": str(self.direct_url),
            "state_dir": os.path.realpath(self.state),
            "current": os.path.join(os.path.realpath(self.state), "current"),
            "tmpdir": str(self.hookroot / "tmp"),
            "deadlines": {"prompt": {"alarm": 5, "kill": 5.5}, "self-check": {"alarm": 20, "kill": 20.5}},
            "python": HOOK_PYTHON,
            "sandbox_exec": SANDBOX,
            "memu_codex": str(self.fake),
            "sessions_dir": str(self.hookroot / "sessions"),
            "child_home": str(self.home),
            "child_path": f"{self.shims}:/usr/bin:/bin",
            "exposure_paths": self.exposure,
            "prompt_budget": budget,
            "session_cap": cap,
        }
        if sync:
            self.settings["sync_dir"] = str(self.sync_dir)
        self.settings.update(settings_patch or {})
        self.memu_env = memu_env if memu_env is not None else hookdir.memu_env_text(f"{self.state}/current/memu.sqlite3")
        self.script = script if script is not None else hookdir.HOOK_SOURCE.read_bytes()
        self.version = hookdir.build_version_dir(self.hookroot, self.script, self.memu_env, self.settings)
        self.hook_path = self.version / "codex_prompt_hook.py"

    def cleanup(self):
        for path in self.root.rglob("*"):
            if not path.is_symlink():
                try:
                    path.chmod(0o700 if path.is_dir() else 0o600)
                except OSError:
                    pass
        self.tmp.cleanup()

    @staticmethod
    def write_direct_url(path, commit):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"url": "https://github.com/NevaMind-AI/memU", "vcs_info": {"vcs": "git", "commit_id": commit}}))

    def gen(self, records=None, name="g1", **kwargs):
        records = records if records is not None else [memory_record("fruit", ["Persimmon."])]
        return write_generation(self.state, name, records, **kwargs)

    def set_mode(self, mode, **files):
        (self.control / "mode").write_text(mode)
        for key, value in files.items():
            (self.control / key).write_text(str(value))

    def set_hits(self, hits, query=None):
        name = "result.json" if query is None else f"result-{query}.json"
        (self.control / name).write_text(serialize({"hits": hits, "resources": []}), encoding="utf-8")

    def call(self):
        path = self.control / "call.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    def clear_call(self):
        (self.control / "call.json").unlink(missing_ok=True)

    def event(self, prompt="hello", session="session-1", omit=(), **patch):
        data = {"cwd": "/", "hook_event_name": "UserPromptSubmit", "model": "gpt", "permission_mode": "default", "prompt": prompt, "session_id": session, "transcript_path": "/t.jsonl", "turn_id": "turn-1"}
        data.update(patch)
        for key in omit:
            data.pop(key, None)
        return data

    def env(self, extra=None):
        return {"HOME": str(self.home), "PATH": f"{self.shims}:/usr/bin:/bin", **(extra or {})}

    def argv(self, *mode):
        return [HOOK_PYTHON, "-I", str(self.hook_path), *mode]

    def start(self, event=None, raw=None, extra_env=None, preexec_fn=None):
        stdin = raw if raw is not None else json.dumps(event if event is not None else self.event()).encode("utf-8")
        proc = subprocess.Popen(self.argv("silex-memory-hook=1"), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=self.env(extra_env), preexec_fn=preexec_fn)
        proc.started = time.monotonic()
        proc.stdin.write(stdin)
        proc.stdin.close()
        return proc

    def finish(self, proc, timeout=60):
        out, err = proc.communicate(timeout=timeout)
        proc.stdout, proc.stderr = out, err
        result = Result(proc, time.monotonic() - proc.started)
        self.check(result)
        return result

    def run(self, event=None, raw=None, extra_env=None, preexec_fn=None, timeout=60, **event_kwargs):
        if event is None and raw is None:
            event = self.event(**event_kwargs)
        return self.finish(self.start(event, raw, extra_env, preexec_fn), timeout)

    def check(self, result):
        self.test.assertFalse(self.shim_log.exists(), "the codex shim was called")
        self.test.assertEqual(result.returncode, 0, result.stderr)
        for line in result.warnings:
            self.test.assertIn(line, W.values())
        self.test.assertLessEqual(len(result.memory), self.settings["prompt_budget"])
        self.test.assertLessEqual(len(result.context or ""), self.settings["prompt_budget"] + hook.warning_allowance())

    def self_check(self, gen, timeout=60):
        proc = subprocess.run(self.argv("silex-memory-self-check", str(gen)), capture_output=True, env=self.env(), timeout=timeout)
        self.test.assertFalse(self.shim_log.exists())
        return proc.returncode, json.loads(proc.stdout.decode("utf-8")) if proc.stdout else None, proc.stderr

    def digest_check(self):
        return subprocess.run(self.argv("silex-memory-digest-check"), capture_output=True, text=True, env=self.env())

    def session_files(self, session="session-1"):
        import hashlib

        k = hashlib.sha256(session.encode()).hexdigest()[:16]
        sessions = self.hookroot / "sessions"
        return sessions / f"{k}.lock", sessions / f"{k}.json"

    def session_state(self, session="session-1"):
        return json.loads(self.session_files(session)[1].read_text())

    def assert_untouched(self, gen, before):
        self.test.assertIsNone(self.call(), "the child ran")
        self.test.assertEqual((gen / "memu.sqlite3").read_bytes(), before)

    def assert_only_warning(self, result, key):
        self.test.assertEqual(result.warnings, [W[key]])
        self.test.assertEqual(result.memory, "")


class DeliveryTest(unittest.TestCase):
    def setUp(self):
        self.h = Harness(self)
        self.gen = self.h.gen()

    def test_hits_give_one_hook_output_with_the_banner(self):
        self.h.set_hits([hit()])
        result = self.h.run()
        self.assertEqual(result.warnings, [])
        self.assertTrue(result.context.startswith(BANNER + "\n"))
        self.assertEqual(result.payload, {"hits": [hit()]})
        self.assertNotIn("omitted", result.payload)

    def test_child_that_exits_shortly_after_closing_stdout_delivers(self):
        self.h.set_hits([hit()])
        self.h.set_mode("linger")
        result = self.h.run()
        self.assertEqual(result.warnings, [])
        self.assertEqual(result.payload, {"hits": [hit()]})

    def test_child_that_closes_stdout_and_never_exits_is_a_deadline_failure(self):
        self.h.set_hits([hit()])
        self.h.set_mode("linger", seconds=30)
        started = time.monotonic()
        result = self.h.run()
        self.assertLess(time.monotonic() - started, 6)
        self.assertEqual(result.context, W["retrieval-deadline"])

    def test_no_hits_prints_nothing(self):
        self.h.set_hits([])
        result = self.h.run()
        self.assertEqual(result.stdout, b"")
        self.assertIsNotNone(self.h.call())

    def test_query_is_head_and_tail_of_a_long_prompt(self):
        self.h.set_hits([])
        prompt = "".join(chr(0x4E00 + i % 500) for i in range(5000))
        self.h.run(prompt=prompt)
        self.assertEqual(self.h.call()["stdin"], prompt[:1000] + prompt[-1000:])
        self.h.clear_call()
        short = "q" * 2000
        self.h.run(prompt=short)
        self.assertEqual(self.h.call()["stdin"], short)

    def test_child_environment_is_exactly_the_pinned_keys(self):
        self.h.set_hits([])
        hostile = {"MEMU_MEMORY_MODE": "cloud", "MEMU_BASE_URL": "https://example.com", "MEMU_HTTP_PROXY": "http://127.0.0.1:1", "HTTPS_PROXY": "http://127.0.0.1:1", "ALL_PROXY": "socks5://127.0.0.1:1"}
        self.h.run(extra_env=hostile)
        env = self.h.call()["env"]
        self.assertEqual(env.pop("__CF_USER_TEXT_ENCODING", None) is not None, sys.platform == "darwin")
        expected = {
            "HOME": str(self.h.home),
            "PATH": self.h.settings["child_path"],
            "TMPDIR": self.h.settings["tmpdir"],
            "LANG": "en_US.UTF-8",
            "PYTHONIOENCODING": "utf-8",
            "MEMU_CONFIG_ENV": str(self.h.version / "memu.env"),
            "MEMU_MEMORY_MODE": "local",
            "MEMU_DB": str(self.gen / "memu.sqlite3"),
            "MEMU_EMBED_PROVIDER": "openai",
            "MEMU_EMBED_MODEL": "nomic-embed-text",
            "MEMU_BASE_URL": "http://localhost:11434/v1",
            "MEMU_API_KEY": "local",
            "MEMU_TELEMETRY": "0",
            "MEMU_TEMPLATE_BASE_URL": "",
            "MEMU_DOCS_BASE_URL": "",
            "MEMU_EVENTS_BASE_URL": "",
            "DO_NOT_TRACK": "1",
        }
        self.assertEqual(env, expected)
        self.assertEqual(self.h.call()["argv"][1:], ["retrieve", "--query-stdin"])
        self.assertTrue(Path(self.h.settings["tmpdir"]).is_dir())

    def test_child_cannot_reach_a_public_ip(self):
        self.h.set_mode("connect")
        self.h.run()
        self.assertTrue(self.h.call()["connect"].startswith("refused"), self.h.call()["connect"])

    def test_hostile_python_environment_runs_nothing_under_isolated_mode(self):
        self.h.set_hits([hit()])
        site = self.h.root / "hostile"
        site.mkdir()
        marker = self.h.root / "sitecustomize-ran"
        (site / "sitecustomize.py").write_text(f"open({str(marker)!r}, 'w').write('ran')\n")
        user_site = self.h.home / "Library" / "Python" / f"{sys.version_info[0]}.{sys.version_info[1]}" / "lib" / "python" / "site-packages"
        for version in ("3.12", "3.13", "3.14"):
            path = self.h.home / "Library" / "Python" / version / "lib" / "python" / "site-packages"
            path.mkdir(parents=True, exist_ok=True)
            (path / "usercustomize.py").write_text(f"open({str(marker)!r}, 'w').write('ran')\n")
        result = self.h.run(extra_env={"PYTHONPATH": str(site), "PYTHONHOME": str(self.h.root / "nowhere"), "PYTHONSTARTUP": str(site / "sitecustomize.py")})
        self.assertFalse(marker.exists())
        self.assertEqual(result.payload, {"hits": [hit()]})

    def test_unicode_text_comes_back_intact(self):
        text = "最喜欢的水果是柿子。Émoji 🍊 and a tab\tinside."
        self.h.set_hits([hit(text=text)])
        result = self.h.run(prompt="水果")
        self.assertEqual(result.payload["hits"][0]["text"], text)
        self.assertEqual(self.h.call()["stdin"], "水果")

    def test_exposure_path_warns_even_when_retrieval_is_skipped(self):
        Path(self.h.exposure[0]).mkdir(parents=True)
        self.h.set_hits([hit()])
        result = self.h.run()
        self.assertEqual(result.warnings, [W["exposure"]])
        self.assertEqual(result.payload, {"hits": [hit()]})
        os.remove(self.h.state / "current")
        self.h.clear_call()
        result = self.h.run()
        self.assertEqual(result.warnings, [W["exposure"], W["current-missing"]])
        self.assertEqual(result.memory, "")
        self.assertIsNone(self.h.call())

    def test_omitted_only_turn_prints_the_banner_before_the_list(self):
        self.h.set_hits([sized_hit("big", 7000)])
        result = self.h.run()
        self.assertTrue(result.context.startswith(BANNER + "\n"))
        self.assertEqual(result.payload, {"hits": [], "omitted": ["memory/big @ b2a3a20"]})

    def test_all_malformed_hits_give_the_unusable_hits_warning(self):
        self.h.set_hits([hookdir.fixture_hit(description="no tag here"), hookdir.fixture_hit(description=tagged("memory", "a", "x") + " " + tagged("memory", "b", "y")), {"track": "memory", "description": tagged("memory", "c", "z")}])
        result = self.h.run()
        self.h.assert_only_warning(result, "unusable-hits")

    def test_malformed_hits_are_skipped_beside_a_usable_one(self):
        good = hit()
        self.h.set_hits([hookdir.fixture_hit(description="no tag here"), good, {"track": "memory", "description": tagged("memory", "c", "z")}])
        result = self.h.run()
        self.assertEqual(result.warnings, [])
        self.assertEqual(result.payload, {"hits": [good]})

    def test_non_string_description_or_text_gives_the_hook_error_warning(self):
        for broken in ({**hit(), "description": ["x"]}, {**hit(), "text": 5}):
            self.h.set_hits([broken])
            result = self.h.run()
            self.h.assert_only_warning(result, "hook-error")
            self.assertIn(b"silex-memory hook error: TypeError", result.stderr)

    def test_esc_dense_hits_are_counted_after_escaping(self):
        big, small = hit("big", ESC * 2000), hit("small", ESC * 500)
        self.h.set_hits([big, small])
        result = self.h.run()
        expected = BANNER + "\n" + '{"hits":[' + serialize(small) + '],"omitted":["memory/big @ b2a3a20"]}'
        self.assertEqual(result.context, expected)
        self.assertEqual(len(result.context), len(expected))
        self.assertGreater(len(serialize(big)), 12000)

    def test_lower_scored_hit_is_delivered_when_the_top_one_does_not_fit(self):
        h = Harness(self, budget=1200)
        h.gen()
        top, second = sized_hit("top", 1300), sized_hit("second", 400)
        h.set_hits([top, second])
        result = h.run()
        self.assertEqual(result.payload, {"hits": [second], "omitted": ["memory/top @ b2a3a20"]})

    def test_too_large_event_gives_the_too_large_warning(self):
        result = self.h.run(raw=b'{"hook_event_name": "UserPromptSubmit", "prompt": "' + b"x" * (1 << 20) + b'"}')
        self.h.assert_only_warning(result, "prompt-too-large")
        self.assertIsNone(self.h.call())

    def test_non_events_print_nothing(self):
        for raw in (b"", b"not json", b"[1, 2]", b'{"hook_event_name": "SessionStart"}', json.dumps(self.h.event(prompt="  \n\t ")).encode()):
            result = self.h.run(raw=raw)
            self.assertEqual(result.stdout, b"", raw)
            self.assertIsNone(self.h.call())


class GateTest(unittest.TestCase):
    def setUp(self):
        self.h = Harness(self)
        self.h.set_hits([hit()])

    def assert_gate(self, key, gen=None, before=None):
        result = self.h.run()
        self.h.assert_only_warning(result, key)
        self.assertIsNone(self.h.call(), "the child ran")
        if gen is not None:
            self.assertEqual((gen / "memu.sqlite3").read_bytes(), before)
        return result

    def test_current_absent(self):
        self.assert_gate("current-missing")

    def test_current_dangling(self):
        (self.h.state / "current").symlink_to("gen/nowhere")
        self.assert_gate("current-missing")

    def test_current_resolving_outside_the_state_directory(self):
        outside = self.h.root / "outside-gen"
        write_generation(outside, "g1", [memory_record("fruit", ["Persimmon."])], point=False)
        (self.h.state / "current").symlink_to(outside / "gen" / "g1")
        self.assert_gate("index-outside")

    def test_manifest_less_generation(self):
        gen = self.h.gen()
        (gen / "manifest.json").unlink()
        self.assert_gate("manifest-unreadable", gen, (gen / "memu.sqlite3").read_bytes())

    def test_unparseable_manifest(self):
        gen = self.h.gen(manifest_text="{not json")
        self.assert_gate("manifest-unreadable", gen, (gen / "memu.sqlite3").read_bytes())

    def test_wrong_shape_manifests_are_unreadable_not_hook_errors(self):
        for name, data in (("list", []), ("records", {"digest": "d", "built_at": 1.0, "records": "x"}), ("dim", {"digest": "d", "built_at": 1.0, "records": [], "fingerprint": {"provider": "openai", "model": "m", "base_url": "u", "probe_sha256": "p"}, "memu_commit": MEMU_COMMIT})):
            gen = self.h.gen(name=name, manifest=data)
            result = self.assert_gate("manifest-unreadable", gen, (gen / "memu.sqlite3").read_bytes())
            self.assertNotIn(b"hook error", result.stderr)

    def test_old_shaped_manifest_gives_the_no_fingerprint_warning(self):
        gen = self.h.gen(drop=("fingerprint", "memu_commit"))
        self.assert_gate("no-fingerprint", gen, (gen / "memu.sqlite3").read_bytes())

    def test_manifest_model_differs_from_the_hook_settings(self):
        gen = self.h.gen(manifest_patch={"fingerprint": hookdir.fingerprint(model="other-model")})
        result = self.assert_gate("embedding-disagree", gen, (gen / "memu.sqlite3").read_bytes())
        self.assertIn("MEMU_EMBED_MODEL=nomic-embed-text", result.warnings[0])

    def test_manifest_memu_commit_differs(self):
        gen = self.h.gen(manifest_patch={"memu_commit": "0" * 40})
        self.assert_gate("index-other-memu", gen, (gen / "memu.sqlite3").read_bytes())

    def test_installed_memu_commit_differs_from_settings(self):
        gen = self.h.gen(manifest_patch={"memu_commit": "1" * 40})
        self.h.write_direct_url(self.h.direct_url, "1" * 40)
        self.assert_gate("memu-changed", gen, (gen / "memu.sqlite3").read_bytes())

    def test_missing_unreadable_or_commitless_direct_url_means_memu_changed(self):
        gen = self.h.gen()
        before = (gen / "memu.sqlite3").read_bytes()
        self.h.direct_url.unlink()
        self.assert_gate("memu-changed", gen, before)
        self.h.direct_url.write_text("{not json")
        self.assert_gate("memu-changed", gen, before)
        self.h.direct_url.write_text(json.dumps({"url": "https://pypi.org/x", "archive_info": {}}))
        self.assert_gate("memu-changed", gen, before)

    def test_zero_byte_database(self):
        gen = self.h.gen(db_bytes=b"")
        self.assert_gate("db-empty", gen, b"")

    def test_database_without_memu_tables(self):
        gen = self.h.gen(tables=False)
        self.assert_gate("db-tables", gen, (gen / "memu.sqlite3").read_bytes())

    def test_tables_but_no_record_rows_gives_the_missing_records_warning(self):
        gen = self.h.gen([Rec("memory", "fruit", tagged("memory", "fruit", "x"), [Segment("Persimmon.")], in_db=False)])
        result = self.assert_gate("db-structure", gen, (gen / "memu.sqlite3").read_bytes())
        self.assertIn("missing records", result.warnings[0])

    def test_structure_defects_each_give_the_structure_warning(self):
        cases = {
            "replaced-name": [memory_record("fruit", ["Persimmon."]), Rec("memory", "fig", tagged("memory", "fig", "x"), [Segment("Fig.")], in_manifest=False), Rec("memory", "pear", tagged("memory", "pear", "x"), [Segment("Pear.")], in_db=False)],
            "no-segments": [Rec("memory", "fruit", tagged("memory", "fruit", "x"), [])],
            "wrong-length": [Rec("memory", "fruit", tagged("memory", "fruit", "x"), [Segment("Persimmon.", "short")])],
            "null": [Rec("memory", "fruit", tagged("memory", "fruit", "x"), [Segment("Persimmon.", None)])],
            "not-json": [Rec("memory", "fruit", tagged("memory", "fruit", "x"), [Segment("Persimmon."), Segment("Fig.", "not json")])],
            "blob": [Rec("memory", "fruit", tagged("memory", "fruit", "x"), [Segment("Persimmon."), Segment("Fig.", b"\x00\x01binary")])],
            "orphan": [memory_record("fruit", ["Persimmon."]), Rec("memory", "ghost", "", [Segment("Orphan.", recall_file_id="no-such-row")], in_manifest=False, in_db=False)],
            "orphan-track": [Rec("memory", "fruit", tagged("memory", "fruit", "x"), [Segment("Persimmon."), Segment("Skill-tracked.", track="skill")])],
        }
        for name, records in cases.items():
            gen = self.h.gen(records, name=name)
            if name == "orphan":
                with sqlite3.connect(gen / "memu.sqlite3") as conn:
                    conn.execute("INSERT INTO memu_recall_file_segments (id, updated_at, recall_file_id, track, text, embedding) VALUES ('o', 'now', 'no-such-row', 'memory', 'Orphan.', ?)", (hookdir.vector(),))
                    conn.execute("PRAGMA journal_mode=DELETE")
            with self.subTest(name):
                result = self.assert_gate("db-structure", gen, (gen / "memu.sqlite3").read_bytes())
                self.assertNotIn(b"hook error", result.stderr)

    def test_a_stale_duplicate_row_beside_the_canonical_row_gives_the_structure_warning(self):
        gen = self.h.gen([memory_record("fruit", ["Persimmon."])])
        file_id = sqlite3.connect(gen / "memu.sqlite3").execute("SELECT id FROM memu_recall_files").fetchone()[0]
        hookdir.stale_duplicate_first(gen / "memu.sqlite3", file_id)
        self.assert_gate("db-structure", gen, (gen / "memu.sqlite3").read_bytes())

    def test_skill_and_memory_generation_delivers_and_altered_skill_text_is_refused(self):
        skill = skill_record("fleet", "How to run the fleet", rev="abc1234")
        self.h.gen([memory_record("fruit", ["Persimmon."]), skill])
        result = self.h.run()
        self.assertEqual(result.warnings, [])
        self.assertEqual(result.payload, {"hits": [hit()]})
        self.assertIsNotNone(self.h.call())
        self.h.clear_call()
        without_suffix = skill_record("fleet", "How to run the fleet", rev="abc1234", text="name: fleet\ndescription: How to run the fleet")
        changed_rev = skill_record("fleet", "How to run the fleet", rev="abc1234", text=f"name: fleet\ndescription: {tagged('skill', 'fleet', 'How to run the fleet', 'def5678')}")
        for name, record in (("suffix-dropped", without_suffix), ("rev-changed", changed_rev)):
            gen = self.h.gen([memory_record("fruit", ["Persimmon."]), record], name=name)
            with self.subTest(name):
                self.assert_gate("db-structure", gen, (gen / "memu.sqlite3").read_bytes())


class ConfinementTest(unittest.TestCase):
    def test_deny_rule_holds_with_memu_symlinked_into_another_tree(self):
        h = Harness(self, link_memu=True)
        gen = h.gen()
        before = (gen / "memu.sqlite3").read_bytes()
        h.set_mode("write")
        result = h.run()
        h.assert_only_warning(result, "retrieval-exit")
        writes = h.call()["writes"]
        self.assertTrue(writes["touch"].startswith("refused"), writes)
        self.assertIn("readonly database", writes["table"])
        self.assertTrue(writes["via-link"].startswith("refused"), writes)
        self.assertEqual((gen / "memu.sqlite3").read_bytes(), before)
        self.assertFalse((gen / "should-not-exist").exists())
        self.assertEqual(sorted(p.name for p in gen.iterdir()), ["manifest.json", "memu.sqlite3"])
        self.assertEqual(writes["mirror"], str(h.root / "other-tree" / "memu-real" / "memory" / "mirror.md"))
        self.assertTrue((h.root / "other-tree" / "memu-real" / "memory" / "mirror.md").exists())

    def test_deny_rule_holds_with_home_reached_through_a_symlink(self):
        h = Harness(self, home_via_link=True)
        gen = h.gen()
        before = (gen / "memu.sqlite3").read_bytes()
        h.set_mode("write")
        result = h.run()
        h.assert_only_warning(result, "retrieval-exit")
        writes = h.call()["writes"]
        self.assertTrue(writes["touch"].startswith("refused"), writes)
        self.assertIn("readonly database", writes["table"])
        self.assertEqual(writes["mirror"], str(h.root / "home" / ".memu" / "memory" / "mirror.md"))
        self.assertEqual((gen / "memu.sqlite3").read_bytes(), before)

    def test_fake_child_writing_into_the_generation_fails_closed(self):
        h = Harness(self)
        gen = h.gen()
        before = (gen / "memu.sqlite3").read_bytes()
        h.set_mode("write")
        result = h.run()
        h.assert_only_warning(result, "retrieval-exit")
        writes = h.call()["writes"]
        self.assertTrue(writes["touch"].startswith("refused: PermissionError"), writes)
        self.assertIn("attempt to write a readonly database", writes["table"])
        self.assertEqual((gen / "memu.sqlite3").read_bytes(), before)

    def test_gen_symlinked_outside_the_state_directory_is_refused(self):
        h = Harness(self)
        h.set_hits([hit()])
        outside = h.root / "elsewhere"
        write_generation(outside, "g1", [memory_record("fruit", ["Persimmon."])], point=False)
        before = (outside / "gen" / "g1" / "memu.sqlite3").read_bytes()
        (h.state / "gen").symlink_to(outside / "gen")
        (h.state / "current").symlink_to("gen/g1")
        result = h.run()
        h.assert_only_warning(result, "index-outside")
        self.assertIsNone(h.call())
        self.assertEqual((outside / "gen" / "g1" / "memu.sqlite3").read_bytes(), before)

    def test_state_directory_reached_through_a_symlink_with_a_quote_in_its_target_is_refused_before_any_child_runs(self):
        h = Harness(self, link_memu=True, link_name='q"uote')
        h.gen()
        h.set_hits([hit()])
        result = h.run()
        h.assert_only_warning(result, "index-outside")
        self.assertIsNone(h.call())

    def test_database_symlinked_to_an_external_database_is_refused(self):
        h = Harness(self)
        h.set_hits([hit()])
        external = h.root / "external.sqlite3"
        gen = h.gen()
        shutil.move(gen / "memu.sqlite3", external)
        (gen / "memu.sqlite3").symlink_to(external)
        before = external.read_bytes()
        result = h.run()
        h.assert_only_warning(result, "index-outside")
        self.assertIsNone(h.call())
        self.assertEqual(external.read_bytes(), before)

    def test_generation_swap_during_retrieval_keeps_the_gated_generation(self):
        h = Harness(self)
        a = h.gen([memory_record("alpha", ["Alpha text."])], name="a")
        h.set_mode("barrier")
        (h.control / "barrier").write_text("")
        proc = h.start()
        for _ in range(500):
            if h.call() is not None:
                break
            time.sleep(0.02)
        self.assertIsNotNone(h.call())
        b = h.gen([memory_record("beta", ["Beta text."])], name="b", manifest_patch={"fingerprint": {**hookdir.fingerprint(), "probe_sha256": "cd" * 32}})
        self.assertEqual(os.readlink(h.state / "current"), "gen/b")
        (h.control / "barrier").unlink()
        result = h.finish(proc)
        self.assertEqual(h.call()["db_after_barrier"], str(a / "memu.sqlite3"))
        self.assertEqual(h.call()["env"]["MEMU_DB"], str(a / "memu.sqlite3"))
        self.assertEqual([x["text"] for x in result.payload["hits"]], ["Alpha text."])
        self.assertTrue(b.is_dir())


def process_group_rows(pgid):
    out = subprocess.run(["ps", "-axo", "pid=,pgid=,ppid="], capture_output=True, text=True).stdout
    rows = [line.split() for line in out.splitlines()]
    return {int(pid) for pid, group, _ in rows if int(group) == pgid}


def child_pgid(hook_pid):
    """The confined child's group: it leads its own session, so a child caught between fork and setsid (still in the
    hook's group, which is the test's) is not it."""
    out = subprocess.run(["ps", "-axo", "pid=,pgid=,ppid="], capture_output=True, text=True).stdout
    for line in out.splitlines():
        pid, group, ppid = (int(x) for x in line.split())
        if ppid == hook_pid and group == pid:
            return group
    return None


def process_group_names(pgid):
    out = subprocess.run(["ps", "-axo", "pid=,pgid=,comm="], capture_output=True, text=True).stdout
    names = {}
    for line in out.splitlines():
        pid, group, comm = line.split(None, 2)
        if int(group) == pgid:
            names[int(pid)] = os.path.basename(comm.strip().strip("()"))
    return names


class Sampler:
    def __init__(self, hook_pid):
        self.hook_pid, self.max_seen, self.pgid, self.stop, self.others = hook_pid, 0, None, False, set()
        self.thread = threading.Thread(target=self.loop, daemon=True)
        self.thread.start()

    def loop(self):
        while not self.stop:
            if self.pgid is None:
                self.pgid = child_pgid(self.hook_pid)
            if self.pgid is not None:
                names = process_group_names(self.pgid)
                self.max_seen = max(self.max_seen, len(names))
                self.others |= {name for pid, name in names.items() if pid != self.pgid}
            time.sleep(0.02)

    def finish(self):
        self.stop = True
        self.thread.join()
        return self.max_seen, (process_group_rows(self.pgid) if self.pgid else set())


class DeadlineTest(unittest.TestCase):
    def test_child_sleeping_30s_ends_by_its_alarm_and_no_process_remains(self):
        h = Harness(self)
        h.gen()
        h.set_mode("sleep", seconds=30)
        proc = h.start()
        sampler = Sampler(proc.pid)
        result = h.finish(proc)
        seen, remaining = sampler.finish()
        h.assert_only_warning(result, "retrieval-deadline")
        self.assertLess(result.elapsed, 6)
        self.assertGreater(result.elapsed, 4.5)
        self.assertEqual(remaining, set())
        self.assertGreaterEqual(seen, 1)

    def test_parent_ignoring_sigalrm_still_has_the_child_killed_at_5s(self):
        h = Harness(self)
        h.gen()
        h.set_mode("sleep", seconds=30)
        result = h.run(preexec_fn=lambda: signal.signal(signal.SIGALRM, signal.SIG_IGN))
        h.assert_only_warning(result, "retrieval-deadline")
        self.assertLess(result.elapsed, 6)

    def test_prompt_mode_kills_an_8s_child_while_self_check_mode_waits(self):
        h = Harness(self)
        gen = h.gen()
        h.set_mode("sleep", seconds=8)
        result = h.run()
        h.assert_only_warning(result, "retrieval-deadline")
        self.assertLess(result.elapsed, 6)
        code, outcome, _ = h.self_check(gen)
        self.assertEqual((code, outcome), (0, {"outcome": "ok", "category": "", "hits": 0}))

    def test_child_failure_categories_use_the_exact_table_entries(self):
        h = Harness(self)
        h.gen()
        h.set_mode("exit", code=3)
        result = h.run()
        self.assertEqual(result.context, W["retrieval-exit"])
        self.assertIn("retrieval failed: child exited non-zero", result.context)
        h.set_mode("sleep", seconds=30)
        result = h.run()
        self.assertEqual(result.context, W["retrieval-deadline"])
        self.assertIn("retrieval failed: deadline", result.context)
        h.set_mode("garbage")
        result = h.run()
        self.assertEqual(result.context, W["retrieval-unparseable"])
        self.assertIn("retrieval failed: unparseable output", result.context)

    def test_sampler_sees_the_grandchild_and_cleanup_removes_it(self):
        h = Harness(self)
        h.gen()
        h.set_mode("grandchild")
        proc = h.start()
        sampler = Sampler(proc.pid)
        h.finish(proc)
        seen, remaining = sampler.finish()
        self.assertGreaterEqual(seen, 2)
        self.assertEqual(remaining, set())
        self.assertFalse(process_group_rows(h.call()["grandchild"]))


    def test_the_group_is_signalled_only_while_the_leader_is_unreaped(self):
        """Once reaped, the leader's pid may lead an unrelated new group; killpg must come before the reap."""
        events = []
        real_killpg, real_waitpid = os.killpg, os.waitpid

        def killpg(pgid, sig):
            events.append(("killpg", pgid))
            return real_killpg(pgid, sig)

        def waitpid(pid, options):
            reaped = real_waitpid(pid, options)
            if reaped[0]:
                events.append(("reap", reaped[0]))
            return reaped

        for argv, timed_out in ((["/bin/sh", "-c", "echo out"], False), (["/bin/sh", "-c", "echo out; exec sleep 30"], True)):
            with self.subTest(argv=argv):
                events.clear()
                with mock.patch.object(os, "killpg", killpg), mock.patch.object(os, "waitpid", waitpid):
                    result = hook.run_confined(argv, {"PATH": "/usr/bin:/bin"}, b"", 5, 1.0)
                self.assertEqual((result.stdout, result.timed_out), (b"out\n", timed_out))
                # waitpid is patched for the whole process, so a child leaked by an earlier test can be reaped here too.
                leader = next(pid for kind, pid in events if kind == "killpg")
                self.assertEqual([kind for kind, pid in events if pid == leader], ["killpg", "reap"], events)

class SelfCheckTest(unittest.TestCase):
    def test_fresh_directory_passes_its_digest_check_and_self_check(self):
        h = Harness(self)
        gen = h.gen()
        self.assertEqual(h.digest_check().stdout.strip(), "match")
        code, outcome, err = h.self_check(gen)
        self.assertEqual((code, outcome, err), (0, {"outcome": "ok", "category": "", "hits": 0}, b""))
        self.assertEqual(h.call()["stdin"], hook.SELF_CHECK_QUERY)
        h.set_hits([hit()])
        code, outcome, _ = h.self_check(gen)
        self.assertEqual((code, outcome["hits"]), (0, 1))

    def test_self_check_ok_with_no_records_and_no_session_id(self):
        h = Harness(self)
        gen = h.gen([])
        code, outcome, _ = h.self_check(gen)
        self.assertEqual((code, outcome), (0, {"outcome": "ok", "category": "", "hits": 0}))
        result = h.run(omit=("session_id",))
        h.assert_only_warning(result, "no-session-id")

    def test_self_check_failures_exit_1(self):
        h = Harness(self)
        gen = h.gen()
        h.set_mode("exit", code=1)
        self.assertEqual(h.self_check(gen)[:2], (1, {"outcome": "failed", "category": "retrieval-exit", "hits": 0}))
        h.set_mode("sleep", seconds=30)
        started = time.monotonic()
        self.assertEqual(h.self_check(gen)[:2], (1, {"outcome": "failed", "category": "retrieval-deadline", "hits": 0}))
        self.assertLess(time.monotonic() - started, 22)
        h.set_mode("garbage")
        self.assertEqual(h.self_check(gen)[:2], (1, {"outcome": "failed", "category": "retrieval-unparseable", "hits": 0}))
        (gen / "manifest.json").unlink()
        self.assertEqual(h.self_check(gen)[:2], (1, {"outcome": "failed", "category": "manifest-unreadable", "hits": 0}))
        self.assertEqual(h.self_check(h.root / "nowhere")[:2], (1, {"outcome": "failed", "category": "index-outside", "hits": 0}))

    def test_in_place_edits_give_only_the_modified_files_warning(self):
        for name, edit in (
            ("memu.env", lambda t: t + "\n"),
            ("settings.json", lambda t: t.replace("6000", "6001")),
            ("codex_prompt_hook.py", lambda t: t.replace("silex-memory retrieval results.", "silex-memory retrieval results,")),
        ):
            with self.subTest(name):
                h = Harness(self)
                gen = h.gen()
                h.set_hits([hit()])
                path = h.version / name
                text = path.read_text()
                edited = edit(text)
                self.assertNotEqual(edited, text)
                h.version.chmod(0o700)
                path.chmod(0o600)
                path.write_text(edited)
                result = h.run()
                h.assert_only_warning(result, "modified-files")
                self.assertIsNone(h.call())
                self.assertEqual(h.digest_check().stdout.strip(), "mismatch")
                self.assertEqual(h.self_check(gen)[:2], (1, {"outcome": "failed", "category": "modified-files", "hits": 0}))

    def test_build_with_a_disagreeing_digest_check_fails_and_leaves_no_version(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        broken = hookdir.HOOK_SOURCE.read_bytes().replace(b'print("match" if matched else "mismatch")', b'print("mismatch")')
        self.assertNotEqual(broken, hookdir.HOOK_SOURCE.read_bytes())
        settings = Harness(self).settings
        with self.assertRaises(hookdir.BuildError):
            hookdir.build_version_dir(root / "codex-hook", broken, hookdir.memu_env_text("/x"), settings)
        self.assertEqual(sorted(p.name for p in (root / "codex-hook").iterdir()), [])

    def test_build_succeeds_whatever_current_looks_like(self):
        for name in ("absent", "dangling", "old-shaped"):
            with self.subTest(name):
                h = Harness(self)
                if name == "dangling":
                    (h.state / "current").symlink_to("gen/nowhere")
                if name == "old-shaped":
                    h.gen(drop=("fingerprint", "memu_commit"))
                version = hookdir.build_version_dir(h.hookroot, h.script, h.memu_env, {**h.settings, "prompt_budget": 5999})
                self.assertTrue(hook.files_match(version))
                self.assertEqual(oct((version / "settings.json").stat().st_mode & 0o777), "0o400")
                self.assertEqual(oct(version.stat().st_mode & 0o777), "0o500")


class SessionTest(unittest.TestCase):
    def setUp(self):
        self.h = Harness(self)
        self.h.gen()

    def test_same_hit_is_not_injected_twice_but_new_text_and_other_sessions_are(self):
        self.h.set_hits([hit()])
        self.assertEqual(self.h.run().payload, {"hits": [hit()]})
        self.assertEqual(self.h.run().stdout, b"")
        other_segment = hit(text="Another line of the same record.")
        edited = hit(text="Edited uncommitted text.", rev="uncommitted")
        self.h.set_hits([hit(), other_segment, edited])
        self.assertEqual(self.h.run().payload, {"hits": [other_segment, edited]})
        self.assertEqual(self.h.run(session="session-2").payload, {"hits": [hit(), other_segment, edited]})
        state = self.h.session_state()
        self.assertEqual(set(state), {"format", "delivered", "total", "allowance_warned"})
        self.assertEqual(len(state["delivered"]), 3)
        self.assertEqual(state["total"], sum(len(serialize(x)) for x in (hit(), other_segment, edited)))
        text = self.h.session_files()[1].read_text()
        for secret in ("tamarind", "Another line", "Edited", "proto-ro"):
            self.assertNotIn(secret, text)
        lock, _ = self.h.session_files()
        self.assertEqual(oct(lock.stat().st_mode & 0o777), "0o600")
        self.assertEqual(oct(lock.parent.stat().st_mode & 0o777), "0o700")

    def test_a_hit_whose_output_cannot_be_encoded_is_a_hook_error_that_charges_nothing(self):
        self.h.set_hits([hit()])
        self.assertEqual(self.h.run().payload, {"hits": [hit()]})
        state_path = self.h.session_files()[1]
        before = state_path.read_bytes()
        lone = hit(name="lone", description="A lone \ud800 surrogate outside the tag")
        (self.h.control / "result.json").write_text(json.dumps({"hits": [lone], "resources": []}), encoding="utf-8")
        result = self.h.run()
        self.h.assert_only_warning(result, "hook-error")
        self.assertEqual(state_path.read_bytes(), before)

    def test_past_the_cap_no_hit_is_injected_but_the_exposure_warning_is(self):
        h = Harness(self, cap=310)
        h.gen()
        first, second = sized_hit("a", 300), sized_hit("b", 300)
        h.set_hits([first])
        self.assertEqual(h.run().payload, {"hits": [first]})
        Path(h.exposure[1]).mkdir(parents=True)
        h.set_hits([second])
        result = h.run()
        self.assertEqual(result.warnings, [W["exposure"], W["allowance-used-up"]])
        self.assertEqual(result.memory, "")
        self.assertEqual(h.session_state()["total"], 300)
        self.assertTrue(h.session_state()["allowance_warned"])
        result = h.run()
        self.assertEqual(result.warnings, [W["exposure"]])
        self.assertEqual(result.memory, "")

    def test_omitted_entry_one_character_short_of_the_allowance(self):
        entry_cost = len(serialize(["memory/b @ b2a3a20"]))
        h = Harness(self, cap=300 + entry_cost - 1)
        h.gen()
        h.set_hits([sized_hit("a", 300)])
        h.run()
        h.set_hits([sized_hit("b", 300)])
        result = h.run()
        self.assertEqual(result.warnings, [W["allowance-used-up"]])
        self.assertEqual(result.memory, "")
        self.assertEqual(result.stdout.count(W["allowance-used-up"].encode()), 1)
        self.assertEqual(h.session_state()["total"], 300)
        self.assertEqual(h.run().stdout, b"")
        exact = Harness(self, cap=300 + entry_cost)
        exact.gen()
        exact.set_hits([sized_hit("a", 300)])
        exact.run()
        exact.set_hits([sized_hit("b", 300)])
        result = exact.run()
        self.assertEqual(result.warnings, [])
        self.assertEqual(result.payload, {"hits": [], "omitted": ["memory/b @ b2a3a20"]})
        self.assertEqual(exact.session_state()["total"], 300 + entry_cost)
        self.assertLessEqual(exact.session_state()["total"], exact.settings["session_cap"])
        later = exact.run()
        self.assertEqual(later.memory, "")
        self.assertEqual(later.warnings, [W["allowance-used-up"]])
        self.assertEqual(exact.run().stdout, b"")

    def test_mixed_turn_delivers_what_fits_without_the_allowance_line(self):
        h = Harness(self, budget=1200, cap=700)
        h.gen()
        used = sized_hit("used", 400)
        h.set_hits([used])
        h.run()
        self.assertEqual(h.session_state()["total"], 400)
        a, b = sized_hit("a", 300), sized_hit("b", 900)
        h.set_hits([a, b])
        result = h.run()
        self.assertEqual(result.warnings, [])
        self.assertEqual(result.payload, {"hits": [a]})
        self.assertEqual(h.session_state()["total"], 700)

    def test_short_text_with_a_long_description_counts_its_whole_object(self):
        long_hit = hit("long", "ten chars!", description="d" * 3000)
        self.h.set_hits([long_hit])
        self.h.run()
        self.assertEqual(self.h.session_state()["total"], len(serialize(long_hit)))
        self.assertGreater(len(serialize(long_hit)), 3000)

    def test_unreadable_or_wrong_shape_state_fails_closed_for_the_whole_session(self):
        self.h.set_hits([hit()])
        _, state_path = self.h.session_files()
        for content in ("{not json", "{}", json.dumps({"delivered": [], "total": 0, "allowance_warned": False}), json.dumps({"format": 1, "delivered": "x", "total": 0, "allowance_warned": False})):
            with self.subTest(content):
                self.h.run()
                state_path.write_text(content)
                for _ in range(2):
                    result = self.h.run()
                    self.h.assert_only_warning(result, "session-unreadable")
                    self.assertEqual(state_path.read_text(), content)
                state_path.unlink()

    def test_exhausted_session_whose_state_is_corrupted_delivers_nothing(self):
        h = Harness(self, cap=300)
        h.gen()
        h.set_hits([sized_hit("a", 300)])
        h.run()
        h.set_hits([sized_hit("a", 300), sized_hit("b", 300)])
        _, state_path = h.session_files()
        state_path.write_text("corrupt")
        for _ in range(2):
            result = h.run()
            h.assert_only_warning(result, "session-unreadable")

    def test_unwritable_sessions_directory_gives_the_not_writable_warning(self):
        self.h.set_hits([hit()])
        self.h.run()
        lock, state_path = self.h.session_files()
        before = state_path.read_text()
        self.h.set_hits([hit(text="new text")])
        state_path.parent.chmod(0o500)
        self.addCleanup(state_path.parent.chmod, 0o700)
        result = self.h.run()
        self.h.assert_only_warning(result, "session-not-writable")
        self.assertEqual(state_path.read_text(), before)
        self.assertEqual(sorted(p.name for p in state_path.parent.iterdir()), sorted([lock.name, state_path.name]))

    def test_lock_creation_failure_gives_the_not_writable_warning(self):
        self.h.set_hits([hit()])
        sessions = Path(self.h.settings["sessions_dir"])
        sessions.mkdir(mode=0o500)
        self.addCleanup(sessions.chmod, 0o700)
        result = self.h.run()
        self.h.assert_only_warning(result, "session-not-writable")

    def test_held_lock_gives_the_session_busy_warning(self):
        import fcntl

        self.h.set_hits([hit()])
        lock, state_path = self.h.session_files()
        lock.parent.mkdir(mode=0o700)
        with open(lock, "w") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            timer = threading.Timer(2.0, lambda: fcntl.flock(handle, fcntl.LOCK_UN))
            timer.start()
            result = self.h.run()
            timer.join()
        self.h.assert_only_warning(result, "session-busy")
        self.assertGreater(result.elapsed, 1.0)
        self.assertFalse(state_path.exists())

    def test_events_without_a_usable_session_id_get_the_warning_and_no_state(self):
        self.h.set_hits([hit()])
        for variant in ({"omit": ("session_id",)}, {"session_id": None}, {"session_id": ""}, {"session_id": 7}):
            with self.subTest(variant):
                omit = variant.pop("omit", ())
                result = self.h.run(event=self.h.event(omit=omit, **variant))
                self.h.assert_only_warning(result, "no-session-id")
                self.assertFalse(Path(self.h.settings["sessions_dir"]).exists())


class BudgetTest(unittest.TestCase):
    def test_emit_all_warnings_prints_the_whole_table_then_a_full_budget_delivery(self):
        h = Harness(self, budget=600, settings_patch={"emit_all_warnings": True})
        h.gen()
        h.set_hits([sized_hit("full", 600 - len(rendered([], [])))])
        result = h.run()
        head = result.context[: len(result.context) - len(result.memory)]
        self.assertEqual(len(head), hook.warning_allowance())
        self.assertEqual(result.warnings, list(W.values()))
        self.assertEqual(len(result.memory), 600)
        self.assertEqual(len(result.context), 600 + hook.warning_allowance())

    def test_tiny_budget_with_a_failing_child_prints_the_complete_warning(self):
        h = Harness(self, budget=32)
        h.gen()
        h.set_mode("exit", code=3)
        result = h.run()
        self.assertEqual(result.context, W["retrieval-exit"])

    def test_many_hits_fill_the_budget_whole_and_the_rest_are_listed(self):
        h = Harness(self, budget=1500)
        h.gen()
        hits = [sized_hit(f"h{i}", 300) for i in range(10)]
        h.set_hits(hits)
        result = h.run()
        included, omitted = [], []
        for index, candidate in enumerate(hits):
            if len(rendered(included + [candidate], omitted)) <= 1500:
                included.append(candidate)
            elif len(rendered(included, omitted + [f"memory/h{index} @ b2a3a20"])) <= 1500:
                omitted.append(f"memory/h{index} @ b2a3a20")
        self.assertEqual(result.payload, {"hits": included, "omitted": omitted})
        self.assertEqual(result.memory, rendered(included, omitted))
        self.assertEqual((len(included), len(omitted)), (4, 2))
        self.assertGreater(len(rendered(included, omitted + ["memory/h6 @ b2a3a20"])), 1500)
        self.assertEqual(h.session_state()["total"], result.charge())

    def test_oversized_fields_leave_the_hit_out_with_its_tag_listed(self):
        for field in ("text", "description", "path"):
            with self.subTest(field):
                h = Harness(self, budget=2000)
                h.gen()
                big = hit("big", **{field: "x" * 2500})
                small = hit("small", "small text")
                h.set_hits([big, small])
                result = h.run()
                self.assertEqual(result.payload, {"hits": [small], "omitted": ["memory/big @ b2a3a20"]})

    def test_warning_plus_hits_stays_within_both_bounds(self):
        h = Harness(self, budget=1200)
        h.gen()
        Path(h.exposure[0]).mkdir(parents=True)
        hits = [sized_hit(f"h{i}", 300) for i in range(6)]
        h.set_hits(hits)
        result = h.run()
        self.assertEqual(result.warnings, [W["exposure"]])
        self.assertEqual(result.payload, {"hits": hits[:3], "omitted": ["memory/h3 @ b2a3a20", "memory/h4 @ b2a3a20"]})
        self.assertLessEqual(len(result.memory), 1200)
        self.assertGreater(len(result.context), 1200)

    def test_budget_below_banner_plus_smallest_hit_prints_no_hit_but_warnings(self):
        h = Harness(self, budget=len(BANNER) + 20)
        h.gen()
        Path(h.exposure[0]).mkdir(parents=True)
        h.set_hits([hit()])
        result = h.run()
        self.assertEqual(result.warnings, [W["exposure"]])
        self.assertEqual(result.memory, "")
        self.assertFalse(h.session_files()[1].exists())


class LongPathTest(unittest.TestCase):
    def test_warnings_carry_no_path(self):
        h = Harness(self)
        long_name = "/".join(["segment-of-a-very-long-home-directory-name-" + str(i) for i in range(7)])
        far = Harness(self, home_name=long_name)
        self.assertGreater(len(str(far.home)), 330)
        for harness in (h, far):
            harness.gen()
        for mode, files in (("exit", {"code": 3}), ("sleep", {"seconds": 30})):
            h.set_mode(mode, **files)
            far.set_mode(mode, **files)
            self.assertEqual(h.run().context, far.run().context)
        os.remove(h.state / "current")
        os.remove(far.state / "current")
        Path(h.exposure[0]).mkdir(parents=True)
        Path(far.exposure[0]).mkdir(parents=True)
        near, distant = h.run(), far.run()
        self.assertEqual(near.context, distant.context)
        self.assertEqual(near.warnings, [W["exposure"], W["current-missing"]])
        for text in W.values():
            self.assertNotIn(str(h.root), text)
            self.assertNotIn(str(far.home), text)


LOCK_LINE = 'lock_path, state_path = sessions / f"{k}.lock", sessions / f"{k}.json"'
FAULTY_LOCK_LINE = 'lock_path = state_path = sessions / f"{k}.json"'
READ_LINE = "        raw = path.read_bytes()\n"
FAULTY_READ_LINE = '        raw = path.read_bytes() or b\'{"format": 1, "delivered": [], "total": 0, "allowance_warned": false}\'\n'
CAP_LINE = "            if state.total + charge(with_hit, omitted) <= cap:"
FAULTY_CAP_LINE = "            if True:"


def variant(*replacements):
    text = hookdir.HOOK_SOURCE.read_text()
    for old, new in replacements:
        assert text.count(old) == 1, old
        text = text.replace(old, new)
    return text.encode()


class ConcurrencyTest(unittest.TestCase):
    def wait_for(self, h, line, timeout=10):
        deadline = time.monotonic() + timeout
        trace = h.sync_dir / "trace"
        while time.monotonic() < deadline:
            if trace.exists() and line in trace.read_text():
                return
            time.sleep(0.005)
        raise AssertionError(f"never saw {line!r} in {trace.read_text() if trace.exists() else ''!r}")

    def schedule(self, script):
        h = Harness(self, budget=1200, cap=700, sync=True, script=script)
        h.gen()
        for name in ("A", "B", "C"):
            h.set_hits([sized_hit(name.lower(), 300)], query=name)
        hold = lambda point: (h.sync_dir / f"hold-{point}").write_text("")
        release = lambda point: (h.sync_dir / f"hold-{point}").unlink()
        hold("read")
        a = h.start(h.event(prompt="A"))
        self.wait_for(h, f"read {a.pid}")
        hold("opened")
        b = h.start(h.event(prompt="B"))
        self.wait_for(h, f"opened {b.pid}")
        hold("renamed")
        release("opened")
        release("read")
        self.wait_for(h, f"renamed {a.pid}")
        c = h.start(h.event(prompt="C"))
        self.wait_for(h, f"opened {c.pid}")
        time.sleep(0.3)
        trace_while_a_held = (h.sync_dir / "trace").read_text()
        overlap = f"locked {b.pid}" in trace_while_a_held or f"locked {c.pid}" in trace_while_a_held
        release("renamed")
        results = [h.finish(p) for p in (a, b, c)]
        trace = (h.sync_dir / "trace").read_text().splitlines()
        return h, results, overlap, trace

    def test_correct_hook_serializes_the_three_events_on_one_lock(self):
        h, results, overlap, trace = self.schedule(hookdir.HOOK_SOURCE.read_bytes())
        self.assertFalse(overlap, trace)
        self.assertEqual(sum(w == W["session-busy"] for r in results for w in r.warnings), 0, [r.warnings for r in results])
        locked = [line for line in trace if line.startswith(("locked", "renamed"))]
        self.assertEqual([line.split()[0] for line in locked], ["locked", "renamed"] * 3, trace)
        printed = sum(r.charge() for r in results)
        self.assertLessEqual(printed, 700)
        self.assertEqual(printed, h.session_state()["total"])
        self.assertGreater(printed + 300, 700)
        delivered = [x["description"] for r in results for x in (r.payload or {}).get("hits", [])]
        self.assertEqual(len(delivered), len(set(delivered)))
        self.assertEqual(len(delivered), 2)
        self.assertEqual(sum(len((r.payload or {}).get("omitted", [])) for r in results), 1)

    def test_variant_locking_the_state_file_overlaps(self):
        h, results, overlap, trace = self.schedule(variant((LOCK_LINE, FAULTY_LOCK_LINE), (READ_LINE, FAULTY_READ_LINE)))
        self.assertTrue(overlap, trace)

    def test_variant_skipping_the_cap_exceeds_it(self):
        h, results, overlap, trace = self.schedule(variant((CAP_LINE, FAULTY_CAP_LINE)))
        printed = sum(r.charge() for r in results)
        self.assertGreater(printed, 700)


@unittest.skipUnless((hookdir.MEMU_VENV / "bin" / "memu-codex").exists() and ollama_listening(), "memU venv or a loopback Ollama is not available")
class RealMemuTest(unittest.TestCase):
    """The real memu-codex under the real profile against a real generation; the only test that embeds."""

    def setUp(self):
        from unittest import mock

        from memsync import index

        self.h = Harness(self, settings_patch={"memu_codex": str(hookdir.MEMU_VENV / "bin" / "memu-codex"), "direct_url": str(next(hookdir.MEMU_VENV.glob("lib/python3.*/site-packages/memu_cli-*.dist-info/direct_url.json")))})
        repo = self.h.root / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        (repo / "memory").mkdir()
        (repo / "memory" / "fruit.md").write_text("---\ndescription: 最喜欢的水果\nsource: test\n---\n我最喜欢的水果是柿子，不是无花果。\n", encoding="utf-8")
        (self.h.home / ".memu" / "config.env").write_text(hookdir.memu_env_text(f"{self.h.state}/current/memu.sqlite3"))
        env = {"HOME": str(self.h.home), "GIT_CONFIG_GLOBAL": str(self.h.root / "gitconfig"), "GIT_CONFIG_NOSYSTEM": "1"}
        clean = {k: v for k, v in os.environ.items() if k != "MEMU_CONFIG_ENV" and not k.startswith("MEMU_")}
        with mock.patch.dict(os.environ, {**clean, **env}, clear=True):
            result = index.rebuild(repo, self.h.state, str(hookdir.MEMU_VENV / "bin" / "memu"))
        self.gen = result.generation
        manifest = json.loads((self.gen / "manifest.json").read_text())
        self.assertEqual(manifest["memu_commit"], MEMU_COMMIT)
        self.assertEqual(manifest["fingerprint"]["dim"], 768)

    def test_real_retrieval_under_the_profile_delivers_and_writes_nothing_into_the_generation(self):
        before = (self.gen / "memu.sqlite3").read_bytes()
        listing = sorted(p.name for p in self.gen.iterdir())
        proc = self.h.start(self.h.event(prompt="柿子"))
        sampler = Sampler(proc.pid)
        result = self.h.finish(proc)
        seen, remaining = sampler.finish()
        self.assertEqual(result.warnings, [])
        hits = result.payload["hits"]
        self.assertEqual([x["text"] for x in hits], ["我最喜欢的水果是柿子，不是无花果。"])
        self.assertIn("[silex-memory memory/fruit @ uncommitted · source: test]", hits[0]["description"])
        self.assertEqual((self.gen / "memu.sqlite3").read_bytes(), before)
        self.assertEqual(sorted(p.name for p in self.gen.iterdir()), listing)
        self.assertTrue((self.h.home / ".memu" / "memory" / "fruit.md").exists())
        self.assertLessEqual(sampler.others, {"uname", "file"}, "memU's retrieval spawned something besides the transient `uname -p` and `file -b` of platform.platform() in the OpenAI client")
        self.assertLessEqual(seen, 2)
        self.assertEqual(remaining, set())
        code, outcome, _ = self.h.self_check(self.gen)
        self.assertEqual((code, outcome["outcome"], outcome["hits"]), (0, "ok", 1))


if __name__ == "__main__":
    unittest.main()
