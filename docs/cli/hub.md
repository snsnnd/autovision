# CLI Hub 资产、知识与远程执行桥接：`hub`

## 1. 职责与入口

将 `D:\hub` 私有仓库、知识库及 Runner/Job 调度（OpenAPI v0.8.0，schema 11）接入 `vision_cli`，实现视觉工程的标准化归档、全局知识检索、跨环境依赖补齐，以及现场工控机的远程部署与远程诊断。

实现模块：

- `vision_cli/hub_client.py`（`HubClient`、`HubSettings`、`RunnerSettings`、`<state_dir>/hub/{config,runner}.json`）
- `vision_cli/hub_ssh.py`（临时 Ed25519 密钥、短期证书、原生 ssh 启动与临时目录清理）
- `vision_cli/hub_bundle.py`（标准仓库目录布局、`env.manifest.json`、`.hub/knowledge/*.md`、`.hub/pipeline*.json`、`deps-manifest.json`、现场报告采集）
- `vision_cli/hub_runner.py`（Option A 跨平台/Windows 兼容 Python Runner，实现 `/api/v1/runner/*` 协议）
- `vision_cli/domains/hub.py`（CLI 领域命令处理）

## 2. 命令清单

### 2.1 第一期：配置、知识检索与资产收发

| 命令 | 作用 | 写入/副作用 |
|---|---|---|
| `hub auth` | 配置 Hub 地址、账号登录（`--password-stdin`）或令牌与默认工程/依赖仓库 | 默认预览，加 `--apply` 写入 `.state/hub/config.json` |
| `hub status [--check]` | 查看本地配置摘要（令牌脱敏），加 `--check` 探测 `/health/ready` 与 `/api/v1/me` | 只读 |
| `hub projects` / `hub repos` | 列出可访问的 Hub 工程与仓库 | 只读 |
| `hub search <query> [--repo R] [--compact]` | 检索 `.hub/knowledge/`；未指定 `--repo` 时优先调全局 `/api/v1/knowledge/search`（旧版服务端回退多仓聚合） | 只读 |
| `hub knowledge-tree` / `hub knowledge-page` | 查看知识目录树与读取指定 Markdown 页 | 只读 |
| `hub publish <project> --repo R [--env-root DIR] [--target-platform P] [--target-label k=v]` | 打包发布标准仓库布局，可选附加环境 inventory JSON（不上传环境文件内容） | 默认预览，加 `--apply` 提交（`hub_agent_*` 自动写 `refs/heads/agent/*`） |
| `hub pull <repo> [--with-deps]` | 拉取工程快照、校验 `env.manifest.json` 与 SHA-256、可选补齐缺失 `Com_dll` 并导入 | 默认预览，加 `--apply` 落盘并触发 `assert_no_holders()` 与备份 |
| `hub deps-publish` / `hub deps-sync` | 上传公共 `Com_dll` 附件并同步本机缺失依赖 | 默认预览，加 `--apply` 生效 |

### 2.2 第二期：Runner 注册、远程部署与远程诊断

