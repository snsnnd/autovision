# 调参运行记录浏览（`algo tune-runs`）与进度输出

## 职责与边界

`algo tune-runs` 是只读浏览器，用于让 Agent/人类检查 `algo auto-tune`、`algo bench`、`algo live-tune` 与 `algo live-tune --isolated` 产生的不可变运行记录。

- parser/entry：`vision_cli/commands/discovery.py -> register()`，具体读取函数为 `algo_tune_runs_list()` / `algo_tune_runs_show()` / `algo_tune_runs_compare()` / `algo_tune_runs_trend()` / `algo_tune_runs_report()`；跨运行分析实现在 `vision_cli/tune_analytics.py`。
- 记录写入：`vision_cli/tune_run_store.py -> write_run_record()`（既有实现，本次不改）。
- registry：`algo.tune_runs_list` / `algo.tune_runs_show` / `algo.tune_runs_compare` / `algo.tune_runs_trend` 为 `read`；`algo.tune_runs_report` 因 `--out` 可写盘为 `artifact`；capability 均为 `local`。
- 耦合：C0–C1（本地 JSON 读取）。**不连接宿主、不启停进程、不删除/修复记录**；唯一写盘路径是显式 `report --out PATH` 的原子报告导出。
- 安全：所有接收 `run_id` 的子命令只接受单一路径段，拒绝 `..`、`/`、`\`、绝对路径、NUL 与解析后越出 `<state_dir>/tune_runs` 的路径；只读打开 `manifest.json` / `report.json`。`--out` 拒绝写入 `<state_dir>/tune_runs`，保证运行记录不可变。

## 运行记录布局

每次调参/基准调用生成一个永不复用的目录：

```text
<state_dir>/tune_runs/<timestamp>_<kind>_<shortid>/
    manifest.json    # run_id/kind/created_at/status/algo/args/argv/command/metrics/duration_ms...
    report.json      # 完整 metrics + results 明细
    command.txt      # 原始命令行
    images/          # 可选渲染图（bench/auto-tune 出现渲染输出时）
