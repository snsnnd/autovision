# 客户端打包与现场部署设计（vcli / vision-client / mvp_bridge）

本文给出 `vcli` CLI、`vision-client` 桌面端和原生桥接的打包、安装期 OpenSSH bootstrap、提权常驻、Hub 短期证书、更新通道与 GUI 嵌入方案。目标是与当前仓库的构建脚本和命令契约保持一致，而不是另建一套运行时。

## 1. 目标与非目标

目标：

- 一个可复制的 **onedir** 包即可在现场完成 CLI 自举：`vcli.exe` + `mvp_bridge.exe` + `skills/vcli` + `docs/cli`；
- 安装期可选、可审计地检测/安装 Windows OpenSSH **客户端**，不默认开启 SSH 服务端；
- 宿主操作通过一次 UAC 提升的常驻 daemon 或计划任务完成，避免反复弹窗；
- Hub 只签发短期证书，客户端不保存静态私钥/密码；
- 版本、哈希和更新通道可验证，可回滚。

非目标：

- 不在安装器中静默把用户加入 `Administrators`；
- 不把 Hub CA 私钥、工程密钥或任何密码打进安装包；
- 不修改 `D:\vision_work\bin_win64` 既有工程/程序；
- 不假设安装机永远在线（允许离线安装 + 事后补 OpenSSH）。

## 2. 当前构建产物（基线）

| 产物 | 构建命令 | 输出 | 说明 |
|---|---|---|---|
| CLI onedir | `powershell -ExecutionPolicy Bypass -File tools\build_exe.ps1 -Mode onedir` | `dist\vcli_onedir\vcli.exe` + `_internal\` | 推荐现场包；启动快，便于替换 |
| CLI onefile | `tools\build_exe.ps1 -Mode onefile` | `dist\onefile\vcli.exe` | 单文件分发；每次启动解压，较慢 |
| 桌面客户端 | `tools\build_client_exe.ps1` | `dist\vision_client\vision-client.exe` | PySide6 WebEngine + 前端 bundle |
| 原生桥接 | `tools\build_native_bridge.ps1` | `dist\mvp_bridge\mvp_bridge.exe` | 依赖 `MVP_BaseLib.dll`，须与现场库 ABI 匹配 |

`vcli.spec` 已把以下资源打入包内：

- `skills/vcli` → `skills/vcli`；
- `docs/cli` → `docs/cli`；
- `dist/mvp_bridge/mvp_bridge.exe` → `dist/mvp_bridge/mvp_bridge.exe`（存在时）。

`vision_cli/config.py` 在 frozen 模式下用 `sys._MEIPASS`（onedir 即 `_internal`）作为 `ASSET_ROOT`，因此上述资源在打包后仍可按原相对路径发现。CLI 版本来自 `vision_cli.__version__`，可用 `vcli --version` 查看（当前 `0.1.0`）。

## 3. 推荐发布包布局

```text
vcli-<version>-win64\
  vcli.exe
  _internal\
    skills\vcli\...
    docs\cli\...
    dist\mvp_bridge\mvp_bridge.exe
  tools\
    ssh_bootstrap.ps1
    install_client.ps1
  INSTALL.md
  MANIFEST.json
  SHA256SUMS