| 命令 | 作用 | 写入/副作用 |
|---|---|---|
| `hub runners` | 列出已注册 Runner 节点及其 `platform`/`labels`/`status`（需管理员） | 只读 |
| `hub runner-register <name> [--platform P] [--label k=v] [--save]` | 注册现场 Runner；加 `--save` 将 `hub_runner_*` 凭据保存至 `.state/hub/runner.json` | 默认预览，加 `--apply` 生效 |
| `hub runner-update <id> [--name N] [--platform P] [--label k=v]... [--clear-labels] [--max-concurrency 1..64] [--status ready\|draining\|disabled] [--version V]` | 使用 `If-Match` CAS 更新 Runner；`--label` 整体替换当前 labels；同步刷新匹配的本地 `runner.json` 展示字段 | 默认预览，加 `--apply` 生效（人类管理员） |
| `hub runner-restore <id> [--version V]` | 将 disabled Runner 恢复为 ready | 默认预览，加 `--apply` 生效（人类管理员） |
| `hub runner-delete <id>` | 永久删除已 disabled 且无运行中任务的 Runner（服务端 `/permanent`） | 默认预览，加 `--apply` 生效；运行中或未停用会被拒绝 |
| `hub runner-run [--once]` | 在现场工控机运行 Option A 兼容 Runner（轮询 `claim -> source tar -> vcli 执行 -> logs/artifacts 回传`；连续模式同步 `/runner/me`、`/runner/config`、`/runner/report`，遵守服务端 `poll_seconds`/`report_interval_seconds` 与 `draining` 状态） | 仅在领到已授权 Job 时于隔离工作区执行步骤；首次为旧版未绑定令牌生成并保存本机 `device_id` |
| `hub deploy <repo> [--wait] [--download-artifacts DIR]` | 触发固定 commit 的远端部署 Job（默认 `.hub/pipelines/deploy.json`） | 默认预览，加 `--apply` 入队 |
| `hub remote-diagnose <repo> [--wait] [--download-artifacts DIR]` | 触发远端现场健康诊断与 NG 拼图采集 Job（默认 `.hub/pipelines/diagnose.json`） | 默认预览，加 `--apply` 入队 |
| `hub release-publish <repo> --job ID --version-label L` / `hub releases` | 从已成功 build Job 创建并列出不可变 Release 快照 | `release-publish` 默认预览，加 `--apply` 生效 |
| `hub env-create` / `envs` / `env-update` / `env-delete` | 管理绑有 `target_platform`/`target_labels` 的部署环境（CAS `If-Match`） | 写操作默认预览，加 `--apply` 生效（仅人类 `project.manage`） |
| `hub release-deploy <env> --release ID` / `deployments` / `deployment` | 部署 Release 到环境（执行 `.hub/deploy.json` + `health_check`）并追踪状态 | `release-deploy` 默认预览，加 `--apply` 生效 |
| `hub release-rollout <release_id>` | 将一个 Release 批量部署到匹配的 Environment（按 `--env`/`--platform`/`--label` 过滤；`--apply` 入队，`--wait` 等终态） | 默认预览，加 `--apply` 生效 |
| `hub deployment-rollback` / `deployment-cancel` / `deployment-reconcile` | 从成功部署回滚上一版、取消部署、或对 `unknown` 部署人工对账 | 默认预览，加 `--apply` 生效 |
| `hub ssh <env> [--ttl 600] [--user U] [--port P] [--print] [--dry-run] [--identity PATH]` | 为 Hub 环境申请短期 SSH 证书并打开原生 `ssh` 会话；`--print` 只打印等价命令，`--dry-run` 只展示计划与证书元数据 | 默认执行交互式 ssh；临时密钥/证书总会清理 |
| `hub jobs <repo>` / `hub job <id> [--wait] [--logs] [--download-artifacts DIR]` | 查询仓库 Job 列表、轮询终态、拉取日志与下载制品 | 只读（`--download-artifacts` 写目标目录） |
| `hub job-cancel <id>` | 请求取消排队或运行中的 Job（Runner 心跳捕获后终止步骤进程树） | 默认预览，加 `--apply` 生效 |
| `hub field-deploy` / `hub field-diagnose` | 供 Runner 流水线或现场直接调用的本地部署校验与诊断/NG拼图报告生成器 | `field-deploy` 默认预览，加 `--apply` 导入落盘 |

## 3. 标准视觉工程仓库目录规范

```text
<vision-project-repo>/
├── project/
│   ├── <ProjectName>.xml
│   ├── companion/              # .c/.h/.mem/HikPara.xml 等伴生文件
│   ├── blueprint.json
│   ├── memos.json
│   ├── history_recent.json
│   └── share_manifest.json     # 全量 SHA-256 清单
├── env.manifest.json           # Com_dll 声明（含 SHA-256）与 env_bindings
├── env.inventory.json          # 仅 --env-root 时生成的完整环境文件清单（无文件内容）
├── BRIEF.md
└── .hub/
    ├── knowledge/
    │   ├── overview.md         # 总览、依赖库、拓扑与 env_bindings
    │   ├── tuning-notes.md     # memo 经验笔记与调参摘要
    │   └── troubleshooting.md  # 跨环境项与现场排查命令
    ├── pipeline.json           # 默认结构校验流水线
    ├── deploy.json             # schema 15 Release 部署与 health_check 清单
    └── pipelines/
        ├── deploy.json         # 现场导入 + 依赖校验 + 部署报告
        └── diagnose.json       # 现场诊断 + NG 拼图 + 基线报告
```

### 3.1 可选环境基线清单（最小纳管闭环）

```powershell
# 只读扫描本地隔离环境并预览；可使用现有 Hub 凭据配置
python -m vision_cli hub publish Demo --repo demo --env-root .state\mvp_environment --json
# 审查清单后才写入 Hub（不会向环境目录写入）
python -m vision_cli hub publish Demo --repo demo --env-root .state\mvp_environment --apply --json
```

