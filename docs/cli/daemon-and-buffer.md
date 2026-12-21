# 常驻进程（daemon）、混合采集（collect）与环形缓冲区（buffer）

本文档说明 `vision_cli` 的三项常驻化与旁路融合能力，面向“产线持续运行、后台旁路/低频抽样留图、Agent 异步分析与隔离回放”的完整工作流。

Edge 的 `poll`、`counter` 自动使用实例所属 WebApi（先验证组件、工程和工作状态读取），不可用时仅尝试该宿主监听的 Native 18066。启动 Native 前先读取 `mvp_bridge.exe` 的 PE 导入与当前内核 `MVP_BaseLib.dll` 导出，确认缺少入口时直接跳过 Native、不启动进程；WebApi 可用时不报错。旧组配置的 `transport` 被忽略；`/v1/edge-monitor` 的 `stats[组ID].transport` 仍记录实际通道。`poll` 的 `interval_ms` 和 `p95_ms` 是最近最多 500 个有效采样间隔的平均值和第 95 百分位（毫秒），约每半秒更新，样本不足或重连时可缺省。它们是采集周期，不是图像帧率。

Edge 的主实例沿用旧配置；在本机设置添加其他 MVPlatform 目录后，每个实例使用独立状态目录、采集 Daemon、哨兵和历史。切换视图不停止其他实例。设备 Runner 仍绑定主实例。运行总览的检测器快照优先读 WebApi，缺图或接口不可用时仅在桥接器与当前内核兼容时尝试同实例 Native，并校验工程；桥接不兼容时保持 WebApi 模式并返回无图像提示，历史图仍读取已有文件。检查点回滚按当前实例重新发现地址，不复用旧端口或跨通道重试写入。通用 CLI 的 transport 约定独立于 Edge。

1 ms 单指标 Native 轮询在 `session-open` 返回 `capabilities.sample_burst=true` 时使用原生 `sample.burst`（`key` 为组件.属性，`samples` 为 `[Unix微秒, 值或null]` 数组），由工作进程在读取时打时间戳；旧桥接程序使用逐次 `get`。WebApi 仍合并读取每条的工程、状态和指标，短周期按绝对时间调度。目标间隔不保证实时截止期。

Native 定时属性组（目标周期 ≤10 ms）以短批次校验工程名和运行状态：每批最多 24 条、目标窗口 32 ms，批末校验通过才整批入库；连续批次可在 5 ms 内复用上一批末尾的校验。请求阻塞可能延长实际窗口。切换工程、停机或读取异常导致校验失败时丢弃本批；仅在批内切换又恢复的情况可能无法识别。显式采集工程名或状态、同步计数器、低频及 HTTP 采集仍逐次校验。首个目标周期 ≤4 ms 且至少三个指标的定时属性组可用三个 Native 常驻连接并读，连接受限时丢弃本批，下一次改用单连接。并行属性不保证同帧。

`daemon exec` 的 `--bin-dir`、`--project-dir`、`--state-dir` 逐项按「子命令显式参数 → 外层显式参数 → daemon 启动时绑定目录」解析。RPC 未指定的目录继承服务端配置，避免提权后重新读取默认目录。切换工程根时用 `project info` 的 `path` 核对目标。

实现模块：

- `vision_cli/buffer_store.py` (`RingBufferStore`, `ConnectOnlyCollector`)
- `vision_cli/daemon.py` (`VcliDaemonServer`, `CollectorManager`)
- `vision_cli/domains/buffer.py`
- `vision_cli/domains/daemon.py`

## 1. 常驻进程：`daemon`、自动透明路由与 `--local`

`vision_cli daemon` 启动一个仅绑定本地回环地址 `127.0.0.1` 的多线程 HTTP JSON-RPC 服务，并将元信息（`pid`、`port`、`token`、`started_at`）写入 `<state_dir>/daemon/vcli_daemon.json`。所有控制和 RPC 请求均校验 `X-VCLI-Token`。

### 命令清单

| 命令 | 作用 | 说明 |
|---|---|---|
| `daemon status` | 查看当前常驻进程与后台采集队列状态 | 只读 |
| `daemon start [--port P]` | 后台拉起常驻 daemon（幂等） | 受限 Job Object 环境会如实返回 `job_detached=false` 与 `job_lifetime_note` |
| `daemon stop` | 优雅停止全部采集任务并退出 daemon | 安全清理元信息文件 |
| `daemon run [--host 127.0.0.1] [--port P]` | 在前台运行 daemon | 适合桌面终端 / 计划任务托管 |
| `daemon exec [--timeout S] -- <subcmd...>` | 通过已运行 daemon 在进程内执行子命令 | 避免 Python 重复冷启动 |

