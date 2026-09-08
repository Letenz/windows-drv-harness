# windows-drv-harness

[English](README.md)

面向 AI Agent 的 Windows 内核驱动测试 Harness，基于 VMware Workstation、VirtualKD-Redux 和 WinDbg，通过一个高层 MCP Server 完成编译、部署、测试、崩溃取证与基线回滚。

**主模型负责分析问题、制定测试任务和验收标准；执行模型负责调用工具、核对结果、交回证据。** 不要求小模型独立解决复杂驱动问题，也不让它自行编排 VMware 命令、调试器进程和管道。

```text
主模型：测试任务 + 验收标准
  -> 执行 Agent：7 个 Harness MCP 工具
       -> 指定 VM -> vmrun + VirtualKD + 独立 WinDbg/KD 会话
       -> windbg-mcp -> 结构化结果、证据文件、清理状态
```

## 核心特性

| 特性 | 能力 |
|---|---|
| 任务级 MCP 接口 | 一个 Server 提供环境检查、编译、测试、交互调试和回滚 |
| 可重复的测试闭环 | 恢复基线、部署驱动、操作服务、收集证据并尝试清理 |
| 有证据的通过判定 | 测试和回滚都通过才返回 `passed=true`，验证实际模块加载和卸载 |
| 结构化崩溃取证 | bugcheck、疑似故障模块，以及可获得的函数、源码位置、内存访问和调用栈 |
| 窗口与后台模式 | 经典 WinDbg 用于交互调试，无控制台窗口的 `kd.exe` 用于自动化内核测试 |
| 多 VM 独立管理 | 每个 target 独立绑定 VMX、快照、账号、KD 管道、MCP endpoint 和状态 |
| 对执行模型友好的调试 | `debug_run` 按需暂停指定 VM，支持分号、顶层换行分隔多条命令 |
| 可追溯的构建与失败 | 选择匹配 WDK 的 MSBuild，返回产物 SHA-256，拒绝含糊产物，保留已有证据 |
| 配置与 skill 分离 | 账号、VM 配置和状态保存在本机目录，更新 skill 不覆盖实验环境配置 |

## 环境要求

- Windows x64 host、Python 3.10+；下文命令使用 Python 3.11。
- VMware Workstation、`vmrun.exe`，以及 guest 内正常运行的 VMware Tools。
- host 和 guest 已配置 VirtualKD-Redux。
- Debugging Tools for Windows：经典 x64 `windbg.exe`；后台模式还需要 `kd.exe`。
- 编译驱动时需要 Visual Studio 和兼容的 WDK。

**基线快照必须在 guest 已开机、VMware Tools 正常，并且 WinDbg 已通过 VirtualKD 挂上目标、确认双机内核调试连通之后保存。** 关机快照，或仅安装了 VirtualKD 但未验证调试连接的快照，都不能作为这里的基线。

测试会恢复指定 VM，崩溃测试还会主动触发蓝屏。请使用自己管理的专用实验 VM，不要在其中保留未保存的工作。

## 快速开始

### 1. 检查内置组件

```powershell
git clone https://github.com/Letenz/windows-drv-harness.git
cd windows-drv-harness
$skill = (Resolve-Path ".\skills\windows-drv-harness").Path
powershell -ExecutionPolicy Bypass -File "$skill\scripts\install-mcp.ps1"
```

脚本检查 Python、内置 bridge 和二进制哈希，**不会安装 VMware/WDK，也不会自动注册 MCP**。高层 Server 只依赖 Python 标准库，底层 `vmware-mcp` submodule 可选。

### 2. 配置自己的 VM

把示例替换为自己的 VMX、已验证的快照、实际 KD 管道和 guest 账号，不要沿用其他电脑的值。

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

guest 部署目录需要事先存在。密码通过隐藏输入提示填写；无交互配置可使用 `--password-stdin`，不要把密码写进模型消息或命令参数。

Host setup 按需提权、发现已安装工具、关闭 VirtualKD 自动拉起 debugger，并复用一个可见的全局 `vmmon64.exe`。这是环境配置步骤，不需要每轮测试都执行。

用 `-DebuggerMode windbg` 选择窗口模式；切换已有会话前先回滚对应 target。后台内核调试使用 KD，不是用户态调试器 CDB。

### 3. 连接 Agent

先检查 Agent 当前实际可调用的工具。如果七个 Harness 工具已经可见，直接使用；脚本探测不能替代 Agent 自己的工具列表。

内置注册脚本面向 Codex CLI：

```powershell
powershell -ExecutionPolicy Bypass -File "$skill\scripts\detect-mcp.ps1"
powershell -ExecutionPolicy Bypass -File "$skill\scripts\register-mcp.ps1" -Apply
```

其他客户端或自写 Agent，配置以下 stdio Server，脚本路径使用绝对路径：