```

约定：

- **以 onedir 为主发布物**；onefile 仅用于“单文件拷贝到 U 盘”的场景，并在文档中说明启动延迟。
- `tools/ssh_bootstrap.ps1` 与 `tools/install_client.ps1` 与包同级复制：前者做 OpenSSH 检测/安装兜底，后者做“提权一次”的完整客户端安装（OpenSSH → 包复制 → 版本校验 → daemon 自启 → 健康检查）。
- `MANIFEST.json` 至少记录：`version`、`git_commit`、`built_at`、`python`、`pyinstaller`、`mvp_bridge_sha256`、`mvp_bridge_abi`、文件列表与 SHA-256。
- 不把 `.state/`、`harness.json`、现场工程、日志或任何密钥放入安装包。

## 4. 安装期 OpenSSH bootstrap

### V7 离线装机

**V8 拆分发布（推荐）**：`tools\build_edge_release.ps1 -ClientDir <运行目录> -Version <版本> -OutDir <发布目录> -OfflineAssetsDir <离线目录>` 分别生成：

- `AutoVisionEdge-runtime-<版本>.zip`：包含 `vision-bridge/`、`vcli_onedir/`、轻量 `bootstrap/` 脚本（含 `ssh-bootstrap/bootstrap-windows.ps1`，不含 `offline_assets` 离线安装包）和 `runtime.json`，用于日常更新；
- `AutoVisionEdge.exe`：无负载的稳定启动器，读取 `%LOCALAPPDATA%\AutoVisionEdge\current.txt` 指向的 `releases\<版本>`；
- `Uninstall.exe`：独立卸载器（同时内嵌到 Setup 并复制到安装根目录）；默认停止客户端/Bridge/采集相关进程，删除程序文件、桌面快捷方式和登录自启任务，保留 `state`；界面可勾选同时清除实例与历史数据；支持 `--silent --keep-state|--purge-state`；
- `AutoVision-Edge-Setup.exe`：离线安装器，内嵌上述运行包、稳定启动器、卸载器和 VC++/WebView2/OpenSSH；首次装机/修复成功后创建桌面快捷方式 `AutoVision Edge.lnk`（指向稳定启动器），重复运行保持幂等；
- `latest.json` 与 `SHA256SUMS`：更新通道清单（版本、运行包 URL/文件名、大小、SHA-256、说明）。

`vcli edge-update --manifest <latest.json 路径或 URL> [--root DIR] [--keep-releases N] [--apply] [--restart] [--restart-delay SEC]` 默认预览；`--apply` 下载/读取运行包，验证大小和 SHA-256，安全检查 ZIP 路径后解压到 `releases\<版本>`，原子切换 `current.txt`，失败回滚并保留上一版本；状态目录不变。`--restart` 在切换成功后（或已是最新版本时）通过脱离父进程的延迟助手关闭当前 `vision-client.exe`、等待其 sidecar 退出并由 `AutoVisionEdge.exe` 重新启动新版本（默认延迟 6 秒，保留 Daemon 与非目标进程）；桌面客户端顶部也提供「重启客户端」按钮，调用 `POST /api/ipc/edge/restart`。旧版单文件 `-SingleExe` 生成 `AutoVision-Edge-SSH.exe` 仍兼容保留。使用系统 .NET Framework 4.x，内嵌客户端 ZIP 和三个安装包。双击后首次释放到 `%LOCALAPPDATA%\AutoVisionEdge\releases\<构建ID>`，各版本共用 `%LOCALAPPDATA%\AutoVisionEdge\state`（可用 `VISION_STATE_DIR` 覆盖）。每次先检查依赖，缺失时仅提权运行内嵌安装逻辑，复查后以原用户打开客户端。默认自动检查模式：VC++/WebView2 为必需依赖；若本机完全未安装 `sshd` 则自动尝试 best-effort 安装 OpenSSH Server，安装/启动失败不阻塞客户端启动（Hub Runner 不依赖 SSH）；若 `sshd` 已存在但停止/异常，不反复重装也不阻塞启动。`--with-ssh`/`--require-ssh` 强制要求 SSH 成功，`--local`/`--no-ssh` 完全跳过 SSH，`--check` 检查并返回 0 就绪 / 10 核心依赖待装 / 11 仅缺可选 SSH（自动模式会尝试安装后照常启动客户端）。

首次向导填写工位名称和 MVPlatform 目标目录，工程目录固定推导为其 `Project` 子目录。同一目录已有绑定时沿用，否则使用唯一 XML 或匹配 `MVPlatform.cfg` 中 `StartProject` 的 XML。没有明确匹配时保存为空，允许继续配置 Hub，在本机设置中可手动绑定。

`tools\build_ipc_bundle.ps1 -V7Zip <V7客户端ZIP> -OfflineAssetsDir <离线目录> -DistRoot <输出目录>` 生成 `AutoVision-Edge-V7-Offline.zip`。离线目录需包含 `vc_redist.x64.exe`（14.44.35211.0）、`MicrosoftEdgeWebView2RuntimeInstallerX64.exe` 和 `OpenSSH-Win64.msi`（Win32-OpenSSH 10.4.0.0p1-Preview）。升级依赖时核对微软签名并同步 `tools/setup_edge.ps1` 的 SHA-256。

完整解压到长期使用的目录，`Setup.bat` 补齐 VC++ x64、机器级 WebView2 并启动客户端；`Setup-With-SSH.bat` 额外安装或启用 sshd，设置自动启动，新装 MSI 的防火墙规则限定本地子网。已有服务保留原端口和防火墙配置。仅依赖安装需要提权；提示重启时重启后重跑同一入口。日志 `%ProgramData%\AutoVision-Setup.log`。仅检查可用 `powershell -NoProfile -ExecutionPolicy Bypass -File bootstrap\setup_edge.ps1 -InstallSshServer`（不传 `-Apply`）。

客户端从解压目录运行。首次无 MVP 时可稍后配置工程，在本机设置绑定 Hub 地址与 Runner 令牌。此包不含远程凭据、MVP 工程或运行环境；启用 SSH 服务不等同于授权登录。

### 4.1 默认策略

- 先 **预览**：`tools\ssh_bootstrap.ps1 -Preview` 或 `ssh_bootstrap.plan_install(apply=False)`；
- **默认仅 client**：`ssh`/`scp`/`ssh-keygen` 是 `vcli hub ssh` 的最小依赖；
- `server`（`sshd` + 22 入站规则）必须由现场角色显式选择，安装器不得默认勾选；
- 安装失败不阻塞主程序安装：记录 `detected`/`warnings`，允许用户稍后重试。

### 4.2 安装器调用方式

当前 `remote ssh-bootstrap` 子命令尚未注册（见 `docs/cli/remote.md` 的 registry 建议）。安装器可二选一：

```powershell
# A. PowerShell 兜底（无 Python 依赖，输出单个 JSON）
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\tools\ssh_bootstrap.ps1 -Preview
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\tools\ssh_bootstrap.ps1 -Apply -Components client

