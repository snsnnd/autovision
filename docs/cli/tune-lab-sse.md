# Tune Lab SSE 实时进度客户端（`tools/tune_lab_sse.py`）

`tools/tune_lab_sse.py` 是一个独立、仅依赖 Python 标准库（Tkinter）的轻量实时客户端，用于观察 `vision_cli daemon` 的事件流（SSE），并可对正在执行的请求发送 Pause / Resume / Cancel。它**只调用 daemon HTTP API**，不导入、不修改 `vision_cli/**`，也不触碰 `bin_win64`。

适用场景：`algo live-tune --progress`、`daemon exec ... --progress` 等通过 daemon 执行并产生 `request_id` 的长任务。CLI 本身只把进度写到 stderr；Tune Lab 用独立窗口展示同一事件流，并提供控制按钮。

## 1. 快速使用

```powershell
# 列出 daemon 活动请求、TTL 内已完成请求、最近一次 --progress 请求与事件流能力
python tools/tune_lab_sse.py --list

# 自动读取 <state_dir>/daemon/vcli_daemon.json，打开 GUI 并选择请求
python tools/tune_lab_sse.py --state-dir .state

# 已知 request_id 时直接连接
python tools/tune_lab_sse.py --request-id 9f2c1d4e-...

# 显式指定 daemon（跳过元数据发现）
python tools/tune_lab_sse.py --base http://127.0.0.1:62688 --token <TOKEN> --request-id <ID>

# 无窗口自检：验证配置、SSE URL、control URL 的构造
python tools/tune_lab_sse.py --headless-check --request-id demo
```

参数：

| 参数 | 说明 |
|---|---|
| `--state-dir` | 状态目录；默认 `$VISION_STATE_DIR`，否则仓库根目录 `.state` |
| `--base` | daemon 基地址，例如 `http://127.0.0.1:62688`；可省略 `http://` |
| `--token` | `X-VCLI-Token`；省略时从 daemon 元数据读取 |
| `--request-id` | 要订阅的请求 id；省略时 GUI 从 `/v1/status` 与 `last_request.json` 发现请求供选择 |
| `--list` | 请求 `/v1/status`，以 JSON 输出 `active_requests`、`recent_requests`、`last_request`、合并后的 `requests`、`suggested_request` 与 `event_stream` 能力后退出 |
| `--headless-check` | 不打开窗口，校验配置并输出构造好的 URL（token 已脱敏）后退出 |

`--headless-check` 示例输出（`sse_url` 中的 token 被替换为 `***`）：

```json
{
  "actions": ["pause", "resume", "cancel"],
  "base": "http://127.0.0.1:62688",
  "control_url": "http://127.0.0.1:62688/v1/control",
  "daemon_meta": {"found": true, "host": "127.0.0.1", "pid": 4260, "port": 62688},
  "ok": true,
  "request_id": "demo",
  "request_id_placeholder": false,
  "sse_url": "http://127.0.0.1:62688/v1/events?request_id=demo&token=***&after_seq=0",
  "token_present": true
}
```

## 2. daemon 元数据发现

daemon 启动时写入 `<state_dir>/daemon/vcli_daemon.json`：

```json
{"pid": 4260, "host": "127.0.0.1", "port": 62688, "token": "..."}
```

未显式传 `--base` / `--token` 时：

1. 读取上述文件；
2. 用 `host` + `port` 构造 `http://host:port`（缺省 host 为 `127.0.0.1`）；
3. 用文件中的 `token` 作为 `X-VCLI-Token`。

任一步缺失都会输出明确错误（GUI 模式退出码 2；`--headless-check` / `--list` 输出 `ok=false` JSON 并以 1 退出）。token 不会出现在 `--list` / `--headless-check` 输出中。

## 3. GUI 行为

- **请求选择**：未传 `--request-id` 时，启动后请求 `/v1/status` 并读取 `<state_dir>/daemon/last_request.json`，把 `active_requests + recent_requests`（去重，active 优先）填入可编辑下拉框；不会自动连接，由用户选择后点击 **Connect**（也可手动输入 id）。
- **无活动请求**：若存在 `last_request.request_id`，下拉框会默认填入该 id（用户点击 Connect 即可查看最近一次 `--progress` 请求，即使它已结束但仍在 TTL 内）；同时提示可启动新的带进度任务，例如 `python -m vision_cli algo live-tune ... --progress`。
- **实时日志**：每行包含事件时间（事件 `ts` 转换到本地时区）、事件类型、`seq` 与内容；`progress`/`log` 优先显示 `data.line`，其他事件显示紧凑 JSON。
- **状态栏**：显示当前 request id 以及 `connecting` / `connected | seq N` / `reconnecting` / `done | ok=...` / `error`。
- **控制按钮**：Pause / Resume / Cancel 在连接后可用；请求进行中时禁用，避免重复提交。收到 `done` 后禁用。
- **线程模型**：SSE 读取、`/v1/status` 与 `/v1/control` 都在后台线程执行，通过 `queue.Queue` 回到 Tk 主线程消费（`root.after`），网络等待不会冻结窗口。
- **关闭窗口**：设置停止事件并退出；后台线程为 daemon 线程，不会阻止进程结束。

