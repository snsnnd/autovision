# CLI 宿主控制：`host`

## 先判断端口、协议和工程是否分别就绪

1. `doctor --native-probe --json` 的 `native_18066_online` 是 TCP 可达性。检查 `checks` 中的 `native_protocol` 和 `native_health.native_online` 确认 bridge 的协议探测结果。连接模式未验证许可证，不能用 `native_kernel_ready=false` 判断该版本没有内核。
2. `host state` 的 `running` 只表示进程存在。原生探测失败时查看可选的 `native_probe_error`，区分 `NATIVE_TCP_UNAVAILABLE`、`BRIDGE_NOT_FOUND` 和 `BRIDGE_TIMEOUT`。超时只说明未按时收到协议结果。`auto` 在原生超时且同宿主 HTTP 组件列表验证成功后，在同一进程内最多 5 秒优先复查 HTTP；更换监听 PID、HTTP 失效或显式 `--transport native` 时重新探测。显式 native 不回退。
3. `host start --target console --project <name>` 只接受当前 `bin-dir/Project` 下的工程，写入 `MVP_Console.cfg` 的 `StartProject` 包含 `.xml` 后缀。指定工程时，启动会核验工程名和非空组件树，失败后用 `host status --target console` 核实进程是否仍在。用 `host verify --target console --project <name> --transport native --json` 验证真实运行链路。Console 可按自身配置自动运行，需与图形宿主分开测试。

新版 `doctor --native-probe` 在 `native_health` 中提供 `protocol_version`、`bridge_version`、`build_arch`、`runtime_dll_path`、`runtime_version` 和 `components_count`。`runtime_dll_matches` 与 `checks` 列表中的 `native_runtime_dll` 对照 **bridge 进程**加载的 DLL 路径与 `<bin-dir>/MVP_BaseLib.dll`，不证明宿主进程加载了同一文件。超时时看 `native_health.error.bridge_stage`（最后进入的阶段，如 `initial`、`project`、`libraries`、`component_tree` 或 `clear`）。旧版或进程未进入探测时这些字段可能缺失。