# B. 注册 CLI 后（推荐，父任务集成）
vcli remote ssh-bootstrap --json
vcli remote ssh-bootstrap --apply --components client --json
```

两者语义一致：预览默认、apply 需提升、幂等、不修改 `Administrators`。

完整客户端安装（推荐入口）使用 `tools\install_client.ps1`；它内部调用上述 bootstrap，并继续完成包复制、版本校验和 daemon 自启/健康检查。详见 5.3。

### 4.3 与服务端部署的关系

现场工控机若要接受 `hub ssh`，需要：

1. `sshd` 安装并运行；
2. Hub CA 公钥写入 `C:\ProgramData\ssh\hub_ca.pub`，`TrustedUserCAKeys` 指向它；
3. `AuthorizedPrincipalsFile` 接受对应 principal；
4. 防火墙放行 SSH 端口。

第 1、4 步可由本 bootstrap 的 server 组件完成；第 2、3 步继续使用现有 `tools\ssh-bootstrap\bootstrap-windows.ps1`（它会备份、校验 `sshd -T`、失败回滚）。两者都不写入静态用户密钥。

## 5. 宿主操作的提权模型

### 5.1 推荐：一次 UAC 的常驻 daemon

```powershell
vcli daemon start --json     # 首次触发一次 UAC，之后普通权限 CLI 自动走本机回环 RPC
vcli daemon status --json
vcli daemon stop --json
```

- daemon 仅监听 `127.0.0.1`，元信息与 token 在 `<state_dir>/daemon/vcli_daemon.json`；
- 普通权限命令（除 `daemon.*` / `collect.*`）自动透明路由到已提升 daemon；
- `--local` / `VCLI_NO_AUTO_DAEMON=1` 可强制本地执行；`--no-elevate` / `VCLI_NO_ELEVATE=1` 可禁止自动提权。

### 5.2 生产：计划任务或服务账户

- Windows 计划任务：触发器“登录时/开机时”，勾选“使用最高权限运行”，动作指向 `vcli daemon run --host 127.0.0.1`；
- 或专用服务账户运行 daemon/宿主，账户只授予：
  - `bin_win64` 与工程目录读写；
  - `.state` 读写；
  - 必要的设备/网络权限；
  - **不加入** `Administrators`（除非厂商明确要求且经过审批）。
- 不把操作员账户加入 `Administrators` 来“图省事”；短期需求使用 `hub ssh` 的短期证书按会话授权。

### 5.3 无人值守现场安装（`tools/install_client.ps1`）

`install_client.ps1` 是“提权一次”的完整安装入口，默认仅预览，`-Apply` 才执行。它按顺序完成：

1. 调用 `ssh_bootstrap.ps1` 安装 OpenSSH **client**（`-InstallSshServer` 才显式选择 server/both）；
2. 把 onedir 包复制/解压到 `-TargetDir`（`-Force` 时保留时间戳备份），校验 `vcli.exe` 存在；
3. 运行 `vcli --version`，可用 `-ExpectedVersion` 固定版本；
4. 通过现有 `vcli daemon install-autostart --apply` 注册 **HIGHEST** 登录计划任务，并立即 `schtasks /Run`；
5. 轮询 `daemon status --json` 与 `http://127.0.0.1:<port>/v1/health`，要求 `health.ok=true` 且 `health.is_admin=true`，确认宿主操作走已提升 daemon；
6. 仅当显式传 `-GrantAdmin` 时才由 bootstrap 执行审计授权（默认关闭）。