- `--env-root` 是本地目录，与 Hub 的部署 Environment 实体无关；不改变 `--bin-dir` / `--project-dir` 的含义。未指定时不扫描环境、不增加返回字段、不增删远端 `env.inventory.json`，默认行为不变。
- 复用 `env_snapshot.build_inventory()`：递归列出全部五类普通文件，包含相对路径、大小、SHA-256、分类/原因、汇总、哈希策略与警告；不限制大文件哈希大小，不读取文件内容到发布载荷。符号链接及 Windows 重解析点（含 junction）跳过并告警。
- 预览、新仓预览、apply 和 noop 回执均可包含 `data.env_inventory_path="env.inventory.json"` 与完整 `data.env_inventory`；仓库文件为该对象的 UTF-8 JSON。仅省略易变的 `generated_at`，用 Hub commit 时间记录发布时点，避免重复扫描引起时间戳提交。
- 使用 `--env-root` 时，回执还包含 `workspace_delivery.delivery_id` 和 `acceptance_next_steps`。`delivery_id` 是不含本机绝对路径的内容交付身份；它只证明环境清单身份，不证明环境二进制已上传或运行时可用。
- 环境清单与 `env.manifest.json` 并存：后者仍是工程依赖/绑定契约，不被完整环境文件清单替代。原有工程伴生文件发布策略不变。
- 默认只有 Hub 读取请求；创建仓库、Agent 分支与提交均仍须 `--apply`。预览会使用既有临时工程 staging；CLI 历史仍写入独立 state，不写 environment root。建议环境根与 CLI state 分离，避免把历史变化扫描入清单。
- 环境目录中的 EXE/DLL、配置、许可证、日志及其他工程**不会因该参数而被上传**，不会自动调用附件上传、依赖同步、restore 或改变 pipeline。清单保留绝对根路径、文件名与哈希，可能也是敏感元数据，apply 前须审查授权。
- 清单 JSON 本身仍受 Hub REST 单文件 2 MiB 上限约束；超限在任何 Hub 写操作之前报 `HUB_BLOB_TOO_LARGE`，不截断、不自动上传附件。无效目录报参数错误。扫描警告原样保留；存在不可读/跳过项时不代表完整可恢复备份，运行中目录也不保证原子快照。
`hub runtime-pull` 只将运行时制品写入隔离目标目录并完成附件 SHA-256 校验，不会自动生成 `.workspace/manifest.json`；如需组合工程 Workspace，仍应显式建立 Workspace 后再执行 `project acceptance`。

## 3.2 显式运行时制品（附件）

环境二进制不会随 `hub publish --env-root` 自动上传。需要显式执行：

```powershell
# 默认 minimal profile：只采集完整 MVP 运行所需的最小环境
python -m vision_cli hub runtime-publish .state\runtime --repo runtime-repo --json
python -m vision_cli hub runtime-publish .state\runtime --repo runtime-repo --apply --json

# full profile：广泛扫描运行时扩展名，但仍排除工程/日志/备份/开发工具链
python -m vision_cli hub runtime-publish D:\vision_work\bin_win64 --repo runtime-repo --profile full --json

python -m vision_cli hub runtime-pull runtime-repo --target .state\runtime-pulled --json
python -m vision_cli hub runtime-pull runtime-repo --target .state\runtime-pulled --apply --json
```

默认只预览，`--apply` 才上传或落盘。pull 目标必须是隔离目录，不会激活宿主；完成后应继续执行 `workspace verify` 和 `project acceptance`。

### 3.2.1 `--profile minimal|full` 采集范围

`--profile` 默认 `minimal`。它按**路径**选择而不是只按扩展名，避免把 6 GB 级 `bin_win64` 全量上传。注意：`hub runtime-publish` 的 `--profile` 是运行时采集 profile，与全局输出 profile（`human|agent`，可在 `hub` 层传入）互不冲突。

**minimal（默认）包含：**

- 根目录启动器与运行库：`MVPlatform.exe`、`MVP_Console.exe`、`MVP_QApp.exe/.dll`、`QAppSimulator`、`QAppScriptTest`、`MVP_ParaTuning`、`MVPScriptTest`、`MVPUserManager`、`MVP_BaseLib.dll`、`MVP_ImgProcLib.dll`、`WebApi.dll`（存在时）。
- 根目录 OpenCV/ONNX/TCC 运行库 DLL（`opencv*`、`onnxruntime*`、`onnx*`、`tcc*`、`libtcc*`）。
- 根目录其余 `.dll`（仅排除 `vld_x64.dll` 调试泄漏检测器）：组件 DLL 会间接依赖相机 SDK 包装、`PCPH_User.dll`、`PW*`、`PythonQt*`、根目录 Qt5 副本、`sqlite3.dll`、`hasp_windows*` 等，缺失任一都会导致 `Com_dll` 组件工厂无法注册（表现为工程已加载但组件树为空）。
- 根目录 `*.cfg`、`*.tdk`、`*.map`、`*.bin`、`ConfigRule*.xml` 与相机参数映射 `HikPara.xml`/`DahuaPara.xml`/`MicroviewPara.xml`/`ITek.xml`；根目录其他 `.xml` 视为工程/伴生数据，不采集。
- `Com_dll`、`Com_depend`、`tcc`、`pyLib` 整个运行时目录。
- `UITemplate`、`Lib`、`DLLs`、`LocatorWrap`、`PCP`（仅当实际存在；它们承载 UI 模板、运行时库/定位器/PCP 资产）。
- Qt 最小运行面：`Qt\Qt5.9.9\5.9.9\msvc2017_64\bin`，以及其 `plugins\platforms`、`plugins\imageformats`、`plugins\styles`、`plugins\sqldrivers`、`plugins\iconengines`；同时包含可执行文件旁的顶层 `platforms`、`imageformats`、`styles`、`sqldrivers`、`iconengines`（Qt 也会从 exe 目录解析这些插件，缺少 `platforms\qwindows.dll` 时 MVPlatform 无法创建主窗口）。`bin` 提供 Qt DLL；插件目录提供平台、图片格式、样式、SQL 驱动与图标引擎，缺少它们会导致 MVP UI/图像/数据库功能在干净机器上启动失败。
- 允许的运行时扩展名：`.exe .dll .pyd .py .pyc .tdk .cfg .json .dat .map .bin .xml .ui .qml .ico .png`，以及 UI 模板常见的 `.jpg .jpeg .bmp .gif .svg .ttf .otf`。扩展名只在上述 profile 路径内生效。

