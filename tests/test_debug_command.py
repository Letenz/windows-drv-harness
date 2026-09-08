from __future__ import annotations

import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/windows-drv-harness/scripts"))
import harness_core as core


class DebugCommandEvidenceTests(unittest.TestCase):
    def invoke(self, payload, is_error=False):
        harness = object.__new__(core.Harness)
        response = {"result": {"isError": is_error, "content": [
            {"type": "text", "text": json.dumps(payload)}]}}
        process = Mock()
        with patch.object(core.subprocess, "Popen", return_value=process), \
                patch.object(core, "_send_json"), \
                patch.object(core, "_read_rpc_response", side_effect=[{"result": {}}, response]):
            try:
                return harness._windbg_call({"windbg_mcp": "unused.exe", "pipe_name": "test"},
                                           "wm_run_cmd", {"cmd": "r; k"}, 15)
            finally:
                process.terminate.assert_called_once()
                process.wait.assert_called_once()

    def test_partial_failure_evidence_and_tip_survive_harness(self):
        payload = {"ok": False, "err": {"code": "engine_error", "tip": "Inspect partial output first."},
                   "output": "PREFIX\nfailed\n", "commands_executed": 2, "commands_skipped": 1,
                   "results": [{"status": "succeeded"}, {"status": "failed"}, {"status": "not_executed"}]}
        with self.assertRaises(core.HarnessError) as caught:
            self.invoke(payload, is_error=True)
        self.assertEqual(caught.exception.details["result"], payload)
        self.assertEqual(caught.exception.next_action, payload["err"]["tip"])

    def test_semantic_timeout_rejected_even_without_mcp_error_flag(self):
        payload = {"ok": False, "err": {"code": "timeout", "tip": "Do not resubmit blindly."},
                   "execution_state": "unknown", "execution_may_continue": True, "safe_to_retry": False}
        with self.assertRaises(core.HarnessError) as caught:
            self.invoke(payload)
        self.assertEqual(caught.exception.details["result"], payload)
        self.assertEqual(caught.exception.next_action, payload["err"]["tip"])

    def test_success_retains_per_command_results(self):
        payload = {"ok": True, "output": "A\nB\n", "results": [
            {"status": "succeeded", "output": "A\n"}, {"status": "succeeded", "output": "B\n"}]}
        self.assertEqual(self.invoke(payload), payload)

    def race_harness(self, error_code, after):
        harness = object.__new__(core.Harness)
        error = core.HarnessError("windbg_tool_failed", "race", "inspect", {
            "result": {"err": {"code": error_code}}})
        harness._windbg_call = Mock(side_effect=[{"attached": True, "exec_status": "BREAK"}, error, after])
        harness._wait_for_tools = Mock(side_effect=RuntimeError("reached guest boundary"))
        return harness, error

    def test_startup_resume_race_checks_current_state_without_retrying_go(self):
        harness, _ = self.race_harness("target_running", {"attached": True, "exec_status": "GO"})
        with self.assertRaisesRegex(RuntimeError, "reached guest boundary"):
            harness._exercise_driver({}, Path("unused.sys"), "test", "success", {})
        self.assertEqual([entry.args[1] for entry in harness._windbg_call.call_args_list],
                         ["wm_session", "wm_run_cmd", "wm_session"])
        harness._wait_for_tools.assert_called_once()

    def test_resume_race_does_not_hide_wrong_or_detached_state(self):
        for after in ({"attached": True, "exec_status": "BREAK"}, {"attached": False, "exec_status": "GO"}):
            with self.subTest(after=after):
                harness, error = self.race_harness("target_running", after)
                with self.assertRaises(core.HarnessError) as caught:
                    harness._exercise_driver({}, Path("unused.sys"), "test", "success", {})
                self.assertIs(caught.exception, error)
                harness._wait_for_tools.assert_not_called()

    def test_uncertain_resume_timeout_is_not_retried_or_swallowed(self):
        harness, error = self.race_harness("timeout", {"attached": True, "exec_status": "GO"})
        with self.assertRaises(core.HarnessError) as caught:
            harness._exercise_driver({}, Path("unused.sys"), "test", "success", {})
        self.assertIs(caught.exception, error)
        self.assertEqual(harness._windbg_call.call_count, 2)
        harness._wait_for_tools.assert_not_called()

    def debug_harness(self, responses):
        harness = object.__new__(core.Harness)
        harness._context = Mock(return_value={"name": "selected"})
        harness._windbg_call = Mock(side_effect=responses)
        return harness

    def running_error(self, **detail):
        return core.HarnessError("windbg_tool_failed", "running", "break", {
            "result": {"ok": False, "err": {"code": "target_running"}, **detail}})

    def test_debug_run_automatically_breaks_only_after_pre_execution_rejection(self):
        harness = self.debug_harness([self.running_error(), {"ok": True, "current_status": "BREAK"},
                                     {"ok": True, "output": "Windows\nnt\n", "exec_status_after": "BREAK"}])
        result = harness.debug_run("selected", "vertarget; lm m nt", 60000)
        self.assertTrue(result["ok"])
        self.assertEqual(result["break_in"]["current_status"], "BREAK")
        calls = harness._windbg_call.call_args_list
        self.assertEqual([call.args[1] for call in calls], ["wm_run_cmd", "wm_break_in", "wm_run_cmd"])
        self.assertTrue(all(call.args[0]["name"] == "selected" for call in calls))
        self.assertEqual(calls[0].args[2], calls[2].args[2])
        self.assertEqual(calls[1].args[2], {"timeout_ms": 30000})

    def test_debug_run_in_break_state_needs_no_extra_calls(self):
        harness = self.debug_harness([{"ok": True, "output": "nt\n"}])
        self.assertIsNone(harness.debug_run("selected", "lm m nt")["break_in"])
        self.assertEqual(harness._windbg_call.call_count, 1)

    def test_debug_run_does_not_replay_unknown_or_partial_execution(self):
        timeout = core.HarnessError("windbg_tool_failed", "timeout", "wait", {
            "result": {"err": {"code": "timeout"}, "execution_may_continue": True}})
        for error in (timeout, self.running_error(commands_executed=1), self.running_error(execution_may_continue=True)):
            with self.subTest(error=error.details):
                harness = self.debug_harness([error])
                with self.assertRaises(core.HarnessError) as caught:
                    harness.debug_run("selected", "r; k")
                self.assertIs(caught.exception, error)
                self.assertEqual(harness._windbg_call.call_count, 1)

    def test_debug_run_break_failure_stops_before_command_retry(self):
        error = core.HarnessError("windbg_tool_failed", "break timed out", "inspect")
        harness = self.debug_harness([self.running_error(), error])
        with self.assertRaises(core.HarnessError) as caught:
            harness.debug_run("selected", "vertarget")
        self.assertIs(caught.exception, error)
        self.assertEqual(harness._windbg_call.call_count, 2)

    def test_debug_run_recovery_is_bounded(self):
        error = self.running_error()
        harness = self.debug_harness([error, {"ok": True}, error])
        with self.assertRaises(core.HarnessError):
            harness.debug_run("selected", "vertarget")
        self.assertEqual(harness._windbg_call.call_count, 3)


if __name__ == "__main__":
    unittest.main()