```powershell
# 1) 只读预览（不需要管理员）
powershell.exe -NoProfile -ExecutionPolicy Bypass -File tools\install_client.ps1 -Preview `
  -SourceDir dist\vcli_onedir -TargetDir C:\vcli -StateDir C:\vcli-state

# 2) 在测试机/现场以管理员身份执行一次
powershell.exe -NoProfile -ExecutionPolicy Bypass -File tools\install_client.ps1 -Apply `
  -SourceDir dist\vcli_onedir -TargetDir C:\vcli -StateDir C:\vcli-state `
  -ExpectedVersion 0.1.0

# 3) 显式、审计、可回滚的管理员组授权（默认关闭）
powershell.exe -NoProfile -ExecutionPolicy Bypass -File tools\install_client.ps1 -Apply `
  -SourceDir dist\vcli_onedir -TargetDir C:\vcli -StateDir C:\vcli-state `
  -GrantAdmin -AdminUser 'CONTOSO\operator' `
  -AdminAuditLog C:\ProgramData\vcli\ssh_bootstrap\admin_grants.jsonl
```

验证与回滚：

```powershell
schtasks.exe /Query /TN VisionCliDaemon /V /FO LIST
C:\vcli\vcli.exe --state-dir C:\vcli-state daemon status --json
Invoke-RestMethod http://127.0.0.1:<port>/v1/health
Remove-LocalGroupMember -Group Administrators -Member 'CONTOSO\operator'   # 显式回滚管理员组
```

说明：

