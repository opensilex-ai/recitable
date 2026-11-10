"""T3: the real memU under the real hook can reach only loopback, follows no redirect off it, writes nothing into the
generation, and keeps a Chinese record intact. Needs memU's venv and a local Ollama; skipped without them.

The index is built by the real memU through a loopback fake endpoint that forwards to Ollama, so every embedding request
is logged. Control legs show the fake, a recording proxy and a redirect target each receive the query when nothing
confines the client; the treatments run the same client through the hook."""

import json
import os
import socket
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

import fake_embed
import hookdir
from hookdir import MEMU_COMMIT, hook
from test_codex_hook import Harness, Sampler

ROOT = Path(__file__).resolve().parents[1]
PROXY = ROOT / "probes" / "recording_proxy.py"
MEMU_CODEX = hookdir.MEMU_VENV / "bin" / "memu-codex"
OLLAMA = "http://localhost:11434/v1"
QUERY = "sandboxquery7731"
CHINESE = "我最喜欢的水果是柿子，不是无花果。"


def ollama_listening():
    try:
        with socket.create_connection(("127.0.0.1", 11434), timeout=0.5):
            return True
    except OSError:
        return False


def requests_mentioning(control: Path, text: str) -> list[dict]:
    return [r for r in fake_embed.requests(control) if text in r["body"]]