**full 包含：**

- 在**未被排除目录**内广泛扫描上述运行时扩展名；适合确认完整环境，但上传量远大于 minimal，首次发布可能很慢。

**两种 profile 都排除：**

- `Project`、`BackupProject`、`backup`（工程 XML/伴生数据不进入运行时包）。
- `log/logs`、`Crash`、`dumps`。
- `docs/doc`、`help`、`samples/sample`、`examples/example`。
- 开发工具链：`Qt\...\Tools`、QtCreator、clang、llvm、MaintenanceTool、vcredist。
- `.pdb`/`.ipdb` 调试符号、`.git/.svn/.hg`、`__pycache__`、`cache/.cache`、`ipch`、`node_modules`。
- 符号链接/Windows junction 目录（不跟随到运行时根之外）。

预览/apply 回执新增 `profile_summary`：`profile`、`included_files/bytes`、`excluded_files/bytes`、`excluded_directories`、`included_reasons`、`excluded_reasons`（按工程/日志/开发工具链/调试符号等分组计数与字节）。为让 6 GB 级 `bin_win64` 扫描保持快速，被排除目录会在遍历时剪枝、不再递归读取，因此这些目录以 `directories` 计数和原因呈现；`excluded_files/bytes` 只统计实际检查后排除的文件（扩展名不符、根目录工程 XML、调试符号等）。

### 3.2.2 增量上传与幂等

1. 发布前读取目标分支的 `runtime.manifest.json`（`walk_tree_blobs` + `get_blob_bytes`），建立 `path -> {size, sha256, attachment_id|chunks}` 映射。
2. 对当前 profile 选中的每个文件计算本地 `size + sha256`；`size` 与 SHA-256 均一致且已有附件（或完整分块）时标记 `skip_unchanged`，复用原 `attachment_id`/`chunks`，不再上传。
3. 只上传新增或内容变化的文件；新 manifest 只包含当前 profile 的文件，已移除文件从 manifest 消失。旧附件可能成为孤儿但**不会删除**。
4. 若最终文件集合、哈希与 manifest 内容完全不变，返回 `changed=false`、`effect_tier=applied_to_hub_noop`，**不执行 commit**；仅当 profile 等元数据变化时才补交 manifest。
5. `delivery_id` 仅由选中文件的 `path/size/sha256` 确定性计算，与本地绝对路径和上传时间无关。

回执新增 `upload_summary`：`selected_files/bytes`、`skipped_unchanged`、`bytes_saved`、`pending_upload_files/bytes`、`uploaded_files/bytes/chunks`、`uploaded_packs`、`packed_files`、`transfer_requests`、`pack_target_bytes`、`transfer_workers`、`chunked_files`、`removed_files/removed_paths`，以及每个文件的 `action`（`skip_unchanged` / `upload` / `reupload` / `upload_chunked` / `reupload_chunked` / `uploaded` / `uploaded_chunked` / `uploaded_packed`）。

### 3.2.3 小文件 pack 与并发传输

- 当本次需要上传的小文件（不超过 16 MiB）数量达到 8 个，或两个以上小文件合计达到 24 MiB 时，按路径顺序打包为不超过约 **24 MiB** 的连续 `.pack` 附件（`runtime/packs/<pack_id>.pack`），每个文件在 manifest 中只记录 `pack_id` + `pack_offset`；1756 个小文件可从 1756 次请求降为几十次。
- pack 内文件和 pack 本身都记录 SHA-256；pull 按 pack 分组，只下载包含缺失/变更文件的 pack，一次流式下载并校验 pack，再按偏移切片校验每个文件后原子落盘。
- 已存在且 `size + SHA-256` 一致的本地文件标记为 `skip_unchanged`，不再发起下载；该行为同样适用于旧 v1/v2 manifest。预览与 apply 回执新增 `download_summary`（`selected_files/bytes`、`skipped_unchanged`、`pending_files/bytes`、`downloaded_files/bytes`、`downloaded_packs`、`transfer_requests` 等）。
- HubClient 使用每线程持久 `HTTPConnection`/`HTTPSConnection`（Keep-Alive，连接复用）并按 4–8（默认 6）并发执行 pack、普通附件与分块下载/上传；大 pack/分块及整体传输在 stderr 显示节流进度，不会污染 `--json` 的 stdout。
- 小文件 pack 仅在需要打包时启用；仅少量改动的小文件仍走单附件以免增量发布重传整包。对已有旧清单可运行 `hub runtime-publish ... --repack --apply` 强制把当前小文件重新打包为 pack（上传走服务器入网，通常远快于拉取）。`--repack` 预览也显示为待上传；pack 条目在 manifest 中使用 `pack_id/pack_offset`，不写 `attachment_id/chunks`。

