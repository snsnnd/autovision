# CLI 性能测量与缓存

本文说明如何用 `vision_cli` 自带的使用记录（history）与图像预检缓存量化性能，以及不同场景下应该测量什么。所有度量都只读或本地派生化，不改变运行/写入安全边界。

## 1. 先确定测什么

| 场景 | 关注指标 | 从哪里取 |
|---|---|---|
| 冷启动 vs 常驻 daemon | 同一命令的 `duration_ms`、`dispatch` | `history list --json` / `history stats --json` |
| 输出体积 / Token 成本 | `output_bytes` 总量与分位 | `history stats --json` 的 `total_output_bytes`、`operations[]` |
| 候选吞吐（调参/bench） | `total_candidate_ms`、`mean_candidate_ms`、`best_candidate_ms`、逐 case 耗时 | `algo auto-tune` / `algo bench` 返回的 `metrics` 与运行记录 |
| 数据集预检 | 首次 vs 二次 `dataset.cache.hits/misses` 与整体 `duration_ms` | `dataset.cache`、`history stats` |
| 工作区物化 | `workspace create` 的 `duration_ms` / `output_bytes` | `history stats` 中对应 `workspace.*` 操作 |

测量时固定输入（同一工程、同一图像集、同一参数空间），并至少跑两轮：第一轮包含冷启动与冷缓存，第二轮体现 daemon 复用与哈希缓存命中。

## 2. 冷启动 vs daemon 复用

- **冷启动**：确保没有常驻 daemon，并抑制自动路由：
  ```powershell
  $env:VCLI_NO_AUTO_DAEMON = "1"
  python -m vision_cli project list --json
  ```
- **复用 daemon**：先 `python -m vision_cli daemon start`，后续命令在 daemon 已连接时自动经 `daemon.exec` 派发（也可显式 `--via-daemon`；单次强制本地用 `--local`）。
- 每条 history 事件都带 `dispatch`（如 `local` / `daemon_rpc`）与 `duration_ms`。用 `history list --json` 按 `dispatch` 对照，或用 `history stats --since-hours` 只看最近一段时间的稳定状态。

> 注意：daemon 复用会消除进程启动与原生库初始化成本，但不会消除真实算法/IO 成本；不要把热态数字当作冷启动承诺。

## 3. `history stats` 的耗时与输出指标

```powershell
python -m vision_cli history stats --json
python -m vision_cli history stats --since-hours 24 --top 20 --json
```

原有字段保持不变（`history_file/total_events/ok_count/error_count/mutating_count/total_duration_ms/total_output_bytes/recent_projects/top_ops`）。默认只返回 `top_ops[]`（前 `--top` 个操作）；完整 `operations[]` 用 `--all-operations` 显式开启，避免默认输出过大。

- `top_ops[]`：前 `--top` 个操作，保留原有 `op/count/errors/avg_ms/total_bytes`，并附加性能字段。
- `operations[]`：**全部**操作（不只是 top N）的逐操作性能画像，按 `count` 降序、再按 `op` 升序；仅 `--all-operations` 时返回。

每个操作行新增字段：

| 字段 | 含义 |
|---|---|
| `count` | 该 `op` 的事件数 |
| `errors` | `ok=false` 的事件数 |
| `mutating` | 被判定为实际变更（落盘/写参/运行态写入）的事件数 |
| `total_ms` | 累积耗时（毫秒） |
| `mean_ms` | 平均耗时；与旧字段 `avg_ms` 相同 |
| `p50_ms` | 耗时中位数（线性插值） |
| `p95_ms` | 耗时的 95 分位（线性插值；小样本下接近最大值） |
| `total_bytes` | 累积输出字节 |
| `mean_bytes` | 平均输出字节 |
| `p95_bytes` | 输出字节的 95 分位 |

输出字节取自 CLI 实际写出的信封：pretty JSON、`--min-json` 紧凑 JSON 或纯文本分别计数，因此能直接反映“同一条命令用 `--min-json`/`--compact`/`--names-only` 后省下的体积”。Token 成本可粗略按 `output_bytes / 3~4`（混合中英文）估算，准确值请以实际模型 tokenizer 为准。

