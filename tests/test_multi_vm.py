from __future__ import annotations

import copy
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import run_multi_vm_eval as multi
from run_multi_vm_eval import distinct_sessions


class MultiVmTests(unittest.TestCase):
    def setUp(self):
        self.contexts = {
            target: {"pipe_endpoint": "pipe-" + target, "kd_pipe_endpoint": "kd-" + target}
            for target in ("one", "two")
        }
        self.results = {
            target: {"ok": True, "windbg_pid": index + 1, "mcp_pipe": "pipe-" + target,
                     "kd_pipe": "kd-" + target,
                     "session": {"attached": True, "pipe_endpoint": "pipe-" + target}}
            for index, target in enumerate(self.contexts)
        }

    def test_distinct_sessions_use_public_session_fields(self):
        self.assertTrue(distinct_sessions(self.results, self.contexts))

    def test_cross_wired_pipe_fails(self):
        for field in ("mcp_pipe", "kd_pipe"):
            results = copy.deepcopy(self.results)
            results["one"][field] = results["two"][field]
            self.assertFalse(distinct_sessions(results, self.contexts))
        self.results["one"]["session"]["pipe_endpoint"] = "pipe-two"
        self.assertFalse(distinct_sessions(self.results, self.contexts))

    def test_shared_process_or_detached_target_fails(self):
        self.results["two"]["windbg_pid"] = 1
        self.assertFalse(distinct_sessions(self.results, self.contexts))
        self.results["two"]["windbg_pid"] = 2
        self.results["two"]["session"]["attached"] = False
        self.assertFalse(distinct_sessions(self.results, self.contexts))

    def test_missing_target_cannot_report_isolation(self):
        self.assertFalse(distinct_sessions({}, {}))
        del self.results["two"]
        self.assertFalse(distinct_sessions(self.results, self.contexts))

    def test_failed_preflight_does_not_reset_vms(self):
        harness = Mock()
        harness._context.side_effect = self.contexts.__getitem__
        client = Mock()
        client.call.return_value = {"ok": False, "status": "not_ready"}
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "report.json"
            argv = ["eval", "--target", "one", "--target", "two", "--phase", "sessions", "--output", str(output)]
            with patch.object(multi.sys, "argv", argv), patch.object(multi, "Harness", return_value=harness), \
                 patch.object(multi, "McpClient", return_value=client), \
                 patch.object(multi, "main_kd_pipes", return_value=[]), \
                 patch.object(multi, "named_pipes", return_value=[]), \
                 patch.object(multi, "process_ids", return_value=[10]), \
                 contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(multi.main(), 1)
            self.assertEqual([args.args[0] for args in client.call.call_args_list], ["lab_doctor", "lab_doctor"])
            self.assertFalse(json.loads(output.read_text())["passed"])
            harness._vm_is_running.assert_not_called()


if __name__ == "__main__":
    unittest.main()
