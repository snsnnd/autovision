# CLI 公共契约：入口、路径、JSON 与错误

`history list` 默认按时间倒序返回最近 20 条记录。`--op` 只筛选事件的 `op`，例如 `history list --op project.info --json` 的顶层 `operation` 始终是 `history.list`。

## 1. 入口

推荐入口：

```powershell
python -m vision_cli <domain> <action> [options]
```

安装后也可以使用：

```powershell
vcli <domain> <action> [options]
```

注册位置：`pyproject.toml`（`[project.scripts]`）。

主解析器：`vision_cli/cli.py -> build_parser()`。

## 2. 全局参数

所有子命令共享：

```text
--json
--min-json
--quiet
--fields <a.b,c>
--profile human|agent
--bin-dir <dir>
--project-dir <dir>
--state-dir <dir>
--via-daemon
--local
--transport auto|native|http
--execution auto|direct|daemon
--runtime-target auto|host|sandbox
```

运行时路由由三个正交维度组成：

```text
transport：native（18066/bridge）或 http（WebApi 兼容）
execution：direct（当前进程）或 daemon（常驻 session）
target：host（真实宿主）或 sandbox（隔离无头内核）
```

兼容映射：`--local` 等价于 `--execution direct`；`--via-daemon` 等价于 `--execution daemon`。同时给出冲突的显式值属于 UsageError。显式请求 native/daemon/sandbox 时不允许被 HTTP 适配器静默接管；运行时发现结果与错误会携带 `requested/actual/fallback/fallback_reason` 路由证据（`RuntimeBase.evidence["routing"]` 或错误 `details["routing"]`）。不是所有命令都把路由证据复制到顶层 `data`，自动化应优先检查具体命令输出的 `transport`/`source` 字段和错误 `details`。

配置优先级：

```text
命令行参数
  > VISION_BIN_DIR / VISION_PROJECT_DIR / VISION_STATE_DIR
  > harness.json
  > 默认 D:\vision_work\bin_win64 与仓库 .state
```

实现：`vision_cli/config.py -> RuntimeConfig.load()`。

`RuntimeConfig` 暴露：

```text
bin_dir
project_dir
state_dir
com_dll_dir
log_dir
exe_path
cfg_path
backup_dir
evidence_dir
jobs_dir
```

### 输出档案（profile / quiet / fields）

全局输出开关由 `vision_cli/cli.py -> _output_settings()` 统一解析，子命令无需重复实现：

- `--quiet`：仅抑制**成功**时的 stdout；失败时仍输出正常 JSON（文本走 stderr）并保留非零退出码。
- `--fields a.b,c`：只投影 `data` 中的点路径字段，自动隐含 `--json`（因此文本输出不适用）。
  - 数字段索引列表，例如 `projects.0.name`（选中的索引按顺序压缩为数组）；负索引从末尾计数，例如 `projects.-1.name` 选最后一个元素，仍保持 `{"projects":[{"name":...}]}` 形状。
  - `[*]` 通配符对列表每个元素投影：`projects[*].name` 返回扁平标量列表 `{"projects":["a","b"]}`，`projects[*]` 返回整项；多个通配路径按索引合并，例如 `projects[*].name,projects[*].size` -> `{"projects":[{"name":"a","size":1},...]}`。
  - 通配符支持嵌套（如 `groups[*].items[0].name`）；缺失路径、越界索引、以及作用在非列表上的通配符直接省略，不报错。
  - 信封键 `ok`/`returncode`/`operation`/`phase`/`error` 始终保留；`--min-json` 的递归空字段裁剪在投影之后执行。
- `--profile human|agent`：默认取环境变量 `VCLI_PROFILE`，否则为 `human`。
  - `human`：完全保持既有行为。
  - `agent`：隐含 `--json` + `--min-json`；普通查询（`list`/`info`/`stats` 等）仍然返回数据；只有显式集合 `QUIET_CHECK_OPERATIONS` 中的 check/validation 命令（`project.validate`、`project.acceptance`、`project.resources`、`route.check`、`host.verify`、`doctor`、`diagnose`、`flow.validate`、`workspace.verify`、`buffer.baseline_run`、`watch.scan`）成功时静默；修改命令仍输出单行 min-json 回执，使 `applied`/`effect_tier`/`persisted_to_disk` 可见。`flow.run` 不整体静默，而是自动附加 `problems_only=True` 以精简问题输出；`diagnose` 自动附加 `errors_only=True`。静默集合是显式白名单，不按操作名或 `mutating` 推断。

