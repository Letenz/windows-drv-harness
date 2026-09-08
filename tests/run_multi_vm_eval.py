#!/usr/bin/env python3
"""Live isolation checks through independent, real harness MCP clients."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import threading
import time

from run_small_model_eval import McpClient, SKILL_DIR

sys.path.insert(0, str(SKILL_DIR / "scripts"))
from harness_core import Harness, main_kd_pipes, named_pipes, pid_running, process_ids, redact


def distinct_sessions(results: dict, contexts: dict) -> bool:
    if len(results) != 2 or results.keys() != contexts.keys():
        return False
    pids, endpoints = set(), set()
    for target, result in results.items():
        session = result.get("session", {})
        if (not result.get("ok") or not session.get("attached")
                or session.get("pipe_endpoint") != contexts[target]["pipe_endpoint"]
                or result.get("mcp_pipe") != contexts[target]["pipe_endpoint"]
                or result.get("kd_pipe") != contexts[target]["kd_pipe_endpoint"]):
            return False
        pids.add(result.get("windbg_pid"))
        endpoints.add(session.get("pipe_endpoint"))
    return (len(pids) == len(results) and None not in pids and 0 not in pids
            and len(endpoints) == len(results))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", action="append", required=True)
    parser.add_argument("--skill-dir", type=Path, default=SKILL_DIR)
    parser.add_argument("--phase", choices=("sessions", "driver"), required=True)
    parser.add_argument("--verify-debug-commands", action="store_true")
    parser.add_argument("--sys", type=Path, dest="sys_path")
    parser.add_argument("--expect", choices=("crash", "success"))
    parser.add_argument("--output", type=Path, required=True)
    ns = parser.parse_args()
    if len(ns.target) != 2 or len(set(ns.target)) != 2:
        parser.error("Exactly two distinct configured targets are required.")
    if ns.phase == "driver" and (not ns.sys_path or not ns.expect):
        parser.error("Driver phase requires --sys and --expect.")
    if ns.verify_debug_commands and ns.phase != "sessions":
        parser.error("--verify-debug-commands requires --phase sessions.")
    harness = Harness(skill_dir=ns.skill_dir)
    contexts = {target: harness._context(target) for target in ns.target}
    bound_pipes = {ctx["kd_pipe_endpoint"] for ctx in contexts.values()}
    before_pipes = set(main_kd_pipes()) - bound_pipes
    before_vmmon = process_ids("vmmon64.exe")
    report = {"phase": ns.phase, "expect": ns.expect, "targets": ns.target,
              "mode": "two_independent_stdio_mcp_clients", "calls": [], "samples": []}
    output_lock = threading.Lock()
    stop_sampling = threading.Event()
    clients = {}

    def call(target, name, **args):
        started = time.monotonic()
        with output_lock:
            print(json.dumps({"event": "begin", "target": target, "tool": name}), flush=True)
        try:
            result = clients[target].call(name, {"target": target, **args})
        except Exception as exc:
            result = {"ok": False, "status": "client_error", "message": str(exc)}
        entry = {"target": target, "tool": name, "elapsed_seconds": round(time.monotonic() - started, 2),
                 "result": result}
        with output_lock:
            report["calls"].append(entry)
            print(json.dumps({"event": "end", "target": target, "tool": name,
                              "status": result.get("status"), "ok": result.get("ok"),
                              "elapsed_seconds": entry["elapsed_seconds"]}), flush=True)
        return result

    def together(name, **args):
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = {target: pool.submit(call, target, name, **args) for target in ns.target}
            return {target: future.result() for target, future in futures.items()}

    def sample():
        while not stop_sampling.is_set():
            pipes = set(named_pipes())
            sessions = {}
            for target, ctx in contexts.items():
                state = harness._read_state(target)
                pid = int(state.get("windbg_pid", 0) or 0)
                sessions[target] = {"status": state.get("status"), "windbg_pid": pid,
                                    "debugger_alive": pid_running(pid),
                                    "bridge_present": ctx["pipe_name"] in pipes,
                                    "kd_present": ctx["kd_pipe_name"] in pipes}
            report["samples"].append({"time": time.time(), "sessions": sessions,
                                      "other_kd_pipes_present": before_pipes.issubset(
                                          {"\\\\.\\pipe\\" + pipe for pipe in pipes})})
            stop_sampling.wait(0.5)

    def verify_debug_commands(target):
        ctx = contexts[target]
        harness._windbg_call(ctx, "wm_break_in", {"timeout_ms": 30000}, 45)
        marker = target + "-\u4e2d\u6587"
        batch = call(target, "debug_run", command=f".echo {marker}; r rip\nlm m nt")
        result = batch.get("result", {})
        partial = call(target, "debug_run", command=".echo KERNEL_PREFIX; .not_a_debugger_command; .echo MUST_SKIP")
        failed = partial.get("details", {}).get("result", {})
        invalid = call(target, "debug_run", command=".echo MUST_NOT_START; g; .echo MUST_SKIP")
        invalid_result = invalid.get("details", {}).get("result", {})
        session = harness._windbg_call(ctx, "wm_session", {}, 15)
        resumed = call(target, "debug_run", command=".echo RESUMING; g")
        return {
            "unicode_mixed_batch": (batch.get("ok") is True and result.get("commands_executed") == 3
                                    and marker in result.get("output", "")),
            "partial_error_preserved": (partial.get("ok") is False and failed.get("failed_command_index") == 1
                                        and failed.get("commands_skipped") == 1
                                        and "KERNEL_PREFIX" in failed.get("output", "")
                                        and "MUST_SKIP" not in failed.get("output", "")),
            "mid_go_rejected": (invalid.get("ok") is False
                                and invalid_result.get("err", {}).get("code") == "invalid_arg"
                                and not invalid_result.get("output")),
            "session_preserved": (session.get("attached") is True and session.get("exec_status") == "BREAK"
                                  and session.get("pipe_endpoint") == ctx["pipe_endpoint"]),
            "terminal_go_works": (resumed.get("ok") is True
                                  and "RESUMING" in resumed.get("result", {}).get("output", "")),
        }

    sampler = threading.Thread(target=sample, daemon=True)
    started = time.monotonic()
    operations_ok = False
    changing_vms = False
    try:
        for target in ns.target:
            clients[target] = McpClient([sys.executable, "-B", str(ns.skill_dir / "scripts/harness_mcp.py")])
        doctors = together("lab_doctor")
        if not all(result.get("status") == "ready" for result in doctors.values()):
            raise RuntimeError("Both targets must pass lab_doctor before changing either VM.")
        sampler.start()
        changing_vms = True
        if ns.phase == "sessions":
            sessions = together("lab_start")
            report["distinct_sessions"] = distinct_sessions(sessions, contexts)
            if not report["distinct_sessions"]:
                raise RuntimeError("Two attached sessions with distinct PIDs and exact target endpoints were not proved.")
            time.sleep(2)
            if ns.verify_debug_commands:
                with ThreadPoolExecutor(max_workers=2) as pool:
                    futures = {target: pool.submit(verify_debug_commands, target) for target in ns.target}
                    report["debug_command_checks"] = {target: future.result() for target, future in futures.items()}
                if not all(all(checks.values()) for checks in report["debug_command_checks"].values()):
                    raise RuntimeError("Kernel debug command regression failed; inspect retained call evidence.")
            reset_target, survivor = ns.target
            reset = call(reset_target, "lab_reset")
            preserved = call(survivor, "lab_start")
            before = sessions[survivor]["session"]
            after = preserved.get("session", {})
            report["reset_isolated"] = (reset.get("ok") is True
                and preserved.get("status") == "already_running" and after.get("attached") is True
                and after.get("pipe_endpoint") == before["pipe_endpoint"]
                and harness._read_state(survivor).get("windbg_pid") == sessions[survivor]["windbg_pid"])
            operations_ok = report["reset_isolated"]
        else:
            tests = together("driver_test", sys_path=str(ns.sys_path.resolve()),
                             service_name="HarnessMultiVm", expect=ns.expect)
            operations_ok = all(result.get("passed") is True for result in tests.values())
            report["results"] = tests
    except Exception as exc:
        report["error"] = str(exc)
    finally:
        # Leave only the selected VMs reverted, including after partial startup.
        cleanup = {}
        for target in clients if changing_vms else ():
            state = harness._read_state(target)
            if state.get("status") == "reverted" and contexts[target]["pipe_name"] not in named_pipes():
                cleanup[target] = {"ok": True, "status": "reverted"}
            else:
                cleanup[target] = call(target, "lab_reset")
        stop_sampling.set()
        if sampler.is_alive():
            sampler.join(timeout=5)
        for client in clients.values():
            client.close()
            client.process.wait(timeout=5)
        report["cleanup"] = cleanup
        final_pipes = set(named_pipes())
        report["final_targets"] = {
            target: {"status": harness._read_state(target).get("status"),
                     "vm_stopped": not harness._vm_is_running(ctx),
                     "kd_absent": ctx["kd_pipe_name"] not in final_pipes,
                     "mcp_absent": ctx["pipe_name"] not in final_pipes}
            for target, ctx in contexts.items()
        } if changing_vms else {}
        report["simultaneous_live_samples"] = sum(
            all(session["status"] == "running" and session["debugger_alive"]
                and session["bridge_present"] and session["kd_present"]
                for session in sample["sessions"].values()) for sample in report["samples"])
        report["other_sessions_preserved"] = (
            before_pipes.issubset(set(main_kd_pipes()))
            and all(sample["other_kd_pipes_present"] for sample in report["samples"]))
        report["vmmon_unchanged"] = before_vmmon == process_ids("vmmon64.exe")
        report["passed"] = (operations_ok and len(cleanup) == 2
                            and all(result.get("ok") for result in cleanup.values())
                            and all(state["status"] == "reverted" and state["vm_stopped"]
                                    and state["kd_absent"] and state["mcp_absent"]
                                    for state in report["final_targets"].values())
                            and report["simultaneous_live_samples"] > 0
                            and report["other_sessions_preserved"] and report["vmmon_unchanged"])
        report["elapsed_seconds"] = round(time.monotonic() - started, 2)
        ns.output.parent.mkdir(parents=True, exist_ok=True)
        ns.output.write_text(json.dumps(redact(report), ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({key: report[key] for key in (
            "passed", "elapsed_seconds", "simultaneous_live_samples", "other_sessions_preserved", "vmmon_unchanged")}
            | {"report": str(ns.output.resolve()), "error": report.get("error")}), flush=True)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