示例（截取）：

```json
{
  "total_events": 12,
  "ok_count": 10,
  "error_count": 2,
  "mutating_count": 3,
  "total_duration_ms": 1234.5,
  "total_output_bytes": 48000,
  "top_ops": [
    {
      "op": "algo.bench",
      "count": 4,
      "errors": 0,
      "avg_ms": 120.5,
      "total_bytes": 8000,
      "mutating": 0,
      "total_ms": 482.0,
      "mean_ms": 120.5,
      "p50_ms": 110.0,
      "p95_ms": 180.0,
      "mean_bytes": 2000.0,
      "p95_bytes": 3000.0
    }
  ],
  "operations": ["... 同上结构，包含全部操作 ..."]
}
```

空历史（或时间窗内无事件）返回零值计数、`total_duration_ms=0.0`、空 `recent_projects/top_ops/operations`，不会报错。

## 4. 图像数据集预检缓存

`algo bench` 与 `algo auto-tune` 在启动 warm session 之前会对图像做 Pillow 解码 + SHA-256 预检。缓存位置：

```text
<state_dir>/cache/image_hash_cache.json
```

- 键：解析后的绝对路径；值：`size`、`mtime_ns`、`sample_sha256`、`sha256`、`width`、`height`、`format`、`ok`、`error`。
- `sample_sha256` 是首尾各 4KB（小文件为全文）的采样哈希，用于识别“同大小、同 mtime 但内容被替换”的极端情况；只有 `size`、`mtime_ns` 与采样哈希同时匹配才复用。
- 写入为临时文件 + 原子替换；缓存缺失、损坏或不可写都不会中断预检（会被忽略/重建）。
- 返回的 `dataset.cache` 提供 `enabled/file/hits/misses`，可直接判断本轮是否真正省掉了哈希。

冷/热对比：

```powershell
# 冷缓存：本次不读也不写缓存
$env:VCLI_DISABLE_IMAGE_CACHE = "1"
python -m vision_cli algo bench "斑点分析工具" --image .\dataset --sweep "二值化下限值=80,120" --no-run-record --json

# 热缓存：删除环境变量后重复同一命令
Remove-Item Env:VCLI_DISABLE_IMAGE_CACHE
python -m vision_cli algo bench "斑点分析工具" --image .\dataset --sweep "二值化下限值=80,120" --no-run-record --json
```

需要彻底清空缓存时，直接删除 `<state_dir>/cache/image_hash_cache.json`；它是可重建的派生数据。

## 5. 调参与 bench 吞吐

`algo auto-tune` 的 `metrics` 已包含：

```text
candidates / valid / best_score / best_params
total_candidate_ms / mean_candidate_ms / best_candidate_ms
```

`algo bench` 的 `metrics` 包含 `cases/ok/failed/total_case_ms/mean_case_ms/case_durations_ms`。结合 `--no-run-record` 做纯测量，或保留运行记录（`<state_dir>/tune_runs/<run_id>/report.json`）对比多轮趋势。候选吞吐 = `candidates / (total_candidate_ms / 1000)`，注意同时记录 `execution_mode`（`native_session` / `native_one_shot` / `unavailable`）和图像数量，否则不同轮次不可比。

## 6. 工作区物化

`workspace plan` 只做计划，不复制文件；`workspace create` 才会实际物化。CLI 会把每次命令的 `duration_ms` 与 `output_bytes` 写入 history，因此可直接比较不同依赖集合/缓存状态下 `workspace.create` 的成本，并用 `history stats --since-hours` 观察长期趋势。清理工作区前先确认对应 `workspace verify`/`state gc` 策略，避免把测量数据误删。

## 7. 建议流程

1. 固定输入与参数，记录 CLI/工程版本。
2. 冷启动 + 冷缓存跑一轮；再 daemon 复用 + 热缓存跑一轮。
3. 用 `history stats --json` 比较 `dispatch`、`duration_ms` 分位与 `output_bytes`。
4. 调参/bench 额外记录 `metrics` 与 `execution_mode`。
5. 任何优化结论都应附带“冷/热、缓存开关、样本数”，避免把缓存命中当成算法提速。