### 3.2.4 大文件分块（>100 MiB）

- Hub 附件上限为 100 MiB（`MAX_ATTACHMENT_BYTES`）。超过上限的文件按 **64 MiB**（`RUNTIME_CHUNK_BYTES`）切片，每片作为独立附件上传，显示名为 `runtime/<path>.part000`、`runtime/<path>.part001` …。
- 上传时逐片流式读取到临时文件并计算 SHA-256，不把整个大文件读入内存；上传与下载均显示分块进度（例如 `runtime pull big.dll chunk 3/14: 12.0/64.0 MiB (18%)`）。
- manifest v2 的分块条目只含 `path,size,sha256,chunks:[{index,offset,size,sha256,attachment_id}]`，**不含**单文件 `attachment_id`。
- pull 时逐片流式下载、逐片校验 `sha256`，写入临时分片文件后再拼接校验整文件 SHA-256，最后 `os.replace` 原子落位；不一次性加载所有分块。
- pull 拒绝：越界/绝对路径、空 `chunks`、重复 `index`、非法 `offset/size`、分块不连续、总大小或整文件 SHA-256 不一致，以及未知/越界的 pack 引用。

### 3.2.5 manifest 版本与兼容性

- 新发布在无 pack 时继续写入 `schema_version=2`（`files` 数组，小文件条目为 `path,size,sha256,attachment_id`，分块条目为 `chunks`）；使用 pack 时写入 `schema_version=3`（额外顶层 `packs` 映射 `pack_id -> {attachment_id,size,sha256}`，文件条目为 `path,size,sha256,pack_id,pack_offset`）。旧 pull 在缺少 `attachments` 时会回退读取 `files`，v1/v2 旧包对旧读者保持兼容；旧客户端不识 v3 pack，需要更新客户端拉取 pack 包。
- `pull_runtime_from_hub` 同时接受 v1（`attachments`/`files` + `attachment_id`）、v2（`files` + `attachment_id`/`chunks`）与 v3（`files` 中的 `pack_id/pack_offset` + 顶层 `packs`）manifest；v1 小文件包可继续拉取。

### 3.2.6 速度预期

- minimal 首次发布只扫描/哈希选中文件并上传新增内容；在干净仓库上仍需完整上传一次所选运行时（通常远小于 6.3 GB 全量）。
- 后续发布仍会遍历并哈希本地选中文件以确认内容，但相同内容不产生任何上传；`bytes_saved` 反映节省的上传字节。
- 多小文件场景使用 pack + Keep-Alive + 并发后，请求数与 TCP 握手开销大幅下降；拉取重复环境时本地哈希一致的已有文件直接跳过。
- full profile 会遍历更广的目录和扩展名，首次扫描/上传明显更慢；日常增量发布建议保持 minimal。
- 发布只读取源目录并写 Hub；拉取只写隔离目标目录，不激活宿主、不写入受保护 `bin_win64`。

## 3.3 本地组合 Workspace

已拉取的工程目录和运行时 staging 可以显式组合：

```powershell
python -m vision_cli hub assemble `
  --project-source .state\pulled-project `
  --runtime-dir .state\runtime-pulled `
  --target .state\workspaces\demo `
  --environment .state\runtime.environment.json `
  --json

python -m vision_cli hub assemble `
  --project-source .state\pulled-project `
  --runtime-dir .state\runtime-pulled `
  --target .state\workspaces\demo `
  --apply `
  --json
```

`hub assemble` 默认只生成计划；`--apply` 才复制文件。它返回 `project/runtime/workspace/acceptance` 分层结果，执行 holder 检查和写后 SHA 校验，但不会启动宿主、激活运行时、替换 `bin_win64` 或连接 Runner。组合完成后再显式执行 `project acceptance`；不需要重复执行基础文件存在性测试。

