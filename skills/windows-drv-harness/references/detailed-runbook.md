# Windows Driver Harness v2: Manual Recovery

Read only the section needed for a failed high-level tool. The implementation
in `scripts/harness_core.py` is authoritative for normal operation.

## Runtime Layout

```text
%LOCALAPPDATA%\windows-drv-harness\
  config.json
  locks\vm-start.lock
  logs\<target>-<timestamp>.log
  state\<target>.json
```

The skill directory contains executable code and bundled binaries only. A
skill update must not overwrite machine config or runtime state.

Config precedence:

1. Explicit CLI `--config`
2. `WINDOWS_DRV_HARNESS_CONFIG`
3. `%LOCALAPPDATA%\windows-drv-harness\config.json`

Legacy single-VM configs are converted in memory to one target. Persist a v2
config with `scripts/configure_target.py` before operating the VM.

## Endpoint Model

VirtualKD exposes a stable kernel-debug pipe for each VM, such as:

```text
\\.\pipe\kd_win10_lab
```

Bind this as `target.kd_pipe`; do not require its name to change after a
snapshot restore. The harness gives the WinDbg extension a separate unique
MCP endpoint:

```text
\\.\pipe\windbgmcp-win10-lab
```

The bundled windbg-mcp 2.0 pair must use the same endpoint on both sides:

```text
0: kd> !mcpext.start windbgmcp-win10-lab
windbg-mcp.exe --pipe windbgmcp-win10-lab
```

Each WinDbg-or-KD/extension/host pair accepts one connection, while pairs with
different endpoints run concurrently. `wm_session.pipe_endpoint` proves which
target answered. The host also pins `bridge_instance_id`, preventing a reused
name from silently switching to another WinDbg instance.

## Host Setup

Run:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\setup-host.ps1
```

The script self-elevates, performs bounded path discovery, sets:

```text
HKLM\Software\VirtualKD-Redux\Monitor\AutoInvokeDebugger = 0
HKLM\Software\VirtualKD-Redux\Monitor\DebuggerType = 2
HKLM\Software\VirtualKD-Redux\Monitor\InitialBreakIn = 1
HKLM\Software\VirtualKD-Redux\Monitor\WaitForOS = 1
```

It restarts `vmmon64.exe` only when host settings changed or duplicate
instances exist. Interactive target sessions may already be using vmmon, so
do not rerun host setup during normal parallel testing.

New monitors launch with a normal visible window. Host setup also restores an
existing hidden monitor window without restarting the process and reports
`vmmon_window_visible`. To show only the window, without changing host settings,
run this in an elevated PowerShell from the skill directory:

```powershell
. .\scripts\vmmon-window.ps1
Get-Process vmmon64 | ForEach-Object { Show-VmmonWindow -ProcessId $_.Id }
```

Do not terminate a monitor serving active VMs just to make its UI visible.

## Debugger Mode

Set the host-wide frontend without editing target profiles or credentials:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\setup-host.ps1 -DebuggerMode kd
```

`windbg` is the backward-compatible default. `kd` runs `kd.exe -noio` with
`CREATE_NO_WINDOW`, null stdin and file-backed stdout/stderr; it never inherits
the MCP protocol streams. `host.kd_path` or `KD_PATH` may specify the executable.
Missing KD is a readiness failure, not permission to fall back to a GUI.
The kernel engine still loads the same `mcpext.dll`; CDB is user-mode only.

Use `-DebuggerMode windbg` to return to the GUI. A mode change takes effect
on new sessions; `lab_start` reports `debugger_mode_changed` for a live session
in the old mode. Reset that target first. Reload long-lived MCP clients after
updating skill code. Existing WinDbg-verified baseline snapshots remain usable.

Results/state report `debugger_mode` and `debugger_pid`; `windbg_pid` remains
a compatibility alias, including for KD. `log_path` is the debugger engine
log, and `debugger_console_log` captures headless startup diagnostics.
No window is expected in KD mode; use MCP evidence, not UI, to judge readiness.

## Session Startup Internals

`lab_start` performs these operations under the host startup lock:

1. Validate the target and host paths.
2. Ensure exactly one `vmmon64.exe` exists.
3. Stop only the selected VM if it is running.
4. Restore its configured snapshot and start it if necessary.
5. Wait for the configured stable `kd_pipe`.
6. Launch the configured debugger with a unique log. WinDbg uses:

```text
-b -c ".load .\mcpext.dll; !mcpext.start <mcp_pipe>; g"
-k com:pipe,port=<kd_pipe>,resets=0,reconnect
```

KD uses `-bonc -noio -lines` instead of `-b`, with the same target pipe and
extension commands. Both frontends run from the bundled extension directory
and load `.\mcpext.dll`, avoiding path quoting and extension-alias differences.

7. Wait for `mcp_pipe` and require `wm_session.attached=true`.
8. Save target-scoped PID, pipes, log path, and state.

