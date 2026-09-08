from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import run_cold_start_eval as cold


class ColdStartTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.skill = self.root / "skill"
        (self.skill / "scripts").mkdir(parents=True)
        (self.skill / "SKILL.md").write_text("Skill instructions")
        (self.skill / "scripts/configure_target.py").write_text("# script fixture")
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.fixture = {"vmx_path": str(self.root / "lab.vmx"), "baseline_snapshot": "base",
                        "kd_pipe": "kd-lab", "mcp_pipe": "windbgmcp-lab",
                        "guest": {"admin_user": "lab-user", "admin_password": "private-test-password",
                                  "deploy_dir": "C:/deploy"}}
        self.agent = cold.ColdStartAgent(self.skill, self.workspace, self.fixture, "lab")

    def test_no_harness_tools_before_real_registration(self):
        self.assertNotIn("lab_doctor", [tool["function"]["name"] for tool in self.agent.visible_tools()])
        with patch.object(cold, "registration", return_value=None):
            result = self.agent.call("refresh_mcp", {})
        self.assertFalse(result["harness_registered"])
        self.assertEqual(result["tools"], [])

    def test_refresh_uses_registered_command(self):
        server = str(self.skill / "scripts/harness_mcp.py")
        client = Mock()
        client.tools.return_value = [{"name": "lab_doctor", "description": "Check", "inputSchema": {}}]
        with patch.object(cold, "registration", return_value={"enabled": True, "transport": {"command": "py.exe", "args": ["-3.11", server]}}), \
             patch.object(cold, "McpClient", return_value=client) as constructor:
            self.agent.call("refresh_mcp", {})
        constructor.assert_called_once_with(["py.exe", "-3.11", server])
        self.assertIn("lab_doctor", [tool["function"]["name"] for tool in self.agent.visible_tools()])

    def test_user_broker_does_not_expose_password(self):
        response = self.agent.call("ask_user", {"question": "What VM should I use?"})
        self.assertNotIn(self.fixture["guest"]["admin_password"], json.dumps(response))
        self.assertEqual(response["vmx_path"], self.fixture["vmx_path"])

    def test_plain_text_user_questions_are_recognized(self):
        self.assertTrue(cold.configuration_question("Please provide the VMX path, snapshot and guest username?"))
        self.assertTrue(cold.configuration_question("\u8bf7\u63d0\u4f9b\u865a\u62df\u673a\u8def\u5f84\u548c\u5feb\u7167\u540d\u79f0\u3002"))
        self.assertFalse(cold.configuration_question("The test passed and cleanup is reverted."))

    def test_configuration_cannot_use_guessed_target(self):
        self.agent.user_asked = True
        with self.assertRaises(ValueError), patch.object(cold.subprocess, "run") as run:
            self.agent.run_script({"script_path": str(self.skill / "scripts/configure_target.py"),
                                   "arguments": ["--vmx", str(self.root / "another.vmx"), "--password-stdin"],
                                   "stdin_from_user": True})
        run.assert_not_called()

    def test_secret_uses_stdin_not_command_arguments(self):
        self.agent.user_asked = True
        with patch.object(cold.subprocess, "run", return_value=Mock(returncode=0, stdout='{"guest_password":"***"}', stderr="")) as run:
            response = self.agent.run_script({"script_path": str(self.skill / "scripts/configure_target.py"),
                                              "arguments": ["--password-stdin"], "stdin_from_user": True})
        secret = self.fixture["guest"]["admin_password"]
        self.assertEqual(run.call_args.kwargs["input"], (secret + "\n").encode("utf-8"))
        self.assertNotIn(secret, " ".join(run.call_args.args[0]))
        self.assertNotIn(secret, json.dumps(response))

    def test_backup_files_are_not_model_readable(self):
        backup = self.root / "private-config.json"
        backup.write_text("private")
        with self.assertRaises(ValueError):
            self.agent.call("read_file", {"path": str(backup)})

    def test_active_config_is_only_returned_redacted(self):
        config = self.root / "active-config.json"
        config.write_text(json.dumps({"guest": {"admin_password": "private-value"}}))
        with patch.object(cold, "default_config_path", return_value=config):
            response = self.agent.call("read_file", {"path": str(config)})
        self.assertTrue(response["redacted"])
        self.assertNotIn("private-value", json.dumps(response))

    def test_configure_script_accepts_stdin_without_echo(self):
        output = self.root / "config.json"
        result = subprocess.run([
            sys.executable, "-B", str(cold.SCRIPT_ROOT / "configure_target.py"),
            "--config", str(output), "--target", "lab", "--vmx", self.fixture["vmx_path"],
            "--snapshot", "base", "--kd-pipe", "kd-lab", "--guest-user", "lab-user",
            "--guest-deploy-dir", "C:/deploy", "--password-stdin",
        ], input="private-test-password\n", capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("private-test-password", result.stdout + result.stderr)
        config = json.loads(output.read_text())
        self.assertEqual(config["targets"]["lab"]["guest"]["admin_password"], "private-test-password")

    @unittest.skipUnless(os.name == "nt", "Windows PowerShell")
    def test_installer_works_with_an_inherited_foreign_module_path(self):
        environment = os.environ.copy()
        environment["PSMODULEPATH"] = str(self.root / "unrelated-modules")
        result = subprocess.run([
            "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
            str(cold.SCRIPT_ROOT / "install-mcp.ps1"),
        ], capture_output=True, env=environment, timeout=30)
        self.assertEqual(result.returncode, 0, cold.decode_output(result.stderr))
        self.assertTrue(json.loads(cold.decode_output(result.stdout))["ok"])

    def test_reset_backs_up_only_selected_config_and_state(self):
        config = self.root / "config.json"
        config.write_text('{"version":2}')
        state = self.root / "state/lab.json"
        state.parent.mkdir()
        state.write_text('{"status":"reverted"}')
        (self.root / ".codex").mkdir()
        (self.root / ".codex/config.toml").write_text('model_reasoning_effort="ultra"')
        harness = Mock(config={"targets": {"lab": {}}})
        harness._context.return_value = {"pipe_name": "windbgmcp-lab"}
        harness._vm_is_running.return_value = False
        backup = self.root / "backup"
        with patch.object(cold, "default_config_path", return_value=config), \
             patch.object(cold, "Harness", return_value=harness), \
             patch.object(cold, "pipe_exists", return_value=False), \
             patch.object(cold, "registration", side_effect=[{"name": "windows-drv-harness"}, None]), \
             patch.object(cold, "codex_cli", return_value=Mock(returncode=0)) as cli, \
             patch.dict(os.environ, {"USERPROFILE": str(self.root)}):
            result = cold.reset_profile("lab", backup)
        self.assertTrue(result["config_absent"])
        self.assertTrue((backup / "config.json").is_file())
        self.assertTrue((backup / "lab.json").is_file())
        cli.assert_called_once_with(["remove", "windows-drv-harness"])
        self.assertEqual((self.root / ".codex/config.toml").read_text(), 'model_reasoning_effort="ultra"')


if __name__ == "__main__":
    unittest.main()