- **Runner 安全隔离**：`hub_runner_*` 凭据独立保存在 `.state/hub/runner.json`（与用户/Agent `.state/hub/config.json` 分离）；tar 解压严格拦截绝对路径、`..` 与符号/硬链接；制品上传路径强制限定在当前 attempt 工作目录内。
- **定向调度兼容性**：`--target-platform` / `--target-label` 与 Runner `platform`/`labels` 匹配依赖 Hub schema 11；旧版 schema 10 服务端可省略这些字段作为无约束 Runner 运行。
- **Agent Job 边界**：按 Hub 契约，目前 `hub_agent_*` 令牌不可创建或取消 Job，远程部署/诊断 Job 需由人类会话令牌发起。
- **设备绑定与激活码**：Hub 新提供的 `POST /api/v1/runners/{id}/activation` 生成一次性 `hub_activate_*` 激活码，设备通过 `POST /api/v1/runner/activate` 提交本机持久 UUID `device_id` 换取设备专属 `hub_runner_*` 凭据。此后所有 `/api/v1/runner/*` 请求携带 `X-Runner-Device-Id`；同节点凭据复制到其他设备会因 `RUNNER_DEVICE_MISMATCH` 被拒绝。旧版未绑定令牌可在首次携带 `device_id` 请求时迁移绑定。`/api/v1/runner/me`、`/runner/config`、`/runner/report`、`/runner/ssh-ca` 均使用该凭据与设备头；旧 Hub 缺少这些接口时客户端忽略同步并保持基础轮询兼容。
- **运行配置与上报**：`hub runner-run` 连续模式读取服务端下发的平台、标签、状态与轮询/上报间隔；`draining` 时停止领取新任务但继续上报。设备报告仅包含客户端版本、主机/系统/架构、本机路径、MVP 是否安装、工程 XML 列表、本机实例清单（`environment.instances`，含实例 ID/名称/目录/绑定工程/工程列表）等非秘密信息，不包含 Runner 令牌。
- **反向外连 SSH 中继**：工控机 Runner 连续运行时主动建立 `ws(s)://<Hub>/relay/tunnel` 出站连接（Runner 设备凭据认证），无需工控机公网 IP 或入站端口。`vcli hub ssh <环境>` 在环境 SSH 配置有效且 `GET /relay/status` 找到唯一匹配 Runner 时，自动打开本机回环 TCP→Hub `/relay/session` WebSocket→Runner 隧道→目标 `127.0.0.1:22`；Hub 只转发不解析 SSH 加密流量。环境 `host` 在纯中继模式下可填占位主机名（如 `relay`），实际连接使用中继。多个 Runner 标签匹配同一环境会拒绝并要求消除歧义；无在线隧道时回退环境直连地址。Hub 部署侧 `/relay/` 由 Nginx 转发到 `hub-relay` 服务（默认 `127.0.0.1:8090`）。
- **机器级 Runner 与实例目标**：一台工控机只有一个 Runner、一个 `device_id` 和一个凭据；本地实例注册表由主状态目录 `ipc_client.json` 的 `instances` 提供（主实例始终为 `main`）。任务可用 job 或 pipeline 的 `instance_id`/`target_instance`/`instance` 指定本地实例（ID、唯一名称或唯一直属工程），未指定时使用 `hub runner-run --default-instance main`。Runner 为该任务解析独立的 `VISION_BIN_DIR`/`VISION_PROJECT_DIR`/`VISION_STATE_DIR`，并注入 `VISION_INSTANCE_ID`/`VISION_INSTANCE_NAME`；步骤 argv 支持 `${INSTANCE_ID}`、`${INSTANCE_NAME}`、`${INSTANCE_BIN_DIR}`、`${INSTANCE_PROJECT_DIR}`、`${INSTANCE_STATE_DIR}` 占位符。任务日志和结果记录 `instance_id`/`instance_name`。`vcli --instance <ID_OR_NAME>` 可对普通 CLI 命令选择同一注册表中的实例（不能与 `--bin-dir`/`--project-dir` 同时使用，`--state-dir` 用作查找注册表的主状态目录）。
- **日志脱敏**：`history_store` 自动掩码 `--token`、`--password` 与 `--runner-token`。
- **耦合等级**：C1–C4。

## 3.4 按请求字节预算分批提交与失败恢复