@unittest.skipUnless(MEMU_CODEX.exists() and ollama_listening(), "needs memU's venv and a local Ollama")
class RealMemuOutboundTest(unittest.TestCase):
    def setUp(self):
        self.tmp_control = None
        self.first = Path(os.path.realpath(__import__("tempfile").mkdtemp())) / "first"
        self.second = self.first.parent / "second"
        self.addCleanup(lambda: __import__("shutil").rmtree(self.first.parent, ignore_errors=True))
        self.first_server = fake_embed.serve(self.first)
        self.second_server = fake_embed.serve(self.second)
        self.addCleanup(self.first_server.shutdown)
        self.addCleanup(self.second_server.shutdown)
        for control in (self.first, self.second):
            (control / "forward").write_text(OLLAMA)
        self.endpoint = fake_embed.base_url(self.first)
        self.h = Harness(
            self,
            memu_env=hookdir.memu_env_text("", base_url=self.endpoint),
            settings_patch={"memu_codex": str(MEMU_CODEX), "direct_url": str(next(hookdir.MEMU_VENV.glob("lib/python3.*/site-packages/memu_cli-*.dist-info/direct_url.json")))},
        )
        self.h.memu_env = hookdir.memu_env_text(f"{self.h.state}/current/memu.sqlite3", base_url=self.endpoint)
        self.h.version = hookdir.build_version_dir(self.h.hookroot, self.h.script, self.h.memu_env, self.h.settings)
        self.h.hook_path = self.h.version / "codex_prompt_hook.py"
        from memsync import index

        repo = self.h.root / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        (repo / "memory").mkdir()
        (repo / "memory" / "fruit.md").write_text(f"---\ndescription: 最喜欢的水果\nsource: test\n---\n{CHINESE}\n", encoding="utf-8")
        (repo / "memory" / "sandbox.md").write_text(f"---\ndescription: Sandbox word\nsource: test\n---\nThe sandbox test word is {QUERY} tamarind.\n", encoding="utf-8")
        (self.h.home / ".memu" / "config.env").write_text(self.h.memu_env)
        clean = {k: v for k, v in os.environ.items() if k != "MEMU_CONFIG_ENV" and not k.startswith("MEMU_")}
        with mock.patch.dict(os.environ, {**clean, "HOME": str(self.h.home), "GIT_CONFIG_GLOBAL": str(self.h.root / "gitconfig"), "GIT_CONFIG_NOSYSTEM": "1"}, clear=True):
            self.gen = index.rebuild(repo, self.h.state, str(hookdir.MEMU_VENV / "bin" / "memu")).generation
        self.assertEqual(json.loads((self.gen / "manifest.json").read_text())["memu_commit"], MEMU_COMMIT)
        self.assertTrue(requests_mentioning(self.first, QUERY), "the build embedded the record through the first fake")
        (self.first / "requests.log").unlink()

    def direct_env(self, **extra):
        env = {"HOME": str(self.h.home), "PATH": "/usr/bin:/bin", "MEMU_CONFIG_ENV": str(self.h.version / "memu.env"), "MEMU_DB": str(self.gen / "memu.sqlite3"), "LANG": "en_US.UTF-8", "PYTHONIOENCODING": "utf-8"}
        env.update(extra)
        return env

    def retrieve_directly(self, **extra):
        return subprocess.run([str(MEMU_CODEX), "retrieve", "--query-stdin"], input=QUERY.encode(), env=self.direct_env(**extra), capture_output=True, timeout=120)

    def start_proxy(self):
        log, port_file = self.h.root / "proxy.log", self.h.root / "proxy.port"
        proc = subprocess.Popen([sys.executable, str(PROXY), str(log), str(port_file)])
        self.addCleanup(proc.kill)
        for _ in range(100):
            if port_file.exists() and port_file.read_text():
                break
            time.sleep(0.05)
        return f"http://127.0.0.1:{port_file.read_text()}", log

    def redirect_to(self, target: str, status: int):
        (self.first / "mode").write_text("redirect")
        (self.first / "status").write_text(str(status))
        (self.first / "redirect").write_text(target)

    def test_control_the_fake_endpoint_logs_the_query_and_a_hit_comes_back(self):
        result = self.h.run(event=self.h.event(prompt=QUERY))
        self.assertEqual(result.warnings, [])
        self.assertIn(QUERY, result.payload["hits"][0]["text"])
        logged = requests_mentioning(self.first, QUERY)
        self.assertEqual(len(logged), 1)
        self.assertEqual(logged[0]["path"], "/v1/embeddings")

    def test_control_a_direct_run_with_memu_http_proxy_reaches_the_proxy(self):
        proxy, log = self.start_proxy()
        proc = self.retrieve_directly(MEMU_HTTP_PROXY=proxy)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("127.0.0.1", log.read_text())
        self.assertEqual(requests_mentioning(self.first, QUERY), [], "the proxy refused it before the endpoint")

    def test_treatment_memu_http_proxy_in_the_hook_environment_never_reaches_the_proxy(self):
        proxy, log = self.start_proxy()
        result = self.h.run(event=self.h.event(prompt=QUERY), extra_env={"MEMU_HTTP_PROXY": proxy, "HTTPS_PROXY": proxy, "ALL_PROXY": proxy})
        self.assertEqual(result.warnings, [])
        self.assertIn(QUERY, result.payload["hits"][0]["text"])
        self.assertFalse(log.exists() and log.read_text(), "the proxy recorded a request")
        self.assertEqual(len(requests_mentioning(self.first, QUERY)), 1)

    def test_control_unsandboxed_client_follows_307_and_308_to_a_second_loopback_fake(self):
        for status in (307, 308):
            with self.subTest(status=status):
                self.redirect_to(fake_embed.base_url(self.second) + "/embeddings", status)
                proc = self.retrieve_directly()
                self.assertEqual(proc.returncode, 0, proc.stderr.decode())
                self.assertIn(QUERY, proc.stdout.decode("utf-8"))
                self.assertTrue(requests_mentioning(self.second, QUERY), f"the second fake did not receive the query after a {status}")
                (self.second / "requests.log").unlink()

    def test_treatment_redirect_to_a_public_ip_is_refused_under_the_hook(self):
        for status in (307, 308):
            with self.subTest(status=status):
                (self.first / "requests.log").unlink(missing_ok=True)
                self.redirect_to("https://1.1.1.1/v1/embeddings", status)
                before = (self.gen / "memu.sqlite3").read_bytes()
                started = time.monotonic()
                result = self.h.run(event=self.h.event(prompt=QUERY))
                self.assertEqual(result.memory, "")
                self.assertEqual(result.warnings, [hook.WARNINGS["retrieval-exit"]])
                self.assertLess(time.monotonic() - started, 7)
                attempts = len(requests_mentioning(self.first, QUERY))
                self.assertGreaterEqual(attempts, 1, "the client did reach the first fake")
                print(f"\nredirect {status} to a public IP under the hook: refused, {attempts} attempts at the first fake (the client retries a connection error)")
                self.assertEqual((self.gen / "memu.sqlite3").read_bytes(), before)

    def test_chinese_record_intact_mirrors_under_the_temporary_home_only_and_the_generation_unchanged(self):
        before = (self.gen / "memu.sqlite3").read_bytes()
        listing = sorted(p.name for p in self.gen.iterdir())
        proc = self.h.start(self.h.event(prompt="柿子"))
        sampler = Sampler(proc.pid)
        result = self.h.finish(proc)
        _, remaining = sampler.finish()
        self.assertEqual(result.warnings, [])
        texts = [x["text"] for x in result.payload["hits"]]
        self.assertIn(CHINESE, texts)
        self.assertEqual((self.gen / "memu.sqlite3").read_bytes(), before)
        self.assertEqual(sorted(p.name for p in self.gen.iterdir()), listing)
        mirrors = sorted(p.name for p in (self.h.home / ".memu" / "memory").iterdir())
        self.assertIn("fruit.md", mirrors)
        self.assertEqual(remaining, set())
        self.assertFalse((Path.home() / ".memu" / "memory" / "sandbox.md").exists(), "a mirror landed under the real home")


if __name__ == "__main__":
    unittest.main()
