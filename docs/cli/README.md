# Vision CLI 功能索引

`vision_cli` 是 MVPlatform/MVP 工程的结构化 CLI。它负责：

- 环境和组件发现；
- XML 工程读取、编辑、校验和对比；
- 宿主生命周期与原生内核直连；
- 原生 `18066`（首选）与 HTTP WebApi（兼容回退）属性读写、矢量 Shape 与图像快照；
- 为 Harness/Agent 提供稳定的 JSON 命令接口与按域惰性加载入口。

入口：

- `vision_cli/__main__.py`
- `vision_cli/cli.py`（`_LazyModule` + `command_specs.py`）

## 命令分类

| 功能域 | 命令 | 主要作用 | 耦合 |
|---|---|---|---|
| 环境发现 | `doctor`、`onboard`、`recipe`、`catalog`、`algo`、`doc`、`script`、`skill` | Agent 自举配方、registry 驱动命令能力发现（`skill list --commands --domain/--mutating/--capability/--effect-tier`）、原生 `native-probe`/`native-refresh` Schema 缓存、`algo bench`/`auto-tune`/`live-tune [--isolated --link-mode]`/`tune-runs`、`.mem` 模板、本地手册、C 脚本离线/在线热写与回归 | C0-C4 |
| 工程管理 | `project` | 工程列表、新建（默认纯原生）、校验、资源、声明式蓝图(`blueprint-apply`/`blueprint-export`)、同步、diff、本地简报(`brief`)与便携分享(`share`/`share-import`) | C1-C3 |
| 隔离工作区 | `workspace plan/create/verify/status` | 本地目录复制计划、显式创建、字节完整性与清单状态；无 Hub / host activate | C1-C3 |
| Hub 资产与知识 | `hub` | 连接 `D:\hub`：认证配置、全局知识库检索、标准结构发布(`publish`)、拉取(`pull`)、依赖同步(`deps-*`)、Option A Runner(`runner-*`)与远程部署/诊断(`deploy`/`remote-diagnose`/`job*`) | C1-C4 |
| 结构编辑 | `comp`、`tool`、`route` | 组件、检测器工具链、槽位连线与上游图像源链路回溯（`route trace`） | C1-C3 |
| 宿主控制 | `host` | 启停 MVPlatform/Console、原生 `native-state/open/save/start/stop/path`、`open --backend powershell` 跨会话打开、配置、日志、验证、`windows/modules/screenshot/exec-session` 会话诊断 | C2-C4 |
| 在线运行时 | `attr`、`snap` | 原生 `18066`（或 WebApi）属性读取（`--outputs-only`/`--changed-only`）、被动采样、严格写入读回、矢量 Shape（`--shape-only`/`--full-shape`）与同步快照 | C2-C4 |
| 健康诊断 | `diagnose` | 静态结构、原生探针、拓扑追踪、设备运行态（`COMMANAGER_CHECKIMGDEVICESTATUS`）、通讯（`PCP_GETCOMLIST`）与日志归因 | C2-C4 |
| 常驻与采样缓冲 | `daemon`、`collect`、`buffer` | 单实例锁常驻后台、持久 Job 队列（`/v1/jobs`：优先级/资源租约/重试/恢复/durable SSE、内存快照 + `since` 增量 + ETag/304）、`NativeSessionRegistry`、Connect-Only 旁路+事件+抽样多源采集、pin 保护环形缓冲区、`native` 黄金样本回归与隔离回放 | C2-C4 |
| 桌面工作台 | `ui` | 启动 VisionCLI Studio 原生桌面控制台（PySide6 WebEngine + 本地闭环 Bridge） | C2-C4 |
| 任意组合编排 | `flow` | `validate`/`plan` 静态校验与副作用计划（不执行 handler）、任意跨域步骤执行（`${vars.*}`/`${steps.*.data.*}` 插值、`stdin_json`、`when`、可选 `gate`、`on_error`/`finally`）、`--strict-plan`/`--stop-after`/`--max-steps` 受控执行、`<state_dir>/flow_runs/` 持久化与 `inspect`/`resume`/`cancel`/`runs`，以及用户宏保存 | C1-C4 |
| L5 实验智能 | `experiment` | 数据集 manifest/分层 split/泄漏/覆盖度、study/trial 血缘注册表、显著性决策、漂移检测、sandbox vs live 迁移分析、产线 NG/漂移触发（默认 record-only）；不生成下一步实验建议 | C1-C3 |
| 使用记录与自省 | `history` | 自动追踪全部 CLI 调用/变更审计流（`<state_dir>/history/events.jsonl`）、`trace_id` 回放、`stats` 画像与日志清理 | C0-C3 |
| 语义经验笔记 | `memo` | 记录工程级/全局经验笔记与踩坑红线（`<state_dir>/memos/memos.json`），自动注入 `onboard`、`project brief` 与分享包 | C0-C3 |
| 状态运维与回收 | `state` | 查看 `.state` 各状态域磁盘占用（`state status`，含 `tune_runs`/`tune_workspaces`/`experiments`/`evidence`）与安全保留清理（`state gc`，默认保留 backups 10 / checkpoints 20 / shares 5 / tune_runs 20 / tune_workspaces 3 / evidence 50；`experiments` 目前仅展示，终态 study 可用 `experiment_store.sweep_studies()` 预览/清理；默认预览，`--apply` 才删除且不删 `memos`/`flows`/pin样本） | C0-C3 |
| 环境基线 | `env` | 只读扫描完整 MVP 部署目录，按 project/dependencies/machine_config/evidence/unknown 生成 inventory；生成恢复计划；默认预览、`--apply` 才恢复到隔离目录并校验 SHA-256 | C2-C3 |
| 外部变更哨兵 | `watch` | 监视工程 XML 与伴生 `.c` 的 hash/mtime；检测非 vcli 修改，保存 before/after 快照、diff 与参数级 Diff，并写入 `history` 的 `external.change` 事件；`watch run` 可由 daemon/Runner 托管 | C1-C3 |
| 自动跟随规则 | `automation` | 声明式“命令成功后可选执行另一条命令”的用户/现场规则；`list`/`validate` 只读查看与校验，默认安全关闭，禁止 shell、自动 `--apply` 与 mutating 目标 | C1-C2 |
| 现场部署工具 | `cam`、`comm` | 网卡静态 IPv4、MVS GigE 扫描/预览/配 IP/改名、参数描述文件 Node 兼容性探测/剔除（`cam para-check`）、原生相机状态/触发快照保存恢复、串口/TCP 与原生 PCP/IO 自检 | C2-C4 |
| 远程访问引导 | `remote` | Windows OpenSSH 检测/按需安装（默认预览、默认仅 client、`--apply` 需管理员）、管理员组策略边界与客户端打包设计 | C1-C4 |

