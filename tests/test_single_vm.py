from __future__ import annotations

import json
import hashlib
import contextlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/windows-drv-harness/scripts"))
import harness_core as core
import harness_mcp
from run_small_model_eval import EvaluationProgress, execute_tool


class SingleVmTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.driver = self.root / "Sample.sys"
        self.driver.write_bytes(b"test-only-driver")
        self.harness = object.__new__(core.Harness)
        self.ctx = {
            "name": "lab", "guest": {"deploy_dir": "C:/deploy"},
            "vmx_path": str(self.root / "lab.vmx"), "snapshot": "base",
            "vmrun": "vmrun.exe", "pipe_name": "lab-pipe",
            "debugger_mode": "windbg", "debugger_path": "debugger.exe",
        }
        self.harness.log_dir = self.root
        self.harness._context = Mock(return_value=self.ctx)
        self.harness._require_start_fields = Mock()
        self.harness.start = Mock(return_value={"ok": True})
        self.harness.reset = Mock(return_value={"ok": True, "status": "reverted"})
        self.harness._read_state = Mock(return_value={})
        self.harness._write_state = Mock()

    def run_driver(self):
        return self.harness.driver_test("lab", str(self.driver), "DifferentService", "success")

    @unittest.skipUnless(os.name == "nt", "Windows startup window flags")
    def test_vmmon_launch_explicitly_shows_window(self):
        with patch.object(core.subprocess, "Popen") as launch:
            self.harness._launch_vmmon({"vmmon": "vmmon64.exe"})
        self.assertEqual(launch.call_args.args[0], ["vmmon64.exe"])
        startup = launch.call_args.kwargs["startupinfo"]
        self.assertTrue(startup.dwFlags & subprocess.STARTF_USESHOWWINDOW)
        self.assertEqual(startup.wShowWindow, 1)
        self.assertFalse(launch.call_args.kwargs.get("creationflags", 0) & subprocess.CREATE_NO_WINDOW)

    def test_vmmon_launch_requires_configured_path(self):
        with patch.object(core.subprocess, "Popen") as launch:
            with self.assertRaises(core.HarnessError) as caught:
                self.harness._launch_vmmon({"vmmon": ""})
        self.assertEqual(caught.exception.code, "vmmon_missing")
        launch.assert_not_called()

    def test_startup_failure_attempts_cleanup_and_preserves_error(self):
        self.harness.start.side_effect = core.HarnessError("kd_pipe_timeout", "simulated", "retry")
        result = self.run_driver()
        self.harness.reset.assert_called_once_with("lab")
        self.assertFalse(result["passed"])
        self.assertEqual(result["error_code"], "kd_pipe_timeout")
        self.assertEqual(result["evidence"]["cleanup"]["status"], "reverted")
        self.assertEqual(json.loads(Path(result["result_log"]).read_text())["run_id"], result["run_id"])

    def test_startup_retries_once_after_verified_reset(self):
        self.harness._start_once = Mock(side_effect=[
            core.HarnessError("debugger_exited", "KD handshake failed", "inspect"),
            {"ok": True, "status": "running"},
        ])
        result = core.Harness.start(self.harness, "lab", fresh=True)
        self.assertEqual(self.harness._start_once.call_count, 2)
        self.harness.reset.assert_called_once_with("lab")
        self.assertEqual(result["startup_recovery"][0]["error_code"], "debugger_exited")
        self.assertEqual(result["startup_recovery"][0]["cleanup"]["status"], "reverted")

    def test_startup_retry_is_bounded(self):
        self.harness._start_once = Mock(side_effect=core.HarnessError("debugger_exited", "still failing", "inspect"))
        with self.assertRaises(core.HarnessError):
            core.Harness.start(self.harness, "lab")
        self.assertEqual(self.harness._start_once.call_count, 2)
        self.harness.reset.assert_called_once()

    @unittest.skipUnless(os.name == "nt", "Windows process handles")
    def test_exited_process_with_retained_handle_is_not_running(self):
        process = subprocess.Popen([sys.executable, "-B", "-c", "pass"])
        process.wait(timeout=10)
        self.assertFalse(core.pid_running(process.pid))

    @unittest.skipUnless(os.name == "nt", "Windows process handles")
    def test_live_process_is_running(self):
        process = subprocess.Popen([sys.executable, "-B", "-c", "import time; time.sleep(20)"])
        try:
            self.assertTrue(core.pid_running(process.pid))
        finally:
            process.terminate()
            process.wait(timeout=10)

    def test_config_failure_is_not_retried(self):
        self.harness._start_once = Mock(side_effect=core.HarnessError("config_incomplete", "missing", "configure"))
        with self.assertRaises(core.HarnessError):
            core.Harness.start(self.harness, "lab")
        self.harness._start_once.assert_called_once()
        self.harness.reset.assert_not_called()

    def test_exited_debugger_does_not_wait_for_pipe_deadline(self):
        self.ctx.update(kd_pipe_name="kd-lab", kd_pipe_endpoint="pipe-kd-lab", pipe_endpoint="pipe-lab",
                        mcpext="extension.dll", windbg="debugger.exe")
        self.harness._startup_lock = Mock(return_value=contextlib.nullcontext())
        self.harness._vm_is_running = Mock(return_value=False)
        self.harness._vmrun = Mock(return_value=core.CommandOutput(0, "", ""))
        proc = Mock(pid=42, returncode=3)
        proc.poll.return_value = 3
        with patch.object(core, "process_ids", return_value=[99]), \
             patch.object(core, "main_kd_pipes", return_value=[]), \
             patch.object(core, "wait_for_pipe_absent", return_value=True), \
             patch.object(core, "wait_for_pipe", return_value=True), \
             patch.object(core, "pipe_exists", return_value=False), \
             patch.object(core.subprocess, "Popen", return_value=proc), \
             patch.object(core.time, "sleep") as sleep:
            with self.assertRaises(core.HarnessError) as caught:
                core.Harness._start_once(self.harness, "lab")
            self.assertEqual(caught.exception.code, "debugger_exited")
            sleep.assert_not_called()

    def test_invalid_config_does_not_touch_vm(self):
        self.harness._require_start_fields.side_effect = core.HarnessError("config_incomplete", "bad", "fix")
        with self.assertRaises(core.HarnessError):
            self.run_driver()
        self.harness.start.assert_not_called()
        self.harness.reset.assert_not_called()

    def test_failure_after_start_returns_partial_evidence_and_cleanup(self):
        def fail(ctx, driver, service, expect, evidence):
            evidence["copy"] = {"exit_code": 0}
            raise core.HarnessError("command_failed", "create failed", "inspect")
        self.harness._exercise_driver = Mock(side_effect=fail)
        self.harness._capture_crash = Mock(return_value=False)
        result = self.run_driver()
        self.assertEqual(result["evidence"]["copy"]["exit_code"], 0)
        self.assertTrue(result["cleanup_ok"])
        self.assertFalse(result["passed"])

    def test_cleanup_failure_cannot_report_passed(self):
        self.harness._exercise_driver = Mock(return_value={"ok": True, "passed": True, "status": "driver_cycle_passed"})
        self.harness.reset.side_effect = core.HarnessError("command_failed", "restore failed", "reset")
        result = self.run_driver()
        self.assertTrue(result["test_passed"])
        self.assertFalse(result["ok"])
        self.assertFalse(result["passed"])
        self.assertEqual(result["status"], "cleanup_failed")
        self.assertEqual(result["test_status"], "driver_cycle_passed")
        self.assertEqual(self.harness._write_state.call_args.args[1]["status"], "cleanup_failed")

    def test_failed_test_and_failed_cleanup_preserve_both_errors(self):
        self.harness._exercise_driver = Mock(side_effect=core.HarnessError("driver_start_failed", "load", "inspect"))
        self.harness._capture_crash = Mock(return_value=False)
        self.harness.reset.side_effect = core.HarnessError("command_failed", "restore", "reset")
        result = self.run_driver()
        self.assertEqual(result["test_error_code"], "driver_start_failed")
        self.assertEqual(result["evidence"]["cleanup"]["error_code"], "command_failed")

    def test_unexpected_crash_keeps_diagnosis_before_cleanup(self):
        self.harness._exercise_driver = Mock(side_effect=core.HarnessError("driver_start_failed", "load", "inspect"))
        def capture(ctx, evidence):
            self.harness.reset.assert_not_called()
            evidence["crash"] = {"bugcheck": {"code": "0x7E"}}
            return True
        self.harness._capture_crash = Mock(side_effect=capture)
        result = self.run_driver()
        self.assertEqual(result["status"], "unexpected_crash")
        self.assertEqual(result["evidence"]["crash"]["bugcheck"]["code"], "0x7E")
        self.assertFalse(result["passed"])
        self.harness.reset.assert_called_once()

    def test_module_verification_uses_binary_name_not_service(self):
        header = "Browse full module list\nstart             end                 module name\n"
        self.harness._windbg_call = Mock(side_effect=[
            {"exec_status": "GO"}, {},
            {"output": header + "fffff802`79600000 fffff802`79607000 Sample (deferred)\n"},
            {}, {}, {"output": header}, {},
        ])
        self.harness._wait_for_tools = Mock()
        self.harness._vmrun_guest = Mock(return_value=core.CommandOutput(0, "", ""))
        self.harness._run_sc = Mock(return_value=core.CommandOutput(0, "", ""))
        result = self.run_driver()
        self.assertTrue(result["passed"])
        self.assertEqual(result["evidence"]["verification"]["module_name"], "Sample")
        commands = [call.args[2].get("cmd") for call in self.harness._windbg_call.call_args_list]
        self.assertEqual(commands.count("lm m Sample"), 2)
        self.harness.start.assert_called_once_with("lab", fresh=True)

    def test_module_names_are_exact_and_require_a_table(self):
        output = "start end module name\nfffff802`79600000 fffff802`79607000 SampleExtra\n"
        self.assertNotIn("sample", core.parse_module_list(output))
        with self.assertRaises(core.HarnessError):
            core.parse_module_list("ERROR: no debug target")
        self.assertEqual(core.parse_module_list("start end module name\n"), set())

    def test_reset_missing_config_cannot_claim_reverted(self):
        with self.assertRaises(core.HarnessError) as caught:
            core.Harness.reset(self.harness, "lab")
        self.assertEqual(caught.exception.code, "reset_config_incomplete")
        self.harness._write_state.assert_not_called()

    def test_reset_failed_revert_does_not_write_reverted_state(self):
        Path(self.ctx["vmx_path"]).write_text("test vmx")
        self.harness._vm_is_running = Mock(return_value=False)
        self.harness._vmrun = Mock(side_effect=core.HarnessError("command_failed", "revert", "reset"))
        with patch.object(core, "pipe_exists", return_value=False), self.assertRaises(core.HarnessError):
            core.Harness.reset(self.harness, "lab")
        self.harness._write_state.assert_not_called()

    def test_missing_config_points_to_an_existing_setup_script(self):
        with self.assertRaises(core.HarnessError) as caught:
            core.load_config(self.root / "missing.json")
        self.assertTrue(Path(caught.exception.details["setup_script"]).is_file())

    def test_prebuilt_driver_does_not_require_msbuild_for_vm_readiness(self):
        Path(self.ctx["vmx_path"]).write_text("test vmx")
        self.ctx.update(kd_pipe_endpoint="pipe-kd", pipe_endpoint="pipe-mcp", vmmon="vmmon.exe",
                        windbg="windbg.exe", windbg_mcp=str(self.driver), mcpext=str(self.driver), msbuild="")
        self.ctx["guest"].update(admin_user="test-user", admin_password="test-only")
        self.harness.config_path = self.root / "config.json"
        self.harness._vmrun = Mock(return_value=core.CommandOutput(0, "Total snapshots: 1\nbase\n", ""))
        with patch.object(core, "is_admin", return_value=False), \
             patch.object(core, "process_ids", return_value=[99]), \
             patch.object(core, "virtualkd_monitor", return_value={"AutoInvokeDebugger": 0, "DebuggerType": 2}):
            result = self.harness.doctor("lab")
        self.assertTrue(result["ok"])
        self.assertFalse(result["checks"]["msbuild"])
        self.assertIn("prebuilt", result["next_action"])

    def test_non_object_config_is_reported_as_config_error(self):
        path = self.root / "invalid.json"
        path.write_text("[]")
        with self.assertRaises(core.HarnessError) as caught:
            core.load_config(path)
        self.assertEqual(caught.exception.code, "config_invalid")

    def test_stale_sidecar_cannot_override_current_bundle(self):
        bundle = self.root / "windbg-mcp"
        bundle.mkdir()
        (bundle / "windbg-mcp.exe").write_bytes(b"current")
        (bundle / "windbg-mcp-v2.exe").write_bytes(b"stale")
        (bundle / "build-manifest.json").write_text(json.dumps({
            "artifacts": {"windbg-mcp.exe": hashlib.sha256(b"current").hexdigest()}
        }))
        self.assertEqual(core.select_native_host(self.root), bundle / "windbg-mcp.exe")
        (bundle / "windbg-mcp.exe").write_bytes(b"wrong")
        with self.assertRaises(core.HarnessError):
            core.select_native_host(self.root)

    def test_bad_mcp_arguments_are_rejected_before_vm_access(self):
        for args in ({"timeout_seconds": 0}, {"timeout_seconds": True}, {"extra": "value"}, [1], [], None):
            with self.subTest(args=args), patch.object(harness_mcp, "Harness") as factory:
                response = harness_mcp.handle({"id": 1, "method": "tools/call",
                                               "params": {"name": "lab_start", "arguments": args}})
                self.assertTrue(response["result"]["isError"])
                self.assertEqual(json.loads(response["result"]["content"][0]["text"])["error_code"], "invalid_arguments")
                factory.assert_not_called()

    def test_crash_in_other_module_is_not_a_passing_reproduction(self):
        self.harness._windbg_call = Mock(side_effect=[{"exec_status": "GO"}, {"bugcheck": {"code": "0x7E"}}])
        self.harness._wait_for_tools = Mock()
        self.harness._vmrun_guest = Mock(return_value=core.CommandOutput(0, "", ""))
        self.harness._run_sc = Mock(return_value=core.CommandOutput(0, "", ""))
        def capture(ctx, evidence):
            evidence["crash"] = {"bugcheck": {"code": "0x7E"}, "probable_culprit": {"module": "Other.sys"}}
            return True
        self.harness._capture_crash = Mock(side_effect=capture)
        result = self.harness.driver_test("lab", str(self.driver), "Service", "crash")
        self.assertEqual(result["status"], "crash_not_attributed")
        self.assertFalse(result["passed"])
        self.assertTrue(result["cleanup_ok"])

    def test_incomplete_native_parser_keeps_raw_diagnostic_excerpt(self):
        self.harness._windbg_call = Mock(side_effect=[
            {"bugcheck": {"code": "0x7E"}},
            {"bugcheck": {"code": "0x7E"}, "faulting": None, "stack": [],
             "raw": {"analyze": "ExceptionAddress: 00000001 (Sample!Entry)\nAttempt to write to address 00000000"}},
        ])
        evidence = {}
        self.assertTrue(self.harness._capture_crash(self.ctx, evidence))
        self.assertIn("Attempt to write", evidence["crash"]["diagnostic_excerpt"])
        self.assertNotIn("raw", evidence["crash"])

    def test_build_rejects_ambiguous_binaries(self):
        solution = self.root / "Driver.vcxproj"
        solution.write_text("project")
        (self.root / "Other.sys").write_bytes(b"other driver")
        self.harness.config = {"host": {}}
        self.harness._find_msbuild = Mock(return_value="MSBuild.exe")
        self.harness._run = Mock(return_value=core.CommandOutput(0, "", ""))
        with self.assertRaises(core.HarnessError) as caught:
            self.harness.driver_build(str(solution))
        self.assertEqual(caught.exception.code, "driver_output_ambiguous")

    def test_eval_rejects_edit_before_crash(self):
        progress = EvaluationProgress()
        with self.assertRaises(ValueError):
            progress.validate("replace_text", {})

    def test_eval_can_read_returned_logs_but_not_unrelated_local_files(self):
        workspace = self.root / "workspace"
        workspace.mkdir()
        log = self.root / "crash.txt"
        log.write_text("crash evidence")
        config = self.root / "private-config.json"
        config.write_text("private")
        client = Mock(readable_logs={log.resolve()})
        result = execute_tool(client, workspace, "read_file", {"path": str(log)}, "lab")
        self.assertEqual(result["content"], "crash evidence")
        with self.assertRaises(ValueError):
            execute_tool(client, workspace, "read_file", {"path": str(config)}, "lab")
        with self.assertRaises(ValueError):
            execute_tool(client, workspace, "replace_text", {"path": str(log)}, "lab")

    def test_eval_requires_rebuild_after_each_edit(self):
        progress = EvaluationProgress(crash_passed=True)
        progress.observe("replace_text", {}, {"ok": True})
        progress.observe("driver_build", {}, {"ok": True, "sys_path": str(self.driver)})
        args = {"expect": "success", "sys_path": str(self.driver)}
        progress.validate("driver_test", args)
        progress.observe("replace_text", {}, {"ok": True})
        with self.assertRaises(ValueError):
            progress.validate("driver_test", args)

    def test_eval_rejects_wrong_artifact_and_early_finish(self):
        progress = EvaluationProgress(crash_passed=True, source_revision=1, built_revision=1,
                                      build_path=str(self.driver))
        with self.assertRaises(ValueError):
            progress.validate("driver_test", {"expect": "success", "sys_path": str(self.root / "Other.sys")})
        with self.assertRaises(ValueError):
            progress.validate("finish", {})
        progress.observe("driver_test", {"expect": "success"}, {
            "passed": True, "evidence": {"cleanup": {"status": "cleanup_failed"}}
        })
        self.assertFalse(progress.success_passed)


if __name__ == "__main__":
    unittest.main()
