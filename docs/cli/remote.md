# 远程运维：Windows OpenSSH bootstrap、Hub 短期证书与安全边界

本文说明现场部署前如何检测/补齐 Windows OpenSSH，以及它与 `vcli hub ssh`、Hub 短期证书和 `Administrators` 组策略之间的关系。

实现入口（本仓库）：

- `vision_cli/ssh_bootstrap.py`（纯 Python 编排，默认预览）
- `tools/ssh_bootstrap.ps1`（PowerShell 兜底，输出单个 JSON）
- `vision_cli/hub_ssh.py`（`hub ssh` 的临时密钥、短期证书与临时目录清理）
- `vision_cli/elevate.py`（UAC 提权与 `require_admin` 语义）

> 当前尚未注册 CLI 子命令；建议的 registry 行见文末“扩展点”。在注册前可直接调用 Python API 或 PowerShell 脚本。

## 1. 职责

`ssh_bootstrap` 只负责**本机 OpenSSH 的检测、安装与服务启用**：

- 检测 `ssh.exe` / `scp.exe` / `ssh-keygen.exe` / `sshd.exe`；
- 查询 `OpenSSH.Client~~~~0.0.1.0` / `OpenSSH.Server~~~~0.0.1.0` 的 Windows capability 状态；
- 查询 `sshd` 服务状态、启动类型、22 端口监听与入站防火墙规则；
- 生成幂等的安装/启用计划，并在 `apply=True` 且管理员权限下执行；
- 只读查询 `Administrators` 组成员；任何授权变更都必须显式、交互、可审计。

它**不负责**：

- 生成或保存任何私钥、密码、静态凭据；
- 配置 Hub SSH CA 的 `TrustedUserCAKeys` / `AuthorizedPrincipalsFile`（由现有 `tools/ssh-bootstrap/bootstrap-windows.ps1` 负责，本模块不修改该脚本）；
- 自动把用户加入 `Administrators`；
- 修改 `D:\vision_work\bin_win64` 或任何现有工程。

## 2. 检测输出

`ssh_bootstrap.detect()` 返回结构化 dict（无副作用）：

```json
{
  "supported": true,
  "platform": "windows",
  "ok": true,
  "elevated": false,
  "executables": {
    "ssh": {"name": "ssh.exe", "present": true, "path": "C:\\Windows\\System32\\OpenSSH\\ssh.exe", "source": "system32"},
    "scp": {"present": true, "source": "system32"},
    "ssh-keygen": {"present": true, "source": "system32"},
    "sftp": {"present": true, "source": "system32"},
    "sshd": {"present": true, "source": "system32"}
  },
  "capabilities": {
    "client": {"name": "OpenSSH.Client~~~~0.0.1.0", "state": "Installed", "installed": true, "query_ok": true, "error": null},
    "server": {"name": "OpenSSH.Server~~~~0.0.1.0", "state": "Installed", "installed": true, "query_ok": true, "error": null}
  },
  "service": {"name": "sshd", "exists": true, "status": "Running", "start_type": "Automatic", "running": true, "automatic": true, "query_ok": true, "error": null},
  "port": {"port": 22, "listening": true, "count": 1, "query_ok": true, "error": null},
  "firewall": {"rule_name": "OpenSSH-Server-In-TCP", "exists": true, "enabled": "True", "direction": "Inbound", "action": "Allow", "local_port": "22", "query_ok": true, "error": null},
  "client_ready": true,
  "client_installed": true,
  "server_installed": true,
  "server_ready": true,
  "warnings": [],
  "probe": {"ok": true, "returncode": 0, "command": "powershell.exe ..."}
}
```

探测失败（PowerShell 不可用、组策略限制、非 Windows）不会抛异常，而是在 `probe.error` / `warnings` 中报告，调用方仍可生成保守计划。

## 3. 计划与执行

### 3.1 默认预览

Python：

```python
from vision_cli import ssh_bootstrap

# 只检测 + 出计划，不执行任何命令
plan = ssh_bootstrap.ssh_bootstrap(apply=False, components=("client",))
print(plan["commands"])
```

