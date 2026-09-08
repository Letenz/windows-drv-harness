#!/usr/bin/env python3
"""Characterize real windbg-mcp command batching without touching any VM.

By default exit zero means the probes completed. --verify-fixes additionally
requires compatibility and regression assertions to pass.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

from run_small_model_eval import McpClient, SKILL_DIR


def decode_response(response):
    if "error" in response:
        return {"api_error": True, "payload": response["error"], "output": ""}
    result = response["result"]
    payload = json.loads(next(item["text"] for item in result["content"] if item["type"] == "text"))
    return {"api_error": bool(result.get("isError") or payload.get("ok") is False),
            "payload": payload, "output": payload.get("output", "")}


class Probe:
    def __init__(self, bundle, debugger, directory, debuggee=None):
        self.bundle = bundle.resolve()
        self.directory = directory
        self.directory.mkdir(parents=True)
        self.pipe = "windbgmcp-command-eval-" + uuid.uuid4().hex
        self.client = None
        self.process = None
        self.debugger = debugger
        self.debuggee = debuggee or [str(Path(os.environ["WINDIR"]) / "System32/cmd.exe"), "/c", "exit"]

    def __enter__(self):
        try:
            with (self.directory / "console.log").open("wb") as log:
                self.process = subprocess.Popen([
                    str(self.debugger), "-noio", "-logo", str(self.directory / "engine.log"),
                    "-c", ".load .\\mcpext.dll; !mcpext.start " + self.pipe, *self.debuggee,
                ], cwd=self.bundle, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                    creationflags=subprocess.CREATE_NO_WINDOW)
            deadline = time.monotonic() + 12
            while self.pipe not in os.listdir(r"\\.\pipe"):
                if self.process.poll() is not None or time.monotonic() >= deadline:
                    raise RuntimeError("Isolated probe did not expose its endpoint; inspect engine.log")
                time.sleep(0.1)
            self.client = McpClient([str(self.bundle / "windbg-mcp.exe"), "--pipe", self.pipe])
            session = self.call("wm_session", {})["payload"]
            if not session.get("attached") or session.get("target_kind") != "user":
                raise RuntimeError("Refusing a probe that is not attached to its isolated user-mode target")
            return self
        except Exception:
            self.__exit__(None, None, None)
            raise

    def call(self, name, args, timeout=12):
        start = time.perf_counter()
        response = self.client.request("tools/call", {"name": name, "arguments": args}, timeout=timeout)
        return decode_response(response) | {"elapsed_ms": round((time.perf_counter() - start) * 1000, 2)}

    def command(self, command, **extra):
        return self.call("wm_run_cmd", {"cmd": command, "timeout_ms": 5000, **extra})

    def pipeline(self, entries):
        expected = {}
        order = []
        started = time.perf_counter()
        for index, arguments in enumerate(entries):
            request_id = self.client.next_id
            self.client.next_id += 1
            expected[request_id] = index
            self.client._send({"jsonrpc": "2.0", "id": request_id, "method": "tools/call",
                               "params": {"name": "wm_run_cmd", "arguments": arguments}})
        results = {}
        deadline = time.monotonic() + 20
        while len(results) < len(expected):
            line = self.client._readline(max(1, int(deadline - time.monotonic())))
            if not line or time.monotonic() >= deadline:
                raise RuntimeError("Pipelined requests failed to complete")
            response = json.loads(line)
            request_id = response.get("id")
            if request_id not in expected or request_id in results:
                raise RuntimeError("Unexpected or duplicate pipelined response ID")
            order.append(expected[request_id])
            results[request_id] = decode_response(response)
        return {"response_order": order, "fifo": order == list(range(len(entries))),
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
                "results": [results[request_id] for request_id in expected]}

    def __exit__(self, *_):
        if self.client:
            self.client.close()
            self.client.process.wait(timeout=5)
        if self.process:
            # Only this newly created CDB and its owned debuggee are terminated.
            if self.process.poll() is None:
                subprocess.run(["taskkill", "/PID", str(self.process.pid), "/T", "/F"],
                               capture_output=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW)
            self.process.wait(timeout=5)


@dataclass
class Case:
    name: str
    command: object
    output: str | None = None
    error: bool | None = None
    note: str = ""


def verify_fixes(cases):
    by_name = {item["name"]: item for item in cases}
    checks = {}
    for name in ("invalid_first", "invalid_middle", "invalid_last", "missing_extension"):
        item = by_name.get(name, {})
        payload = item.get("payload", {})
        expected_index = 0 if name == "invalid_first" else 1
        states = [entry.get("status") for entry in payload.get("results", [])]
        checks[name] = (item.get("api_error") is True and payload.get("ok") is False
                        and payload.get("failed_command_index") == expected_index
                        and states[:expected_index] == ["succeeded"] * expected_index
                        and states[expected_index:expected_index + 1] == ["failed"]
                        and all(state == "not_executed" for state in states[expected_index + 1:])
                        and "AFTER_ERROR" not in item.get("output", "")
                        and (expected_index == 0 or "BEFORE_ERROR" in item.get("output", "")))
    file_case = by_name.get("failed_batch_file_capture", {})
    checks["partial_failure_file"] = (file_case.get("api_error") is True
                                      and file_case.get("file_matches_output") is True
                                      and file_case.get("payload", {}).get("output_file_written") is True
                                      and "PREFIX_BEFORE_FAILURE" in file_case.get("output", ""))
    file_error = by_name.get("failed_file_write_retains_output", {})
    checks["file_error_retains_output"] = (file_error.get("api_error") is True
                                           and file_error.get("payload", {}).get("output_file_written") is False
                                           and file_error.get("output") == "FILE_ERROR_EVIDENCE\n")
    short = by_name.get("timeout_100ms_sleep_1500ms", {}).get("payload", {})
    checks["deadline_skips_remaining"] = (short.get("ok") is False
                                          and short.get("err", {}).get("code") == "timeout"
                                          and short.get("commands_executed") == 1
                                          and short.get("commands_skipped") == 1
                                          and short.get("execution_may_continue") is False
                                          and "LATE_SUCCESS" not in short.get("output", ""))
    long = by_name.get("timeout_100ms_sleep_7000ms", {}).get("payload", {})
    checks["transport_timeout_is_unknown"] = (long.get("err", {}).get("code") == "timeout"
                                              and long.get("execution_may_continue") is True
                                              and long.get("safe_to_retry") is False
                                              and long.get("execution_state") == "unknown")
    queued = by_name.get("expired_queued_command", {}).get("payload", {})
    checks["expired_queue_not_executed"] = (queued.get("ok") is False
                                           and queued.get("commands_executed") == 0
                                           and queued.get("commands_skipped") == 1)
    for name in ("state_after_failed_batch", "state_after_timeout"):
        item = by_name.get(name, {})
        checks[name] = (item.get("api_error") is False
                        and "Evaluate expression: 1 =" in item.get("output", ""))
    for name in ("go_last", "go_last_trailing_semicolon", "go_last_trailing_newline", "go_in_middle"):
        item = by_name.get(name, {})
        if name == "go_in_middle":
            checks[name] = (item.get("api_error") is True and item.get("output") == ""
                            and item.get("payload", {}).get("err", {}).get("code") == "invalid_arg"
                            and item.get("elapsed_ms", 99999) < 1000)
        else:
            checks[name] = item.get("api_error") is False and item.get("output") == "BEFORE_GO\n"
        followup = by_name.get(name + "_next_command", {})
        checks[name + "_healthy"] = (by_name.get(name + "_session_after", {}).get("payload", {}).get("attached") is True
                                      and followup.get("api_error") is False
                                      and followup.get("output") == "NEXT_CALL\n")
    guard_state = by_name.get("preflight_state_unchanged", {})
    checks["preflight_before_side_effect"] = (guard_state.get("api_error") is False
                                              and "Evaluate expression: 0 =" in guard_state.get("output", ""))
    return checks


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, default=SKILL_DIR / "windbg-mcp")
    parser.add_argument("--debugger", type=Path, default=Path(
        r"C:\Program Files (x86)\Windows Kits\10\Debuggers\x64\cdb.exe"))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--verify-fixes", action="store_true")
    ns = parser.parse_args()
    root = ns.output.resolve().parent
    if root.exists() and any(root.iterdir()):
        parser.error("Use a fresh --output directory so prior probe evidence is not overwritten.")
    root.mkdir(parents=True, exist_ok=True)
    report = {"scope": "Real native MCP + isolated CDB user-mode targets; no VM operations",
              "verification_mode": ns.verify_fixes, "cases": [],
              "binary_sha256": {name: hashlib.sha256((ns.bundle / name).read_bytes()).hexdigest()
                                for name in ("windbg-mcp.exe", "mcpext.dll")}}

    def save():
        ns.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    def add(name, result, **detail):
        report["cases"].append({"name": name, **detail, **result})
        save()
        payload = result.get("payload", {})
        print(json.dumps({"case": name, "api_error": result.get("api_error"),
                          "error_code": payload.get("err", {}).get("code"),
                          "contract_met": detail.get("contract_met"),
                          "elapsed_ms": result.get("elapsed_ms"),
                          "output_preview": result.get("output", "")[:240]}), flush=True)

    cases = [
        Case("semicolon", ".echo A; .echo B", "A\nB\n", False),
        Case("lf", ".echo A\n.echo B", "A\nB\n", False, "Tool schema advertises newline batching"),
        Case("crlf", ".echo A\r\n.echo B", "A\nB\n", False),
        Case("cr", ".echo A\r.echo B", "A\nB\n", False),
        Case("literal_backslash_n", r".echo A\n.echo B", note="Double-escaped newline from an AI"),
        Case("semicolon_and_newline", ".echo A;\n.echo B", "A\nB\n", False),
        Case("blank_lines", ".echo A\n\n.echo B", "A\nB\n", False),
        Case("tabs_and_spaces", " \t.echo A ; \t.echo B  ", "A\nB\n", False),
        Case("leading_trailing_semicolons", ";; .echo A; .echo B;;", "A\nB\n", False),
        Case("two_expressions", "? 1+1; ? 2+2", error=False),
        Case("newline_expressions", "? 1+1\n? 2+2", error=False),
        Case("quoted_semicolon", r'.printf "A;B\n"; .echo C', "A;B\nC\n", False),
        Case("unicode_echo", ".echo \u7532; .echo \u4e59", "\u7532\n\u4e59\n", False),
        Case("markdown_fenced", "```text\n.echo A;\n.echo B\n```", error=True),
        Case("shell_style_separator", ".echo A && .echo B", note="Shell operators are not debugger command separators"),
        Case("conditional", ".if (1) { .echo A; .echo B } .else { .echo WRONG }; .echo C", "A\nB\nC\n", False),
        Case("multiline_conditional", ".if (1) {\n.echo A;\n.echo B;\n}; .echo C", "A\nB\nC\n", False),
        Case("comment_swallows_tail", "* comment; .echo NOT_EXECUTED", "", False, "WinDbg comment syntax"),
        Case("comment_in_middle", ".echo A; * comment; .echo NOT_EXECUTED", note="Comment consumes the remaining line"),
        Case("alias_swallows_tail", "as BatchProbeAlias VALUE; .echo NOT_EXECUTED", note="Alias commands consume the rest of the line"),
        Case("invalid_first", "? __BATCH_MISSING__; .echo AFTER_ERROR", note="Capture loss and stop behavior"),
        Case("invalid_middle", ".echo BEFORE_ERROR; ? __BATCH_MISSING__; .echo AFTER_ERROR"),
        Case("invalid_last", ".echo BEFORE_ERROR; ? __BATCH_MISSING__"),
        Case("missing_extension", ".echo BEFORE_ERROR; !batch_probe_missing_extension.fake; .echo AFTER_ERROR"),
        Case("invalid_memory_read", "db 0 L4; .echo AFTER_READ"),
        Case("empty_string", "", error=True),
        Case("whitespace_only", " \t\r\n ", note="Must not repeat the last command"),
        Case("newline_only", "\n", "", False),
        Case("command_array", [".echo A", ".echo B"], error=True),
        Case("null_command", None, error=True),
        Case("quit_in_batch", ".echo MUST_NOT_EXECUTE; q", error=True),
        Case("quoted_quit_word", r'.printf "text; q; text\n"; .echo AFTER', "text; q; text\nAFTER\n", False),
        Case("quoted_unload_word", r'.printf "literal .unload only\n"; .echo AFTER', "literal .unload only\nAFTER\n", False),
        Case("alias_literal_lifecycle", "as BatchLiteral value; q; .unload\n.echo ALIAS_OK", "ALIAS_OK\n", False),
        Case("nested_go_rejected", ".if (1) { g }; .echo AFTER_GO", "", True),
        Case("nested_j_rejected", ".if (1) { j (1) 'g'; 'r' }", "", True),
        Case("unbalanced_quote", '.echo BEFORE; .printf "broken', "", True),
        Case("too_many_commands", ";".join([".echo NOT_EXECUTED"] * 65), "", True),
        Case("embedded_nul", ".echo BEFORE\0; .echo AFTER", "", True),
    ]
    try:
        with Probe(ns.bundle, ns.debugger, root / "syntax") as probe:
            descriptor = next(item for item in probe.client.tools() if item["name"] == "wm_run_cmd")
            report["descriptor"] = descriptor
            for case in cases:
                result = probe.command(case.command)
                checks = []
                if case.output is not None:
                    checks.append(result["output"].replace("\r\n", "\n") == case.output)
                if case.error is not None:
                    checks.append(result["api_error"] == case.error)
                add(case.name, result, command=case.command, expected_output=case.output,
                    expected_error=case.error, contract_met=all(checks) if checks else None, note=case.note)
                health = probe.call("wm_session", {})
                if health["api_error"] or not health["payload"].get("attached"):
                    raise RuntimeError("Probe lost attachment after " + case.name)
            add("pseudo_register_init", probe.command("r @$t0=0; ? @$t0"))
            add("preflight_batch_rejected", probe.command("r @$t0=9; g; .echo AFTER_GO"))
            add("preflight_state_unchanged", probe.command("? @$t0"))
            add("pseudo_register_persists", probe.command("? @$t0"))
            add("state_before_and_after_error", probe.command("r @$t0=1; ? __BATCH_MISSING__; r @$t0=2"))
            add("state_after_failed_batch", probe.command("? @$t0"))
            failed_output = root / "failed-batch-output.txt"
            result = probe.command(".echo PREFIX_BEFORE_FAILURE; ? __BATCH_MISSING__; .echo AFTER_ERROR",
                                   output_file=str(failed_output))
            add("failed_batch_file_capture", result,
                file_exists=failed_output.exists(), file_bytes=failed_output.stat().st_size if failed_output.exists() else None,
                file_matches_output=(failed_output.exists() and failed_output.read_text(encoding="utf-8") == result["output"]))
            add("failed_file_write_retains_output", probe.command(".echo FILE_ERROR_EVIDENCE",
                output_file=str(root / "missing-parent" / "output.txt")))

            entries = [{"cmd": f".echo PIPE_{index:03d}", "timeout_ms": 5000} for index in range(40)]
            for index in (7, 17, 27, 37):
                entries[index]["cmd"] = ["invalid-array"]
            burst = probe.pipeline(entries)
            valid = all(
                item["api_error"] if index in (7, 17, 27, 37)
                else not item["api_error"] and item["output"].strip() == f"PIPE_{index:03d}"
                for index, item in enumerate(burst["results"]))
            add("pipelined_40_requests", burst, contract_met=valid and burst["fifo"], request_count=40)
            repeated = [probe.command(".echo REPEAT_A; .echo REPEAT_B") for _ in range(30)]
            add("repeat_30_batches", {"results": repeated},
                contract_met=all(not item["api_error"] and item["output"] == "REPEAT_A\nREPEAT_B\n" for item in repeated))

            long_command = (r'.for (r @$t0=0; @$t0<0n4000; r @$t0=@$t0+1) '
                            r'{ .printf "%04d-ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-END\n", @$t0 }; .echo LARGE_TAIL')
            inline = probe.command(long_command, timeout_ms=10000)
            add("large_inline_output", inline,
                contract_met=(not inline["api_error"] and inline["payload"].get("truncated_in_response") is True
                              and "LARGE_TAIL" in inline["output"]))
            output_file = root / "large-output.txt"
            streamed = probe.command(long_command, timeout_ms=10000, output_file=str(output_file), preview_bytes=64)
            file_data = output_file.read_bytes() if output_file.exists() else b""
            add("large_file_output", streamed, file_bytes=len(file_data),
                file_sha256=hashlib.sha256(file_data).hexdigest(),
                contract_met=(not streamed["api_error"] and len(file_data) == streamed["payload"].get("bytes_total")
                              and file_data.startswith(b"0000-") and file_data.endswith(b"LARGE_TAIL\n")))
            unicode_line = "\u7532\u4e59" * 10
            unicode_command = (".for (r @$t0=0; @$t0<0n6000; r @$t0=@$t0+1) { .echo "
                               + unicode_line + " }; .echo UTF8_TAIL")
            unicode_file = root / "unicode-\u4e2d\u6587.txt"
            unicode_result = probe.command(unicode_command, timeout_ms=10000,
                                           output_file=str(unicode_file), preview_bytes=1)
            unicode_data = unicode_file.read_text(encoding="utf-8") if unicode_file.exists() else ""
            add("unicode_file_chunks_and_preview", unicode_result,
                contract_met=(not unicode_result["api_error"] and unicode_data == (unicode_line + "\n") * 6000 + "UTF8_TAIL\n"
                              and "\ufffd" not in unicode_result["output"]
                              and unicode_result["payload"].get("truncated_in_response") is True
                              and unicode_result["payload"].get("output_file_written") is True))

        with Probe(ns.bundle, ns.debugger, root / "timeout") as probe:
            add("short_timeout_init", probe.command("r @$t0=0"))
            add("timeout_100ms_sleep_1500ms", probe.command(".sleep 0n1500; .echo LATE_SUCCESS", timeout_ms=100),
                note="Measure whether timeout_ms limits engine execution")
            add("timeout_100ms_sleep_7000ms", probe.command("r @$t0=1; .sleep 0n7000; r @$t0=2; .echo LATE_SIDE_EFFECT", timeout_ms=100),
                note="Bounded command; test whether transport timeout cancels queued engine work")
            add("expired_queued_command", probe.command("r @$t0=3", timeout_ms=100))
            add("state_after_timeout", probe.command("? @$t0; .echo RECOVERED"))

        pythonw = Path(sys.executable).with_name("pythonw.exe")
        program = "import ctypes,time; time.sleep(0.5); ctypes.windll.kernel32.DebugBreak(); time.sleep(60)"
        for name, command in (("go_last", ".echo BEFORE_GO; g"),
                              ("go_last_trailing_semicolon", ".echo BEFORE_GO; g;"),
                              ("go_last_trailing_newline", ".echo BEFORE_GO; g\n"),
                              ("go_in_middle", ".echo BEFORE_GO; g; .echo AFTER_GO")):
            with Probe(ns.bundle, ns.debugger, root / name,
                       [str(pythonw), "-B", "-c", program]) as probe:
                result = probe.command(command, timeout_ms=1000)
                add(name, result, command=command)
                time.sleep(1)
                try:
                    add(name + "_session_after", probe.call("wm_session", {}, timeout=8))
                    add(name + "_next_command", probe.command(".echo NEXT_CALL", timeout_ms=1000))
                except RuntimeError as exc:
                    add(name + "_followup_timeout", {"api_error": True, "output": "",
                        "payload": {"client_error": str(exc)}}, note="Probe cleanup terminates only its own debugger and debuggee")
    except Exception as exc:
        report["fatal_error"] = str(exc)
    finally:
        report["case_count"] = len(report["cases"])
        report["probes_completed"] = not bool(report.get("fatal_error"))
        report["contract_failures"] = [item["name"] for item in report["cases"] if item.get("contract_met") is False]
        if ns.verify_fixes:
            report["regression_checks"] = verify_fixes(report["cases"])
            report["regression_failures"] = [name for name, passed in report["regression_checks"].items() if not passed]
        report["probe_endpoints_absent"] = not any(name.startswith("windbgmcp-command-eval-") for name in os.listdir(r"\\.\pipe"))
        save()
        print(json.dumps({key: report.get(key) for key in ("case_count", "contract_failures", "regression_failures", "fatal_error", "probe_endpoints_absent")}
                         | {"report": str(ns.output)}), flush=True)
    failed = (report.get("fatal_error") or (ns.verify_fixes and
              (report["contract_failures"] or report["regression_failures"] or not report["probe_endpoints_absent"])))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