- `HubClient.plan_commit_changes()` 与 HTTP 发送使用同一 UTF-8 JSON serializer，计入路径/消息的 Unicode、JSON 转义、base64 膨胀、逗号空格、分支/CAS 字段和批次后缀；每批同时不超过 100 changes 与 `MAX_COMMIT_REQUEST_BYTES`（默认 1 MiB，与官方 Hub 的 JSON 请求体上限一致）。该预算不是对任意 Hub/反向代理限制的能力探测；Python 集成可通过 `HubClient(..., max_commit_request_bytes=N)` 对齐实际部署限制，CLI 本轮不新增参数。
- 先预检所有 change，再执行任何 commit POST；`hub publish` 还在创建仓库/Agent ref 之前做同一预检。单个 change 无法容纳时返回 `HUB_COMMIT_REQUEST_TOO_LARGE`，携带 `path/request_bytes/max_request_bytes`，不截断、不切开文件、不偷偷改用附件。原有 decoded 单文件 2 MiB 限制保持；单文件小于该值仍可能因 JSON/base64 预算被拒绝。
- `preview/apply/noop` 增量返回 `data.commit_plan={max_request_bytes,batches_count,atomic,batches:[{changes_count,request_bytes}]}`；未来批次按 40 字符 SHA-1 CAS OID 预算。预览不发送任何 Hub 写请求。小请求仍只发原有单次 commit，不改变 REST 字段；多批继续返回原有 `receipts` 列表，首批保留原 `expected_head_oid`，后续只用前一批校验过的 `head_oid`，冲突后不重读 head 强行续写。
- 发布层将 `project/share_manifest.json` 放在所有 upsert/delete 之后；最终成功 head 的校验清单与文件保持一致。时间戳 noop 必须验证远端 manifest 的有效 checksum/语义，不能吞掉中断后的 manifest-only 补交。
- **多个 REST commits 不是原子快照事务**：中间 head 可能缺失或持有旧 manifest，不能用于 pull/部署/Release；只有成功返回的最终 `head_oid` 才是完成快照。并发读者须固定最终 OID；若需要分支在全程始终呈现完整旧版/新版，必须有服务端 staging + 原子 CAS finalize，单靠当前旧 API 客户端不能保证。
- 任一批失败立即停止，不自动重试 POST、不回滚/重置分支；保持错误类型、code 与退出码，补充 `partial` 和 `details.commit_progress`：仓库/分支、初始 CAS、`last_confirmed_head_oid`、已确认回执、批数/change 数与失败批序号、`failed_batch_outcome=rejected|unknown`。超时、网络/5xx、缺失或不一致回执视作结果未知，不能假定服务端未落盘。
- 恢复：先重新读取 refs/tree，再重新 `hub publish ... --json` 审查剩余差异，显式 `--apply`；已提交数据按 blob OID 跳过，manifest 补交不能被 noop 吞掉。不盲重放原 POST，不自行覆盖其他写者；恢复期间本地内容若已改变，发布的是重新构建的快照，而非保证逐字节重放原始 staging。

## 3.5 短期 SSH 会话（`hub ssh`）

```powershell
# 仅预览连接计划与证书元数据（不执行 ssh）
python -m vision_cli hub ssh line-1 --dry-run --json
# 只打印等价 ssh 命令（不执行）
python -m vision_cli hub ssh line-1 --print --json
# 申请短期证书并打开交互式 ssh（继承当前终端；连接字段以证书响应为准）
python -m vision_cli hub ssh line-1 --ttl 600 --json
# 环境查询失败时的 host 回退：--user/--port 生效，不申请证书
python -m vision_cli hub ssh legacy-host --user vision --port 22 --json
```

- **环境解析**：先按现有 `hub` 域方式解析环境（UUID 直接 `GET /api/v1/environments/{ref}`，非 UUID 再走工程/环境列表 slug 匹配）。直接查询返回 404 且 slug 解析也无结果时，回退为把 `<environment>` 当作 SSH host，返回 `data.resolution="host_fallback"`、`data.environment=null` 与 `data.resolution_error`；该路径不读取环境 SSH 配置、不申请证书，仅使用 `--user`/`--port`（默认当前系统用户/22）和原生 ssh 认证。
- **环境 SSH 配置**：`GET /api/v1/environments/{id}/ssh` 返回 `{environment_id, enabled, host, port, username, version, updated_by{kind,id}, created_at, updated_at}`。`enabled=false` 或缺少 `host`/`username` 报 `HUB_SSH_NOT_CONFIGURED`（`data.server_code=SSH_CONFIG_DISABLED` 或 `SSH_NOT_CONFIGURED`）。
- **证书契约**：真实执行模式才调用 `POST /api/v1/environments/{id}/ssh/certificates`，请求体仅 `{public_key, ttl_seconds}`（不再传 `principals`）；成功返回 201，字段为 `{id, environment_id, serial, key_id, principal, public_key_fingerprint, certificate, ca_public_key, host, port, username, ttl_seconds, valid_after, valid_before, expires_at, created_at}`。CLI 以响应的 `host/port/username` 作为最终 ssh 连接字段；`GET /ssh` 的值仅用于预检和用户一致性校验。
- **用户名边界**：环境配置存在时，若显式 `--user` 与配置 `username` 不一致，返回结构化 `SSH_USER_MISMATCH`（退出码 2），绝不静默换用户；`--user` 只在 `host_fallback` 生效。
- **本地材料**：真实执行模式在受限临时目录（`vcli-hub-ssh-*`）调用系统 `ssh-keygen` 生成 Ed25519 密钥对；`--identity PATH` 复用已有私钥（优先读取相邻 `.pub`，否则调用 `ssh-keygen -y` 导出公钥）。不引入新的 Python 依赖。
- **执行**：环境模式写入临时证书后调用原生 `ssh -i <key> -o CertificateFile=<cert> -o IdentitiesOnly=yes -p <port> <user>@<host>`；host 回退模式省略 `CertificateFile`。stdio 继承当前终端。无论成功、失败、`--print` 还是 `--dry-run`，退出时都会删除临时密钥/证书目录。
- **无副作用预览**：`--dry-run` 和 `--print` 只执行环境解析与 `GET /ssh`，**不生成密钥、不调用 `POST /ssh/certificates`、不创建临时文件**（避免 audit 记录、serial 消耗和无用证书）。计划中的 `host/port/username` 来自 `GET /ssh`（回退路径来自 ref/`--user`/`--port`）；命令使用 `<temp_key>`/`<temp_cert>` 占位符。`--dry-run` 输出计划文本，`--print` 只输出等价命令模板。
- **结构化错误**：`HUB_SSH_NOT_CONFIGURED`（`SSH_NOT_CONFIGURED`/`SSH_CONFIG_DISABLED`/端点未实现）、`SSH_KEYGEN_FAILED`（找不到或执行 `ssh-keygen` 失败）、`HUB_SSH_GRANT_FAILED`（`SSH_CA_UNAVAILABLE`/`SSH_PUBLIC_KEY_INVALID`/证书响应非法）、`SSH_EXEC_FAILED`（找不到 `ssh`、启动失败或非零退出）。保留服务端原始码于 `data.server_code`、客户端码于 `data.hub_code`；非零 ssh 以退出码 5 报告并在 `data.exit_code` 保留原始 ssh 退出码。