## 4. SSE 订阅与重连语义

客户端使用：

```text
GET /v1/events?request_id=<id>&after_seq=<n>
X-VCLI-Token: <token>
Accept: text/event-stream
```

每帧为：

```json
{"request_id":"...","seq":3,"event":"progress","data":{"line":"candidate 1/8 c001"},"ts":"2026-12-09T10:00:00.123+00:00"}
```

- 事件类型：`start|progress|log|metric|state|result|error|done`。
- 心跳注释 `: ping`（以及任何 `:` 开头的行）被解析器忽略，不进入日志。
- 多行 `data:` 字段按 SSE 规范以换行拼接后再做 JSON 解析；非法 JSON 帧被丢弃。
- 收到 `done` 即视为终止，停止重连并禁用控制按钮（daemon 通常还会保留约 5 分钟 backlog 供迟到客户端回放）。
- **订阅已完成请求（TTL 内）**：`/v1/status.recent_requests` 列出的已完成请求仍可通过 `GET /v1/events?request_id=...` 一次性回放 backlog（含终态 `done`）。因此无需在任务启动瞬间抢占 id，`last_request.json` 或 `--list` 中发现的近期 id 都可直接 Connect。
- 断线或流意外结束：约 1 秒后重连，并携带最后一次成功事件的 `seq` 作为 `after_seq`，避免重复展示已收到的事件。
- 检测到 `seq` 跳号：先按 `after_seq` 重连尝试补放，最多两次；若 daemon 的环形缓冲已淘汰缺口事件，则接受跳号继续显示，不会陷入死循环。
- 未知/过期 request id 会得到 HTTP 404：客户端短暂重试（最多 5 次，便于等待 RPC 注册 request id），仍失败则提示使用 `--list` 查找活动请求。
- 401 表示 token 错误，直接停止并提示检查 `--token` / 元数据。

旧版 daemon 若没有 `after_seq` 支持，会忽略该查询参数；客户端仍会按 `seq` 去重。

## 5. 控制接口与降级

```text
POST /v1/control
Content-Type: application/json
X-VCLI-Token: <token>

{"request_id":"<id>","action":"pause"|"resume"|"cancel"}
```

- 成功：日志显示 `control <action> ok`，按钮恢复可用。
- **HTTP 404**：视为 daemon 不支持 `/v1/control`（旧版本），记录一次提示后永久禁用三个按钮；SSE 观察功能不受影响。
- 其他 HTTP / 网络错误：记录失败原因并恢复按钮，可手动重试。
- action 与 request id 在发请求前本地校验；非法值不会触达网络。
- 注意：404 也可能来自“请求已不存在”。本工具按“控制能力不可用”处理，最安全的降级是停止发送控制请求。

## 6. 兼容性与已知限制

- **没有活动请求**：`--list` 的 `active_requests` 可能为空，但 `recent_requests` 仍可能列出 TTL 内已完成请求，`last_request` 也可能给出最近一次 `--progress` 启动的 id。若旧 daemon 没有 `active_requests` / `recent_requests` 字段，对应 `*_supported=false`，需要手动输入 request id。
- **过期提示**：`last_request.json` 只是尽力而为的发现提示，可能因进程崩溃而过期；若请求已超出事件总线 TTL，Connect 会在短暂重试后得到 404 并提示用 `--list` 查找当前可用的 id。
- **旧 daemon**：`/v1/status` 可能没有 `event_stream` / `event_stream_version` / `active_requests` / `recent_requests`；`/v1/control` 可能返回 404。工具按上述规则降级，不会因为缺少字段而崩溃。
- **token**：Tk 客户端使用请求头而不是 URL query；`sse_url(..., token=...)` 的 query token 形式仅为兼容浏览器 `EventSource` 和测试保留。
- **UI 线程**：所有 Tk 调用只在主线程执行；后台线程只写入队列。
- **无 Tk 环境**：`--list` 与 `--headless-check` 不导入 Tkinter；GUI 模式在无法打开窗口时以退出码 2 结束。

## 7. 测试

```powershell
python -m unittest discover -s tests -p "test_tune_lab_sse.py" -v
python -m unittest discover -s tests -p "test_daemon_events.py" -v
```

测试覆盖元数据加载、URL/token/`after_seq` 构造、SSE 解析（心跳、多行 data、`done`、分块/不完整行）、控制请求 payload/header/404 降级，以及 `--headless-check` / `--list` 的 JSON 输出。测试全部使用临时目录和本地假 daemon，不要求 Tk 窗口。