- `-StateDir` 默认 `%LOCALAPPDATA%\vcli\state`。请以**将被登录任务使用的同一交互账户**运行安装器；若用不同管理员账户提权，请显式传 `-StateDir`，否则 daemon 与任务可能读到不同状态目录。
- 升级前先停止旧 daemon（`vcli daemon stop` 或 `-StopDaemonBeforeCopy`），再用 `-Force` 替换包；旧目录保留为 `*.bak-<timestamp>`。
- 复制完成后若版本校验、计划任务注册或 `/v1/health` 失败，安装器会自动删除新包、把 `.bak-<timestamp>` 移回 `-TargetDir`，并尝试重启旧 daemon；失败回执中的 `package.backup`、`package.restored` 与 `rollback.*` 给出备份路径和恢复结果。
- `-SkipSlowProbes` 只用于预览/CI 快速路径，`-Apply` 会拒绝；它不会改变实际安装语义。
- 测试只运行 `-Preview`；`-Apply`、计划任务注册、管理员组变更需按上面的手动步骤在测试机验证。

#### 三种“无人值守”方案对比

| 方案 | 是否推荐 | 免每次 UAC | 管理员组变更 | 说明 |
|---|---|---|---|---|
| (a) 安装器提升一次 + 已提升 daemon/计划任务/服务账户 | **推荐** | 是 | 否 | 安装时只提升一次；之后 host 操作走 HIGHEST 登录任务或服务账户。最小权限、可审计。 |
| (b) 安装器 `-GrantAdmin` / `grant_admin=True` | 仅显式需要时 | **否** | 是 | 显式、审计、可回滚；只改变账户权限，**不会**消除未来提权时的 UAC 提示。 |
| (c) 关闭 UAC | **拒绝** | 名义上是 | 否 | 严重安全回退，扩大攻击面，破坏系统策略；不提供该选项。 |

必须澄清的事实：

- **非提升进程不能自我提权，也不能把自己加入 Administrators**。修改本地管理员组本身就需要提升权限；Windows 不会允许普通进程静默完成。
- **加入 Administrators 不等于免 UAC**。UAC 会对管理员令牌做过滤；每次启动需要提升的进程仍会弹确认，除非由已提升的 daemon/service/计划任务代为执行。方案 (a) 才是真正的“无 per-run UAC”。
- 现场应优先使用方案 (a)；方案 (b) 只用于确需账户权限且经过审批的场景，并按审计日志和 `Remove-LocalGroupMember` 可回滚。

### 5.4 布局化升级（`scripts/upgrade_vcli.ps1`，中断安全）

`tools\install_client.ps1` 是“原地替换”安装器；跨版本、远程、可能被打断的场景使用 `scripts\upgrade_vcli.ps1`。它把安装根目录改成版本化布局：

```text
D:\vcli\
  current -> releases\0.1.1-20261213_101121     # junction，任务/快捷方式指向这里
  releases\0.1.1-20261213_101121\
  releases\0.1.0-20261213_090000\               # N-1，回滚用
  upgrade\journal.json                          # 写前事务日志
  upgrade\lock                                  # 独占锁
```

一次升级的流程：解压到 staging → 校验 `SHA256SUMS` 并在 staging 上跑 `vcli --version` → 移入 `releases\` → 禁用自启任务、停 daemon → 切换 `current` junction → 重新启用任务并启动 daemon → `/v1/health` 校验 → 写 `journal.json` 的 `committed`。

中断处理：

- 任何在 `committed` 之前的中断，下一次 `-Apply`/`-Recover` 会自动把 `current` 指回旧 release，并恢复计划任务的旧 `-TR`，不会把半成品留在运行路径上。
- `current` 切换只改目录 junction，不搬 40MB 文件；旧版本目录在切换期间完全不动。
- `state_dir` 永不写入/移动；如果配置在安装根目录内，脚本直接拒绝。
- 升级前检查 `/v1/status` 的 `active_jobs`/`collectors`，有活动任务时拒绝切换（`-Force` 才继续）。
- 可选 `-StateBackup` 在切换前把 `state_dir` 打包到 `upgrade\state-backup-<时间戳>.zip`（主要防跨 schema 回滚）。

命令：

```powershell
# 首次：把旧扁平安装迁移成 releases\ + current（必须显式 -Migrate）
powershell.exe -NoProfile -ExecutionPolicy Bypass -File scripts\upgrade_vcli.ps1 `
  -Root D:\vcli -SourceRoot D:\vision_work\vcli_onedir4\vcli -Migrate -Apply `
  -StateDir D:\vision_work\vcli\state

