"""Tests for the evolve handler, worker scheduler and verified listen runner."""

from __future__ import annotations

import builtins
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from memsync import StoreMoved
from memsync.evolve import buttons, cardindex, listener


RUNNER_PATH = Path(__file__).resolve().parents[1] / "memsync" / "bin" / "evolve_run.py"
SPEC = importlib.util.spec_from_file_location("evolve_listener_test_runner", RUNNER_PATH)
runner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runner)


class FakeChannel:
    def __init__(self):
        self.updates = []
        self.notices = []

    def update_card(self, ref, card_json):
        self.updates.append((ref, card_json))

    def notice(self, text):
        self.notices.append(text)


def trigger(event_id="event-1", operator="paired", value=None):
    if value is None:
        value = {
            "kind": "evolve",
            "week": "2026-W46",
            "key": "fixture-key",
            "action": "retract",
        }
    return SimpleNamespace(
        header=SimpleNamespace(event_id=event_id),
        event=SimpleNamespace(
            operator=SimpleNamespace(open_id=operator),
            context=SimpleNamespace(open_message_id="message-1"),
            action=SimpleNamespace(value=value),
        ),
    )


class ListenerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name)
        self.ctx = SimpleNamespace(state=self.state)
        self.channel = FakeChannel()
        self.stop = threading.Event()
        self.wake = threading.Event()

    def queue(self, event_id, mtime=None):
        press = buttons.Press(
            event_id, "paired", "message-1", "2026-W46", "fixture-key", "retract"
        )
        buttons.enqueue(self.state, press)
        path = cardindex.lark_root(self.state) / "queue" / f"{event_id}.json"
        if mtime is not None:
            data = json.loads(path.read_text())
            data["queued"] = int(mtime * 1e9)
            path.write_text(json.dumps(data))
        return path

    def close(self, path):
        done = cardindex.lark_root(self.state) / "done" / path.name
        done.parent.mkdir(parents=True, exist_ok=True)
        done.write_text('{"outcome": "applied"}\n')

    def test_handle_queues_once_and_wakes(self):
        # Record-key syntax belongs to records; isolate it while exercising the
        # real boundary parser, real enqueue and duplicate link behavior.
        with patch.object(buttons.records, "parse_key", return_value=None):
            response = listener.handle(self.state, "paired", trigger(), self.wake)
            self.assertEqual(response, listener.toast(listener.TOAST))
            self.assertTrue(self.wake.is_set())
            path = buttons.pending(self.state)[0]
            original = path.read_bytes()
            self.wake.clear()
            response = listener.handle(self.state, "paired", trigger(), self.wake)
        self.assertEqual(response, listener.toast(listener.TOAST))
        self.assertTrue(self.wake.is_set())
        self.assertEqual(buttons.pending(self.state), [path])
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_handle_refuses_invalid_presses(self):
        good = trigger().event.action.value
        cases = [
            trigger(operator="foreign"),
            trigger(value="not a mapping"),
            trigger(value={**good, "extra": "no"}),
            trigger(value={k: v for k, v in good.items() if k != "action"}),
            trigger(value={**good, "kind": "review"}),
            trigger(value={**good, "action": "delete"}),
            trigger(value={**good, "week": "bad-week"}),
            trigger(event_id="../unsafe"),
        ]
        with patch.object(buttons.records, "parse_key", return_value=None):
            for data in cases:
                with self.subTest(data=data):
                    response = listener.handle(self.state, "paired", data, self.wake)
                    self.assertEqual(
                        response,
                        listener.toast("这个按钮无法识别或不是配对用户", "error"),
                    )
                    self.assertEqual(buttons.pending(self.state), [])
                    self.assertFalse(self.wake.is_set())
        with patch.object(buttons.records, "parse_key", side_effect=ValueError("bad key")):
            self.assertEqual(
                listener.handle(self.state, "paired", trigger())["toast"]["type"],
                "error",
            )
        self.assertEqual(buttons.pending(self.state), [])

    def test_worker_oldest_first_counts_done_and_prunes_once(self):
        now = time.time()
        newest = self.queue("a-newest", now)
        oldest = self.queue("z-oldest", now - 2)
        middle = self.queue("m-middle", now - 1)
        seen = []

        def process(ctx, path, channel, stamp):
            self.assertIs(ctx, self.ctx)
            self.assertIs(channel, self.channel)
            seen.append(path)
            self.close(path)
            if len(seen) == 3:
                self.stop.set()
            return "done"

        with patch.object(buttons, "process", side_effect=process), \
                patch.object(cardindex, "prune") as prune:
            count = listener.work(
                self.ctx, self.channel, stop=self.stop, wake=self.wake, retry=0.01
            )
        self.assertEqual(count, 3)
        self.assertEqual(seen, [oldest, middle, newest])
        prune.assert_called_once_with(self.state)
        logfile = cardindex.lark_root(self.state) / "listener.log"
        self.assertEqual(
            logfile.read_text().splitlines(),
            ["z-oldest done", "m-middle done", "a-newest done"],
        )
        self.assertEqual(stat.S_IMODE(logfile.stat().st_mode), 0o600)

    def test_busy_and_retry_wait_then_repeat_oldest(self):
        for outcome in ("busy", "retry"):
            with self.subTest(outcome=outcome):
                self.stop.clear()
                self.wake.clear()
                now = time.time()
                first = self.queue(f"{outcome}-first", now - 1)
                second = self.queue(f"{outcome}-second", now)
                seen = []
                stamps = []

                def process(ctx, path, channel, stamp):
                    seen.append(path)
                    stamps.append(time.monotonic())
                    if len(seen) == 1:
                        return outcome
                    self.close(path)
                    if path == second:
                        self.stop.set()
                    return "done"

                with patch.object(buttons, "process", side_effect=process), \
                        patch.object(cardindex, "prune") as prune:
                    count = listener.work(
                        self.ctx, self.channel, stop=self.stop, wake=self.wake, retry=0.01
                    )
                self.assertEqual(count, 2)
                self.assertEqual(seen, [first, first, second])
                self.assertGreaterEqual(stamps[1] - stamps[0], 0.008)
                prune.assert_called_once_with(self.state)

    def test_new_press_wakes_idle_worker(self):
        waiting = threading.Event()

        class ObservedEvent(threading.Event):
            def wait(self, timeout=None):
                waiting.set()
                return super().wait(timeout)

        wake = ObservedEvent()
        results = []
        errors = []
        seen = []

        def process(ctx, path, channel, stamp):
            seen.append(path.stem)
            self.close(path)
            self.stop.set()
            return "done"

        def run():
            try:
                results.append(listener.work(
                    self.ctx, self.channel, stop=self.stop, wake=wake, retry=30.0
                ))
            except BaseException as error:
                errors.append(error)

        with patch.object(buttons, "process", side_effect=process), \
                patch.object(cardindex, "prune"):
            worker = threading.Thread(target=run, daemon=True)
            worker.start()
            try:
                self.assertTrue(waiting.wait(2.0))
                with patch.object(buttons.records, "parse_key", return_value=None):
                    listener.handle(self.state, "paired", trigger("wakeup"), wake)
                worker.join(2.0)
                self.assertFalse(worker.is_alive())
            finally:
                self.stop.set()
                wake.set()
                worker.join(2.0)
        self.assertEqual(errors, [])
        self.assertEqual(results, [1])
        self.assertEqual(seen, ["wakeup"])

    def test_a_worker_that_fails_unexpectedly_ends_the_process(self):
        self.queue("boom")
        crashed = []
        with patch.object(buttons, "process", side_effect=RuntimeError("private text")), \
                patch.object(cardindex, "prune"):
            listener.run_worker(self.ctx, self.channel, stop=self.stop, wake=self.wake,
                                on_crash=lambda: crashed.append(True))
        self.assertEqual(crashed, [True])
        log = (cardindex.lark_root(self.state) / "listener.log").read_text()
        self.assertIn("worker crashed: RuntimeError", log)
        self.assertNotIn("private text", log)

    def test_a_failed_prune_is_logged_and_presses_still_run(self):
        self.queue("after-prune")
        seen = []

        def process(ctx, path, channel, stamp):
            seen.append(path.stem)
            self.close(path)
            self.stop.set()
            return "done"

        with patch.object(buttons, "process", side_effect=process), \
                patch.object(cardindex, "prune", side_effect=PermissionError("denied")):
            listener.work(self.ctx, self.channel, stop=self.stop, wake=self.wake, retry=0.01)
        self.assertEqual(seen, ["after-prune"])
        self.assertIn("prune failed: PermissionError", (cardindex.lark_root(self.state) / "listener.log").read_text())

    def test_a_press_that_cannot_be_queued_gets_an_error_toast(self):
        with patch.object(buttons.records, "parse_key", return_value=None), \
                patch.object(buttons, "enqueue", side_effect=OSError("disk full")):
            reply = listener.handle(self.state, "paired", trigger("full"), self.wake)
        self.assertEqual(reply["toast"]["type"], "error")
        self.assertFalse(self.wake.is_set())

    def test_store_moved_calls_restart_and_returns(self):
        self.queue("moved")
        restarted = []

        with patch.object(buttons, "process", side_effect=StoreMoved("private text")), \
                patch.object(cardindex, "prune"):
            count = listener.work(
                self.ctx, self.channel, stop=self.stop, wake=self.wake,
                on_moved=lambda: restarted.append(True), retry=0.01,
            )
        self.assertEqual(count, 0)
        self.assertEqual(restarted, [True])
        self.assertEqual(
            (cardindex.lark_root(self.state) / "listener.log").read_text(),
            "moved store-moved\n",
        )

    def test_stop_ends_idle_loop(self):
        waiting = threading.Event()

        class ObservedEvent(threading.Event):
            def wait(self, timeout=None):
                waiting.set()
                return super().wait(timeout)

        wake = ObservedEvent()
        results = []
        with patch.object(cardindex, "prune") as prune:
            worker = threading.Thread(
                target=lambda: results.append(listener.work(
                    self.ctx, self.channel, stop=self.stop, wake=wake, retry=30.0
                )),
                daemon=True,
            )
            worker.start()
            try:
                self.assertTrue(waiting.wait(2.0))
            finally:
                self.stop.set()
                wake.set()
                worker.join(2.0)
            self.assertFalse(worker.is_alive())
        self.assertEqual(results, [0])
        prune.assert_called_once_with(self.state)

    def test_prune_runs_again_after_a_day(self):
        self.queue("day-one")
        self.queue("day-two")
        rounds = []

        def process(ctx, path, channel, stamp):
            rounds.append(path)
            if len(rounds) == 1:
                return "busy"
            self.close(path)
            if len(rounds) == 3:
                self.stop.set()
            return "done"

        # First round: prune at 0 and process at 0. Second round: a day later.
        clock = iter([0.0, 0.0, 86400.0, 86400.0, 86400.0])
        with patch.object(cardindex, "prune") as prune, \
                patch.object(buttons, "process", side_effect=process):
            count = listener.work(
                self.ctx, self.channel, stop=self.stop, wake=self.wake,
                retry=0.0, clock=lambda: next(clock),
            )
        self.assertEqual(count, 2)
        self.assertEqual(prune.call_count, 2)


class RunnerListenTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def bundle(self):
        files = {
            "memsync/__init__.py": b"",
            "memsync/__main__.py": (
                b"import json\n"
                b"import os\n"
                b"from pathlib import Path\n"
                b"def main(args):\n"
                b"    Path(os.environ['MEMSYNC_STATE']).joinpath('called.json')"
                b".write_text(json.dumps(args))\n"
                b"    return 7\n"
            ),
        }
        settings = {
            "state": str(self.root / "state"),
            "repo": str(self.root / "repo"),
            "tool": "fixture-tool",
            "interpreter": sys.executable,
            "role": "host",
        }
        digest = runner.bundle_digest(files, settings)
        bundle = self.root / f"v-{digest}"
        bundle.mkdir()
        for rel, data in files.items():
            path = bundle / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        settings.update({
            "root": str(bundle),
            "digest": digest,
            "files": {rel: hashlib.sha256(data).hexdigest() for rel, data in files.items()},
        })
        (bundle / "settings.json").write_text(json.dumps(settings))
        return bundle, settings

    def test_modified_bundle_refused_before_import(self):
        for modification in ("settings", "file", "extra"):
            with self.subTest(modification=modification):
                # Give each fixture its own state and bundle directory.
                old_root = self.root
                self.root = old_root / modification
                self.root.mkdir()
                bundle, settings = self.bundle()
                self.assertIsNone(runner.verify(bundle, settings))
                if modification == "settings":
                    settings["role"] = "scan"
                    (bundle / "settings.json").write_text(json.dumps(settings))
                elif modification == "file":
                    (bundle / "memsync" / "__init__.py").write_text("# modified\n")
                else:
                    (bundle / "extra.txt").write_text("unexpected\n")

                imported = []
                real_import = builtins.__import__

                def guard(name, *args, **kwargs):
                    if name == "memsync" or name.startswith("memsync."):
                        imported.append(name)
                        raise AssertionError("refused bundle must not import memsync")
                    return real_import(name, *args, **kwargs)

                try:
                    with patch("builtins.__import__", side_effect=guard), \
                            contextlib.redirect_stderr(io.StringIO()):
                        code = runner.main([str(bundle), "listen"])
                    self.assertEqual(code, 2)
                    self.assertEqual(imported, [])
                    self.assertEqual(
                        (Path(settings["state"]) / "evolve" / "agent.log").read_text(),
                        runner.REFUSED + "\n",
                    )
                finally:
                    self.root = old_root

    def test_valid_listen_invokes_bundle_and_logs_exit(self):
        bundle, settings = self.bundle()
        state = Path(settings["state"])
        state.mkdir()
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        proc = subprocess.run(
            [sys.executable, "-B", str(RUNNER_PATH), str(bundle), "listen"],
            capture_output=True, text=True, env=env, timeout=10,
        )
        self.assertEqual(proc.returncode, 7, proc.stderr)
        self.assertEqual(json.loads((state / "called.json").read_text()), ["evolve", "listen"])
        self.assertEqual(
            (state / "evolve" / "agent.log").read_text(),
            "evolve: listener exited 7\n",
        )


if __name__ == "__main__":
    unittest.main()
