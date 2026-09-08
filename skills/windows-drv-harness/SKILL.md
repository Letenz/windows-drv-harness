---
name: windows-drv-harness
description: Build and test Windows kernel drivers in user-owned VMware labs through target-scoped VirtualKD/WinDbg sessions. Use for driver build, deploy, load/unload, BSOD analysis, snapshot reset, lab setup, or concurrent testing across configured VMs.
---

# Windows Driver Harness

Use the high-level `windows-drv-harness` MCP tools. They hide VMware,
VirtualKD, WinDbg startup, credentials, and cleanup from the model. Do not
reimplement that orchestration with ad-hoc shell commands while these tools
are available.

## Normal Flow

1. If the target is not explicit, call `lab_list_targets` and use the default
   target or ask the user to choose.
2. Call `lab_doctor(target)`. Continue only when it returns `status=ready`.
3. Call `driver_build(solution_path)`. Use the returned absolute `sys_path`.
4. Call `driver_test(target, sys_path, service_name, expect)`.
5. Read `status`, `passed`, evidence, and `next_action`; do not infer success
   from a window, screenshot, or process alone.

`driver_test` starts each test from baseline and attempts reset after startup
or test failure. `passed=true` requires both verified test evidence and a
successful reset. `test_passed` reports the test alone; `cleanup_ok` reports
cleanup. On `cleanup_failed`, call `lab_reset` before another test.

For an intentionally crashing sample:

```text
driver_build -> driver_test(expect="crash") -> inspect crash evidence ->
patch the smallest source area -> driver_build ->
driver_test(expect="success")
```

A successful crash run must contain a WinDbg bugcheck and probable culprit.
A fault report includes the function, source location, access type/address
and stack when the debugger provides them. Base the repair on that evidence.
A successful fixed run must show service create/start/stop/delete, module load
and unload evidence, and `cleanup.status=reverted`.

## Tool Choice

- `lab_list_targets`: discover configured profile names without exposing
  credentials.
- `lab_doctor`: read-only readiness check. Follow its `failed_checks` and
  `next_action` exactly.
- `lab_start`: open a target-scoped debugger session in the configured mode. Ordinary
  build/test loops can skip this because `driver_test` starts the lab itself.
- `driver_build`: select an MSBuild compatible with the installed WDK and
  return the generated `.sys` path.
- `driver_test`: deploy and exercise a driver, collect debugger evidence, and
  reset the VM.
- `debug_run`: run targeted WinDbg commands only when `driver_test`
  evidence is insufficient. It breaks into only the selected VM when needed;
  the target stays paused unless the commands explicitly resume it.
- `lab_reset`: restore only the selected target after an interrupted or
  interactive session.

Read `result_log` or `evidence.crash_log` if returned evidence is insufficient.
The crashed session has already been reset when `driver_test` returns;
`debug_run` is for a separately started interactive session. Do not use it for
routine load/unload checks already implemented by `driver_test`.

For `debug_run`, separate commands with semicolons or actual newlines. Put `g`
or stepping in a separate call or last. On failure, inspect per-command
`results` and partial `output` (under `details.result` in an error). Later
commands are skipped; earlier effects remain. A timeout may leave a single
DbgEng command executing: never blindly repeat the batch.

## Configuration

The active config is machine-local, not part of the skill:

```text
%LOCALAPPDATA%\windows-drv-harness\config.json
```

`WINDOWS_DRV_HARNESS_CONFIG` may override that path. Config version 2 keeps
shared host tools under `host` and any number of VM profiles under `targets`.
Every target binds four user-confirmed values:

```text
vmx_path             absolute .vmx path
baseline_snapshot    snapshot saved after a verified WinDbg attach
kd_pipe              that VM's stable VirtualKD main pipe
mcp_pipe             unique windbg-mcp endpoint for this target
```

Guest credentials are target-specific. They may be plaintext in this local
file or `${env:VAR_NAME}`. Never print or commit them.

To add or update a target, run `scripts/configure_target.py`; it prompts for
the password without putting it on the command line. Headless agents can use
`--password-stdin` and pass the user's secret through stdin, outside model
messages and command arguments. Ask the user for missing VM-specific fields;
do not infer them from other VMs or example configuration. Then run
`scripts/setup-host.ps1`. That script self-elevates when required, configures
VirtualKD for harness-managed WinDbg, records bounded-discovery tool paths,
and ensures one global `vmmon64.exe` process.

`host.debugger_mode` selects `windbg` (GUI, default for old configs) or `kd`
(background kernel debugger, no console window). Set it with
`scripts/setup-host.ps1 -DebuggerMode kd`; use `windbg` to switch back.
`host.kd_path` is discovered next to WinDbg or in the SDK debugger directory.
Do not substitute CDB: it is for user-mode debugging. Both modes use the same
MCP tools and baseline snapshots. Keep vmmon visible for manual host control.
On `debugger_mode_changed`, reset only the selected target before starting
the new mode; a config change must not silently restart a live session.

## MCP Setup

First inspect the tools already exposed by the current agent. If the seven
tools above are visible, use them directly.

If they are missing:

```powershell
powershell -ExecutionPolicy Bypass -File <SKILL_DIR>\scripts\install-mcp.ps1
powershell -ExecutionPolicy Bypass -File <SKILL_DIR>\scripts\detect-mcp.ps1
```

Register only after the user authorizes changing the current MCP client:

```powershell
powershell -ExecutionPolicy Bypass -File <SKILL_DIR>\scripts\register-mcp.ps1 -Apply
```

The client receives one high-level server named `windows-drv-harness`, not a
large set of raw VMware tools.

## Invariants

- Operate only the requested target. Never choose a VM from `vmrun list`.
- Do not scan drives for VMX files, snapshots, credentials, or tools.
- A baseline is valid only when saved after the guest booted and classic
  WinDbg successfully attached through VirtualKD/KDNET.
- Each target needs a unique `mcp_pipe`. Multiple target sessions may run in
  parallel; startup is briefly serialized so VirtualKD pipe ownership remains
  unambiguous.
- `vmmon64.exe` is host-global. Configure/restart it during host setup, not at
  the beginning of every target session. Launch it visibly and reuse the
  existing instance; never kill it just to recover its window.
- Never close another target's WinDbg/KD or restore another target's snapshot.
- On a failed gate, follow `next_action` and retry once after a concrete fix.
  If the same gate remains blocked, report it instead of improvising.
- Never expose passwords, API keys, tokens, or unredacted local config.

## Manual Recovery

Read [references/detailed-runbook.md](references/detailed-runbook.md) only to
diagnose the harness itself, recover an interrupted target, or use the raw
windbg-mcp endpoint. Normal driver tasks should not load it.

## Report

Return the selected target, build result, test status, key WinDbg evidence,
and final cleanup state. Keep command logs on disk and return their path rather
than pasting large raw output. Keep observed warnings separate from unverified
causes; do not invent an explanation for a timeout or missing evidence.