# 全新机器：Root 为空时可直接安装（mode=install）
powershell.exe -NoProfile -ExecutionPolicy Bypass -File scripts\upgrade_vcli.ps1 `
  -Root D:\vcli -Zip .\vcli-0.1.0-win64-20261213_101121.zip -Apply `
  -StateDir D:\vision_work\vcli\state

# 后续升级：默认只预览，-Apply 才执行
powershell.exe -NoProfile -ExecutionPolicy Bypass -File scripts\upgrade_vcli.ps1 `
  -Root D:\vcli -Zip .\vcli-0.1.1-win64-<stamp>.zip -Apply `
  -StateDir D:\vision_work\vcli\state -KeepReleases 2

# 中断后恢复（任意 -Apply 开始时也会自动执行）
powershell.exe -NoProfile -ExecutionPolicy Bypass -File scripts\upgrade_vcli.ps1 `
  -Root D:\vcli -Recover -Apply -StateDir D:\vision_work\vcli\state
```

- 必须显式 `-Migrate` 才会转换扁平布局；否则脚本报错并提示，避免误改路径与计划任务。
- `-KeepReleases` 默认 2（当前 + 上一版）；只清理 `releases\`，不碰状态目录。
- 退出码：`0` 成功；`1` 切换前失败；`2` 切换后失败并已回滚；`3` 需要人工介入（锁/恢复/计划任务失败），读 `upgrade\journal.json`。
- 沙箱/离线验证可用 `-SkipDaemon -SkipTask -NoElevationCheck`（仅测试，三者必须同时使用）。
- 接 Hub：把上述命令作为一个 `executable/args` step 写进 `.hub/deploy.json`；Runner 超时或取消后，下一次运行靠 `journal.json` 回滚/清理。

### 5.5 Hub 统一更新与 `vcli upgrade`

Hub 是**拉取模型**：`hub release-publish` 只创建不可变 Release，**不会**主动推送到设备。在线设备要更新，必须同时满足：

1. 设备上的 `vcli hub runner-run` 常驻运行（建议计划任务，`HIGHEST`）；
2. 为该设备所在的 Environment 创建了 Deployment（可用 `hub release-rollout` 批量创建）；
3. 仓库的 `.hub/deploy.json` 中包含升级步骤；
4. Release 中带有 `vcli-*-win64-*.zip` 制品，且设备能读取该制品（用户/Agent 令牌或内部制品源）。

完整链路：

```powershell
# 1. build Job 产出 vcli-*-win64-*.zip 制品后，发布 Release
vcli hub release-publish <repo> --job <build_job_id> --version-label v0.1.1 --apply

# 2. 把 Release 批量部署到所有匹配的环境（预览后加 --apply）
vcli hub release-rollout <release_id> --platform windows-x64 --apply --wait

