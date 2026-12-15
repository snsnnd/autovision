# CLI 会话诊断与跨会话执行：`doctor session` / `session_runner`

## 1. 职责

Windows 会话隔离（尤其是 SSH/服务进程位于 **session 0**、MVP GUI 位于控制台 **session 1**）会让窗口消息、控件读写和桌面抓图全部失效。本域提供：

- 只读会话诊断（`doctor session`）；
- 在交互会话中执行命令的受控通道（`session_runner` / `host exec-session`）；
- 供 `host open --backend powershell` 与 `host screenshot` 复用的临时计划任务基础设施。

C4：依赖 Windows Terminal Services 会话、计划任务、桌面与 Win32 窗口。

## 2. 入口与 owner source

| 入口 | owner source |
|---|---|
| `doctor session` | `vision_cli/domains/doctor.py -> doctor_session()` |
| `host exec-session` | `vision_cli/domains/host.py -> host_exec_session()` |
| `run_in_session()` | `vision_cli/session_runner.py` |
| 内嵌脚本 | `vision_cli/ui_scripts.py` |

## 3. `doctor session`

```powershell
python -m vision_cli doctor session --json
```

只读，不启动/停止宿主、不创建任务、不写文件。返回：

```text
ok
user
session_id
is_session0
active_console_session
is_admin
is_elevated
integrity { sid, rid, rid_hex, name }      # S-1-16-*，如 medium/high
window_station / desktop                    # WinSta0 / Default
sessions[]                                  # WTS 会话：id/state/winstation/username
logged_on_users[]
openssh { client, client_path, server, server_path, service_state, port_22_listening }
host { exe, running, pids, sessions:[{pid,session,same_session}], same_session }
warnings[]
```

判定规则：

- `session_id` 为当前进程会话；`active_console_session` 为 `WTSGetActiveConsoleSessionId()`。
- `host.same_session` 为任一 MVP 宿主进程与当前进程会话相同。
- 生产环境典型告警：当前 `session_id=0`、宿主在会话 1 时提示改用 `host open --backend auto|powershell` 或 `host exec-session`。
- 该命令是“观测证据”，不替调用方做故障归因；退出码恒为 0（诊断本身成功）。

## 4. `session_runner.run_in_session()`

```python
run_in_session(
    command,                # argv 列表
    session="interactive",  # "interactive" -> 活动控制台会话；或显式会话号
    elevated=True,          # /RL HIGHEST；False 为 LIMITED
    timeout=120.0,
    poll_interval=0.25,
    task_name=None,
    workdir=None,
)
```

执行顺序（全部通过可测试的纯函数拼装）：

1. `resolve_session()` 解析目标会话；无活动控制台会话则失败。
2. 校验目标用户已登录交互会话（`is_user_logged_on`）。**明确为 False 时拒绝**，因为 `/IT` 任务不会运行；无法枚举时返回 `None` 并继续（回执 `user_logged_on` 标记不确定性）。
3. 在临时目录写入 `run.cmd`：执行命令、把 stdout/stderr/退出码分别重定向到 `stdout.txt` / `stderr.txt` / `exit_code.txt`。
4. `schtasks /Create /TN <task> /TR "<run.cmd>" /SC ONCE /ST 00:00 /IT /RL HIGHEST|LIMITED /F`。
5. `schtasks /Run /TN <task>`，轮询 `exit_code.txt` 直到超时。
6. `finally` 中始终 `schtasks /Delete /TN <task> /F`。

返回体（成功）：

```text
task_name, session_requested, session, elevated, run_level
user, user_logged_on
command, command_line, cmd_path, out_path, err_path, code_path
schtasks_create_argv / schtasks_run_argv / schtasks_delete_argv
applied=true, returncode, stdout, stderr, timed_out=false
```

失败时抛出 `RuntimeFailure`，details 尽量附带任务名/会话/部分输出。预览使用 `plan_session_run()`，不写文件、不调用 `schtasks`，返回 `applied=false`、`effect_tier=previewed`。

## 5. `host exec-session`

```powershell
python -m vision_cli host exec-session --json -- cmd /c echo hi
python -m vision_cli host exec-session --apply --json -- cmd /c echo hi
```

- 默认**预览**：仅返回任务名、命令、目标会话与 `schtasks` argv。
- `--apply`：显式创建/运行/清理临时任务；命令退出码非 0 时 CLI 退出码为 1，但任务仍会删除。
- `--session`、`--no-elevated`、`--timeout` 对应 `run_in_session` 参数。
- 安全边界在 CLI 硬代码：不修改用户组、不保存凭据、提权仅来自 `/RL HIGHEST` 或既有 `elevate.py`。

## 6. 安全与副作用

- `doctor session`、`host windows`、`host modules`：只读。
- `host screenshot`：只读取证，但会写 `--out` 指定的 PNG（artifact）。
- `host exec-session`：`--apply` 是唯一执行开关；默认仅预览。
- 计划任务名带 PID + 随机后缀，避免冲突；无论成功/失败/超时都会删除。
- 不在 docs/回执中记录凭据；`user` 仅账户名。

## 7. 测试

`tests/test_session_and_host_diag.py`：

- 覆盖 `.cmd` 拼装、`schtasks` argv 契约、预览、拒绝未登录用户、成功/失败路径的任务删除；
- 覆盖 `doctor session` 字段（mock 会话/完整性/SSH/宿主）；
- 覆盖 `host windows/modules/screenshot` 与 `host open --backend powershell|auto` 的 mock 流程；
- 不创建真实计划任务、不触发 UAC、不依赖 GUI。

```powershell
python -m unittest discover -s tests -p "test_session_and_host_diag.py"
```

## 8. 扩展点

- 新增交互会话操作时优先复用 `session_runner.run_in_session()` 和 `ui_scripts`，不要在业务层直接拼 `schtasks`。
- 新增内嵌 PowerShell 时保持输出为单行 JSON；Python 侧用 `_json_from_stdout` 解析。
- 若未来支持非当前用户会话，需要显式 `/RU` 与凭据/服务账户模型，且必须重新评审安全边界。