- **启动即自动提权**：在 Windows 非管理员环境执行 `daemon start` / `daemon run`（或直接双击打包后的无参 `vcli.exe`），默认会自动触发一次 UAC 提权以管理员身份常驻运行（若 daemon 已在线则跳过弹窗，加 `--no-elevate` 或 `VCLI_NO_ELEVATE=1` 可保持普通权限）；此后普通权限 Agent 调用任意子命令都会自动透明走该高权限 daemon，无需反复弹窗。
- **自动透明路由**：只要检测到 `<state_dir>/daemon/vcli_daemon.json` 中的常驻 daemon 在线（除 `daemon.*` 与 `collect.start|stop|status` 外），普通 CLI 命令会自动走进程内 RPC 免冷启动；传 `--local`（或设环境变量 `VCLI_NO_AUTO_DAEMON=1`）可显式绕过在当前进程执行；`--via-daemon` 则严格要求 daemon 在线否则报错。
- **Stdin 转发**：命令行含 `-` / `--from-stdin` / `=-` 且标准输入非 TTY 时，`daemon_exec` 自动读取 `stdin_text` 随 `/v1/rpc` 一并转发至服务端，并在服务端 `sys.stdin` 隔离重放。
- **进度流转发（`--progress`）**：客户端为每个需要进度的 RPC 请求生成 `request_id`（uuid），同时准备 `<state_dir>/daemon/progress/<request_id>.jsonl` 作为回退文件，并随 `/v1/rpc` 的 `request_id` / `progress_file` 字段发送。服务端优先通过事件总线 + SSE 实时推送，同时继续写该请求级文件作为回退；客户端优先消费 SSE，SSE 不可达或中途失败时自动回退到文件 tail。因此 `--progress` 不再隐含 `--local`，`--local` 仍强制本地执行，`--via-daemon` 使用同一机制。
- **请求发现提示**：`--progress` 走 daemon 时，客户端还会向 **stderr** 打印一行 `progress request_id=<id>`（stdout 仍只有命令 JSON），并把最近一次请求原子写入 `<state_dir>/daemon/last_request.json`（字段 `request_id` / `argv` / `started_at` / `pid`，尽力而为，失败不影响命令）。脚本可直接捕获 stderr 的 id，Tune Lab 等工具也可读取该文件作为默认请求。

```powershell
python -m vision_cli daemon start --json
python -m vision_cli buffer list DemoProject --min-json          # daemon 在线时自动走 RPC
python -m vision_cli --local buffer list DemoProject --json       # 强制本地执行
python -m vision_cli --via-daemon buffer list DemoProject --json  # 严格走 daemon
```

> 说明：`daemon run|start|stop|exec` 与 `collect start|stop|status` 始终在本地客户端发起控制，不会通过 `/v1/rpc` 嵌套转发。

### 事件总线与 SSE 实时进度（`GET /v1/events`）

`vision_cli/event_bus.py` 提供一个进程内、线程安全的 `EventBus`。每个 `request_id` 拥有独立的环形缓冲（默认 512 条）与任意数量的实时订阅者队列；命令完成后缓冲保留 **5 分钟**（TTL），供迟到的客户端重放终态事件。

daemon 生命周期内运行一个低频维护线程（`maintenance_interval_s`，默认 30 秒，随 `daemon start/run` 启动、随 `shutdown` 停止且不阻塞关闭）：

- 调用 `EventBus.sweep()` 回收超过 TTL 的已完成/无订阅者请求；
- 删除 `<state_dir>/daemon/progress/` 下超过 TTL 的陈旧进度文件（`progress_channel.sweep_progress_files`）；仍被打开的文件在 Windows 上会保留到下一轮，且名字与**仍在执行的请求** `request_id` 相同的回退文件始终保留。

维护失败只记录为“无操作”，绝不影响命令执行。

**事件形状**（每个 SSE `data:` 帧一个 JSON 对象）：

```json
{"request_id": "9f2c...", "seq": 3, "event": "progress", "data": {"line": "candidate 1/8 c001"}, "ts": "2026-12-09T10:00:00.123+00:00"}
```

- `seq` 在每个 `request_id` 内从 1 单调递增；`ts` 为 UTC ISO-8601（毫秒）。
- `event` 取值：`start`、`progress`、`log`、`metric`、`state`、`result`、`error`、`done`。
  - `/v1/rpc` 带 `request_id` 时依次发布 `start` → 命令产生的 `progress` → `result` →（失败时）`error` → `done`；`done.data` 含 `{"ok": bool, "returncode": int}`。
  - `progress` 的 `data.line` 与本地 `progress_channel.emit` 的文本一致。

**HTTP 协议**：