PowerShell 兜底：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File tools\ssh_bootstrap.ps1 -Preview
```

预览结果包含：

- `actions[]`：每个动作的 `id`、`kind`、`needed`、`skip`、`reason`、完整 `command` 与 `command_text`；
- `commands[]`：仅未跳过动作的完整 PowerShell argv（可直接审阅/复制）；
- `skipped[]`、`warnings[]`、`detected` 摘要；
- `changes_admin_membership=false` 与 `admin_membership_policy="read_only_by_default"`。

### 3.2 apply 条件

`apply=True` 必须同时满足：

1. 平台为 Windows；
2. 至少有一个未跳过的动作；
3. 当前进程通过 `vision_cli.elevate.is_admin()` 确认具备管理员权限（否则 `ElevationRequiredError`，exit 5）。

已安装且服务已运行、规则已存在时，计划为空，`apply=True` 也是 no-op，**不会触发 UAC**。这就是幂等路径。

### 3.3 精确命令

| action id | 组件 | 命令 |
|---|---|---|
| `install_client` | client | `Add-WindowsCapability -Online -Name 'OpenSSH.Client~~~~0.0.1.0' -ErrorAction Stop \| Out-Null` |
| `install_server` | server | `Add-WindowsCapability -Online -Name 'OpenSSH.Server~~~~0.0.1.0' -ErrorAction Stop \| Out-Null` |
| `set_service_startup` | server | `Set-Service -Name 'sshd' -StartupType Automatic -ErrorAction Stop` |
| `start_service` | server | `$svc = Get-Service -Name 'sshd' -ErrorAction Stop; if ($svc.Status -ne 'Running') { Start-Service -Name 'sshd' -ErrorAction Stop }` |
| `firewall_rule` | server | 先查 `Get-NetFirewallRule -Name 'OpenSSH-Server-In-TCP'`；不存在才 `New-NetFirewallRule -Name 'OpenSSH-Server-In-TCP' -DisplayName 'OpenSSH Server (sshd)' -Enabled True -Direction Inbound -Protocol TCP -Action Allow -LocalPort 22` |

安全默认：`components=("client",)`。`sshd` + 22 端口入站规则意味着**把机器暴露为 SSH 服务端**，必须由现场角色显式选择 `components=("client", "server")` 或 `components="both"`（PowerShell：`-Components both`）。

执行后（`verify=True`，默认）会重新探测并返回 `verification`。任一命令非零退出立即抛 `RuntimeFailure`，`code=SSH_BOOTSTRAP_APPLY_FAILED`，`partial=true`，`details` 含失败 action、exit code、stderr/stdout 摘要和已执行动作列表。

### 3.4 输入 / 输出 / 依赖 / 耦合

- 输入：`apply`、`components`、`port`、`force`、`runner`（测试注入）、`detection`（测试注入）、`include_admin_membership`（只读）。
- 输出：计划/执行 receipt dict；失败为 `ElevationRequiredError` / `RuntimeFailure` / `UsageError`。
- 依赖：Windows PowerShell 5.1、`Dism`/`WindowsCapability`、`NetTCPIP`、`NetSecurity`、`Service` 模块；执行期依赖 Windows Update（首次安装 capability）。
- 耦合：检测/计划为 C1（可注入 runner），apply 为 C4（Windows OS、服务、防火墙、Windows Update）。
- 写入/副作用：仅 `apply=True`；不改 XML、不改工程、不写私钥/密码；默认不改 `Administrators`（仅 `installer_profile(grant_admin=True, ...)` 显式授权路径例外，见 5.3）。

## 4. 与 `vcli hub ssh` 的关系

`vcli hub ssh` 的连接链路：

1. `hub_ssh.resolve_target()` 解析 Hub Environment，读取 `GET /api/v1/environments/{id}/ssh`；
2. 真实执行时在受限临时目录生成临时 Ed25519 密钥（或复用 `--identity`）；
3. `POST /api/v1/environments/{id}/ssh/certificates` 申请短期用户证书；
4. 写入临时 cert，执行 `ssh -i <key> -o CertificateFile=<cert> -o IdentitiesOnly=yes -p <port> <user>@<host>`；
5. 退出时删除临时密钥/证书目录。

因此 bootstrap 只解决**客户端是否具备 `ssh`/`scp`/`ssh-keygen`**。服务端仍需：

- `sshd` 已安装并运行（本模块 server 组件或现有 `tools/ssh-bootstrap/bootstrap-windows.ps1`）；
- `TrustedUserCAKeys` 指向 Hub CA 公钥、`AuthorizedPrincipalsFile` 接受对应 principal；
- 22（或自定义端口）入站规则、正确的 `ListenAddress`。

`hub ssh` 的密钥/证书生命周期：

- 私钥只在本地临时目录，权限尽量 0600，命令结束即删除；
- 证书 TTL 由 `--ttl`（默认 600 秒）控制，由 Hub CA 签发；
- 不落盘静态私钥、不保存密码、不把证书上传到 Hub；
- Hub CA 私钥只存在于 Hub 服务端受控存储，**不得放在 DrvFs / 客户端安装包 / 仓库**。

## 5. 安全边界：为什么不做静默提权

### 5.1 默认不修改 `Administrators`

`admin_membership()` 只读返回：

- 当前用户/SID、是否已在该组、`elevated_token`（当前令牌是否已提升）、成员列表与 `query_ok`；
- `changes_made=false`；
- 不包含密码、令牌或密钥。

永久把普通用户加入 `Administrators` 会：

- 扩大攻击面（该用户的所有进程都获得管理员组令牌，后续 UAC 提示可被绕过/被社工利用）；
- 破坏最小权限与审计边界；
- 让“安装一次”变成“永久提权”，难以回滚。

**推荐替代方案**：

1. `vcli daemon` 以管理员身份常驻一次（`daemon start` 触发一次 UAC），普通权限 CLI 通过本机回环 RPC 自动路由，避免反复弹窗；
2. 生产现场使用 Windows 计划任务/服务账户，以“最高权限”运行，账户只授予完成宿主操作所需的最小权限；
3. `hub ssh` 使用 Hub 短期证书，按会话授权、到期自动失效，而不是永久管理员组。

### 5.2 显式、可审计的授权 helper

若确有运维场景需要临时授权，`grant_admin_membership()` 要求**全部**满足：

1. `grant_admin=True`；
2. `confirm_token == admin_grant_confirmation_token(user)`（例如 `GRANT-ADMIN:PC\alice`）；
3. 交互式 TTY（非交互/静默调用直接拒绝）；
4. 进程已提升；
5. `admin_membership()` 能成功读回当前成员（无法确认就拒绝，避免重复添加）；
6. 能先写入审计意图行。

执行 `Add-LocalGroupMember -Group 'Administrators' -Member '<user>'`，并在 `<state_dir>/ssh_bootstrap/admin_grants.jsonl` 写 JSONL 审计（`requested` → `applied` / `failed` / `already_member`）。审计记录包含操作者、目标用户、命令、时间、结果，**不包含确认令牌**。用户名会拒绝引号、控制符和命令分隔符。

直接调用该 helper 时不提供 `--unattended` / 静默绕过，非交互调用仍会被拒绝。

### 5.3 安装器/无人值守 profile（显式、审计、默认关闭）

`installer_profile()` 是部署/安装器专用组合入口：

```python
from vision_cli import ssh_bootstrap

