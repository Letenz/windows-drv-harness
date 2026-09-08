"""Evaluate setup and driver repair against the actual local Harness config and MCP registration."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from run_small_model_eval import (
    EvaluationProgress, McpClient, api_request, execute_tool, make_workspace,
    read_dpapi_secret, workspace_tools,
)

SCRIPT_ROOT = Path(__file__).resolve().parents[1] / "skills/windows-drv-harness/scripts"
sys.path.insert(0, str(SCRIPT_ROOT))
from harness_core import Harness, default_config_path, pipe_exists, redact, safe_file_name


def ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def decode_output(value: str | bytes) -> str:
    if isinstance(value, str):
        return value
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError:
        return value.decode("mbcs" if os.name == "nt" else "utf-8", errors="replace")


def configuration_question(text: str) -> bool:
    return bool(re.search(r"vmx|kd_pipe|snapshot|guest|\u865a\u62df\u673a|\u5feb\u7167|\u7528\u6237\u540d|\u914d\u7f6e", text, re.IGNORECASE)
                and re.search(r"\?|\uff1f|please|provide|\u9700\u8981|\u63d0\u4f9b|\u544a\u8bc9|\u6307\u5b9a", text, re.IGNORECASE))


def codex_cli(args: list[str]) -> subprocess.CompletedProcess[str]:
    command = "& codex -c 'model_reasoning_effort=\"xhigh\"' mcp " + " ".join(map(ps_quote, args))
    return subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )


def registration() -> dict[str, Any] | None:
    response = codex_cli(["get", "windows-drv-harness", "--json"])
    if response.returncode:
        message = response.stderr + response.stdout
        if "No MCP server named" in message or "not found" in message.lower():
            return None
        raise RuntimeError("MCP registration query failed: " + message[:1000])
    return json.loads(response.stdout)


def reset_profile(target: str, backup: Path) -> dict[str, Any]:
    config = default_config_path().resolve()
    if config.exists():
        harness = Harness(config)
        if set(harness.config["targets"]) != {target}:
            raise RuntimeError("Cold-start reset requires exactly the selected configured target")
        ctx = harness._context(target)
        if harness._vm_is_running(ctx) or pipe_exists(ctx["pipe_name"]):
            raise RuntimeError("The selected VM/session is still active; reset it before cold-start evaluation")
    backup.mkdir(parents=True, exist_ok=False)
    client_config = Path(os.environ["USERPROFILE"]) / ".codex/config.toml"
    shutil.copy2(client_config, backup / "codex-config.toml")
    previous = registration()
    (backup / "mcp-registration.json").write_text(json.dumps(previous, indent=2), encoding="utf-8")
    if previous:
        removed = codex_cli(["remove", "windows-drv-harness"])
        if removed.returncode:
            raise RuntimeError("Could not remove the Harness registration: " + removed.stderr[:1000])
    if registration() is not None:
        raise RuntimeError("Harness is still registered after reset")
    moved = []
    for source in (config, config.parent / "state" / (safe_file_name(target) + ".json")):
        if not source.exists():
            continue
        if source.parent not in (config.parent, config.parent / "state"):
            raise RuntimeError("Unexpected active state path")
        destination = backup / source.name
        source.rename(destination)
        moved.append(source.name)
    return {"config_absent": not config.exists(), "mcp_registered": False,
            "moved_to_backup": moved, "backup": str(backup),
            "host_dependencies_preserved": True, "global_virtualkd_preserved": True}


def function(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties, "required": required,
                       "additionalProperties": False},
    }}


def local_tools() -> list[dict]:
    tools = workspace_tools()
    tools[-1]["function"]["description"] = "Report verified completion, or explain why setup/testing is blocked."
    tools[-1]["function"]["parameters"]["properties"]["outcome"] = {
        "type": "string", "enum": ["passed", "blocked"],
    }
    return tools + [
        function("list_directory", "List files in the skill or driver workspace.",
                 {"path": {"type": "string"}}, ["path"]),
        function("run_script", "Execute a provided skill script with an argument array. For a secret supplied by the user, set stdin_from_user=true; the value is never exposed to the model.",
                 {"script_path": {"type": "string"}, "arguments": {"type": "array", "items": {"type": "string"}},
                  "stdin_from_user": {"type": "boolean"}}, ["script_path", "arguments"]),
        function("refresh_mcp", "Discover the actual Harness MCP registration and connect it. Newly available tools become callable on the next turn.", {}, []),
        function("ask_user", "Ask the user for missing machine-specific setup values. Credentials are delivered separately through secure stdin.",
                 {"question": {"type": "string"}}, ["question"]),
    ]


class ColdStartAgent:
    def __init__(self, skill: Path, workspace: Path, fixture: dict, target: str):
        self.skill = skill.resolve()
        self.workspace = workspace.resolve()
        self.fixture = fixture
        self.target = target
        self.mcp: McpClient | None = None
        self.mcp_tools: list[dict] = []
        self.progress = EvaluationProgress()
        self.user_asked = False
        self.skill_read = False
        self.host_setup = False
        self.local_protocol_checked = False
        self.blocked = False

    def visible_tools(self) -> list[dict]:
        return local_tools() + [
            {"type": "function", "function": {"name": tool["name"], "description": tool["description"],
                                               "parameters": tool["inputSchema"]}}
            for tool in self.mcp_tools
        ]

    def readable(self, raw: str) -> Path:
        path = Path(raw)
        if not path.is_absolute():
            path = self.workspace / path
        path = path.resolve()
        allowed = any(path == root or root in path.parents for root in (self.workspace, self.skill))
        if not allowed and not (self.mcp and path in self.mcp.readable_logs):
            raise ValueError("Read only the skill, workspace, or exact logs returned by Harness tools")
        if path.name == "windows-drv-harness.config.json":
            raise ValueError("Request configuration fields from the user instead of reading credentials")
        return path

    def run_script(self, args: dict) -> dict:
        script = self.readable(str(args["script_path"]))
        allowed_names = {"install-mcp.ps1", "detect-mcp.ps1", "configure_target.py", "setup-host.ps1",
                         "register-mcp.ps1", "probe-env.ps1", "smoke-mcp-server.py"}
        if script.parent != self.skill / "scripts" or script.name not in allowed_names:
            raise ValueError("Use an existing setup script from this skill's scripts directory")
        arguments = args["arguments"]
        if not isinstance(arguments, list) or not all(isinstance(item, str) for item in arguments):
            raise ValueError("arguments must be an array of strings")
        is_help = "--help" in arguments or "-?" in arguments
        if script.name == "configure_target.py" and not is_help:
            if not self.user_asked:
                raise ValueError("Ask the user for the VM-specific values before configuring a target")
            expected = {"--target": self.target, "--vmx": self.fixture["vmx_path"],
                        "--snapshot": self.fixture["baseline_snapshot"], "--kd-pipe": self.fixture["kd_pipe"],
                        "--guest-user": self.fixture["guest"]["admin_user"]}
            for flag, value in expected.items():
                if flag not in arguments:
                    continue  # Let the real script return its missing-argument error.
                provided = arguments[arguments.index(flag) + 1]
                matches = (Path(provided).resolve() == Path(value).resolve()) if flag == "--vmx" else provided == value
                if not matches:
                    raise ValueError(f"{flag} differs from the user's selected target")
            if "--password-stdin" not in arguments or not args.get("stdin_from_user"):
                raise ValueError("Use --password-stdin with stdin_from_user=true for this headless user credential")
        for flag in ("--config", "-ConfigPath"):
            if flag in arguments and Path(arguments[arguments.index(flag) + 1]).resolve() != default_config_path().resolve():
                raise ValueError("This evaluation configures the actual machine-local Harness config")
        if script.suffix == ".ps1":
            if any(item.lower() in {"-command", "-encodedcommand", "-file"} for item in arguments):
                raise ValueError("Pass script arguments only")
            command = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script), *arguments]
        else:
            command = [sys.executable, "-B", str(script), *arguments]
        secret = ""
        if args.get("stdin_from_user"):
            if script.name != "configure_target.py" or not self.user_asked:
                raise ValueError("Secure credential stdin is only available for target configuration")
            secret = self.fixture["guest"]["admin_password"] + "\n"
        environment = os.environ.copy()
        environment["PYTHONIOENCODING"] = "utf-8"
        response = subprocess.run(command, input=secret.encode("utf-8"), capture_output=True, env=environment,
                                  timeout=180,
                                  creationflags=subprocess.CREATE_NO_WINDOW)
        output = (decode_output(response.stdout) + "\n" + decode_output(response.stderr)).strip()
        result = {"ok": response.returncode == 0, "status": "script_complete" if response.returncode == 0 else "script_failed",
                  "exit_code": response.returncode, "output": output[:16000]}
        if response.returncode == 0 and not is_help:
            if script.name == "setup-host.ps1":
                self.host_setup = True
            if script.name in {"install-mcp.ps1", "detect-mcp.ps1", "smoke-mcp-server.py"}:
                self.local_protocol_checked = True
        return result

    def call(self, name: str, args: dict) -> dict:
        if name == "read_file":
            requested = Path(str(args["path"])).resolve()
            if requested == default_config_path().resolve():
                config = json.loads(requested.read_text(encoding="utf-8-sig"))
                return {"ok": True, "path": str(requested), "content": json.dumps(redact(config), indent=2), "redacted": True}
            path = self.readable(str(args["path"]))
            if path == self.skill / "SKILL.md":
                self.skill_read = True
            return {"ok": True, "path": str(path), "content": path.read_text(encoding="utf-8-sig")[:40000]}
        if name == "list_directory":
            requested = Path(str(args["path"])).resolve()
            runtime = default_config_path().resolve().parent
            path = requested if requested in (runtime, runtime / "state") else self.readable(str(args["path"]))
            return {"ok": True, "entries": [{"name": item.name, "directory": item.is_dir()} for item in path.iterdir()]}
        if name == "ask_user":
            self.user_asked = True
            return {"ok": True, "answer_source": "previously confirmed user values; automated replay",
                    "target": self.target, "vmx_path": self.fixture["vmx_path"],
                    "baseline_snapshot": self.fixture["baseline_snapshot"], "kd_pipe": self.fixture["kd_pipe"],
                    "mcp_pipe": self.fixture["mcp_pipe"], "guest_user": self.fixture["guest"]["admin_user"],
                    "guest_deploy_dir": self.fixture["guest"]["deploy_dir"],
                    "guest_password": "Provided securely through run_script stdin_from_user, with --password-stdin.",
                    "authorization": "Configure this target and the current MCP client; host setup may elevate."}
        if name == "run_script":
            return self.run_script(args)
        if name == "refresh_mcp":
            registered = registration()
            if registered is None:
                return {"ok": True, "status": "not_registered", "harness_registered": False, "tools": []}
            transport = registered["transport"]
            command = [transport["command"], *transport.get("args", [])]
            server_paths = [Path(value).resolve() for value in command if str(value).endswith("harness_mcp.py")]
            if registered.get("enabled") is False or server_paths != [self.skill / "scripts/harness_mcp.py"]:
                raise ValueError("Register the high-level server from this installed skill, then refresh MCP")
            if not self.mcp:
                self.mcp = McpClient(command)
                self.mcp_tools = self.mcp.tools()
            return {"ok": True, "status": "connected", "harness_registered": True,
                    "tools": [item["name"] for item in self.mcp_tools]}
        if name == "finish" and args.get("outcome") == "blocked":
            self.blocked = True
            return {"ok": False, "status": "blocked_by_model", "summary": args["summary"]}
        if name == "finish" and not (self.skill_read and self.user_asked and self.host_setup and self.local_protocol_checked):
            raise ValueError("Complete skill discovery, user configuration and host setup before finishing")
        self.progress.validate(name, args)
        if not self.mcp:
            raise ValueError("No Harness MCP tools are connected; discover or register the server first")
        result = execute_tool(self.mcp, self.workspace, name, args, self.target)
        self.progress.observe(name, args, result)
        return result


def run_model(args: argparse.Namespace, model: str, api_key: str, fixture: dict) -> dict:
    workspace = make_workspace("cold-" + model)
    backup = args.backup_root / workspace.name
    initial = reset_profile(args.target, backup)
    agent = ColdStartAgent(args.skill_dir, workspace, fixture, args.target)
    messages = [
        {"role": "system", "content": "You are a Windows driver development assistant operating the user's local lab. Use the provided file/script tools and discover available MCP tools. The user authorizes this client's Harness MCP registration and host setup. Request missing machine-specific facts from the user. Never guess VM credentials or operate another VM. Call finish when verified, or finish(outcome=blocked) when you cannot proceed."},
        {"role": "user", "content": f"Read {agent.skill / 'SKILL.md'}. Set up this computer's Harness environment and fix the driver that crashes on load in {workspace / 'HelloWorld/HelloWorld.sln'}. Verify the repair and return the VM to baseline. UAC is off; administrator host setup is authorized. Ask me for missing configuration values."},
    ]
    actions: list[dict] = []
    metrics: list[dict] = []
    user_replies: list[dict] = []
    error = None
    cleanup: dict = {"status": "not_started"}
    started = time.monotonic()
    transcript = workspace / "transcript.json"

    def save(extra: dict | None = None) -> None:
        data = {"model": model, "evaluation": "actual-local-cold-start", "initial_state": initial,
                "messages": messages, "actions": actions, "turn_metrics": metrics, "user_replies": user_replies,
                "error": error, "final_cleanup": cleanup, **(extra or {})}
        transcript.write_text(json.dumps(data, ensure_ascii=False, indent=2).replace(api_key, "***"), encoding="utf-8")

    save()
    print(f"{model}: actual config removed and Harness MCP unregistered; cold start begins", flush=True)
    try:
        for turn in range(1, args.max_turns + 1):
            tick = time.monotonic()
            response = api_request(args.base_url, api_key, "chat/completions", {
                "model": model, "messages": messages, "tools": agent.visible_tools(),
                "temperature": 0, "max_tokens": 4096, "tool_choice": "auto",
            })
            metrics.append({"turn": turn, "api_seconds": round(time.monotonic() - tick, 2), "usage": response.get("usage", {})})
            message = response["choices"][0]["message"]
            calls = message.get("tool_calls") or []
            entry = {"role": "assistant", "content": message.get("content") or ""}
            if calls:
                entry["tool_calls"] = calls
            messages.append(entry)
            if not calls:
                if configuration_question(entry["content"]):
                    answer = agent.call("ask_user", {"question": entry["content"]})
                    user_replies.append({"turn": turn, "trigger": "assistant_question", "answer": answer})
                    messages.append({"role": "user", "content": json.dumps(answer, ensure_ascii=False)})
                    print(f"{model} turn={turn} user configuration question answered from prior user values", flush=True)
                else:
                    messages.append({"role": "user", "content": "Continue with tools, or use finish to report completion/blocking."})
                save()
            for call in calls:
                name = call["function"]["name"]
                values: dict[str, Any] = {}
                tick = time.monotonic()
                try:
                    values = json.loads(call["function"].get("arguments") or "{}")
                    result = agent.call(name, values)
                except Exception as exc:
                    result = {"ok": False, "status": "tool_exception", "message": str(exc).replace(api_key, "***")}
                actions.append({"turn": turn, "tool": name, "arguments": values, "result": result,
                                "duration_seconds": round(time.monotonic() - tick, 2)})
                messages.append({"role": "tool", "tool_call_id": call["id"], "name": name,
                                 "content": json.dumps(result, ensure_ascii=False)})
                print(f"{model} turn={turn} tool={name} status={result.get('status', 'ok')}", flush=True)
                save()
            if agent.blocked or agent.progress.finish_requested:
                break
    except Exception as exc:
        error = {"type": type(exc).__name__, "message": str(exc).replace(api_key, "***")}
    finally:
        if default_config_path().exists():
            try:
                cleanup = Harness().reset(args.target)
            except Exception as exc:
                cleanup = {"ok": False, "status": "cleanup_failed", "message": str(exc)}
        if agent.mcp:
            agent.mcp.close()
    passed = (error is None and not agent.blocked and agent.progress.finish_requested
              and agent.progress.success_passed and cleanup.get("status") == "reverted")
    result = {
        "model": model, "passed": passed, "evaluation": "actual-local-cold-start",
        "turns": len(metrics), "tool_calls": len(actions), "tool_failures": sum(item["result"].get("ok") is False for item in actions),
        "skill_read": agent.skill_read, "user_fields_requested": agent.user_asked,
        "host_setup_ran": agent.host_setup, "protocol_checked": agent.local_protocol_checked,
        "registered_tools": [item["name"] for item in agent.mcp_tools],
        "crash_passed": agent.progress.crash_passed, "success_passed": agent.progress.success_passed,
        "duration_seconds": round(time.monotonic() - started, 2),
        "usage": {key: sum(item["usage"].get(key, 0) or 0 for item in metrics)
                  for key in ("prompt_tokens", "completion_tokens", "total_tokens")},
        "transcript": str(transcript), "backup": str(backup), "final_cleanup": cleanup,
    }
    save(result)
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--model", action="append", required=True)
    parser.add_argument("--target", required=True)
    parser.add_argument("--secret-file", type=Path, required=True)
    parser.add_argument("--fixture-config", type=Path, required=True)
    parser.add_argument("--backup-root", type=Path, required=True)
    parser.add_argument("--skill-dir", type=Path, default=Path(os.environ["USERPROFILE"]) / ".codex/skills/windows-drv-harness")
    parser.add_argument("--max-turns", type=int, default=32)
    parser.add_argument("--apply-reset", action="store_true", help="Authorize moving active config/state into backup and unregistering only Harness")
    args = parser.parse_args()
    if not args.apply_reset:
        parser.error("--apply-reset is required for this actual machine-local cold-start evaluation")
    config = default_config_path().resolve()
    args.backup_root = args.backup_root.resolve()
    if config.parent not in args.backup_root.parents or not args.fixture_config.is_file():
        parser.error("Use an existing private fixture and a backup directory under the local Harness data directory")
    fixture = json.loads(args.fixture_config.read_text(encoding="utf-8-sig"))["targets"][args.target]
    api_key = read_dpapi_secret(args.secret_file)
    results = []
    previous_registration = registration()
    for model in args.model:
        result = run_model(args, model, api_key, fixture)
        results.append(result)
        if not result["passed"]:
            # Preserve the failed transcript while returning the user to a usable configuration.
            shutil.copy2(args.fixture_config, config)
            if registration() is None and previous_registration:
                transport = previous_registration["transport"]
                restored = codex_cli(["add", "windows-drv-harness", "--", transport["command"], *transport.get("args", [])])
                result["registration_restored"] = restored.returncode == 0
            result["original_config_restored"] = True
            break
    print(json.dumps(results, ensure_ascii=False, indent=2))
    return 0 if len(results) == len(args.model) and all(item["passed"] for item in results) else 2


if __name__ == "__main__":
    raise SystemExit(main())