```text
GET /v1/events?request_id=<id>                    # 推荐用 X-VCLI-Token 头
GET /v1/events?request_id=<id>&token=...          # 浏览器 EventSource 兼容
GET /v1/events?request_id=<id>&after_seq=<last>   # 断线重连 / 缺口补齐
```

- 响应头：`Content-Type: text/event-stream`、`Cache-Control: no-cache`、`Connection: keep-alive`，使用 HTTP/1.1 chunked 传输。
- 先回放该请求的 backlog，再推送实时事件；每帧为 `data: <json>\n\n`。
- **慢客户端重同步（`after_seq`）**：`after_seq` 为非负整数时，只回放 `seq > after_seq` 的缓冲事件，随后继续推送实时事件。客户端检测到 `seq` 不连续（丢帧）时，应记录最后收到的 `seq` 并用 `after_seq=<last_seen>` 重连，避免重复或遗漏。`after_seq` 非法（非整数/负数）返回 `400`（这是硬错误，不会静默从头发送）；省略或空值等价于 `0`（完整回放）。
- 空闲时每 15 秒发送心跳注释 `: ping\n\n`（客户端不得把它当作进度）；终止时发送最终的 `done` 帧并结束流。
- 认证：`X-VCLI-Token` 头或（仅 SSE）`?token=` 查询参数，任一匹配即可；缺失/错误返回 `401`。
- 缺失或非法 `request_id`（只允许 1–64 位 `[A-Za-z0-9_-]`）返回 `400`；**未知或已过期**的 `request_id` 返回 `404`（不建立永远不结束的空流）。若流因 daemon 停止等异常结束且尚未发送 `done`，服务端会补发一个合成 `done`。

### 能力协商（`GET /v1/status`）

`/v1/status` 新增以下字段，供客户端在执行 RPC 前判断是否值得尝试 SSE：

```json
{
  "event_stream": true,
  "event_stream_version": 1,
  "active_requests": [
    {"request_id": "9f2c...", "status": "running", "control_state": "running",
     "subscribers": 1, "buffered": 4, "last_seq": 4}
  ],
  "recent_requests": [
    {"request_id": "1a2b...", "status": "ok", "finished": true,
     "finished_at": "2026-12-09T10:00:03.000+00:00", "seq": 12, "buffered": 9}
  ]
}
```

- `event_stream=true` 且 `event_stream_version >= 1` 表示支持 `GET /v1/events`。旧 daemon 不返回这些字段。
- 客户端（`daemon_exec`）先读取能力：不支持时**直接走进度文件回退**，不再对 SSE 做连接重试，避免旧 daemon 上的长等待。
- `active_requests` 仅列出尚未完成的请求；有控制状态时附带 `control_state`（`running`/`paused`/`cancelling`）与 `cancelled`。
- `recent_requests` 列出**已完成但仍在事件总线 TTL（默认 5 分钟）内**的请求，字段 `request_id` / `status` / `finished` / `finished_at` / `seq` / `buffered`。discovery 客户端可据此在请求结束后继续 `GET /v1/events` 回放 backlog，无需在启动瞬间抢占 `request_id`。

### 最近请求提示（`<state_dir>/daemon/last_request.json`）

`--progress` 经 daemon 路由时，客户端会在发出 `/v1/rpc` 前原子写入该文件（尽力而为）：

```json
{"request_id": "9f2c...", "argv": ["algo", "live-tune", "...", "--progress"],
 "started_at": "2026-12-09T10:00:00+00:00", "pid": 12345}
```

- `pid` 为发起 CLI 的客户端进程号；`started_at` 为 UTC ISO-8601。
- 该文件只是**发现提示**，可能因进程崩溃而过期；使用前应结合 `/v1/status.active_requests` / `recent_requests` 或 `GET /v1/events` 的 404 判断请求是否仍可订阅。
- 写入失败（权限、磁盘、并发替换）永远不会影响 RPC 执行或返回码。

### 控制面：暂停 / 继续 / 取消（`POST /v1/control`）

请求体：

```json
{"request_id": "<id>", "action": "pause" | "resume" | "cancel"}
```