### 通用 Hub 接口需求（建议，当前未实现/未修改服务端）

1. **P0 能力与现有行为契约**：只读 capabilities 明确 `max_commit_request_bytes/max_changes/max_blob_bytes/object_format`（body/decoded 计量与代理有效最小值）；commit 严格执行每请求 `expected_head_oid` 原子 CAS，`413` 保证不落盘，成功回执包含一致 `head_oid/commit_oid`。本地默认 1 MiB 不能替代服务端/代理限额核实。
2. **P1 独立 blob 上传**：可复用 streaming/chunk upload session（序号/offset、长度、digest、查询/续传、完成 SHA 校验），返回不可变 `blob_oid`；commit 增加引用既有 blob 的 change，同时兼容旧 `text/content_base64`，解决单个文件 JSON body 超限而非仅批间超限。
3. **P2 原子快照发布与幂等**：staging transaction 挂载多个 change/blob，最后 `finalize(expected_head_oid, operation_id)` 原子推进分支；提供 operation 状态查询/幂等重试、过期/清理与失败不改变目标 head 的保证。

上述能力属于通用 Hub；视觉工程路径布局、share manifest、memo/noop、默认 Agent 分支和工程校验留在 `vision_cli`，不要求 Hub 理解 MVP 工程。

## 5. 测试

- `tests/test_hub_commit_batching.py`：UTF-8/转义/base64 的实际 wire body 字节、精确边界、条数限制与 CAS 链、后置大 change 提前拒绝、409/413/5xx/网络失败的 partial receipts、坏回执阻止续写、真实 HTTP stub 中 manifest 最后/失败后 manifest-only 恢复与新仓/Agent ref 写前预检。

- `tests/test_hub_domain.py`：一期认证、全局检索、增量发布、Agent 分支策略、依赖同步、拉取导入、2 MiB 拦截与 `REF_CONFLICT`；另覆盖 `--env-root` 实际 parser/预览/发布/noop、默认不扫描且保留旧清单、完整哈希与仅元数据上传、无效目录及清单超限先于 Hub 写入。
- `tests/test_hub_ssh.py`：本地假 Hub + mock 的 `ssh-keygen`/`ssh`，覆盖证书响应字段优先、`/ssh/certificates` 请求体、`SSH_USER_MISMATCH`、未配置/禁用/CA 不可用/公钥非法的服务端码保留、`--print`/`--dry-run` 无证书请求/无密钥/无临时文件、`--identity`、host 回退以及真实执行后的临时文件清理；不会启动真实 ssh。
- `tests/test_hub_runtime_profile.py`：minimal/full 路径选择（排除 Project/log/Qt Tools/开发工具链，包含启动器、Com_dll 与 Qt 运行面）、增量发布（首次全传、二次跳过、内容变化重传、文件移除后 manifest 收敛、无变化 `changed=false` 且不提交）、>上限文件分块与整文件 SHA 重组、重复分块序号/越界路径/空分块拒绝，以及 v1 manifest 回拉兼容。
- `tests/test_env_snapshot.py`：分类、哈希、隔离恢复与 Windows junction 不跟随。
- `tests/test_hub_runner_and_jobs.py`：二期 Runner 注册、platform/labels 定向过滤、远程部署（含自动补 DLL 与制品回传）、远程诊断（含 NG 拼图采集下载）、tar 路径穿越拦截与心跳取消终止进程树。