实测依据：[StartProject 对照及原生验收](../acceptance/field-20261217a-fixes.md#startproject)。

## 1. 命令总览

```text
host status
host state
host verify
host login
host open
host start
host stop
host eval
host logs
host windows
host modules
host screenshot
host exec-session
host cfg get
host cfg set
```

实现：

- `vision_cli/domains/host.py`
- `vision_cli/win_ui.py`
- `vision_cli/session_runner.py`（交互会话临时计划任务）
- `vision_cli/ui_scripts.py`（内嵌 PowerShell/C# Win32 辅助脚本）
- `vision_cli/elevate.py`
- `vision_cli/host_client.py`

## 2. `host status`

```powershell
python -m vision_cli host status --json
python -m vision_cli host status --target console --check --json
```

输出：

```text
target
running
pids
exe
exe_exists
listening_ports
```

`--check` 会在未运行时返回失败码，适合脚本健康检查。

## 2.5 `host state`

```powershell
python -m vision_cli host state --json
```

汇总宿主进程（`running`/`pids`/`listening_ports`）、传输通道（`runtime_transport`/`transport`: `native_18066` 或 `webapi`、`native_online`、`webapi_online`/`base`）、当前加载工程与工作状态（`project`/`work_state`/`components_count`），以及 `.state/persist_plans/` 下待固化的属性计划计数（`pending_persist`）。`host start` 与 `host stop` 完成时也会自动随回执附带轻量的 `host_state` 摘要。

`webapi_online` 只表示 HTTP WebApi 的真实可用性：native 18066 在线时不会再被伪报为 `webapi_online=true`；请使用 `runtime_transport` 判断当前实际通道。`host verify` 同样以 `runtime_transport` 为检查项。

### native 宿主控制

以下命令只使用已确认的运行时属性/命令，不依赖 GUI 对话框：

```powershell
python -m vision_cli host native-state --json                  # 当前工程/工作状态/工程界面的组件
python -m vision_cli host native-open demo.xml --json          # 组件管理器.当前工程名称 + 读回校验
python -m vision_cli host native-save [demo.xml] --json        # 组件管理器.保存当前工程 + 严格 XML 读回
python -m vision_cli host native-start --json                  # 启停开关=true，轮询工作状态=2(working)
python -m vision_cli host native-stop --json                   # 启停开关=false，轮询工作状态=1(idle)
python -m vision_cli host native-path --json                   # COMMANAGER_GETPATHINFO(209) 三段目录
```

- 打开/启停/保存都会轮询读回；未达预期返回失败，不伪造成功。
- `native-open demo` 按 `demo.xml` 请求，要求名称匹配且组件树非空才返回 `opened=true` 和 `components_count`。探针报告 DLL `2.5.2701.0` 或 `2.5.2726.0` 时，同名只核验，异名在写入前返回冲突（`write_attempted=false`），避免原生服务失联。空闲 GUI 可显式 `host open demo --restart`；Console 先处置未保存变更，再 `host stop`、`host start --project demo`。
- 通过 Windows Python 启动的 Console 使用独立控制台，`host stop --target console` 仅在确认专属输入缓冲区后发送 `exit`，仍等待进程实际退出。
- `host start` 指定工程及 `host open` 提交前检查图像检测器的 `用户注释`，该字段存在 `LinkAttr` 时拒绝加载（包括 `--skip-preflight`）。2701 现场该绑定可触发宿主退出。先用 `comp link <工程> <检测器>.用户注释 --clear` 预览，确认后加 `--apply`。
- `native-save` 对落盘文件执行严格 XML 读回校验，不代替资源检查。校验失败返回 4、`write_state=mismatch`，文件可能已写入，不能盲目重试。若返回 `repair_plan`，按 [project sync](projects.md#7-project-sync) 单独预览，停机后再应用。
- 连接模式下的远程取图使用 `ISP_GETCURRENTIMAGE(304)`/`IPO_GETOUTPUTIMAGE(305)` 的“48 字节头 + 像素”缓冲；本地指针在远程进程无效。

> 说明：`host_client.py` 优先通过原生 `MVP_BaseLib.dll` 内核端口 `18066`（`native://127.0.0.1:18066`，经由 `mvp_bridge.exe --connect 127.0.0.1`）直读直写宿主内存状态与渲染结果图，**无需在工程内挂载 `WebApi.dll`**；仅当显式传入 `--url http://...`、`VCLI_NO_NATIVE=1` 或 `18066` 不可用且存在 HTTP WebApi 时回退 HTTP 通道。

## 3. `host login`、`host open` 与 `host start`

```powershell
python -m vision_cli host login --json
python -m vision_cli host open <project> --json
python -m vision_cli host open <project> --restart --transport native --json
python -m vision_cli host start \
  --project <project> \
  --window minimized \
  --run \
  --ensure-webapi \
  --json

# 显式跳过启动前严格预检（仅用于已知资源由其他流程保证的场景）
python -m vision_cli host start --project <project> --skip-preflight --json

# 将相机参数文件缺失/缺键 warning 视为启动前 ValidationError
python -m vision_cli host start --project <project> --para-strict --json
```

全局通用提权参数：

- `--elevate`：显式通过 Windows UAC 提权执行当前命令（并转发标准输出与退出码，保持 `--json` 单对象契约）。
- `--no-elevate` / `VCLI_NO_ELEVATE=1`：禁用遇到 `WinError 740` 或 UIPI `WinError 5` 时的自动 UAC 重试，直接返回结构化错误。

窗口模式：

```text
normal
minimized
hidden
```

职责与关键机制（对齐 `MVPlatform` 实测行为）：

- **启动前预检**：指定 `--project` 且未传 `--skip-preflight` 时，先执行
  `project validate --strict --with-resources` 等价校验（结构、路由、DLL/脚本/模板等资源）；
  任一项必需资源缺失或结构非法即抛出 `ValidationError`（退出码 4），不再拉起宿主。
  失败详情包含 `stage=preflight`、`errors`、`missing_resources`、`warnings`、`companion` 与 `readiness`。
  成功时返回体附带精简的 `preflight` 摘要（`ok`、`project`、`components`、`warnings`、`companion_ok` 等）；
  `--skip-preflight` 时返回 `preflight.skipped=true`。`--dry-run` 仍会执行预检，但不启动宿主。
- **相机参数文件预检**：同一预检阶段还会**静态**扫描工程内 `<参数描述文件>` 引用（不打开相机、不调用 MVS），
  在 `cfg.bin_dir` 下解析文件并检查必需键 `图像宽度`、`图像高度`、`图像格式`、`触发模式`、`触发源`。
  结果写入 `preflight.para`：`{files:[{name, exists, missing_keys, ok, components}], warnings, checked}`。
  缺失文件或缺键默认只是 warning，不阻止启动；显式 `--para-strict` 会将其转为 `ValidationError`
  （退出码 4，`details.stage=preflight`、`details.para_strict=true`、`details.para`）。
  `doctor`（默认只读）在可推断出默认工程时会附带同样的静态摘要 `camera_para`（无法推断则静默跳过）。
  `doctor session` 不受影响。
- 检查 exe 和目标工程、确保不重复启动冲突宿主；
- `target=mvp`：工程在当前 `<bin-dir>/Project`、`MVPlatform.cfg` 有 `StartProject`、`MVPServerIP=local` 且 `AutoRun=false` 时，用完整 XML 文件名冷启动，跳过文件选择对话框。配置写入前备份，退出后保留启动项。其他 GUI 启动先清空非空的旧启动项，有工程时走对话框；
- 遇 `WinError 740`（进程拉起需提权）或 UIPI `WinError 5`（向管理员宿主发窗口消息）时，触发按需 UAC 重跑（未禁用提权时）；
- 登录确认：定位启动 `"登录"` 对话框，优先点击可见 `"确定"`/`IDOK` 按钮并检查初始化错误弹窗；
- 对话框路径：等待主窗口就绪后发送 `ID_FILE_OPEN`，严格过滤隐藏 `CFileDialog` 模板只匹配含可见 `Edit`（`1045`）的 `#32770` 对话框；对 `<bin_dir>/Project` 内工程写入文件名、外部工程写入完整路径；通过 `WM_GETTEXT` 读回核验一致后再点击 `"确定"`/`"打开"`，并即时捕获 `"工程文件为空"` 等拒绝弹窗（注：`MVPlatform.exe` 原生文件打开通常只解析 `bin_win64\Project` 下的工程，外部路径失败时会自动附带诊断提示）；
- `--window normal` 下若主窗口最小化或位于屏幕外（如 `(-21333,-21333)`），自动恢复并挪回桌面可视区；
- `--run` 时带重试发现运行时，核验 `组件管理器.当前工程名称` 一致后再置 `组件管理器.启停开关=true` 并等待 `正在运行`，同时尽力拉起名称含 `相机` 的组件 `启停开关=true`。若工程已加载但 WebApi 只有在运行后才监听，会回退发送主窗口菜单命令「启动工程」并再次等待运行时；失败时保留首次探测错误与菜单错误。
- 宿主已经运行且指定了工程时，不再直接拒绝：若当前工程不一致或未加载，会复用/打开目标工程并继续执行 `--run`；返回 `attached=true`、`already_running=true`，可通过 `opened`/`load_method=attach_open` 判断是否重新打开了工程。
- `--ensure-webapi` 在工程缺少 `WebApi服务` 时通过 `catalog.find_webapi_template` 补齐：有供体工程时优先复制供体（优先 `webapi.xml`）；干净最小运行环境（`<bin_dir>/Project` 为空）没有供体时自动使用内置最小模板，登记 `WebApi` 库、写入 `启动服务=true` 和 `--webapi-port`（默认 `8090`）。原生 18066 通道本身不要求工程包含 `WebApi服务`。

指定工程时，`host start --dry-run` 和启动结果中的 `load_method` 为 `StartProject` 或 `dialog`。两个宿主使用 `StartProject` 时均核验工程名和非空组件树；走原生通道时还核对 18066 的监听 PID。验收失败后先查 `host status`，避免对已启动实例重复打开工程。

`--dry-run` 只输出启动计划，不启动宿主；`host open --no-submit` 只弹出并检查文件选择对话框控件。若宿主进程受父终端 Job Object 限制未能脱离，返回体会附带 `job_detached: false` 与 `job_lifetime_note`，提示改用单命令闭环 `host eval`。

### 3.1 跨会话后端（session 0 → session 1）

SSH/服务会话通常落在 Windows **session 0**，而 MVP GUI 在**控制台会话**（通常为 1）。窗口消息、`GetDlgItem`、桌面抓图都不能跨会话，因此进程内 Win32（`native`）后端会“看不到主窗口/文件对话框”。

`host open --restart` 用于已加载工程、空闲的本机 MVPlatform（仅默认 `--backend native`）。**此操作会退出并重启宿主**。先严格预检目标及资源，确认当前进程持有 18066、窗口与原工程一致、没有待固化计划，再正常退出（`--timeout` 为退出等待秒数）。遇保存提示不代选，不强制结束。目标须满足 `StartProject` 条件，不能同时用 `--no-submit`。冷启动后独立核验 18066 的 PID、工程名称、空闲状态和非空组件树。成功返回 `previous_project`、`previous_pid`、`pid`、`components_count` 和 `write_state=verified`；关闭请求发出后未能确认结果则为 `unknown`，先核对 `host status`、`host native-state`。

`host open` 后端选择：

```powershell
python -m vision_cli host open demo.xml --backend native --json       # 默认，行为不变
python -m vision_cli host open demo.xml --backend powershell --json   # 交互会话临时计划任务
python -m vision_cli host open demo.xml --backend auto --json         # native 失败后自动回退
```

- `powershell` 后端通过 `session_runner` 在活动控制台会话创建临时计划任务（`/IT /RL HIGHEST`），执行 `ui_scripts.py` 内嵌脚本：点击 `登录` 的 `确定` → 向主窗口 `PostMessage(WM_COMMAND, 0xE101)` → 等待可见 `#32770` 且 `GetDlgItem(1045)` → `WM_SETTEXT` 写入工程文件名并读回 → 提交 `IDOK`；随后仍用 `_wait_project_loaded`（native/WebApi）核验加载。
- `auto` 仅在消息为 `未能打开 MVPlatform 文件选择对话框` 或 `未等到 ... 主窗口` 时回退，不掩盖权限/路径等其他错误；回执额外带 `fallback_from: "native"` 与 `native_error`。
- 目标用户必须已在交互会话登录；`/IT` 任务否则不会运行（`session_runner` 会拒绝）。提权只使用计划任务 `/RL HIGHEST` 或既有 UAC 机制，不修改用户组、不保存凭据。

## 3.2 `host windows`

```powershell
python -m vision_cli host windows --json
python -m vision_cli host windows --pid 1234 --json
```

按宿主目标（`mvp`/`console`）或显式 `--pid` 枚举顶层窗口，返回 `hwnd/title/class_name/visible/enabled/pid`。纯 ctypes/psutil，只读；用于确认登录框、`#32770` 文件对话框是否可见。

## 3.3 `host modules`

```powershell
python -m vision_cli host modules --json
python -m vision_cli host modules --pid 1234 --match WebApi --json
```

列出宿主进程已加载模块（名称+路径），用于诊断 `Com_dll` 工厂未加载。优先 `EnumProcessModules/GetModuleFileNameExW`（`PROCESS_QUERY_INFORMATION|VM_READ`）；访问被拒绝时回退到 PowerShell `Get-Process.Modules`，回执 `source` 字段标明 `psapi` 或 `powershell`。只读。

## 3.4 `host screenshot`

```powershell
python -m vision_cli host screenshot --out .state/evidence/desktop.png --json
python -m vision_cli host screenshot --out .state/evidence/desktop.png --session 1 --json
```

抓取交互桌面为 PNG（`System.Drawing`）。若当前进程已在目标会话则本地直接执行（`mode="direct"`）；否则通过 `session_runner` 在目标会话执行（`mode="scheduled_task"`）。这是只读取证，不改变宿主状态；输出文件写入 `--out` 指定路径。

## 3.5 `host exec-session`

```powershell
python -m vision_cli host exec-session --json -- cmd /c echo hi          # 预览计划
python -m vision_cli host exec-session --apply --json -- cmd /c echo hi  # 创建并运行任务
```

默认只返回预览计划（`task_name`、命令、目标会话、`schtasks` argv），**不会**创建任务或触发 UAC；显式 `--apply` 才创建临时 `.cmd` + 计划任务、等待并捕获 stdout/stderr/退出码，且**始终**删除任务。`--session interactive`（默认）解析为活动控制台会话，也可传显式会话号；`--no-elevated` 使用 `/RL LIMITED`。该命令是特权执行面，`--apply` 即显式确认。

## 3.6 `host eval`

```powershell
python -m vision_cli host eval <project> \
  --attr <Comp.Attr> \
  --frames 10 \
  [--shm <name|auto> | --sync-comp <AggComp>] \
  --snap <shm|Comp>:<out.png> \
  --wait 1.5 \
  --compact \
  --json
```

在单进程生命周期内原子完成：`host start --run` → **优先探测或按 `--shm` 使用 Win32 SPSC SHM 零竞态采集（免 18066/WebApi 轮询，`sample_transport="shm_ring"`）；无 SHM 时回退同步计数器轮询** → 多路 `snap` 抓图（`--snap shm:<out.png>` 或显式 `--shm` 自动走原子 `native_atomic` 抓图；WebApi/native 组件抓图传 `--wait > 0` 自动探测计数器，无则降级 `--wait 0`）→ 提取本次启动以来的错误日志（`since_bytes` 隔离历史日志并过滤 TCC/正常断连噪声）→ `finally` 优雅 `host stop`。`--compact` 仅返回聚合统计、抓图结果与去重错误摘要（完整逐帧数据可通过 `--save-report <path>` 落盘）。若请求的采样 `0` 帧命中或所有 `--snap` 均失败，则返回非零退出码（`ok: false`）。

`host eval` 是主动接管宿主生命周期的闭环命令；如果只想在外部宿主已经运行时被动采样任意属性，应使用 `attr sample`，它不会启动或停止 MVPlatform，并支持 `--sync-counter`、`--warmup-frames`、`--save-csv` 与 p95/计数器缺口报告。

## 4. `host verify`

```powershell
python -m vision_cli host verify --project <project> --json
```

验证：

```text
进程存在
目标工程存在
工程身份匹配
WebApi 可访问
组件树可访问
```

静态工程通过但宿主未运行时，`host verify` 仍然应失败。这是运行时检查，不是工程 XML 检查。

## 5. `host stop`

```powershell
python -m vision_cli host stop --discard --json
python -m vision_cli host stop --save --json
python -m vision_cli host stop --force --json
python -m vision_cli host stop --discard --no-persist --json
```

默认要求明确选择保存或放弃；`--force` 只在优雅停止超时后使用。

若此前执行过 `attr set ... --persist`，`host stop`（未传 `--no-persist` 且非 `--save` 时）会在停稳宿主后**自动**把待固化属性写回工程 XML 并校验，结果写入返回体的 `persisted_plan` 字段（脚本运行时动态 `ADD_*_PROP` 属性无法写入静态 XML 时会自动跳过并记录于 `skipped`，同时清理对应持久化计划以免阻塞后续 `host state`）。

## 6. `host logs`

```powershell
python -m vision_cli host logs --tail 50 --errors [--compact] [--include-noise] [--since-last-start] --json
```

读取并解码 GBK 平台日志（自动剔除空行；默认过滤 C 脚本 `TCC:` 调试打印、正常断连噪声以及 `mvp/get-attributes` 等例行 WebApi 请求访问日志，如需查看原始行传 `--include-noise`；只读取文件尾部有限字节，默认最多 512 KiB，避免大日志整文件读入；`--compact` 按正文去重并保留**最近一次**出现的时间戳与 `(xN)` 计数；`--since-last-start` 仅取最近一次启动会话后日志），返回：

```text
path
exists
lines
error_count
total_lines
truncated_tail
filtered_noise_count
filtered_request_noise_count
```

日志诊断是观测证据，不等于故障归因；归因由 `diagnose` 和 Harness verifier 完成。

## 7. `host cfg`

```powershell
python -m vision_cli host cfg get --json
python -m vision_cli host cfg get StartProject --json
# 仅预览 Console 配置差异；实际启动用 host start --target console --project demo
python -m vision_cli host cfg set StartProject=demo.xml --target console --json
```

配置文件修改必须考虑：

- 目标宿主；
- 编码；
- 宿主是否运行；
- 是否需要备份；
- 修改后是否需要重启才生效。

## 8. 耦合

- C1：宿主命令解析。
- C2：JSON 契约。
- C3：工程 XML 和 cfg 文件。
- C4：Windows 进程、窗口、会话/计划任务、原生内核 18066（`mvp_bridge.exe`）/ HTTP WebApi 回退、宿主行为。

不要在纯离线测试中假设 `host verify` 通过；在线测试必须明确标记真实宿主、Stub 或 mock。