# 3. 在线 Runner 领取 Deployment，执行 .hub/deploy.json 中的升级步骤
#    设备侧也可以手动/由脚本执行：
vcli upgrade --latest --repo <repo> --root D:\vcli --state-dir D:\vision_work\vcli\state --apply
# 或指定 Release：
vcli upgrade --release <release_id> --root D:\vcli --state-dir D:\vision_work\vcli\state --apply
# 或本地包：
vcli upgrade --zip .\vcli-0.1.1-win64-<stamp>.zip --root D:\vcli --state-dir D:\vision_work\vcli\state --apply
```

`vcli upgrade` 的职责：

- 默认只预览：解析 Release/制品、打印将执行的 `upgrade_vcli.ps1` 命令；`--apply` 才下载并执行；
- `--latest --repo` 选仓库最新 Release，`--release` 指定 Release，`--zip` 用本地包；
- 下载后按 Release 元数据校验 SHA-256，再调用 `scripts/upgrade_vcli.ps1`；
- 脚本内部继续使用 journal/junction/健康检查/自动回滚，行为与手动执行完全一致；
- `--migrate` 仅用于把扁平安装迁移成版本化布局（一次性）；迁移后不要再对同一根目录使用 `install_client.ps1`。

`.hub/deploy.json` 示例：

```json
{
  "version": 1,
  "steps": [
    {
      "executable": "vcli",
      "args": ["upgrade", "--latest", "--repo", "<repo>", "--root", "D:\\vcli",
               "--state-dir", "D:\\vision_work\\vcli\\state", "--apply", "--json"],
      "timeout_seconds": 900
    }
  ],
  "health_check": {
    "executable": "vcli",
    "args": ["doctor", "--json"],
    "timeout_seconds": 120
  }
}
```

重要边界：

- **首次升级是引导问题**：设备上的旧 CLI 必须已经包含 `vcli upgrade` 子命令（本版本），否则只能先通过 SSH/安装包手动升级一次；之后才能用 Hub 自动拉取。
- 升级脚本会停止 daemon。**不要让 Runner 运行在即将被停止的 daemon 进程内**；应把 `hub runner-run` 作为独立计划任务/前台进程运行。
- Runner 与升级脚本都需要管理员权限；否则脚本会明确失败，不会半途假成功。
- 离线设备不会收到推送；重新上线并领取 Deployment 后才会更新。Release 发布本身不等于设备更新。
- 只升级 vcli 包；工程/运行时制品仍走 `hub release-deploy` 的 `.hub/deploy.json` 步骤。

### 5.6 UAC 取消

UAC 被拒绝返回 1223，CLI 应保持失败而不是静默降级或循环弹窗。安装器/客户端应提示“需要管理员权限或已提升 daemon”，并提供手动重试入口。

## 6. Hub 短期证书与密钥生命周期

```
操作员机器                          Hub 服务端                      现场 sshd
  ssh-keygen 临时 Ed25519  ──公钥──>  POST /ssh/certificates
        │                              签发短期证书（TTL）
        │<──────────── certificate ─────┘
  ssh -i <temp_key> -o CertificateFile=<temp_cert> ... ──────────> sshd
        │                                                          TrustedUserCAKeys = Hub CA 公钥
 退出/失败/中断时删除临时目录                                     AuthorizedPrincipalsFile = principal