# 默认：只跑 OpenSSH 计划，不修改 Administrators
ssh_bootstrap.installer_profile(apply=False)

# 显式授权：必须同时给出 admin_user、精确确认令牌，且 apply=True
ssh_bootstrap.installer_profile(
    apply=True,
    grant_admin=True,
    admin_user=r"PC\alice",
    confirm_token=ssh_bootstrap.admin_grant_confirmation_token(r"PC\alice"),
    audit_log=r"C:\ProgramData\vcli\ssh_bootstrap\admin_grants.jsonl",
)
```

- `grant_admin=False`（默认）时只返回 `admin_membership.requested=false`，绝不授权。
- `grant_admin=True` 但缺少 `admin_user` 或令牌不匹配时，在任何安装动作之前直接拒绝。
- 预览（`apply=False`）只返回 `would_grant=true`，不调用授权。
- `apply=True` 时才调用 `grant_admin_membership()`，返回 `admin_membership` 审计块，并把 `ssh_changed` / `admin_changed` 分开报告。
- PowerShell 对应开关为 `tools/ssh_bootstrap.ps1 -GrantAdmin`（默认关闭，`-Apply` 且提升时执行，审计 + 成员读回）。

**关键事实**：把账户加入 `Administrators` **不会**消除后续提权时的 UAC 提示；非提升进程既不能自我提权，也不能把自己加入管理员组。真正的“无 per-run UAC”方案是：安装器提升一次后，由已提升的 daemon/service/计划任务（`vcli daemon install-autostart`）代为执行宿主操作。详见 `docs/cli/packaging.md` 的 5.3。

## 6. 失败模式与处置

| 现象 | 可能原因 | 处置 |
|---|---|---|
| `probe.ok=false` / capability `query_ok=false` | 非 Windows、PowerShell 受限、组策略禁用 WindowsCapability | 改用 `tools/ssh_bootstrap.ps1`；检查 `Get-WindowsCapability` 是否可用；联系域管理员 |
| `Add-WindowsCapability` 超时/失败 | 无外网/WSUS 不可达、Windows Update 被策略禁用 | 预装 OpenSSH MSI/离线 Feature-on-Demand，或使用 `-Force` 前先修复更新源 |
| `ElevationRequiredError` | 未提升 | 以管理员终端运行；或走已提升 daemon/计划任务 |
| UAC 被取消（1223） | 用户拒绝提升 | 不重试静默绕过；提示用户手动运行 `-Apply` |
| `sshd` 启动失败 | 端口被占用、配置损坏、权限/防火墙策略 | 查看 `sshd -T` 与服务日志；先解决端口冲突；必要时回退服务配置 |
| 22 端口被其他进程占用 | 现场已有 SSH/代理 | 使用 `--port` 自定义端口，并同步 Hub Environment SSH 配置与防火墙规则 |
| `New-NetFirewallRule` 失败 | GPO 统一管理防火墙、无 NetSecurity 模块 | 由域策略下发规则，或改用允许的端口/管理网络 |
| `Get-NetTCPConnection` 不可用 | 旧系统/受限模块 | 以 `sshd` 服务状态与手工会话验证为准 |
| `hub ssh` 报 `SSH_KEYGEN_FAILED` | 客户端缺少 `ssh-keygen` | 先执行 client 组件 bootstrap |
| `hub ssh` 报 `SSH_EXEC_FAILED` | 缺少 `ssh` 或非零退出 | 先执行 client 组件 bootstrap；检查证书/端口/服务端 CA 配置 |

## 7. 测试

```powershell
python -m unittest discover -s tests -p "test_ssh_bootstrap.py" -v
```

`tests/test_ssh_bootstrap.py` 全部使用注入的 fake runner，不会启动 PowerShell、Windows Update、`sshd` 或真实 UAC。覆盖：检测结构、预览不执行、apply 精确命令序列、已安装幂等、非管理员拒绝、失败详情、授权 helper 的显式 flag/令牌/非交互拒绝/审计无密钥。

## 8. 扩展点与建议 registry 行

建议新增命令 `remote ssh-bootstrap`（尚未注册，父任务集成）：

```text
operation:  remote.ssh_bootstrap
command:    ('remote', 'ssh-bootstrap')
summary:    检测并按需安装 Windows OpenSSH（默认预览；--apply 需管理员；默认仅 client）
owner:      vision_cli/ssh_bootstrap.py:ssh_bootstrap
effect:     dynamic（保守：可能安装 OS capability、启动服务、创建防火墙规则）
mutating:   True
capability: local
```

建议参数：

- `--apply` / `--json`；
- `--components client|server|both`（默认 `client`；`server` 必须显式）；
- `--port 22`、`--force`；
- `--include-admin-membership`（只读）；
- 不把 `grant_admin_membership()` 暴露为安装器默认参数；若必须暴露，应作为独立、交互式、需要 `--grant-admin --confirm-admin-token <token>` 的命令，且拒绝非 TTY。

父任务还需在 `docs/cli/README.md`、`docs/agent/README.md`、`skills/vcli/` 中补充索引与运行时说明（本任务未修改这些文件）。