```json
{
  "command": "py",
  "args": ["-3.11", "-B", "C:\\path\\to\\windows-drv-harness\\scripts\\harness_mcp.py"]
}
```

不同客户端的外层配置格式可能不同。注册或更新后重连，再检查实际工具列表；无法自动注册时，手动配置同一条启动命令。使用说明见 [SKILL.md](skills/windows-drv-harness/SKILL.md)，仅复制 skill 不等于注册 MCP。

## MCP 工具

| 工具 | 职责 |
|---|---|
| `lab_list_targets` | 发现配置的 target 和默认目标，不返回凭据 |
| `lab_doctor` | 只读检查环境，返回失败项和下一步操作 |
| `lab_start` | 启动或复用指定 target 的交互调试会话 |
| `driver_build` | 编译 solution/project，返回实际 `.sys` 路径和哈希 |
| `driver_test` | 部署、测试、收集证据并回滚基线 |
| `debug_run` | 执行额外 WinDbg 命令，必要时自动暂停指定 VM |
| `lab_reset` | 停止指定调试器和 VM，恢复其配置的基线 |

### 测试结果

崩溃复现任务使用 `expect="crash"`，正常加载、卸载验收使用 `expect="success"`。候选版本意外蓝屏，应报告验收失败，而不是修改预期再跑成绿色。

| 字段 | 含义 |
|---|---|
| `test_passed` | 实际行为满足本次测试预期 |
| `cleanup_ok` | 基线回滚已验证 |
| `passed` | 上述两项都通过 |
| `evidence` / `result_log` | 已获得的测试事实及详细结果文件 |
| `status` / `next_action` | 当前结果及下一步支持的操作 |

正常验收检查服务 create/start/stop/delete，并通过 WinDbg 确认模块实际加载、卸载，服务名可以不同于 `.sys` 文件名。失败时保留已有证据；前置参数校验失败可能尚未生成结果日志。遇到 `cleanup_failed`，先回滚 target，再开展下一轮测试。

`driver_test` 在启动或测试失败时也会尝试清理。返回时，原崩溃会话通常已经回滚；复查这次运行应读取保存的证据，不要重新开一个调试会话来寻找旧现场。

### 交互调试

任务需要额外证据时，使用 `lab_start` 和 `debug_run`。后者只在底层明确返回“目标正在运行、命令尚未执行”时暂停目标并执行一次，不重试状态未知或部分执行的命令。除非命令主动恢复运行，VM 会保持暂停；交互任务结束后调用 `lab_reset`。

分号和实际的顶层换行可分隔多条命令，`g` 或步进命令必须放在最后。失败时检查 `details.result` 中的逐条结果和部分输出。**超时不等于命令已取消，也不代表已回滚。**

## 配置与多 VM

```text
%LOCALAPPDATA%\windows-drv-harness\
  config.json    host 公共设置和多个命名 target
  state\         每个 target 的会话状态
  logs\          测试结果和调试证据
```

可用 `WINDOWS_DRV_HARNESS_CONFIG` 指定其他配置文件。每个 target 独立绑定 `vmx_path`、`baseline_snapshot`、`kd_pipe`、`mcp_pipe` 和 guest 账号。再次运行 `configure_target.py` 即可增加目标。

MCP endpoint 必须唯一，默认生成 `windbgmcp-<target>`；KD 管道使用实际观察到的稳定绑定，不在恢复快照后猜测新名字。

独立客户端可以并行测试不同 target；启动阶段短暂串行化以确认 VirtualKD 归属。单个 MCP 进程仍串行处理请求，同一 VM 的并发操作不是受支持的工作流。回滚只处理选中的 target，不关闭其他调试器，也不重启共享的 vmmon。

guest 凭据可保存在本机配置中，或使用 `${env:VAR_NAME}` 引用。结果按敏感字段脱敏，但分享日志前仍需检查私有路径和业务数据。不要提交活动配置、凭据、VM 状态及原始实验日志。

## HelloWorld 示例

[HelloWorld 示例](example/HelloWorld)在 `DriverEntry` 中故意执行空指针写，用于崩溃复现和后续验证，不是生产驱动。

该示例已使用 `qwen3.8-flash` 和 `glm-5.3-flash` 跑通。

## 相关组件

- [Skill 使用说明](skills/windows-drv-harness/SKILL.md)与[恢复手册](skills/windows-drv-harness/references/detailed-runbook.md)。
- [windbg-mcp](https://github.com/Letenz/windbg-mcp)：内置原生调试 bridge；[构建清单](skills/windows-drv-harness/windbg-mcp/build-manifest.json)记录源码来源和二进制哈希。
- [ZacharyZcR/vmware-mcp](https://github.com/ZacharyZcR/vmware-mcp)：第三方项目，作为可选的底层操作 submodule 引入，并非本仓库维护。高层流程直接调用 `vmrun`。

## License

MIT。第三方组件保留各自许可证。