The lock is released after binding. Existing sessions continue concurrently.
An exited debugger is detected immediately. Transient startup failures get at
most one retry after a verified snapshot reset and KD pipe release; the first
failure and its cleanup remain in `startup_recovery`.

## Driver Test Internals

`driver_test` waits for VMware Tools, copies the `.sys`, deletes stale service
state, creates a demand-start kernel service, and starts it.

For `expect=crash`, the guest command and debugger observation overlap. The
bugcheck state is persistent, so the high-level tool confirms it through
`wm_session` even when a VirtualKD version does not push a `bugcheck` event.
It then calls `wm_analyze_crash` and writes full raw output under `logs`.

For `expect=success`, it verifies module load, resumes the guest, stops and
deletes the service, then verifies module unload using the binary module name,
which need not equal the service name. Startup and both test paths are inside
the cleanup block. Unexpected crashes during a success test are analyzed before
reset. Failure responses retain partial evidence, cleanup and a JSON result log.

`passed` requires `test_passed` and `cleanup_ok`; a failed cleanup overrides the
overall status to `cleanup_failed` while retaining the original test outcome.
The reset command must actually restore the configured snapshot and release the
target debugger before it can report `reverted`.

## Failure Map

`config_missing` or `config_incomplete`:
Run `configure_target.py`. Do not search for another VM or guess credentials.

`cleanup_failed`:
Read the returned cleanup error, correct that gate and call `lab_reset` before
another test. The earlier test evidence remains available under `result_log`.

`unexpected_crash` or `crash_not_attributed`:
Read `evidence.crash` and the saved crash log. The VM has already been reset;
`debug_run` cannot inspect that earlier crashed session. Use its source location,
access evidence and stack to guide the repair; do not infer the culprit from the
bugcheck code alone.

`driver_output_ambiguous`:
Build the specific driver `.vcxproj`, or resolve stale outputs for that project.
Do not choose a `.sys` by the newest filename timestamp.

`host_setup_required`, `vmmon_missing`, or `vmmon_state`:
Run `setup-host.ps1` outside active sessions, then rerun `lab_doctor`.

`kd_pipe_timeout`:
Confirm the target's explicit `kd_pipe`, baseline state, and that vmmon was
running before restore. Do not select one of another running VM's pipes.

`mcp_pipe_busy`:
Call `lab_reset` for that target or assign it a unique `mcp_pipe`. Do not kill
other target debuggers.

`windbg_bridge_timeout` or `debugger_not_attached`:
Read the returned WinDbg log. Verify `-b`, the bundled DLL path, the target
endpoint argument, and classic WinDbg rather than Preview.

`vmware_tools_timeout`:
Confirm the guest was running (`g` in WinDbg), VMware Tools is installed, and
the baseline was captured after boot.

`command_failed` for a guest operation:
Validate the configured guest account with one authenticated operation. Do
not try common passwords or host usernames.

## Raw Debug Bridge

High-level `debug_run` handles the running-to-break transition for its selected
target. Only a native pre-execution `target_running` rejection triggers break-in
and one execution attempt. Timeouts, partial execution and other failures are
not retried. The VM stays paused unless the command resumes it; reset the target
when the assigned inspection is complete. Workers do not need a separate raw
`wm_break_in` tool for this flow.

Use the one-shot helper only while diagnosing the high-level layer:

```powershell
py -3.11 scripts\invoke-windbg-mcp.py --pipe <mcp_pipe> wm_session
py -3.11 scripts\invoke-windbg-mcp.py --pipe <mcp_pipe> wm_run_cmd "lm m nt"
```

`wm_run_cmd` accepts one UTF-8 string with up to 64 top-level commands,
separated by semicolons or actual newlines. Do not pass arrays, Markdown
fences, shell `&&`, or double-escaped `\\n`. Quoted strings and control blocks
remain intact; blocks still require normal WinDbg semicolons. `g`/stepping
must be the final standalone statement. Use `.if` blocks instead of `j`
command-string branches. This guard is not a sandbox for aliases or scripts.

Read `ok`, `results`, `commands_executed`, and `commands_skipped`. A failed
command stops the remaining batch and preserves partial output; a missing
extension is an error, not a successful call. Ordinary `??` memory output can
still require manual interpretation. Set an absolute `output_file` for large
results; `output_file_written=true` confirms the complete UTF-8 log was written.

`timeout_ms` is not hard cancellation. A single in-flight DbgEng call may
continue; the host then returns `execution_state=unknown`,
`execution_may_continue=true`, and `safe_to_retry=false`. Wait for a response
and inspect state instead of repeating commands. Already-executed effects are
not rolled back; work still queued past its deadline is skipped.

The 2.0 lifecycle tools have distinct meanings:

- `wm_detach`: detach the target and keep the bridge running.
- `wm_shutdown`: stop the bridge after returning its response; leave target
  attachment unchanged.
- `wm_exit`: deprecated alias for `wm_detach`.

Use `wm_shutdown` before terminating the target-scoped WinDbg process during
reset. Restart the native MCP host after a deliberate extension restart,
because the host pins the original bridge instance.