- 需要 `X-VCLI-Token` 头（缺失/错误 `401`）。
- 非法 `action` 或非法 `request_id` 返回 `400`；**未知**请求返回 `404`；请求已结束（仍保留在事件总线 TTL 内）或控制状态已终止返回 `409`；成功返回 `200` 与 `{"ok": true, "state": ...}`。
- `/v1/rpc` 携带 `request_id` 时，daemon 会发布 `start` 并在**等待执行锁之前**注册控制状态与线程局部事件/控制上下文，然后才进入 daemon 内的串行执行区。控制状态通过线程局部上下文暴露给命令处理器（与进度通道同机制），无需改动每个函数签名。
- **排队中的请求也可控制**：后到的 RPC 若仍在等待前一个请求释放执行锁，`/v1/control` 依然能找到其控制状态并返回 `200`（`pause` 会清空 resume 事件，请求真正开始后会在第一个安全边界阻塞；`cancel` 会设置 cancel 事件），不会因为“尚未开始执行”而返回 `404`。只有真正未知/已过期（超出 TTL）的 id 才返回 `404`。
- 请求结束（或执行前失败）时，daemon 在 `finally` 中清除线程局部上下文、`finish()` 控制状态并 `drop_control()`，随后发布终态 `done`。
- 状态机与 SSE `state` 事件：`running`（注册）→ `paused`（pause）→ `resumed`（resume）→ `cancelling`（cancel）→ `cancelled`（命令结束且取消已生效）。暂停/恢复是幂等的（重复动作返回 `changed=false` 的 `200`）；取消是终态。
- **语义边界**：暂停和取消只在安全边界生效（调参的候选之间、隔离调参的阶段之间），不会打断一次属性写入或采样中途。暂停期间命令在边界处阻塞，等待 `resume` 或 `cancel`；取消会设置 cancel 事件（同时唤醒暂停等待），命令抛出结构化取消（`phase=cancelled`、`returncode=130`），并仍执行 `finally` 的检查点回滚 / 临时宿主停止。取消后请求的终态事件 `done` 必定是该请求的最后一帧。
- 本地 CLI（无 daemon）不会注册控制状态，Ctrl+C 行为保持不变。

**客户端回退链**：

1. 发送 RPC 时并行连接 SSE；连接 404 会短暂重试（RPC 尚未注册该请求）。
2. SSE 正常：后台线程把 `progress`/`log` 事件的 `data.line` 写到 **stderr**，忽略心跳，收到 `done` 或 RPC 返回后停止。
3. SSE 不可达/被拒：自动改尾随 `progress_file`；SSE 中途解析或网络失败：RPC 结束后按已打印行数跳过，从文件补齐剩余行，避免重复。两种情况下命令都会照常执行并返回。
4. 任一情况下 stdout / `--json` envelope 与返回码都不变；进度文件最终尽力删除。

**清理与并发**：

- 每个请求的环形缓冲有上限，慢订阅者队列满时仅丢弃该订阅者的事件，不影响命令。
- `finish(request_id, status)` 标记完成并保留 backlog 至 TTL；未完成且无订阅者的请求在 TTL 后同样被清扫。
- 多客户端可同时订阅同一请求（各自收到 backlog + 实时事件）；订阅队列使用超时轮询并响应 daemon 停止事件，不会阻塞关闭。
- 事件投递失败永远只影响诊断输出，绝不影响命令执行或返回码。

### 持久化 Job / 会话队列（`/v1/jobs`，MVP）

`/v1/rpc` 的 `request_id` 仍是**进程内临时请求**；新增的 `/v1/jobs` 把长任务持久化到磁盘，daemon 重启后队列、事件和终态结果都不丢失。实现：

- `vision_cli/job_store.py`（`JobStore`）：原子 JSON + append-only `events.jsonl`。
- `vision_cli/job_manager.py`（`JobManager`、`JobControl`、`LeaseManager`）：持久化优先队列、单 worker、资源租约与协作式控制。

#### 磁盘布局与字段

```text
<state_dir>/jobs/<job_id>/
    job.json        # 原子替换的可变 Job 记录
    events.jsonl    # 追加式持久事件，seq 从 1 单调递增
    result.json     # 终态结果摘要（原子替换）
    progress.jsonl  # 可选的人类可读进度行（与 events 同步产生）
```

`job.json` 关键字段：`job_id`、`request_id`、`argv`、`operation`、`status`、`priority`、`resources`、`created_at`/`started_at`/`finished_at`、`pid`、`lease`、`max_retries`、`attempt`、`attempts`、`idempotent`、`result`、`error`/`error_code`。

- `job_id` / `request_id` 只允许 1–64 位 `[A-Za-z0-9_-]`；`job_id` 由 daemon 生成，`request_id` 可由客户端在提交时提供（否则生成 uuid），并与 `/v1/events` 的临时请求 id 兼容。
- 状态机：`queued` → `running` → (`paused` ⇄ `running`) → `succeeded` / `failed` / `cancelled` / `interrupted`；`cancelling` 表示运行中的取消已请求、等待协作检查点。终态集合为 `succeeded` / `failed` / `cancelled` / `interrupted`。
- 启动阶段（置 `running` / 写 `start` 事件 / 激活 control）失败时，worker 会释放运行槽、资源租约与 control 句柄，并把该 job 终结为 `failed`（`error_code=JOB_START_FAILED`），队列继续领取后续任务，不会因残留的“运行中”标记永久卡住。
- `events.jsonl` 每行 `{"job_id","seq","event","data","ts"}`；`seq` 在 store 锁内分配，崩溃最多留下不可解析的尾行，读取时忽略、后续追加会自动换行，绝不重写历史。事件类型：`queued`、`start`、`progress`、`state`、`retry`、`result`、`error`、`done`；终态 `done` 必定是最后一条。

