"""probes/t5_codex_contract.py's exit status, with every leg stubbed: no Codex, no model, no ~/.codex read."""

import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import hookdir

ROOT = Path(__file__).resolve().parents[1]
T5 = hookdir.load_module("t5_codex_contract", ROOT / "probes" / "t5_codex_contract.py")
EXPOSURE_OK = {"exposure_warning_first": True, "memory_delivered_after_it": True, "developer_count": 5}
UNTRUSTED_OK = {"trust_status": ["untrusted"], "developer_messages": [], "task_complete": True, "exit": 0, "no_memory_context": True, "answer": "OK", "answer_clause_blocked_by": None}
CONTEXTS_OK = {name: {"status": "arrived-whole"} for name in ("ascii", "chinese", "emoji", "warnings-emoji", "escapes")}
SLEEPING_OK = {"turn_seconds": 12.3, "task_complete": True, "sleeper_ran": True, "sleeper_context_arrived": False, "sleeping_hook_alive_after_turn": False, "sleeping_hooks_child_alive_after_turn": False}
MEASURED_B = {**CONTEXTS_OK, "chinese": {"status": "truncated", "original_tokens": 4323, "bytes": 17291}}
CONTROL_B = {"status": "truncated", "original_tokens": 1501, "bytes": 6003}
QUOTA = "ERROR: You've hit your usage limit."
HANGING_OK = {"standalone_context_is_deadline_warning": True, "task_complete": True, "deadline_warning_in_developer_context": True, "leftover_fake_children": []}


class RunnerExitTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.out = base / "t5"
        auth = base / "auth.json"
        auth.write_text("{}")
        venv = base / "venv"
        (venv / "bin").mkdir(parents=True)
        (venv / "bin" / "memu-codex").write_text("")
        for patch in (
            mock.patch.object(T5, "REAL_AUTH", auth),
            mock.patch.object(T5, "VENV", venv),
            mock.patch.object(T5, "HOOK_OUTPUTS", str(base / "hook_outputs")),
            mock.patch.object(T5.cx, "codex_version", return_value="codex-cli 0.0.0"),
            mock.patch.object(T5.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "ollama version 0.0.0", "")),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def run_main(self, results):
        def leg(name, log, args):
            outcome = results[name]
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        stderr = io.StringIO()
        with mock.patch.object(T5, "run_leg", side_effect=leg), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr):
            code = T5.main(["--out", str(self.out), "--only", *results])
        return code, stderr.getvalue(), json.loads((self.out / "summary.json").read_text())

    def test_a_leg_that_raised_or_failed_its_clause_exits_non_zero_naming_each(self):
        code, stderr, summary = self.run_main({"comparator": RuntimeError("boom"), "exposure": {**EXPOSURE_OK, "exposure_warning_first": False}, "untrusted": UNTRUSTED_OK})
        self.assertEqual(code, 1)
        self.assertIn("t5: FAIL comparator: raised", stderr)
        self.assertIn("t5: FAIL exposure: exposure warning in the developer context", stderr)
        self.assertNotIn("untrusted", stderr)
        self.assertEqual(set(summary) - {"environment"}, {"comparator", "exposure", "untrusted"})
        self.assertIn("RuntimeError: boom", summary["comparator"]["error"])

    def test_legs_that_hold_their_clauses_exit_zero(self):
        code, stderr, summary = self.run_main({"exposure": EXPOSURE_OK, "untrusted": UNTRUSTED_OK})
        self.assertEqual(code, 0, stderr)
        self.assertEqual(summary["exposure"], EXPOSURE_OK)

    def test_an_answer_clause_blocked_by_the_quota_is_a_failure(self):
        coexist = {"listed": [], "marker_developer_message": True, "ours": "arrived-whole", "developer_count": 6, "answer": None, "both_delivered": True, "answer_clause_blocked_by": "ERROR: You've hit your usage limit."}
        code, stderr, _ = self.run_main({"coexist": coexist})
        self.assertEqual(code, 1)
        self.assertIn("t5: FAIL coexist: the answer echoes the hooks.json marker", stderr)

    def test_contexts_final_fails_when_empty_or_missing_a_context(self):
        missing = {name: value for name, value in CONTEXTS_OK.items() if name != "escapes"}
        for label, result in (("empty", {}), ("missing escapes", missing)):
            with self.subTest(label):
                code, stderr, _ = self.run_main({"contexts-final": result})
                self.assertEqual(code, 1)
                self.assertIn("t5: FAIL contexts-final: all five contexts present", stderr)
        code, stderr, _ = self.run_main({"contexts-final": CONTEXTS_OK})
        self.assertEqual(code, 0, stderr)

    def test_sleeping_hook_fails_when_the_sleeper_never_ran_or_outlived_the_turn(self):
        for field, value, clause in (
            ("sleeper_ran", False, "the sleeping hook ran"),
            ("sleeping_hook_alive_after_turn", True, "the sleeping hook is gone after the turn"),
            ("sleeping_hooks_child_alive_after_turn", True, "its child is gone after the turn"),
            ("turn_seconds", 3.0, "the turn waited out the sleeping hook's 10 s timeout"),
            ("turn_seconds", 25.0, "the turn ended within the sleeping hook's timeout plus 10 s"),
            ("sleeper_context_arrived", True, "the sleeping hook's context never arrived"),
        ):
            with self.subTest(field):
                code, stderr, _ = self.run_main({"sleeping-hook": {**SLEEPING_OK, field: value}})
                self.assertEqual(code, 1)
                self.assertIn(f"t5: FAIL sleeping-hook: {clause}", stderr)
        code, stderr, _ = self.run_main({"sleeping-hook": SLEEPING_OK})
        self.assertEqual(code, 0, stderr)

    def test_the_untrusted_leg_needs_a_model_answer_and_fails_when_quota_blocked(self):
        for label, change in (("no answer", {"answer": None}), ("quota blocked", {"answer": None, "answer_clause_blocked_by": QUOTA})):
            with self.subTest(label):
                code, stderr, _ = self.run_main({"untrusted": {**UNTRUSTED_OK, **change}})
                self.assertEqual(code, 1)
                self.assertIn("t5: FAIL untrusted: the model answers", stderr)
        code, stderr, _ = self.run_main({"untrusted": UNTRUSTED_OK})
        self.assertEqual(code, 0, stderr)

    def test_needs_model_runs_the_untrusted_leg(self):
        ran = []

        def leg(name, log, args):
            ran.append(name)
            raise RuntimeError("stub")

        with mock.patch.object(T5, "run_leg", side_effect=leg), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            T5.main(["--out", str(self.out), "--needs-model"])
        self.assertIn("untrusted", ran)

    def test_a_measured_context_absent_fails_the_measuring_leg_and_the_decision(self):
        absent = {**MEASURED_B, "ascii": {"status": "absent"}}
        code, stderr, summary = self.run_main({"contexts-measure": absent, "control": CONTROL_B})
        self.assertEqual(code, 1)
        self.assertIn("t5: FAIL contexts-measure: no measured context is absent", stderr)
        self.assertIn("t5: FAIL decision: nothing ships (branch not-delivered)", stderr)
        self.assertIsNone(summary["decision"]["ships"])
        missing = {name: value for name, value in MEASURED_B.items() if name != "escapes"}
        code, stderr, _ = self.run_main({"contexts-measure": missing, "control": CONTROL_B})
        self.assertEqual(code, 1)
        self.assertIn("t5: FAIL contexts-measure: all five contexts present", stderr)

    def test_a_decision_that_ships_nothing_fails_the_run(self):
        code, stderr, summary = self.run_main({"contexts-measure": MEASURED_B, "control": {"status": "arrived-whole", "bytes": 6003}})
        self.assertEqual(summary["decision"]["branch"], "c")
        self.assertEqual(code, 1)
        self.assertIn("t5: FAIL decision: nothing ships (branch c)", stderr)
        code, stderr, summary = self.run_main({"contexts-measure": MEASURED_B, "control": CONTROL_B})
        self.assertEqual(summary["decision"]["ships"], T5.BUDGET + T5.hook.warning_allowance() + 512)
        self.assertEqual(code, 0, stderr)

    def test_branch_a_ships_the_limit_in_codex_four_byte_units(self):
        decision = T5.decide(CONTEXTS_OK, {"status": "arrived-whole"})
        self.assertEqual(decision["branch"], "a")
        self.assertEqual(decision["ships"], T5.BUDGET + T5.hook.warning_allowance() + 512)
        self.assertEqual(decision["ships"], 12152)

    def test_hanging_child_fails_without_the_deadline_warning(self):
        for field, clause in (("standalone_context_is_deadline_warning", "the standalone hook gives the deadline warning"), ("deadline_warning_in_developer_context", "the deadline warning reaches the developer context")):
            with self.subTest(field):
                code, stderr, _ = self.run_main({"hanging-child": {**HANGING_OK, field: False}})
                self.assertEqual(code, 1)
                self.assertIn(f"t5: FAIL hanging-child: {clause}", stderr)
        code, stderr, _ = self.run_main({"hanging-child": HANGING_OK})
        self.assertEqual(code, 0, stderr)

    def test_the_default_run_includes_contexts_final(self):
        ran = []

        def leg(name, log, args):
            ran.append(name)
            raise RuntimeError("stub")

        with mock.patch.object(T5, "run_leg", side_effect=leg), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            T5.main(["--out", str(self.out)])
        self.assertEqual(ran, list(T5.LEGS))


if __name__ == "__main__":
    unittest.main()