判断命令是否成功必须同时检查 `returncode`，判断修改是否生效必须检查 `data.applied`/`data.effect_tier`：`ok=true` 只表示命令执行完成，不代表改动已落盘或写入宿主。

信封还可能携带顶层 `write_state`，取值为 `unchanged` / `verified` / `rejected` / `mismatch` / `unknown`，用于回答"这次到底改没改"。它由 `effect_tier`、`applied`、命令是否 `mutating` 与错误类型统一推导，不改动 `applied`/`effect_tier` 的原语义；直连 CLI、daemon RPC 与客户端 bridge 三条路径给出同一结论。判定口径见 [写入语义契约](../contracts/write-semantics.md)。

参数解析失败（`operation: "cli.parse"`）的回执不只给英文原文：`data` 带 `issue`（`missing_required` / `unrecognized_arguments` / `invalid_choice`）、`domain`、`action`，缺参时给 `missing` 列表，并附 `write_state=unchanged`，Agent 可直接补齐参数重试。

失败回执统一带 `code` / `owner` / `retryable`：`code` 只取 [错误码契约](../contracts/error-codes.md) 中的标准码，表外值降级为 `INTERNAL_ERROR` 并把原值放进 `unknown_code`；`owner` 指出该由谁处理；`retryable` 默认取表值，命令的显式判定（如 Hub HTTP 429/5xx）优先。该元数据由异常与解析失败路径附加；handler 直接返回非零 `CommandResult` 的路径目前未使用，若将来使用需接入 `attach_error_meta()`。

预览类回执（`effect_tier="previewed"`）还带顶层 `next`：`{"argv": [...], "reason": "apply_preview"}`，即真正执行所需的完整命令；已执行的写不回带 `next`。

## 3. JSON 输出契约

所有命令处理器返回 `CommandResult`：

```python
CommandResult(
    data: Mapping[str, Any],
    text: str = "",
    returncode: int = 0,
    phase: str = "ok",
    error: str | None = None,
    partial: bool = False,
)
```

实现：`vision_cli/envelope.py -> CommandResult` / `run_command()` / `read_stdin_text()`。

- `--min-json`：自动隐含 `--json`，以无缩进单行 `separators=(",", ":")` 输出，并递归剔除 `data` 内值为 `null`、`""`、`[]`、`{}` 的冗余空字段（严格保留 `false`/`0` 与顶层 6 个信封键）。
- **Stdin 管道（规避 Windows PowerShell 5.1 引号转义）**：`project blueprint-apply --spec -`（或 `--spec-json -`）、`project sync --plan -`、`script write --from-stdin`（或 `--from-file -`）、`attr cmd -`、`flow run --spec -` 均支持从标准输入读取 UTF-8 载荷，并透明支持通过常驻 `daemon` 转发。
- **全局使用审计（`history`）**：每次 CLI 执行（含本地、常驻 `daemon` RPC 与 `flow run` 内部子步骤）自动向 `<state_dir>/history/events.jsonl` 追加一行紧凑审计事件（含 `trace_id`、`op`、`project`、`mutating`、`effect_tier`、`duration_ms`、`output_bytes`；设 `VCLI_DISABLE_HISTORY=1` 可临时关闭）。通过 `history list|show|stats|clear` 查询与清理，`onboard --lite` 会带出最近变更与最近错误摘要实现跨会话记忆接续。

`--json` 输出：

```json
{
  "ok": true,
  "returncode": 0,
  "operation": "project.validate",
  "phase": "ok",
  "data": {},
  "error": null
}
```

失败时仍然必须输出一个 JSON 对象，不得输出 traceback。调用方至少检查：

```text
ok
returncode
operation
phase
code        （标准错误码，如 VALIDATION_ERROR / NATIVE_SHAPE_UNSUPPORTED / bridge_timeout；全集与可重试语义见 [错误码契约](../contracts/error-codes.md)）
data
error
partial
transport   （可选：native_18066 / native_worker / http_webapi）
source      （可选：错误来源）
retryable   （可选：bool）
```

实现：`vision_cli/envelope.py -> emit_json()` / `run_command()`。

## 4. 退出码

| 类别 | 码 | phase | 含义 |
|---|---:|---|---|
| `CheckFailed` | 1 | check | 命令运行正常，但检查目标不满足 |
| `UsageError` | 2 | parse | 参数、工程名或计划格式错误 |
| `ConflictError` | 3 | conflict | 工程被宿主占用或发生外部修改 |
| `ValidationError` | 4 | validation | XML、资源、Schema、读回或快照校验失败 |
| `RuntimeFailure` | 5 | runtime | 原生内核、WebApi、宿主、文件系统或 OS 失败 |
| 中断 | 130 | cancelled | 用户中断 |