#### HTTP API

所有端点都要 `X-VCLI-Token`（SSE 端点额外允许 `?token=`）。

```text
POST /v1/jobs
{"argv": ["algo","live-tune", ...], "priority": 5, "resources": ["host:demo","gpu:0"],
 "max_retries": 2, "request_id": "optional-id", "idempotent": false}
-> {"ok": true, "job_id": "...", "request_id": "...", "status": "queued", ...}

GET  /v1/jobs[?status=running&limit=20]      -> {"ok": true, "count": N, "jobs": [...]}
GET  /v1/jobs?ids=<id1,id2>&since=<version>  -> {"ok": true, "data": {...}}
GET  /v1/jobs/<job_id>                       -> {"ok": true, "job": {...}} + ETag
GET  /v1/jobs/<job_id>/events?after_seq=<n>  -> text/event-stream（durable backlog + live tail）
POST /v1/jobs/<job_id>/control               -> {"action": "pause"|"resume"|"cancel"}
```

- `GET /v1/jobs/<id>/events` 由 **磁盘 JSONL** 驱动：先回放 `seq > after_seq` 的全部事件，再轮询新增行；终态 `done` 后结束。`after_seq` 非法/负数返回 `400`，未知 job 返回 `404`，缺失/错误 token 返回 `401`。daemon 重启后同一 URL 仍可完整回放。
- `POST /v1/jobs` 返回 `200` 和提交瞬间的快照（`status=queued`）；缺少/非法 `argv`、非字符串 `resources`、负数 `max_retries`、非法 `request_id` 返回 `400`。
- `POST /v1/jobs/<id>/control`：未知 job `404`，终态 job `409`，非法 action `400`，否则 `200` 且返回 `{changed, state, terminal}`。重复 `pause`/`resume` 幂等返回 `changed=false`。

##### 内存快照与版本（高频轮询优化）

daemon 在内存中维护每个 job 的权威快照，`JobStore`（`job.json` / `events.jsonl`）仅作为**持久化与重启恢复源**：

- daemon 启动（`JobManager` 构造 / `recover()`）时一次性从磁盘装载全部 job 快照；此后 `GET /v1/jobs`、`GET /v1/jobs/<id>` 与 worker 的排队判定都只读内存，**不做文件 stat/read**。
- 每次写入（submit、状态更新、pause/resume/cancel、worker 状态迁移、终态 finalize）都会原子替换快照并递增进程内 **单调 `version`**；`version` 仅存在于内存，不写入 `job.json`。
- 每个 job 快照额外返回自己的 `version`（最后修改它的全局版本号）。`queue_position` 是派生值，排队结构变化不一定递增 `version`。
- daemon 重启后 `version` 以墙钟毫秒为基线重新起算，保证旧进程的游标一定小于新进程的任意版本：旧游标会被当作 **stale** 并返回全量快照，不会遗漏 job。
- 维护线程的 `JobStore.sweep()` 删除终态 job 目录时，会通过回调同步丢弃对应的内存快照，避免列表继续返回已过期的 job。

##### 批量 / 增量轮询（`ids`、`since`）

当请求包含 `ids` 或 `since` 时启用新响应形状（两者可组合）：

```text
GET /v1/jobs?since=<version>
GET /v1/jobs?ids=<job_id,job_id>&since=<version>&status=queued&limit=50

-> {"ok": true,
    "data": {"jobs": [...], "version": 1710000000123,
             "next_poll_ms": 50, "unchanged": false}}
```

- `since`：只返回快照版本 **严格大于** 该值的 job；值为当前版本时返回空数组且 `unchanged=true`。若 `since` 大于当前版本（未知/来自旧 daemon 的 stale 游标），返回全部 job（`unchanged=false`）。非法（非整数/负数）返回 `400`。
- `ids`：逗号分隔的 job id 列表，仅返回这些 job；非法 id 或空列表返回 `400`。
- `status` / `limit` 与旧接口语义一致，在增量过滤后应用。
- `data.version` 是响应时刻的全局版本；客户端下次轮询把它作为 `since`。
- `data.unchanged=true` 表示自该游标以来没有任何 job 快照变化（在 `ids`/`status` 过滤前判定）；客户端可据此退避。
- `data.next_poll_ms` 是服务端建议的下次轮询间隔：有 `queued`/`running`/`cancelling` job 时为 `50`，仅有 `paused` 时为 `250`，否则（空/全部终态）为 `500`。
- **不传 `ids`/`since` 时保持旧响应形状** `{"ok": true, "count": N, "jobs": [...]}`，现有客户端无需修改（`jobs[]` 现在额外含 `version` 字段）。