## 文档分区

- [contracts.md](contracts.md)：入口、路径、JSON、错误码（含 `code`/`transport`/`source`/`retryable`）、公共契约。
- [discovery.md](discovery.md)：doctor/catalog/algo/doc/script/skill/diagnose。
- [projects.md](projects.md)：project 命令与 XML 语义。
- [workspace.md](workspace.md)：本地工作区计划/物化/校验、核心 Workspace v1（兼容 workspace_store）适配与 registry/generated index。
- [hub.md](hub.md)：Hub 私有仓库认证、知识库检索、工程发布/拉取与依赖同步。
- [hub-vision-closed-loop.md](hub-vision-closed-loop.md)：Hub + Runner + MVPlatform 的视觉工程 build/deploy/health_check/诊断闭环与示例 pipeline。
- [environment-baseline.md](environment-baseline.md)：完整 MVP 现场环境的只读 inventory、分类、隔离 restore 基线，以及 Hub 存储/清理校验建议。
- [change-sentinel.md](change-sentinel.md)：工程 XML/伴生脚本的外部变更哨兵、before/after 快照、参数 Diff 与 `external.change` history 事件。
- [automation.md](automation.md)：声明式自动跟随规则文件（`<state_dir>/automation/rules.json`）、匹配/插值、无 shell/无自动 apply/mutating 护栏/递归限制，以及 `automation list|validate`。
- [editing.md](editing.md)：comp/tool/route 命令（含 `route trace`）。
- [write-and-batch.md](write-and-batch.md)：`--apply`、备份、baseline、事务、`flow` 与批操作。
- [host.md](host.md)：host 启停、原生控制、配置、日志、身份验证、`host open` 的 native/PowerShell 后端与诊断子命令。
- [session.md](session.md)：`doctor session`、交互会话/完整性级别诊断、`host exec-session` 与跨会话窗口/截图基础设施。
- [runtime.md](runtime.md)：attr 与 snap 的原生 18066 传输、WebApi 回退、读回、shape 与帧一致性。
- [perf-report-viewer.md](perf-report-viewer.md)：`mask_perf_monitor` 的 JSON/CSV 数据输出、可拖动/缩放/悬停的独立查看器与 EXE 打包。
- [performance.md](performance.md)：性能测量维度、`history stats` 的耗时/输出字节指标、图片预检缓存与调参吞吐。
- [tuning-runs.md](tuning-runs.md)：`tune_runs` 运行记录、`algo tune-runs list/show`、`--progress` 与回收策略。
- [experiments.md](experiments.md)：study/trial 血缘注册表、漂移检测、沙箱 vs 在线迁移分析、生产 NG/漂移触发（record-only 默认）与安全边界。
- [experiment-data.md](experiment-data.md)：数据集 manifest、标签/工位/光照/角度/批次、分层 split、SHA-256 泄漏与覆盖度校验。
- [experiment-decision.md](experiment-decision.md)：调参统计评估（bootstrap/Welch/置换检验、MAD 异常值过滤）与保守 apply 决策、报告结论；不含下一次实验建议。
- [ops-readiness.md](ops-readiness.md)：L6 仿真故障矩阵、现场就绪清单、证据采集与真机 GO/NO-GO 边界。
- [remote.md](remote.md)：Windows OpenSSH 检测/按需安装、管理员组策略边界与 Hub 短时证书/密钥生命周期。
- [packaging.md](packaging.md)：vcli onedir + mvp_bridge 打包、客户端集成、提权 daemon、OpenSSH 引导与更新通道设计。
- [tune-lab-sse.md](tune-lab-sse.md)：Tune Lab 最小实时客户端、daemon `/v1/events` SSE 订阅、pause/resume/cancel 与断线重连。
- [daemon-and-buffer.md](daemon-and-buffer.md)：常驻 daemon、Connect-Only 混合采集与环形缓冲区消费/回放。
- [field-tools.md](field-tools.md)：cam 网卡/MVS GigE/原生触发快照与 comm TCP/串口/原生 PCP 自检。
- [extension.md](extension.md)：如何新增命令和保持兼容。
- [product-boundaries-and-roadmap.md](product-boundaries-and-roadmap.md)：CLI 产品边界、状态/路由模型、Flow 演进、Agent 能力和分阶段实施目标。

## 通用调用原则

```powershell
python -m vision_cli <domain> <action> --json
```

修改类操作默认只预览；必须显式使用 `--apply` 才会落盘。在线 `attr set` 是运行时写入，采用严格预检 + 独立读回确认，不使用离线 XML 的 `--apply`。

- [commands.generated.md](commands.generated.md)：由 command registry 自动生成的完整命令索引（请勿手工编辑）。
