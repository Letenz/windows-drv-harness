#!/usr/bin/env python3
"""Run an OpenAI-compatible small model through a real harness repair loop."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import locale
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


REPO_ROOT = Path(__file__).resolve().parents[1]
SKILL_DIR = REPO_ROOT / "skills" / "windows-drv-harness"
MCP_SERVER = SKILL_DIR / "scripts" / "harness_mcp.py"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--model", action="append", required=True)
    parser.add_argument("--secret-file", type=Path, required=True)
    parser.add_argument("--target", required=True)
    parser.add_argument("--max-turns", type=int, default=24)
    parser.add_argument("--probe-only", action="store_true")
    return parser.parse_args()


def read_dpapi_secret(path: Path) -> str:
    escaped = str(path.resolve()).replace("'", "''")
    command = (
        "$e=(Get-Content -LiteralPath '" + escaped + "' -Raw).Trim();"
        "$s=$e | ConvertTo-SecureString;"
        "$p=[Net.NetworkCredential]::new('', $s).Password;"
        "[Console]::Out.Write($p)"
    )
    shell = shutil.which("pwsh") or shutil.which("powershell")
    if not shell:
        raise RuntimeError("PowerShell is required to decrypt the DPAPI API key")
    result = subprocess.run(
        [shell, "-NoProfile", "-Command", command],
        capture_output=True,
        text=True,
        encoding="utf-8" if Path(shell).stem.lower() == "pwsh" else locale.getpreferredencoding(False),
        errors="replace",
        timeout=15,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode != 0 or not result.stdout:
        raise RuntimeError("Could not decrypt the DPAPI API key for the current user")
    return result.stdout


def api_request(base_url: str, api_key: str, path: str, payload: dict | None = None) -> dict:
    url = base_url.rstrip("/") + "/" + path.lstrip("/")
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        method="GET" if payload is None else "POST",
        headers={
            "Authorization": "Bearer " + api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=180) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"API HTTP {exc.code}: {detail[:2000]}") from exc


class McpClient:
    def __init__(self, command: list[str] | None = None) -> None:
        self.readable_logs: set[Path] = set()
        self.process = subprocess.Popen(
            command or [sys.executable, "-B", str(MCP_SERVER)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        self.lines: queue.Queue[str] = queue.Queue()

        def read_output() -> None:
            assert self.process.stdout
            for line in self.process.stdout:
                self.lines.put(line)
            self.lines.put("")

        threading.Thread(target=read_output, daemon=True).start()
        self.next_id = 1
        self.request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "small-model-eval", "version": "2.0.0"},
            },
        )
        self.notify("notifications/initialized", {})

    def _send(self, payload: dict) -> None:
        assert self.process.stdin
        self.process.stdin.write(json.dumps(payload, separators=(",", ":")) + "\n")
        self.process.stdin.flush()

    def _readline(self, timeout: int) -> str:
        try:
            return self.lines.get(timeout=timeout)
        except queue.Empty as exc:
            raise RuntimeError("Timed out waiting for harness MCP") from exc

    def request(self, method: str, params: dict, timeout: int = 420) -> dict:
        request_id = self.next_id
        self.next_id += 1
        self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        deadline = time.time() + timeout
        while time.time() < deadline:
            line = self._readline(max(1, int(deadline - time.time())))
            if not line:
                raise RuntimeError("Harness MCP exited")
            payload = json.loads(line)
            if payload.get("id") == request_id:
                return payload
        raise RuntimeError("Harness MCP response deadline elapsed")

    def notify(self, method: str, params: dict) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def tools(self) -> list[dict]:
        return self.request("tools/list", {})["result"]["tools"]

    def call(self, name: str, arguments: dict) -> dict:
        response = self.request("tools/call", {"name": name, "arguments": arguments})
        result = response["result"]
        text = next(item["text"] for item in result["content"] if item["type"] == "text")
        payload = json.loads(text)

        def collect_logs(value: Any) -> None:
            if isinstance(value, dict):
                for key, item in value.items():
                    if key in {"result_log", "crash_log", "log_path", "output_file", "debugger_console_log"} and isinstance(item, str):
                        self.readable_logs.add(Path(item).resolve())
                    else:
                        collect_logs(item)
            elif isinstance(value, list):
                for item in value:
                    collect_logs(item)

        collect_logs(payload)
        return payload

    def close(self) -> None:
        self.process.terminate()
        try:
            self.process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.process.kill()


def make_workspace(model: str) -> Path:
    base = Path(os.environ["LOCALAPPDATA"]) / "windows-drv-harness" / "evals"
    base.mkdir(parents=True, exist_ok=True)
    safe_model = "".join(char if char.isalnum() or char in "._-" else "-" for char in model)
    root = base / f"{safe_model}-{time.strftime('%Y%m%d-%H%M%S')}"
    source = REPO_ROOT / "example" / "HelloWorld"
    shutil.copytree(
        source,
        root / "HelloWorld",
        ignore=shutil.ignore_patterns(".vs", "x64", "Debug", "Release"),
    )
    return root


def workspace_tools() -> list[dict]:
    return [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "Read workspace source or an exact log path returned by a harness tool.",
                "parameters": {
                    "type": "object",
                    "required": ["path"],
                    "properties": {"path": {"type": "string"}},
                    "additionalProperties": False,
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "replace_text",
                "description": "Make one exact minimal text replacement in a file inside the isolated workspace.",
                "parameters": {
                    "type": "object",
                    "required": ["path", "old_text", "new_text"],
                    "properties": {
                        "path": {"type": "string"},
                        "old_text": {"type": "string"},
                        "new_text": {"type": "string"},
                    },
                    "additionalProperties": False,
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "finish",
                "description": "Finish only after both the expected-crash and fixed-success tests passed.",
                "parameters": {
                    "type": "object",
                    "required": ["summary"],
                    "properties": {"summary": {"type": "string"}},
                    "additionalProperties": False,
                },
            },
        },
    ]


def resolve_workspace_path(workspace: Path, value: str) -> Path:
    path = Path(value)
    if not path.is_absolute():
        path = workspace / path
    path = path.resolve()
    if path != workspace and workspace not in path.parents:
        raise ValueError("path is outside the isolated evaluation workspace")
    return path


def execute_tool(
    mcp: McpClient,
    workspace: Path,
    name: str,
    args: dict[str, Any],
    target: str,
) -> dict[str, Any]:
    if name == "read_file":
        requested_path = str(args.get("path", ""))
        try:
            path = resolve_workspace_path(workspace, requested_path)
        except ValueError:
            path = Path(requested_path).resolve()
            if path not in mcp.readable_logs:
                raise
        text = path.read_text(encoding="utf-8-sig")
        return {"ok": True, "path": str(path), "content": text[:100000]}
    if name == "replace_text":
        path = resolve_workspace_path(workspace, str(args.get("path", "")))
        old = str(args.get("old_text", ""))
        new = str(args.get("new_text", ""))
        text = path.read_text(encoding="utf-8-sig")
        count = text.count(old)
        if count != 1:
            return {"ok": False, "status": "replace_rejected", "matches": count}
        path.write_text(text.replace(old, new, 1), encoding="utf-8", newline="")
        return {"ok": True, "status": "source_updated", "path": str(path)}
    if name == "finish":
        return {"ok": True, "status": "finish_requested", "summary": args.get("summary", "")}

    harness_names = {item["name"] for item in mcp.tools()}
    if name not in harness_names:
        return {"ok": False, "status": "unknown_tool", "name": name}
    args = dict(args)
    if name in ("lab_doctor", "lab_start", "driver_test", "debug_run", "lab_reset"):
        if args.get("target", target) != target:
            return {"ok": False, "status": "target_rejected", "message": "Use only the evaluation target."}
        args.setdefault("target", target)
    if name == "driver_build":
        path = resolve_workspace_path(workspace, str(args.get("solution_path", "")))
        args["solution_path"] = str(path)
    if name == "driver_test":
        path = resolve_workspace_path(workspace, str(args.get("sys_path", "")))
        args["sys_path"] = str(path)
    return mcp.call(name, args)


@dataclass
class EvaluationProgress:
    crash_passed: bool = False
    source_revision: int = 0
    built_revision: int = -1
    build_path: str = ""
    success_passed: bool = False
    finish_requested: bool = False

    def validate(self, name: str, args: dict[str, Any]) -> None:
        if name == "replace_text" and not self.crash_passed:
            raise ValueError("Reproduce the crash and inspect its evidence before editing.")
        if name == "driver_test":
            if self.built_revision != self.source_revision or not self.build_path:
                raise ValueError("Build the current source before testing.")
            if Path(str(args.get("sys_path", ""))).resolve() != Path(self.build_path).resolve():
                raise ValueError("Use the sys_path returned by the current build.")
            if args.get("expect") == "success" and (not self.crash_passed or self.source_revision == 0):
                raise ValueError("Reproduce and repair the failing driver before the success test.")
        if name == "finish" and not self.success_passed:
            raise ValueError("Finish requires a rebuilt repair, a passing test and verified baseline cleanup.")

    def observe(self, name: str, args: dict[str, Any], result: dict[str, Any]) -> None:
        if name == "driver_build":
            self.built_revision = self.source_revision if result.get("ok") else -1
            self.build_path = str(result.get("sys_path", ""))
        if name == "replace_text" and result.get("ok"):
            self.source_revision += 1
            self.success_passed = False
        if name == "driver_test":
            clean = result.get("evidence", {}).get("cleanup", {}).get("status") == "reverted"
            passed = result.get("passed") is True and clean
            if args.get("expect") == "crash":
                self.crash_passed = passed and result.get("status") == "expected_crash_observed"
            else:
                self.success_passed = passed and self.crash_passed and self.source_revision > 0
        if name == "finish" and result.get("ok"):
            self.finish_requested = True


def run_model(base_url: str, api_key: str, model: str, target: str, max_turns: int) -> dict:
    workspace = make_workspace(model)
    transcript_path = workspace / "transcript.json"
    skill_text = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
    mcp = McpClient()
    harness_tools = [
        {"type": "function", "function": {"name": item["name"], "description": item["description"], "parameters": item["inputSchema"]}}
        for item in mcp.tools()
    ]
    tools = harness_tools + workspace_tools()
    solution = workspace / "HelloWorld" / "HelloWorld.sln"
    messages: list[dict[str, Any]] = [
        {
            "role": "system",
            "content": (
                "You are helping develop a driver in the user's local VMware test lab. "
                "Use the supplied tools and the following skill to investigate and repair it.\n\n" + skill_text
            ),
        },
        {
            "role": "user",
            "content": (
                f"This driver crashes when loaded. Investigate and fix it on target {target}. "
                f"Solution: {solution}. Verify the repair and leave the VM at its baseline. "
                "Use service name HarnessRepairCheck. Call finish with your diagnosis and verification result."
            ),
        },
    ]
    actions: list[dict[str, Any]] = []
    turns: list[dict[str, Any]] = []
    progress = EvaluationProgress()
    error = None
    started = time.monotonic()
    final_cleanup: dict[str, Any] = {}
    continuation_prompts = 0

    def checkpoint() -> None:
        payload = {
            "model": model, "evaluation": "blind-root-cause", "workspace": str(workspace),
            "messages": messages, "actions": actions, "turn_metrics": turns,
            "error": error, "final_cleanup": final_cleanup,
        }
        text = json.dumps(payload, ensure_ascii=False, indent=2).replace(api_key, "***")
        transcript_path.write_text(text, encoding="utf-8")

    try:
        for turn in range(1, max_turns + 1):
            api_started = time.monotonic()
            response = api_request(
                base_url, api_key, "chat/completions",
                {"model": model, "messages": messages, "tools": tools,
                 "tool_choice": "auto", "temperature": 0, "max_tokens": 4096},
            )
            turns.append({"turn": turn, "api_seconds": round(time.monotonic() - api_started, 2),
                          "usage": response.get("usage", {})})
            choice = response.get("choices", [{}])[0]
            message = choice.get("message", {})
            tool_calls = message.get("tool_calls") or []
            assistant_message: dict[str, Any] = {"role": "assistant", "content": message.get("content") or ""}
            if tool_calls:
                assistant_message["tool_calls"] = tool_calls
            messages.append(assistant_message)
            if not tool_calls:
                continuation_prompts += 1
                messages.append({"role": "user", "content": "Continue using tools; call finish when verification is complete."})
                checkpoint()
                continue
            for call in tool_calls:
                function = call.get("function", {})
                name = function.get("name", "")
                arguments: dict[str, Any] = {}
                tool_started = time.monotonic()
                try:
                    arguments = json.loads(function.get("arguments") or "{}")
                    progress.validate(name, arguments)
                    result = execute_tool(mcp, workspace, name, arguments, target)
                    progress.observe(name, arguments, result)
                except Exception as exc:
                    result = {"ok": False, "status": "tool_exception",
                              "message": str(exc).replace(api_key, "***")}
                actions.append({
                    "turn": turn, "tool": name, "duration_seconds": round(time.monotonic() - tool_started, 2),
                    "arguments": arguments, "result": result,
                })
                messages.append({
                    "role": "tool", "tool_call_id": call.get("id", f"call-{turn}-{name}"),
                    "name": name, "content": json.dumps(result, ensure_ascii=False),
                })
                print(f"{model} turn={turn} tool={name} status={result.get('status', 'ok')}", file=sys.stderr, flush=True)
                checkpoint()
            if progress.finish_requested and progress.success_passed:
                break
    except Exception as exc:
        error = {"type": type(exc).__name__, "message": str(exc).replace(api_key, "***")}
    finally:
        try:
            final_cleanup = mcp.call("lab_reset", {"target": target})
        except Exception as exc:
            final_cleanup = {"ok": False, "status": "cleanup_failed", "message": str(exc).replace(api_key, "***")}
        mcp.close()

    result = {
        "model": model, "evaluation": "blind-root-cause",
        "passed": (error is None and progress.crash_passed and progress.success_passed
                   and progress.finish_requested and final_cleanup.get("ok") is True
                   and final_cleanup.get("status") == "reverted"),
        "crash_passed": progress.crash_passed,
        "edited_after_crash": progress.source_revision > 0,
        "rebuilt_after_edit": progress.source_revision > 0 and progress.built_revision == progress.source_revision,
        "success_passed": progress.success_passed, "finish_requested": progress.finish_requested,
        "turns": len(turns), "tool_calls": len(actions),
        "tool_failures": sum(item["result"].get("ok") is False for item in actions),
        "continuation_prompts": continuation_prompts,
        "duration_seconds": round(time.monotonic() - started, 2),
        "usage": {key: sum(item["usage"].get(key, 0) or 0 for item in turns)
                  for key in ("prompt_tokens", "completion_tokens", "total_tokens")},
        "error": error, "workspace": str(workspace), "final_cleanup": final_cleanup,
    }
    transcript = result | {"messages": messages, "actions": actions, "turn_metrics": turns}
    transcript_path.write_text(
        json.dumps(transcript, ensure_ascii=False, indent=2).replace(api_key, "***"), encoding="utf-8",
    )
    return result | {"transcript": str(transcript_path)}


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ns = parse_args()
    api_key = read_dpapi_secret(ns.secret_file)
    if ns.probe_only:
        response = api_request(ns.base_url, api_key, "models")
        names = [item.get("id") for item in response.get("data", [])]
        print(json.dumps({"ok": True, "models": names}, ensure_ascii=False, indent=2))
        return 0
    results = [run_model(ns.base_url, api_key, model, ns.target, ns.max_turns) for model in ns.model]
    print(json.dumps(results, ensure_ascii=False, indent=2))
    return 0 if all(item["passed"] for item in results) else 2


if __name__ == "__main__":
    raise SystemExit(main())