定义：`vision_cli/errors.py`。

## 5. 读取、预览、落盘、在线写入与分层生效回执

### 只读命令

例如：

```text
doctor
project list/info/validate/resources/diff
workspace plan/verify/status
comp list/info/get
tool list/info
route list/check
host status/state/verify/logs
attr list/info/get
snap
diagnose
```

这些命令不应修改工程 XML。

### 离线修改命令与分层生效标识

默认是预览/内存修改（不写盘）：

```powershell
python -m vision_cli comp set demo "组件-3.属性=值" --json
```

真正写盘必须显式：

```powershell
python -m vision_cli comp set demo "组件-3.属性=值" --apply --json
```

所有修改命令的 `data` 默认附带分层生效字段，调用方不得只看 `ok=true`，而必须核对 `applied` 与 `effect_tier`：

- `effect_tier="previewed"`（`applied=false`, `persisted_to_disk=false`）：仅预览，同时附带 `holders` 提示当前是否有持有进程。
- `effect_tier="applied_to_disk"`（`applied=true`, `persisted_to_disk=true`）：已严格写盘、重读并复检通过。
- `effect_tier="applied_to_host_runtime"`（`persisted_to_xml=false`）：`attr set` 已通过 WebApi 写入宿主内存并读回一致，但未写回 XML。
- `effect_tier="applied_to_host_runtime_queued_persist"`（`persist_queued=true`）：`attr set --persist` 已写入宿主内存并排入待持久化计划，将在 `host stop` 时自动落盘。

`workspace create` 同样默认 preview，仅 `create --apply` 才从 split 源或 inventory 物化；同内容幂等保留，不同内容拒绝覆盖。`workspace verify/status` 是只读检查，其 `applied=false` 表示本次未写入，不代表工作区从未创建。具体字段、核心接口与无 Hub / host activate 边界见 [workspace.md](workspace.md)。

`effect_tier` / `applied` 到写入结论（`Unchanged`/`Verified`/`Rejected`/`Mismatch`/`Unknown`）的完整映射、铁律与待改造项见 [写入语义契约](../contracts/write-semantics.md)；逐用例证据见 [验收台账](../acceptance/README.md)。

```json
"data": {
  "applied": true
}
```

`ok=true` 但 `applied=false` 只表示预览校验通过，不表示磁盘已改变。

### 在线运行时写入

```powershell
python -m vision_cli attr set "组件.属性=值" --strict --json
```

这是 WebApi 写入，不使用离线 `--apply`。它要求：

```text
Schema 预检
→ set-attributes
→ 服务端 OK
→ get-attributes 读回
→ 值比较
```

## 6. 被动运行时采样报告

`attr sample` 只读且不接管宿主生命周期。位置参数接受任意 `组件.属性`；`--sync-counter` 可显式指定同步计数器，显式配置优先于自动发现。未指定同步参数时，CLI 优先寻找图像源/相机组件自己的帧计数器，排除 `检测结果综合-*` 等结果聚合计数器；只有找不到图像源计数器时才降级为轮询观察。`--warmup-frames` 的行只进入 `discarded_frames`，不会参与统计。

数值属性的 `summary.numeric[key]` 保留 `count/min/max/mean/sd`，并新增近似最近秩算法的 `p95`；非数值属性仍使用 `summary.categorical[key]` 统计频次。同步计数器可产生 `counter_gap`、`counter_reset` 和 `synchronization` 质量信息。没有可用同步计数器时，结果必须标记为轮询观察，不能宣称一帧一条。

`--save-report` 写完整 JSON 证据，`--save-csv` 写保留帧宽表，`--report-dir` 同时生成两者。保存文件的完整逐帧数据不受 `--compact` 影响；`--compact` 只影响 stdout 的 `data`。

## 7. 兼容规则

- 中文输出必须保持 UTF-8；重定向输出由 `configure_streams()` 处理。
- JSON 字段新增应向后兼容；不要随意改名或改变已有字段类型。
- 文本输出只用于人工阅读，Harness 必须消费 JSON。
- 新命令必须定义稳定的 `operation`、`phase` 和 `data` 结构。
- 外部 WebApi 的错误不得被包装成成功的空数据。
