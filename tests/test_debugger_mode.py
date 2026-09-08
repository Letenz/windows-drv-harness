from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/windows-drv-harness/scripts"))
import harness_core as core


class DebuggerModeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for name in ("vmrun.exe", "vmmon64.exe", "windbg.exe", "kd.exe", "msbuild.exe", "lab.vmx"):
            (self.root / name).touch()
        bundle = self.root / "windbg-mcp"
        bundle.mkdir()
        for name in ("windbg-mcp.exe", "mcpext.dll"):
            (bundle / name).touch()
        self.config_path = self.root / "config.json"
        self.config_path.write_text(json.dumps({
            "version": 2, "default_target": "lab",
            "host": {name + "_path": str(self.root / (name + ".exe"))
                     for name in ("windbg", "kd", "vmrun", "vmmon64", "msbuild")},
            "targets": {"lab": {"vmx_path": str(self.root / "lab.vmx"),
                "baseline_snapshot": "base", "kd_pipe": "kd-lab", "mcp_pipe": "mcp-lab",
                "guest": {"admin_user": "test", "admin_password": "test-only", "deploy_dir": "C:/deploy"}}},
        }))
        self.harness = core.Harness(self.config_path, self.root)

    def doctor(self):
        with patch.object(self.harness, "_vmrun", return_value=core.CommandOutput(0, "Total snapshots: 1\nbase\n", "")), \
             patch.object(core, "process_ids", return_value=[3]), \
             patch.object(core, "virtualkd_monitor", return_value={"DebuggerType": 2, "AutoInvokeDebugger": 0}):
            return self.harness.doctor("lab")

    def test_legacy_config_defaults_to_windbg(self):
        ctx = self.harness._context("lab")
        self.assertEqual(ctx["debugger_mode"], "windbg")
        self.assertEqual(Path(ctx["debugger_path"]).name, "windbg.exe")

    def test_cdb_mode_is_rejected_before_startup(self):
        self.harness.config["host"]["debugger_mode"] = "cdb"
        with patch.object(self.harness, "_vmrun") as vmrun, self.assertRaises(core.HarnessError) as caught:
            self.harness.start("lab")
        self.assertEqual(caught.exception.code, "debugger_mode_invalid")
        vmrun.assert_not_called()

    def test_kd_is_discovered_next_to_windbg(self):
        self.harness.config["host"].pop("kd_path")
        self.harness.config["host"]["debugger_mode"] = "kd"
        with patch.dict(os.environ, {"KD_PATH": ""}):
            self.assertEqual(Path(self.harness._context("lab")["debugger_path"]), self.root / "kd.exe")

    def test_kd_readiness_does_not_require_windbg(self):
        self.harness.config["host"]["debugger_mode"] = "kd"
        with patch.object(self.harness, "_find_windbg", return_value=""):
            result = self.doctor()
        self.assertTrue(result["ok"])
        self.assertFalse(result["checks"]["windbg"])
        self.assertEqual(result["debugger_mode"], "kd")

    def test_missing_kd_does_not_fall_back_to_gui(self):
        self.harness.config["host"]["debugger_mode"] = "kd"
        with patch.object(self.harness, "_find_kd", return_value=""):
            result = self.doctor()
        self.assertFalse(result["ok"])
        self.assertTrue(result["checks"]["windbg"])
        self.assertIn("debugger", result["failed_checks"])
        self.assertEqual(result["debugger_path"], "")

    @unittest.skipUnless(os.name == "nt", "Windows process launch flags")
    def test_kd_launch_has_no_console_or_inherited_mcp_io(self):
        self.harness.config["host"]["debugger_mode"] = "kd"
        ctx = self.harness._context("lab")
        ctx["mcpext"] = str(self.root / "skill with spaces" / "mcpext.dll")
        with patch.object(core.subprocess, "Popen") as launch:
            self.harness._launch_debugger(ctx, self.root / "kd.log", ctx["kd_pipe_endpoint"])
        args = launch.call_args.args[0]
        options = launch.call_args.kwargs
        for flag in ("-noio", "-bonc", "-lines", "-logo", "-k"):
            self.assertIn(flag, args)
        self.assertEqual(args[0], ctx["debugger_path"])
        command = args[args.index("-c") + 1]
        self.assertIn('.load .\\mcpext.dll;', command)
        self.assertNotIn(str(self.root), command)
        self.assertEqual(Path(options["cwd"]), Path(ctx["mcpext"]).parent)
        self.assertTrue(options["creationflags"] & subprocess.CREATE_NO_WINDOW)
        self.assertEqual(options["stdin"], subprocess.DEVNULL)
        self.assertEqual(options["stderr"], subprocess.STDOUT)
        self.assertEqual(Path(options["stdout"].name), self.root / "kd.console.log")

    def test_windbg_remains_a_gui_launch(self):
        ctx = self.harness._context("lab")
        with patch.object(core.subprocess, "Popen") as launch:
            self.harness._launch_debugger(ctx, self.root / "windbg.log", ctx["kd_pipe_endpoint"])
        self.assertNotIn("-noio", launch.call_args.args[0])
        self.assertNotIn("creationflags", launch.call_args.kwargs)

    def test_mode_change_does_not_restart_an_active_session(self):
        self.harness.config["host"]["debugger_mode"] = "kd"
        self.harness._write_state("lab", {"status": "running", "windbg_pid": 42})
        with patch.object(self.harness, "_require_start_fields"), \
             patch.object(core, "pipe_exists", return_value=True), \
             patch.object(core, "pid_running", return_value=True), \
             patch.object(self.harness, "reset") as reset, \
             patch.object(self.harness, "_launch_debugger") as launch, \
             self.assertRaises(core.HarnessError) as caught:
            self.harness.start("lab")
        self.assertEqual(caught.exception.code, "debugger_mode_changed")
        reset.assert_not_called()
        launch.assert_not_called()

    def test_reset_uses_generic_debugger_pid(self):
        self.harness.config["host"]["debugger_mode"] = "kd"
        self.harness._write_state("lab", {"status": "running", "debugger_pid": 42, "debugger_mode": "kd"})
        with patch.object(self.harness, "_vm_is_running", return_value=False), \
             patch.object(self.harness, "_vmrun"), patch.object(core, "pipe_exists", return_value=False), \
             patch.object(core, "wait_for_pipe_absent", return_value=True), \
             patch.object(core, "pid_running", return_value=False), patch.object(core, "terminate_pid") as stop:
            result = self.harness.reset("lab")
        self.assertTrue(result["ok"])
        stop.assert_called_once_with(42)

    def test_target_update_preserves_mode_unless_explicitly_changed(self):
        self.harness.config["host"]["debugger_mode"] = "kd"
        self.config_path.write_text(json.dumps(self.harness.config))
        script = Path(__file__).resolve().parents[1] / "skills/windows-drv-harness/scripts/configure_target.py"
        args = [sys.executable, "-B", str(script), "--config", str(self.config_path),
                "--target", "lab", "--vmx", str(self.root / "lab.vmx"), "--snapshot", "base",
                "--guest-user", "test", "--guest-deploy-dir", "C:/deploy", "--keep-password"]
        for extra, expected in (([], "kd"), (["--debugger-mode", "windbg"], "windbg")):
            result = subprocess.run(args + extra, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
            config = json.loads(self.config_path.read_text())
            self.assertEqual(config["host"]["debugger_mode"], expected)
            self.assertEqual(config["targets"]["lab"]["guest"]["admin_password"], "test-only")
            self.assertNotIn(b"test-only", result.stdout)


if __name__ == "__main__":
    unittest.main()
