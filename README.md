# windows-drv-harness

[中文说明](README.zh-CN.md)

A Windows kernel-driver test harness for AI agents, built on VMware Workstation,
VirtualKD-Redux and WinDbg. One high-level MCP server handles building,
deployment, testing, crash evidence and baseline recovery.

**A capable model investigates the problem and assigns tests; an execution
model runs those tests and returns evidence.** Small models do not need to
solve complex driver bugs or coordinate raw VMware commands, debugger
processes and pipes.

```text
Supervisor: test assignment + acceptance criteria
  -> Execution agent: 7 Harness MCP tools
       -> Selected VM -> vmrun + VirtualKD + target-scoped WinDbg/KD
       -> windbg-mcp -> structured results, evidence files, cleanup status
```

## Features

| Feature | What It Provides |
|---|---|
| Task-level MCP tools | One server for readiness checks, build, test, interactive inspection and reset |
| Repeatable test cycles | Restore baseline, deploy the driver, exercise the service, collect evidence and attempt cleanup |
| Verified outcomes | `passed=true` requires both the test and cleanup; module load/unload is checked in the debugger |
| Structured crash evidence | Bugcheck, probable culprit, and available function, source, memory-access and stack details |
| GUI or background debugging | Classic WinDbg for interactive work; windowless `kd.exe` for automated kernel tests |
| Multiple VM profiles | Separate VMX, snapshot, guest account, KD pipe, MCP endpoint and state per target |
| Agent-friendly inspection | `debug_run` handles break-in when needed; batches support semicolons and top-level newlines |
| Traceable builds and failures | WDK-compatible MSBuild selection, artifact SHA-256, ambiguity checks and retained partial evidence |
| Machine-local configuration | Credentials and VM state live outside the skill; skill updates do not replace the lab config |

## Prerequisites

- Windows x64 host with Python 3.10+; examples below use Python 3.11.
- VMware Workstation with `vmrun.exe` and VMware Tools running in the guest.
- VirtualKD-Redux configured on the host and guest.
- Debugging Tools for Windows: classic x64 `windbg.exe`, plus `kd.exe` for background mode.
- Visual Studio and a compatible WDK when building drivers.

**Save the baseline snapshot after the guest has booted, VMware Tools is
running, and WinDbg is already attached through VirtualKD in a verified
two-machine kernel-debugging session.** A powered-off snapshot or an
unverified VirtualKD installation is not a suitable baseline.

Tests restore the selected VM and may intentionally trigger BSODs. Use a
dedicated, user-owned lab VM without unsaved work.

## Quick Start

### 1. Check the Bundled Components

```powershell
git clone https://github.com/Letenz/windows-drv-harness.git
cd windows-drv-harness
$skill = (Resolve-Path ".\skills\windows-drv-harness").Path
powershell -ExecutionPolicy Bypass -File "$skill\scripts\install-mcp.ps1"
```

This checks Python, the bundled bridge and artifact hashes. It does **not**
install VMware/WDK or register MCP in an agent client. The high-level server
uses Python's standard library; the raw `vmware-mcp` submodule is optional.

### 2. Configure Your VM

Replace the examples with your own VMX, verified snapshot, observed KD pipe
and guest account. Do not reuse values from another machine.

```powershell
py -3.11 "$skill\scripts\configure_target.py" `
  --target win10-lab `
  --vmx "D:\VMs\win10-lab\win10-lab.vmx" `
  --snapshot baseline-debug-ready `
  --kd-pipe kd_win10_lab `
  --guest-user testadmin `
  --guest-deploy-dir "C:\Users\testadmin\Desktop" `
  --make-default