##### 条件 GET（ETag / `If-None-Match`）

`GET /v1/jobs/<job_id>` 返回 `ETag`（响应体内容的 SHA-1 强校验器）。客户端携带 `If-None-Match: <etag>`（支持 `W/<etag>` 与 `*`）：

- 表示未变化时返回 `304 Not Modified`（无响应体，保留 `ETag` 头）；
- 不匹配时返回 `200` 与完整快照。
- 不发送 `If-None-Match` 的客户端行为完全不变。

##### 客户端轮询与退避建议

1. 首次全量：`GET /v1/jobs`（或 `?since=0` 获取带 `version` 的批量形状）。
2. 之后按 `next_poll_ms` 轮询 `GET /v1/jobs?since=<data.version>&ids=<关心的 job>`；把返回的 `data.version` 作为新游标。
3. `unchanged=true` 时可指数退避（`min(当前间隔 × 1.5, 1000ms)`）；有变化或 `next_poll_ms` 变小（队列活跃）时立即回到服务端建议值。
4. 单 job 详情优先用 `If-None-Match` 条件 GET，`304` 不消耗解析成本。
5. 需要逐事件进度时使用 `GET /v1/jobs/<id>/events?after_seq=<last_seq>` 的 SSE 长连接，不要用高频列表轮询代替事件流。
6. 高频轮询（如 20ms）现在只访问内存快照，不会与 worker 的持久化写入争用同一把锁；但生产客户端仍应遵守 `next_poll_ms`，避免无意义 CPU 占用。

#### 队列、资源租约与重试

- **单 worker、优先级顺序**：`priority` 越大越先执行，同优先级按 `created_at`（再按 `job_id`）FIFO。worker 每轮重新读取 `job.json`，因此 paused/cancelled 的排队项会被跳过。
- **资源锁**：提交时声明字符串资源键（约定 `host:<name>`、`component:<name>`、`gpu:<id>`、`port:<n>`，实现不强制前缀）。执行前一次性原子获取全部资源；任一冲突则**保持 queued 并尝试下一个候选**，绝不并发持有同一资源。执行结束（含异常/取消）在 `finally` 释放，并写入 `lease` 事件。
- **租约 TTL**：`lease` 记录 `expires_at`（默认 3600 秒）；过期租约视为可回收，下一次 acquire 时清理。MVP 单 worker 不会出现两个正在执行的任务同时持锁。
- **重试**：仅当错误码属于显式瞬态集合（如 `BRIDGE_TIMEOUT`、`BRIDGE_START_FAILED`、`HOST_BUSY`、`RATE_LIMITED`、`ECONNRESET`）且 `attempt <= max_retries` 时自动重新入队；默认 `max_retries=0`。每次执行记录到 `attempts`，重试写入 `retry` 事件，非终态不产生 `done`。

#### 崩溃恢复

daemon 启动时 `JobManager.recover()` 扫描 `<state_dir>/jobs/*`：

- `queued`：保持 queued 并重新入队；
- `paused` 且从未开始：保持 paused（等待显式 resume）；
- `running` / `cancelling` / 已开始的 `paused`：标记 `interrupted`，写 `result.json`、`state` 和终态 `done`（`reason=daemon_restart`），并清理租约；
- 已终态：原样保留，事件可继续回放；
- 显式 `requeue_idempotent=True` 且 job 的 `idempotent=true`、仍有重试预算时，才从 `running` 重新入队（写 `state=queued` 事件）。默认关闭。

#### 控制与协作检查点

`JobControl` 继承 `progress_channel.RequestControl`，因此 `tuning_live` / `tuning_isolated` 等已接受 `control` 的处理器无需改动即可响应：

- `pause`：运行中清空 `resume_event`，命令在下一个 `pause_point` 阻塞；排队中则直接转为 paused，不执行。
- `resume`：排队暂停回到 queued；运行暂停恢复 `resume_event`。
- `cancel`：排队/未开始立即终态 `cancelled`；运行中进入 `cancelling` 并设置 `cancel_event`，处理器在下一个安全边界抛出结构化取消（通常 `returncode=130`、`phase=cancelled`），manager 在返回后标记 `cancelled` 并写 `done`。取消是协作式的，不会打断一次属性写入/采样中途。
- 其他长命令可使用稳定 helper：`progress_channel.checkpoint(where=..., progress=...)`（返回 True 表示应停止）与 `progress_channel.control_state()`；无 daemon 上下文时为 no-op。
- **已接入检查点的处理器**：`flow run`（顶层步骤之间、循环迭代之间、长 `sleep_ms` 切片，以及外部 `flow cancel` 的持久状态轮询）、`algo live-tune` / `--isolated`（候选/阶段边界）、`attr sample`（采样轮询边界，返回 additive `cancelled/partial`）。`host start|stop` 与 `workspace create` 的整份物化是不可中断临界区：取消在操作完成后的下一个边界生效。
- **取消与完成的竞态**：取消请求晚于处理器成功返回时，成功结果优先（job 记 `succeeded`，并追加 `state=succeeded reason=completed_after_cancel`）；只有返回 `130`、`TUNE_CANCELLED`/`JOB_CANCELLED`，或取消后失败的结果才记 `cancelled`。