```

`kind` 为 `auto-tune`、`bench`、`live-tune` 或 `isolated-tune`。JSON 通过临时文件 + `os.replace` 原子写入，目录名含 uuid，不会覆盖既有记录。

`auto-tune` 的 `manifest.args` 额外记录搜索空间与数据来源，便于无像素回放：`space`/`space_schema`、`space_fingerprint`、`space_source`（`legacy|schema`）、`strategy`/`strategy_impl`、`evaluation_estimate`、`early_stop`（含 `remaining_budget`/`full_fidelity_available`/`best_fidelity`）、`halving_rounds`/`reduction_factor`；使用 `--dataset-manifest` 时还记录 `dataset_manifest{path,fingerprint,dataset_id,split_counts,search,validation,test,validation_dataset,test_dataset}` 与三个 split 名称。多保真度策略的 `args` 还包含总预算契约：`budget_mode="total"`、`requested_max_evals`、`allocated_evaluations`、`evaluations_used`、`budget_truncated`、`budget_remaining`、`insufficient_budget`（顺序/自适应策略为 `budget_mode="evaluations"`）。`validation_dataset`/`test_dataset` 是会话启动前预检的摘要（`total/valid/invalid/duplicates/warnings/fingerprint/cache`），不包含像素。`report.json` 的 `results[]` 在顺序策略下包含候选参数/score/`images_evaluated`，多保真度策略额外包含 `round`/`fidelity`/`bracket`。这些字段只记录元数据，不复制数据集或改写工程。

## 命令

```powershell
python -m vision_cli algo tune-runs list [--limit N] [--kind auto-tune|bench|live-tune|isolated-tune] [--json]
python -m vision_cli algo tune-runs show <run_id> [--json] [--compact]
python -m vision_cli algo tune-runs compare <run_a> <run_b> [--json]
python -m vision_cli algo tune-runs trend [--algo NAME] [--kind auto-tune|bench|live-tune|isolated-tune] [--limit N] [--json]
python -m vision_cli algo tune-runs report <run_id> [--baseline-run RUN_ID] [--out PATH] [--json]
```

所有子命令都继承全局 `--fields`/`--min-json`/`--profile` 输出投影，不实现额外的字段裁剪逻辑；`--json` 输出统一 envelope 的 `data`，非 `--json` 输出人类可读文本。

### list

- 默认按目录名（即带时间戳的 `run_id`）倒序扫描，最多返回 `--limit` 条（默认 20；`0` 表示不返回条目）。
- `--kind` 在读取 manifest 后过滤；不匹配的记录不会被计入 limit。
- 每条摘要字段：`run_id`、`kind`、`created_at`、`status`、`algo`、`duration_ms`、`candidates`、`cases`、`valid`、`best`、`best_score`。
  - `candidates` 优先取 `manifest.metrics.candidates`，其次 `metrics.cases`，最后回退到 `report.results` 条数；bench 的 `cases` 同时单独保留。
  - `best`/`best_score` 依次取 `metrics.best_params`/`metrics.best_score`、`metrics.best.params`/`metrics.best.score`，最后尝试 `report.results[*].best`。
- 成功 data：

  | 字段 | 含义 |
  |---|---|
  | `runs_dir` | `<state_dir>/tune_runs` 绝对路径 |
  | `count` | 返回条数 |
  | `limit` / `kind` | 本次过滤条件 |
  | `runs` | 摘要数组 |
  | `skipped` | 缺少 manifest 或 JSON 损坏而被跳过的目录及原因 |

  损坏的单条记录不会让整个列表失败；`show` 对损坏记录返回结构化 `ValidationError`。

### show

- 默认返回完整 `manifest.json` 与 `report.json`：

  ```json
  {"run_id": "...", "run_dir": "...", "manifest": {...}, "report": {...}}
  ```

  `report.json` 缺失时 `report` 为 `null`（容忍崩溃后只写好 manifest 的记录），`manifest.json` 缺失则报 `UsageError`。
- `--compact` 返回较小投影，省略完整 `manifest`/`report`，保留：`run_id`、`run_dir`、`kind`、`created_at`、`status`、`algo`、`duration_ms`、`candidates`、`cases`、`valid`、`best`、`best_score`、`command`、`args`、`metrics`、`results_count`。
- 不存在或非法 `run_id` 返回 `UsageError`；JSON 解析失败返回 `ValidationError`。两者都不会修改记录。

### compare

对比两个运行记录，返回结构化 diff（只读；两侧的 `manifest.json` 与 `report.json` 均必需，缺失或损坏返回结构化 `ValidationError`）。

```powershell
python -m vision_cli algo tune-runs compare 20260101_000000_live-tune_aaaa 20260102_000000_live-tune_bbbb --json
```

成功 data 关键字段：

| 字段 | 含义 |
|---|---|
| `same_run` / `comparable` | 是否同一 run；kind 与 algo 是否一致 |
| `run_a` / `run_b` | 两侧摘要（`run_id/kind/algo/status/duration_ms/candidates/valid/best/best_params/best_score`） |
| `fields` | `kind/algo/status/created_at/duration_ms/objective` 的 `{a,b,changed,delta}` |
| `changed_fields` | 发生变化的字段名数组 |
| `params` / `changed_params` | 输入参数（优先 `args.space`，其次 `args.params`）的 `{a,b,changed,added,removed,unchanged}` 与仅变化项 |
| `objective` | `{a,b,changed}` |
| `best` | 两侧最佳参数/分数、参数变化与 `score_delta` |
| `best_score_delta` / `candidate_count_delta` / `valid_delta` / `duration_ms_delta` | 顶层便捷增量（不可比较时为 `null`） |
| `metrics` / `metric_deltas` | 两侧 metrics 与“双方均为有限数值”时的逐指标 `{a,b,delta}` |

缺失字段不会报错：对应增量为 `null`，缺失参数进入 `added`/`removed`。非 `--json` 输出多行摘要。

### trend

按时间（`created_at`，其次 `run_id`）升序汇总运行记录，并给出相邻两条运行的简单增量；无绘图依赖。

```powershell
python -m vision_cli algo tune-runs trend --algo 斑点分析工具 --kind live-tune --limit 10 --json
```

- `--algo` / `--kind` 先过滤，再按时间排序；`--limit N` 保留过滤后最近 N 条（仍按升序返回），`0` 返回空数组。
- 每条 run 字段：`run_id`、`created_at`、`kind`、`algo`、`status`、`best_score`、`best_params`、`duration_ms`、`valid`、`candidates`，以及 `deltas`（`best_score/duration_ms/valid/candidates`，首条或不可比较时为 `null`）。
- data：`runs_dir`、`algo`、`kind`、`limit`、`count`、`runs`、`skipped`。缺少/损坏 manifest、缺失/损坏 report 的目录会被跳过并记入 `skipped`，不会使整个 trend 失败。
- 注意：增量是“过滤并截取最近 N 条后”的相邻差值；首条的 `deltas` 恒为 `null`。

### report

生成单次运行的 Markdown 报告，包含 Summary、Parameters（输入参数与最佳参数）、Objective、Metrics、Results（计数、状态分布、前 10 条候选）、Artifacts（运行目录、命令行、manifest/report、图像）与 Conclusion。Conclusion 复用 `experiment_stats`/`experiment_decision`：`verdict`、`significant`、`confidence`、`effect_size`、`p_value`、`risk`、`deploy_recommendation`、`reasons`；`--baseline-run` 显式指定基线运行，否则使用当前记录内的基线观测/分数。**不生成下一步实验建议**。

```powershell
python -m vision_cli algo tune-runs report 20260102_000000_live-tune_bbbb
python -m vision_cli algo tune-runs report 20260102_000000_live-tune_bbbb --out .state/reports/run.md --json
```

- 默认把 Markdown 打印到 stdout；`--json` 只输出 envelope，`data` 包含 `run_id`、`run_dir`、`summary`、`params`、`objective`、`metrics`、`best`、`results`（`count`/`status_counts`）、`artifacts`、`markdown`。
- `--out PATH` 会先写同目录临时文件再 `os.replace` 原子替换目标；父目录自动创建，失败时清理临时文件且保留原文件。拒绝写入 `<state_dir>/tune_runs`。成功时 `data.out` 为绝对路径。
- `report.json` 缺失返回 `ValidationError`（报告需要 results/artifacts）；损坏的 manifest/report 同样返回结构化错误，均不会修改记录。

## 进度输出（`--progress`）

`algo live-tune`（含 `--isolated`）新增 `--progress`：阶段与候选进度写入 **stderr**，stdout/`--json` envelope 保持不变。

```powershell
python -m vision_cli algo live-tune --project demo --component Tool-1 --space '{"阈值":[1,2]}' --objective '{"metric":"分数","goal":"maximize"}' --confirm-live --progress --json
```

- live-host 阶段：`project check`、`checkpoint`、`candidate i/N`（含 params/status/score）、`apply-best` 或 `restore baseline`、`run record`。检查点只覆盖搜索空间参数（含条件参数），缺项时在候选写入前中止；逐帧变化的指标不随组件整体回滚。
- isolated 阶段：`workspace plan`、`workspace materialize`、`temp host start`、`temp host ready`、`live tuning`、`host stop`、`workspace discard`、`run record`；内层 live-host 候选进度也会透传。
- plan-only（未加 `--confirm-live`）不写入宿主：isolated 模式只输出 workspace 计划行，live 模式不产生阶段行。
- 进度回调是诊断用途：回调自身异常会被吞掉，不影响命令结果；`KeyboardInterrupt` 不会被吞掉，仍会进入既有 `finally` 的 checkpoint 回滚 / 临时宿主停止路径。
- 不加 `--progress` 时行为与既有版本完全一致；加 `--progress` 不改变 `data` 字段或返回码。

### 与常驻 daemon 的协作

`--progress` **不再强制 `--local`**，自动/显式 daemon 路由都能看到实时进度。客户端优先生成 `request_id`（uuid）走 **SSE 事件流**，同时保留请求级进度文件作为回退：

1. 客户端为本次调用生成 `request_id`，向 **stderr** 打印 `progress request_id=<id>`，把 `{request_id, argv, started_at, pid}` 原子写入 `<state_dir>/daemon/last_request.json`，并准备 `<state_dir>/daemon/progress/<request_id>.jsonl`；stdout/JSON envelope 不受影响。
2. 并行发起 `/v1/rpc`（携带 `request_id` 与 `progress_file`）与 `GET /v1/events?request_id=...` SSE 连接；
3. daemon 校验 `request_id`（1–64 位 `[A-Za-z0-9_-]`）与 `progress_file`（必须位于 `<state_dir>/daemon/progress/` 下，拒绝相对路径、`..` 穿越与目录外路径），在命令执行期间同时：
   - 向事件总线发布 `start` → `progress`（`data.line` 与文件行一致）→ `result`/`error` → `done`；
   - 用线程局部 writer 把同样内容逐行追加到进度文件；
4. 客户端 SSE 读取线程把 `progress`/`log` 行的 `data.line` 写到 **stderr**，忽略 `: ping` 心跳，收到 `done` 或 RPC 返回后停止；
5. 若 SSE 不可达、被拒或中途解析/网络失败，客户端自动回退到既有「文件 tail」：轮询进度文件把新增行写到 stderr，中途失败时按已打印行数跳过避免重复；RPC 仍会照常执行并返回；
6. 响应返回后停止读取/ tail 并删除进度文件（尽力而为）；daemon 侧在 `finally` 中清除线程局部 writer / 事件上下文并发布终态事件，进度投递失败不会影响命令执行。

**SSE 能力协商**：客户端在尝试 SSE 前先读 `GET /v1/status`；只有 `event_stream=true` 且 `event_stream_version >= 1` 才连接 `GET /v1/events`。旧 daemon 不返回这些字段时直接走进度文件回退，不做 SSE 连接重试。检测到事件 `seq` 缺口时可带 `after_seq=<last_seen>` 重连补帧（详见 [daemon-and-buffer.md](daemon-and-buffer.md)）。

**暂停 / 继续 / 取消（HTTP 控制面）**：CLI 本身不新增控制子命令；daemon 模式下可通过 HTTP 控制正在运行的调参请求（`request_id` 由客户端生成，可从 stderr 的 `progress request_id=<id>`、`<state_dir>/daemon/last_request.json`、或 `/v1/status` 的 `active_requests` / `recent_requests` 发现）。排队等待执行锁的请求同样可控制（`/v1/control` 返回 `200` 而非 `404`）：

```text
POST /v1/control
X-VCLI-Token: <token>
{"request_id": "<id>", "action": "pause" | "resume" | "cancel"}
```

- `pause`：在候选/阶段边界以及采样轮询的帧间立即生效；live-tune 在候选边界阻塞，`attr sample` 在下一帧前阻塞，不再产生新样本（暂停时长不计入采样超时）。向 SSE 发布 `state=paused`。
- `resume`：解除暂停，发布 `state=resumed`；候选循环与帧间采样都从暂停处继续。
- `cancel`：发布 `state=cancelling`，采样轮询在下一个轮询/帧边界提前返回已采集的部分结果（结果带 `cancelled=true` 与警告），随后在下一个安全边界抛出结构化取消（`phase=cancelled`、`returncode=130`）并发布 `state=cancelled`；live-tune 仍会在 `finally` 回滚到候选前检查点，isolated 仍会停止临时宿主（并按 `--discard-workspace` 决定是否删除工作区）。
- 在线参数写入仍是原子操作，取消/暂停**不会**打断一次 `attr set` 写入；写入只在边界之间发生。采样停止是协作式的：最坏延迟为一个轮询间隔（`--interval`）或一次 SHM drain，而非等整个采样窗口结束。未知请求 `404`，已结束请求 `409`，非法动作/ID `400`。本地（无 daemon）执行不注册控制状态，行为与 Ctrl+C 路径不变。
- 排队中的请求（等待 daemon 执行锁）同样可控制：控制状态在进入执行区之前注册，`pause`/`cancel` 返回 `200` 而不是 `404`，请求真正开始后会在第一个安全边界遵守该状态。
- 请求完成后事件总线仍保留 backlog 至 TTL（默认 5 分钟）：`/v1/status.recent_requests` 会列出这些已完成请求，客户端可在 TTL 内继续 `GET /v1/events?request_id=...` 回放，用于事后查看进度日志。

### 持久化 Job 模式（`/v1/jobs`）

除临时 `request_id` 外，daemon 还提供持久化 Job 队列，适合“提交后离开、重启后仍可查询/回放”的调参任务。调参命令本身不变，仍由 daemon 的同一 `execute_cli` 路径解析执行；差异只在提交与订阅方式：

```text
POST /v1/jobs
{"argv": ["algo","live-tune","--project","demo","--component","Tool-1",
          "--space","{...}","--objective","{...}","--confirm-live","--progress"],
 "priority": 5, "resources": ["host:demo", "component:Tool-1"], "max_retries": 0}