```

约束：

- 客户端 **不落盘长期私钥**；`hub_ssh.py` 只在受限临时目录生成/使用密钥与证书，并在所有退出路径清理；
- 证书 TTL 默认 600 秒（`--ttl` 可调）；到期自动失效，无需长期吊销列表；
- Hub CA 私钥只保存在 Hub 服务端受控存储，**不得放在 DrvFs、客户端包、仓库或共享目录**；
- 服务端只信任 CA 公钥与 principal，不接收长期 `authorized_keys` 用户密钥；
- bootstrap 不读取、不写入、不打印任何私钥/密码/证书内容。

## 7. 更新通道与版本固定

- 发布物按 `vcli-<version>-win64` 命名，Hub Release/制品库保存不可变对象 + `MANIFEST.json` + `SHA256SUMS`；
- 客户端升级前校验 SHA-256 与版本兼容性：
  - CLI 与 Hub API 的兼容范围（当前 CLI `0.1.0`）；
  - `mvp_bridge.exe` 与现场 `MVP_BaseLib.dll` 的 ABI/哈希；
  - `skills/vcli` 与 `docs/cli` 随 CLI 同版本发布，不单独漂移；
- 采用 onedir 原子替换：下载到临时目录 → 校验 → 重命名旧目录为 `.bak` → 切换 → 失败回滚；
- 保留 N-1 版本用于回滚；不做无提示后台自动更新；Edge 客户端更新需显式执行 `vcli edge-update --apply` 或由后续 UI/update helper 触发，更新运行包不含离线依赖；
- 固定 Python / PyInstaller / 依赖版本于构建流水线，构建产物可复现；
- 不把模型提示词或 `skills/` 当作安全边界；写入保护仍在 CLI 硬代码（`--apply`、baseline、备份、写后复检）。

## 8. GUI 客户端的嵌入路径

当前 `vision-client.exe` 通过 `client/bridge.py` 在**进程内**调用 `vision_cli.cli.main()` 执行命令并解析 JSON envelope，已有统一的错误/进度通道。后续保持：

- GUI 只依赖 CLI 的 JSON 契约，不复制宿主/XML/采集逻辑；
- 需要管理员权限的宿主操作：
  - 优先调用已提升 daemon（`/v1/rpc`、`/v1/events` SSE）；
  - 未启动 daemon 时提示“启动常驻服务”，由用户确认一次 UAC；
- GUI 的 OpenSSH 检测复用 `ssh_bootstrap.detect()` 的结构化结果，展示 `warnings` 与预览命令，`apply` 必须由明确的“安装”按钮触发；
- 不在 GUI 安装流程中默认开启 `sshd`，更不提供“加入管理员组”按钮；若未来提供，只作为独立的高级运维页面，调用交互式、带令牌和审计的 helper。

## 9. 验证清单

```text
[ ] vcli --version 与 MANIFEST.json 一致
[ ] onedir 包内 skills/vcli、docs/cli、dist/mvp_bridge/mvp_bridge.exe 存在
[ ] mvp_bridge 与现场 MVP_BaseLib.dll 哈希/ABI 匹配
[ ] ssh_bootstrap.ps1 -Preview 在无管理员权限下也能输出 JSON
[ ] ssh_bootstrap.ps1 -Apply -Components client 幂等（二次执行无变更）
[ ] 未显式选择 server 时不会安装 sshd / 不会开放 22
[ ] vcli hub ssh --dry-run / --print 不生成密钥、不申请证书
[ ] 真实 hub ssh 退出后临时目录已清理
[ ] 安装包与日志中无私钥、密码、证书或 Hub CA 私钥
[ ] UAC 取消时失败可恢复，不循环弹窗
```

## 10. 失败与回滚

| 场景 | 行为 | 回滚/恢复 |
|---|---|---|
| OpenSSH 安装失败（离线/策略） | 主程序继续安装，记录 `warnings` | 修复 Windows Update/WSUS 或离线 FoD 后重跑 `-Apply` |
| SSH 服务端配置失败 | 由 `bootstrap-windows.ps1` 校验 `sshd -T` 并恢复备份 | 从 `sshd_config.bak.<timestamp>` 还原 |
| 升级后 CLI 异常 | 保留 N-1 onedir | 切回上一版本目录，保留现场工程与 `.state` |
| bridge ABI 不匹配 | 启动时校验失败并明确报错 | 重新用现场库构建 `mvp_bridge.exe` |
| UAC 被取消 | 命令失败（1223），不重试静默提权 | 用户手动以管理员运行或启用计划任务 |

## 11. 相关文档

- `docs/cli/remote.md`：OpenSSH bootstrap、`hub ssh`、证书生命周期与安全边界；
- `docs/cli/hub.md`：Hub 认证、发布/拉取、`hub ssh` 契约；
- `docs/cli/daemon-and-buffer.md`：常驻 daemon、自动路由与提权；
- `docs/client-design.md`：桌面客户端定位与只读透视边界；
- `tools/build_exe.ps1`、`tools/build_client_exe.ps1`、`tools/build_native_bridge.ps1`、`vcli.spec`、`client.spec`。