powershell -ExecutionPolicy Bypass -File "$skill\scripts\setup-host.ps1" -DebuggerMode kd
py -3.11 "$skill\scripts\harness_cli.py" doctor --target win10-lab
```

The guest deployment directory must exist. Password input is hidden;
headless setup can use `--password-stdin`. Keep passwords out of model
messages and command arguments.

Host setup can elevate, discovers installed tools, disables VirtualKD's
automatic debugger launch and reuses one visible, host-global `vmmon64.exe`.
Run it during setup, not before every test.

Use `-DebuggerMode windbg` for GUI mode; reset an active target before
switching its frontend. Background kernel debugging uses KD, not the
user-mode debugger CDB.

### 3. Connect Your Agent

First inspect the tools the agent actually has. If all seven Harness tools
are available, use them. A script cannot replace the agent's own tool list.

The included registration helper targets Codex CLI:

```powershell
powershell -ExecutionPolicy Bypass -File "$skill\scripts\detect-mcp.ps1"
powershell -ExecutionPolicy Bypass -File "$skill\scripts\register-mcp.ps1" -Apply
```

For other clients or a custom agent, configure this stdio server with an
absolute script path:

```json
{
  "command": "py",
  "args": ["-3.11", "-B", "C:\\path\\to\\windows-drv-harness\\scripts\\harness_mcp.py"]
}
```

Client-specific wrappers differ. Reconnect after registration or an update,
then check the actual tool list. If automatic registration is unavailable,
register the same command manually. Read [SKILL.md](skills/windows-drv-harness/SKILL.md)
for agent instructions; copying the skill alone does not register MCP.

## MCP Tools

| Tool | Purpose |
|---|---|
| `lab_list_targets` | Discover target names and the default without exposing credentials |
| `lab_doctor` | Read-only readiness check with failed checks and next actions |
| `lab_start` | Start or reuse the selected target's interactive debugger session |
| `driver_build` | Build a solution/project and return the actual `.sys` path and hash |
| `driver_test` | Deploy, test, collect evidence and restore baseline |
| `debug_run` | Run additional WinDbg commands, breaking into only the selected VM if needed |
| `lab_reset` | Stop the selected debugger/VM and restore its configured baseline |

### Test Results

Use `expect="crash"` for an assigned crash-reproduction task and
`expect="success"` for normal load/unload acceptance. An unexpected BSOD is
a failed acceptance test, not a reason to change the expectation and rerun.

| Field | Meaning |
|---|---|
| `test_passed` | The observed behavior satisfied the requested test |
| `cleanup_ok` | Baseline recovery was verified |
| `passed` | Both of the above are true |
| `evidence` / `result_log` | Available test facts and the saved detailed result |
| `status` / `next_action` | Outcome and the next supported operation |

Normal acceptance verifies service create/start/stop/delete and actual module
load/unload. Service names need not match the `.sys` filename. Failed runs
retain available evidence; early input failures may have no result log.
On `cleanup_failed`, reset the target before another test.

`driver_test` attempts cleanup even when startup or testing fails. Its crashed
session is normally gone when the result returns: read the saved evidence,
not a new debugger session, to inspect that run.

### Interactive Inspection

Use `lab_start` and `debug_run` when an assignment needs extra debugger
evidence. Only a pre-execution `target_running` rejection triggers break-in
and one execution attempt. Uncertain or partially executed commands are not
retried. The VM stays paused unless the commands resume it; call `lab_reset`
when the interactive task is done.

Semicolons and actual top-level newlines separate commands. A `g` or stepping
command must be last. On failure, inspect per-command results and partial
output under `details.result`. **Timeout is not cancellation or rollback.**

## Configuration and Multiple VMs

```text
%LOCALAPPDATA%\windows-drv-harness\
  config.json    shared host settings + named targets
  state\         per-target session state
  logs\          test results and debugger evidence
```

`WINDOWS_DRV_HARNESS_CONFIG` can select another config file. Each target binds
its own `vmx_path`, `baseline_snapshot`, `kd_pipe`, `mcp_pipe` and guest account.
Run `configure_target.py` again to add a target.

MCP endpoints must be unique; the default is `windbgmcp-<target>`. KD pipes
are stable observed bindings, not names guessed after each snapshot restore.

Independent clients can test different targets concurrently. Startup is
briefly serialized to establish VirtualKD ownership. A single MCP process
handles requests serially; simultaneous operations on the same VM are not a
supported workflow. Reset affects only the selected target, not other
debuggers or the shared vmmon process.

Guest credentials can be plaintext in the local config or `${env:VAR_NAME}`
references. Results redact sensitive fields, but review logs for private paths
and project data before sharing. Do not commit active configs, credentials,
VM state or raw lab logs.

## HelloWorld Example

The [HelloWorld example](example/HelloWorld) deliberately writes through `NULL`
in `DriverEntry` for crash reproduction and subsequent verification. It is
a test fixture, not a production driver.

The example workflow has been completed successfully using `qwen3.8-flash`
and `glm-5.3-flash`.

## Related Components

- [Skill instructions](skills/windows-drv-harness/SKILL.md) and [recovery runbook](skills/windows-drv-harness/references/detailed-runbook.md).
- [windbg-mcp](https://github.com/Letenz/windbg-mcp): the bundled native debugger bridge. The [build manifest](skills/windows-drv-harness/windbg-mcp/build-manifest.json) records source provenance and binary hashes.
- [ZacharyZcR/vmware-mcp](https://github.com/ZacharyZcR/vmware-mcp): a third-party project included as an optional raw-operation submodule, not maintained by this repository. The high-level path calls `vmrun` directly.

## License

MIT. Third-party components retain their own licenses.