-> {"job_id": "<id>", "status": "queued"}

GET  /v1/jobs/<id>                      # 状态、attempts、结果摘要、租约
GET  /v1/jobs/<id>/events?after_seq=N   # 持久 SSE：queued/start/progress/state/.../done
POST /v1/jobs/<id>/control              # {"action":"pause"|"resume"|"cancel"}
```

- 任务运行在 `JobControl` 下，daemon 在命令线程设置的控制上下文与 `request_id` 模式完全一致，因此 `tuning_live` 的 `control` 解析、候选边界暂停和 `TuneCancelled`（`phase=cancelled`、`returncode=130`）无需改动即可生效。
- `pause`/`resume`/`cancel` 的语义、候选/采样边界与安全检查点回滚、isolated 临时宿主停止与临时 request_id 模式相同；区别是状态和事件**持久化**到 `<state_dir>/jobs/<job_id>/`，`done` 为最后一条，daemon 重启后仍可通过 `GET /v1/jobs/<id>/events` 回放。
- 建议把 `host:<project>`、`component:<name>` 等作为 `resources`，避免两个调参 job 同时写同一宿主/组件。
- daemon 重启时仍在 `running` 的调参 job 会被标记为 `interrupted`（除非显式 `idempotent` 且以 `requeue_idempotent` 恢复）；`queued` 任务继续排队。
- 完整字段、优先级/租约/重试/恢复/清理语义见 [daemon-and-buffer.md](daemon-and-buffer.md) 的「持久化 Job / 会话队列」一节。

- `--local`：强制当前进程执行，不生成 `request_id`、不连接 daemon；进度经 `progress_channel.emit` 直接回退到 stderr（与旧行为一致）。
- `--via-daemon`：显式使用同一套「SSE 优先 + 进度文件回退」机制；daemon 未运行时报错。
- 自动路由：daemon 在线时默认走 RPC（与其它命令一致），不会再因 `--progress` 退回本地。
- 进度行只写 stderr，不进入 stdout JSON，也不改变返回码；daemon stderr 本身可能为 `DEVNULL`，因此不要依赖 daemon 日志收集进度。

SSE 协议、事件形状、backlog/TTL、认证与清理细节见 [daemon-and-buffer.md](daemon-and-buffer.md) 的「事件总线与 SSE 实时进度」一节。

## 隔离工作区 link mode（`link_mode`）

`algo live-tune --isolated` 的 Workspace 物化默认整份复制（`link_mode="copy"`）。隔离入口参数为 `algo_isolated_tune(..., link_mode=...)`，可选 `"copy"` / `"hardlink"`（CLI 形态为 `--link-mode copy|hardlink`）；默认 `copy`，未显式给出时不改变既有行为。

- **只硬链接安全类别**：`dependencies` / `machine_config` / `unknown`，且仅普通文件、源与目标同卷。`project`（工程 XML 与 companion 文件）和 `evidence` 永远复制；隔离调参不会因为链接而把写操作穿透到生产工程。
- **逐文件回退**：跨卷（`EXDEV`）、权限、文件系统不支持、竞态或链接后 hash/size 不符时，删除该次尝试创建的目录项并改用复制；单个文件失败不会中止整个物化。物化结束后仍对全部文件复检大小与 SHA-256。
- **记录暴露**：plan-only 与 apply 的 `data` 均含 `link_mode` 与 `workspace_link_counts`（`copy_count` / `hardlink_count` / `already_present_count` / `copy_size` / `hardlink_size`）；`data.isolated.link_mode`、`data.isolated.workspace.link_mode` 同步；run record 的 `args.link_mode` 与 `args.workspace_link_counts` 保存实际结果，`args.workspace_link_counts` 在 apply 后反映实际 copy/hardlink 数量（含回退）。
- **预期收益**：数 GB 的运行依赖在 hardlink 模式下几乎零字节复制，只保留少量工程 XML/companion 副本；`state gc` 或 `--discard-workspace` 删除工作区只移除目录项，不改动源文件。
- **风险边界**：硬链接与源共享数据块，运行期必须视这些类别为只读。若隔离宿主或算子可能改写 `machine_config` / `unknown` 文件，请使用默认 `copy`。
- **幂等**：已存在且内容一致的文件记为 `already_present`，即使切换 link mode 也不会覆盖或重建；不同内容仍拒绝覆盖并需要人工处理。

## 清理与保留

运行记录与隔离工作区由 `state gc` 统一回收（默认预览，`--apply` 才删除）：

```powershell
python -m vision_cli state gc --keep-tune-runs 20 --keep-tune-workspaces 3 --json
python -m vision_cli state gc --keep-tune-runs 5 --keep-tune-workspaces 1 --apply --json
```

- `--keep-tune-runs`：保留最近 N 个 `tune_runs` 目录（默认 20）。
- `--keep-tune-workspaces`：保留最近 N 个 `tune_workspaces` 隔离工作区（默认 3）。
- `state gc` 只按 mtime 保留最近条目，不修改保留中的记录；`tune-runs` 命令本身永不删除或改写记录。

## 测试与扩展点

- `tests/test_tune_runs_cli.py`：list/show 摘要、过滤、只读性、路径穿越/缺失/损坏记录、parser 与 registry 契约。
- `tests/test_tune_analytics.py`：compare 参数/指标增量与缺失字段、trend 过滤/排序/limit/相邻增量、report Markdown/JSON/`--out` 原子性、路径穿越/缺失/损坏与只读性、parser 与 registry 精确性。
- `tests/test_tune_progress.py`：live/isolated 阶段事件、JSON 数据不变、stderr 接线、Ctrl+C 回滚路径、回调异常隔离。
- 扩展：新增 kind 时同步更新 `vision_cli/tune_run_store.py` 常量、本文件与 `command_registry.py`；不要在 `tune-runs` 中引入写入/删除能力。