#### 保留与清理

daemon 维护线程的 `run_maintenance()` 额外调用 `JobStore.sweep()`：仅删除**终态** job 目录，默认保留最近 100 个、最长 7 天（`job_retention_count` / `job_retention_ttl_s`），非终态目录永不清理。`/v1/status` 增加 `job_stream=true`、`job_count`、`active_jobs`、`recent_jobs` 与 `job_recovery`，便于客户端发现能力与恢复结果。

## 2. 仅连接混合采集：`collect`（最优融合方案）

`ConnectOnlyCollector` 遵守严格安全不变量：

- **绝不启停宿主**：不调用 `win_ui.start_host` 或 `win_ui.stop_host`，仅连接已在运行的 MVPlatform 原生 `18066` 内核或 WebApi；daemon 采用文件锁保障单实例，且将运行中的采集任务持久化至 `.state/collector_jobs/` 以支持重启恢复。
- **工程身份校验**：每次采样前核对 `组件管理器.当前工程名称`（归一化对比）与 `组件管理器.工作状态 == "正在运行"`（可用 `--allow-stopped` 放宽状态校验），不匹配或离线时安全跳过并累计 `host_skips`。
- **旁路 + 事件 + 抽样三路融合**：
  1. **旁路目录监听 (`--watch-dir`)**：零产线周期入侵，自动监视 MVP 自动保存或 C 脚本导出的图像目录（如 `AllImg`/`ErrorImg`）及同名 `.json` sidecar，基于文件尺寸与 `mtime_ns` 去重，自动识别 NG/OK 并入库。
  2. **原生事件驱动触发（`native://18066`）**：当宿主经原生内核接入时，采集循环复用 `NativeSession` 轮询 `events.poll`（`EVENT_MAJOR_INSPECTOR_IMAGE` / `EVENT_MAJOR_DEV_OUTPUT` / `EVENT_MAJOR_ATTRIBUTE`），命中目标组件事件立即触发采样。
  3. **多源 / 低频抽样 (`--comp` / `--sources-file` + `--sample-interval`)**：按低频节拍调用 `runtime.snap` 抓取带指标的在线渲染帧，绝不修改工程 XML 或线上参数。

### 命令清单

| 命令 | 作用 |
|---|---|
| `collect start --project P [--shm NAME|auto ...] [--watch-dir D ...] [--comp C] ...` | 在常驻 daemon 中启动持久后台采集线程（默认自动拉起 daemon；若工程挂载了 `atomic-shm` C 脚本且未指定 `--comp`/`--watch-dir`/`--sources-json`，**自动发现并订阅其 SHM 环**，免 18066/WebApi 轮询；兼容 `--watch-dir` 与 `--comp` 混合采集） |
| `collect stop [--job-id ID]` | 停止指定或全部后台采集任务 |
| `collect status` | 查看各采集任务周期数、跳过次数、最新宿主检查和缓冲汇总 |
| `collect once --project P ...` | 在当前进程同步执行单个非阻塞采集周期（同样支持工程 `atomic-shm` 自动发现） |
| `collect start/once --project P --sources-file sources.json`（或 `--sources-json`） | 多相机显式源：每个对象含 `camera_id`（必填且唯一）、`snap_comp` 或 `shm_name`，可选 `image_attr/attrs/wait/sync_comp/status_attr`；逐源独立调度与错误隔离，buffer 记录各自的 `camera_id/source_sequence` |

### 可靠性与多源

- daemon 使用 `.state/daemon/daemon.lock` 单实例锁：活 PID 直接拒绝，崩溃遗留的 stale PID 自动回收。
- collector job 持久化到 `.state/collector_jobs/<job>.json`；daemon 启动时自动恢复 `state=running` 的任务（仍严格 Connect-Only），`stopped` 任务不恢复。
- 多源 source 不允许按组件名猜 `camera_id`；缺失或重复直接 `UsageError`。
- 旁路 sidecar 不会仅因存在 metrics/inspection_id 就标 `exact`；`native_verified` 但 `atomic=false` 的快照最多标 `capture_window_stable`。仅 `--shm`（Win32 SPSC SHM Ring + `seq-lock`）消费 `atomic-shm` C 脚本提交的同帧图像+属性包，并异步落盘为 PNG 与 `source_mode="shm_ring"`、`sync_status="exact"`、`extra.atomic=true`。
- `collect status` 中的 `restored_jobs` / `native_sessions` 分别展示恢复结果与 daemon 持有的常驻 native session（`/v1/native/open|request|close|status`）。

## 3. 环形缓冲区消费与隔离回放：`buffer`

缓冲区持久化目录为 `<state_dir>/buffers/<project_key>/`：

- `index.json`：原子替换写入的索引与统计信息
- `frames/`：独立落盘的不可变图像副本（淘汰时仅删除该目录下的未固定图像）

### 样本记录字段契约

每条记录严格区分采集标识与同步语义，绝不伪造平台原生 ID：

- `capture_id`、`run_id`、`camera_id`、`source_mode`（`webapi_snap` / `bypass_watch` / `manual_import`）
- `source_sequence`（来自计数器或文件名序号，未知则为 `null`）
- `inspection_id`（仅当源文件/sidecar 显式提供时记录，否则严格为 `null`）
- `sync_status`：`exact` / `capture_window_stable` / `unverified` / `unknown`
- `params_hash`、`status`（`ok` / `ng` / `unknown`）、`metrics`
- `pinned`（`bool`）、`pinned_by`、`pinned_at`、`note`

### 容量淘汰与 Pin 保护规则

- 当样本数超出 `max_items`（默认 200）或总字节超出 `max_bytes`（默认 256 MiB）时，仅淘汰 `pinned=false` 的记录。
- 淘汰优先级：**最旧的 `ok` 记录最先被淘汰**，其次才淘汰 `ng`/`unknown` 记录。
- **`pinned=true` 的记录永不自动淘汰或被 `buffer prune` 删除**。

### 命令清单

| 命令 | 作用 | 安全说明 |
|---|---|---|
| `buffer projects` | 列出全部已有缓冲区概览 | 只读 |
| `buffer list [project] [--status ok\|ng\|unknown] [--camera C] [--pinned\|--unpinned] [--limit N] [--oldest]` | 检索缓存样本 | 只读 |
| `buffer show <project> <capture_id>` | 查看单条样本完整元数据与磁盘存在性 | 只读 |
| `buffer pin <project> <capture_id> [--by WHO] [--note TEXT]` | 固定重点异常/对照帧 | 修改 `.state` 缓冲区 |
| `buffer unpin <project> <capture_id>` | 取消固定 | 修改 `.state` 缓冲区 |
| `buffer ingest <project> --image <path> ...` | 手动导入图像到缓冲区 | 修改 `.state` 缓冲区 |
| `buffer prune <project> [--max-items N] [--max-bytes B] [--clear-unpinned] [--only-ok] [--apply]` | 收紧容量或清理未固定记录 | 默认预览，加 `--apply` 生效 |
| `buffer collage <project> [--status ng] [--pinned-only] [--limit 9] [--cols 3] [--out grid.png]` | 拼接带 `capture_id`/OK/NG 角标的网格对比图 | 便于多模态 Agent 一次审阅多帧 |
| `buffer replay <project> [capture_ids...] [--status ng] [--pinned-only] [--execute] [--apply]` | 将缓存原图导出到 `.state/replays/` 隔离目录，生成克隆回放 XML | 绝不改 `<bin_dir>/Project`；若宿主正运行，禁止 `--execute`（抛出 `ConflictError`） |
| `buffer baseline-set <project> [--from-pinned] [--spec JSON] [--targets-json JSON] [--script S] [--image-attr A] [--apply]` | 绑定黄金样本集、预期 OK/NG 与数值/枚举期望目标（`target/tol`/`min/max`/`eq`） | 存储于 `.state/golden_baselines/`，默认预览，加 `--apply` 落盘 |
| `buffer baseline-show <project>` | 查看黄金基线用例、目标规则与最近回归摘要 | 只读 |
| `buffer baseline-run <project> [--mode auto|script|native|host|metrics] [--script S] [--algo A] [--libs DLL...] [--eval-attrs ...] [--metrics-file JSON] [--update-baseline] [--apply]` | 对比历史 `baseline_observed` 与期望目标，支持 C 脚本、`native`（无头原生 `mvp_bridge.exe` 单算子沙盒）、`host` 离线隔离回放与外部 JSON 四种评估模式 | 失败或退化返回 `returncode=1` |
| `buffer baseline-del <project> [--apply]` | 删除工程黄金样本基线 | 默认预览，加 `--apply` 生效 |
