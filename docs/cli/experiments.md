# 实验管理、漂移与迁移分析、生产反馈

本页描述 L5 实验闭环的底层模块。它们目前**只有 Python 模块 API，没有 CLI 子命令**（命令接线由后续任务完成）。所有能力都遵守两条硬边界：

- **不推荐下一次实验**：不输出“下一步该调哪个参数/取值”。只给事实性 verdict、统计量、告警与触发信号。
- **不改生产**：不启停宿主、不写工程 XML、不修改运行中的参数。唯一落盘位置是 `<state_dir>/experiments/`（生产反馈的 `enqueue` 回调也只是提交 daemon job 描述，由调用方显式启用）。

## 1. 存储布局与通用约束

```text
<state_dir>/experiments/
    studies/<study_id>.json
    trials/<study_id>/<trial_id>.json
    triggers/<trigger_id>.json
```

- JSON 通过临时文件 + `os.replace` 原子写入，读取端不会把损坏的 JSON 当作空记录覆盖。
- ID 必须是单一安全路径段：`^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`；拒绝空值、`.`、`..`、`/`、`\`、NUL、绝对路径。显式传入空字符串同样报错（只有 `None` 表示自动生成）。
- 列表读取按 `(created_at, id)` 确定性排序；单条损坏记录进入 `skipped`，不会让整个列表失败。
- `update_*` 对损坏记录抛结构化 `ValidationError`，绝不覆盖。
- 终态 study（`completed` / `abandoned` / `archived`）默认拒绝新增 trial，可用 `allow_terminal_study=True` 显式放宽。

### Study 字段

`id`、`name`、`task`（目标/任务描述）、`project`、`algorithm`、`dataset_fingerprint`、`environment_fingerprint`、`code_fingerprint`、`budget`、`status`、`tags`、`notes`、`created_at`、`updated_at`。

- fingerprint 接受**任意不透明字符串**（调用方可直接传入 `experiment_data` 计算出的指纹）；非字符串会按排序 JSON 确定性地序列化。
- `budget` 归一化为 `{"max_trials": int|null, "max_seconds": float|null, ...}`，兼容 `max_time_s` / `max_time_seconds` 别名。
- `status` 可选 `active` / `paused` / `completed` / `abandoned` / `archived`。

### Trial 字段

`id`、`study_id`、`run_id`（关联既有 `tune_run_store` run id）、`params`、`objective`、`status`、`result`、`parent_id`、`derived_from`、`artifacts`、`created_at`、`updated_at`、`started_at`、`finished_at`。

- `status` 可选 `planned` / `running` / `succeeded` / `failed` / `aborted`。
- `running` 首次进入时补 `started_at`；进入终态时补 `finished_at`。
- `link_tune_run()` 只保存 run id，不复制/解析 `tune_runs` 的 JSON 布局。

### 实验管理 API（`vision_cli.experiment_store`）

```python
from vision_cli import experiment_store as xs

study = xs.create_study(
    state_dir, name="阈值实验", project="demo", algorithm="斑点分析工具",
    dataset_fingerprint="ds-abc", budget={"max_trials": 20},
)
xs.update_study(state_dir, study["id"], status="completed", notes="done")
xs.read_study(state_dir, study["id"])
xs.list_studies(state_dir, status="active", project="demo", limit=20)

trial = xs.add_trial(state_dir, study["id"], params={"阈值": "10"},
                     objective={"metric": "分数", "goal": "minimize"},
                     parent_id=None, derived_from="baseline-run")
xs.link_tune_run(state_dir, study["id"], "20260101_000000_isolated-tune_abcd",
                 trial_id=trial["id"], status="succeeded")
xs.find_trial_by_run(state_dir, "20260101_000000_isolated-tune_abcd")
xs.list_trials(state_dir, study["id"])
xs.lineage_summary(state_dir, study["id"])
```

`lineage_summary()` 返回：`trial_count`、`root_count`、`max_depth`、`roots`、`status_counts`、`children`、`nodes`（含 depth/children）、`dangling_parents`（父 trial 不存在）、`cycles`（父链成环）、`derived_from`。它只陈述结构事实，不推断哪条支线更好。

### 保留/清理 API

```python
xs.sweep_studies(state_dir, older_than_days=30, keep=0, apply=False)
```

- 默认**预览**；`apply=True` 才删除。
- 仅删除终态 study（及其 `trials/<study_id>/`）；`active` / `paused` 永远受保护。
- `keep=N` 保护最近 N 个终态候选；损坏记录不删除并进入 `skipped`。
- 返回 `effect_tier` 为 `previewed` 或 `applied_to_disk`。

## 2. 漂移检测（`vision_cli.drift`）

输入是普通样本记录（典型来自 `buffer_store.RingBufferStore`），字段按需读取：

- `status`（`ok` / `ng` / `unknown`，兼容 bool 与中文 OK/NG 词表，复用 `buffer_store.normalize_status`）；
- `metrics`（或 `attrs`）中的数值指标；
- `captured_at` / `captured_iso` / `timestamp` / `created_at`；
- 可选图像元数据：`image_path`、`image_bytes`、`image_sha256`、`image_size=[w,h,bpp]`、`width`/`height`。

```python
from vision_cli import drift

profile = drift.profile_records(records)
baseline = drift.build_baseline(baseline_records, name="golden-window")
report = drift.compare_window(
    baseline,
    recent_records,
    min_baseline_samples=30,
    min_recent_samples=30,
)
```

`build_baseline()` 保存：样本数、OK/NG/unknown 计数与 NG 率（分母为 OK+NG）、每个数值指标的 `count/mean/std/min/max/p95` 与分位直方图、图像元数据摘要、采集时间范围。

`compare_window()` 计算：

- NG 率增量 `recent - baseline`；
- 每个指标 `mean/std/p95` 的绝对增量、标准化均值效应、p95 相对变化；
- 基于基线分位直方图的 **PSI**（仅标准库，无需 scipy）；
- 样本量充分性。

### Verdict 语义

| verdict | 含义 |
|---|---|
| `stable` | 所有信号均未达到 watch 阈值 |
| `watch` | 至少一个信号达到 watch、但未达到 drift |
| `drift` | 至少一个信号达到 drift（NG 率、指标均值/p95 或 PSI） |
| `insufficient_data` | 基线或近期窗口样本量不足，即使观察到信号也不宣称 drift |

默认阈值（均可通过 `compare_window` 参数覆盖）：

| 信号 | watch | drift |
|---|---|---|
| NG 率增量 | 0.03 | 0.08 |
| 指标均值效应（`|Δmean| / max(baseline std, |baseline mean|)`） | 0.5 | 1.0 |
| p95 相对变化 | 0.10 | 0.25 |
| PSI | 0.10 | 0.25 |

`reasons` 为事实性字符串（例如 `ng_rate_delta=0.150 ... >= drift threshold`、`metric=分数 psi=0.42 >= drift threshold`、`recent_samples=12 < min_recent_samples=30`）。`retune_suggested` 仅在 verdict 为 `drift` 时为 `true`，它只是触发信号，不包含参数建议。

## 3. 沙箱/隔离 vs 在线迁移分析（`vision_cli.transfer`）

只读比较两个 `tune_run_store` 运行记录（前者通常 `kind="isolated-tune"`，后者 `kind="live-tune"`）。候选按参数映射匹配；无参数时回退到 `candidate_id`（并在 warnings 中说明）。

```python
from vision_cli import transfer

report = transfer.analyze_transfer(
    state_dir,
    sandbox_run_id="20260101_000000_isolated-tune_abcd",
    live_run_id="20260102_000000_live-tune_efgh",
    min_pairs=3,
    tolerance=0.10,
)
```

输出：重叠候选数/比例、逐候选 `sandbox_score/live_score/delta/abs_error/relative_error`、Pearson 相关、Spearman 秩一致度、成对一致性、MAE、RMSE、平均误差、平均相对误差、`relative_bias`，以及 warnings（低重叠、低相关、低秩一致度、kind/component/objective 不一致、按 candidate_id 回退等）。

### Verdict 语义

默认 `score_direction="lower_better"`（与 `algo` 调参“分数越低越好”一致，包括 `goal=maximize` 在内部已转为负分）：

| verdict | 含义 |
|---|---|
| `consistent` | 重叠对足够，且相对偏差在 `tolerance` 内 |
| `overestimates_live` | 沙箱分数系统性**优于**在线分数（乐观） |
| `underestimates_live` | 沙箱分数系统性**差于**在线分数（悲观） |
| `insufficient_data` | 重叠候选数 `< min_pairs` |

`score_direction="higher_better"` 会反转“优于”的方向判断。模块只给事实性 warnings，不给出“下一次在沙箱里试哪个参数”。

## 4. 生产反馈触发（`vision_cli.production_feedback`）

```python
from vision_cli import production_feedback as pf

result = pf.evaluate(
    state_dir,
    project="demo",
    records=recent_buffer_records,
    baseline=baseline,                 # 可选
    drift_report=drift_report,         # 可选；优先于 baseline
    drift_verdict="drift",             # 可选；仅给 verdict 时使用
    study_id=None,
    ng_rate_threshold=0.05,
    min_samples=20,
    min_new_ng=1,
    allow_enqueue=False,               # 默认 False：只记录
    enqueue=None,                      # 显式启用后才允许的回调
    now=None,
)
```

### 触发条件

| kind | 条件 |
|---|---|
| `retune_trigger` | 自上次 retune 触发以来的**新增**样本中：`ng_count >= max(1, min_new_ng)`、`sample_count >= min_samples`、`ng_rate >= ng_rate_threshold` |
| `dataset_refresh_trigger` | 漂移输入 verdict 为 `drift`（漂移输入来自 `drift_report` / `drift_verdict` / `baseline` 与新增窗口比较） |

漂移输入优先级：`drift_report` → `drift_verdict` → `baseline`（用 `drift.compare_window` 与自上次 dataset 触发以来的窗口比较）→ 无。

### 记录与幂等

- 触发记录写入 `experiments/triggers/<trigger_id>.json`，包含 `kind/status/project/study_id/dedupe_key/summary/payload/job/enqueue_result/created_at`。
- 去重键内嵌“最新 NG 样本标记”（`capture_id` / `inspection_id` / `image_sha256` / `source_path` / 稳定 JSON 哈希回退）：
  - 没有新 NG 样本时不会重复写入，也不会重复 enqueue；
  - 新 NG 样本会生成新的去重键，允许新触发；
  - dataset refresh 的去重键还包含 drift verdict/统计量的稳定哈希。
- 重复评估返回已存在的记录，并带 `duplicate=true`（该标记不落盘）。
- `since` 中的时间来自上次触发 payload 的 `window_end_epoch`；无时间戳的新样本不会被误认为“新样本”，会计入 `window.missing_new_timestamps`。

### 安全默认：record-only 与显式 enqueue

- 默认 `allow_enqueue=False`：只写触发记录，`result.record_only=true`，`enqueue_enabled=false`。
- 只有调用方同时传入 `enqueue` 回调且 `allow_enqueue=True` 时，才会对**新建**的 `retune_trigger` 调用一次回调；重复触发不会再次提交。
- 回调接收事实性 job 描述：

  ```json
  {
    "type": "retune",
    "project": "demo",
    "study_id": null,
    "trigger_id": "trigger_...",
    "dedupe_key": "demo|retune_trigger|ng:...",
    "reason": "ng_rate_threshold",
    "ng_rate": 0.2,
    "ng_count": 4,
    "sample_count": 20
  }
  ```

  回调的契约是把它提交到 daemon `/v1/jobs`；本模块不生成 argv、不猜参数、不启动宿主。回调异常会被捕获，触发记录状态变为 `enqueue_failed`，不会丢失记录；成功则状态为 `enqueued`。
- `allow_enqueue=True` 但未提供 `enqueue` 回调会抛 `UsageError`。

## 5. 安全边界汇总

- 所有模块只操作 `<state_dir>/experiments/`；不触碰 `bin_win64`、工程 XML、宿主或运行中参数。
- 原子写入 + 路径安全 ID + 损坏记录不覆盖。
- 保留清理默认预览，且永不删除 `active` / `paused` study。
- 输出不包含“下一个参数/下一次实验”的建议；仅 `retune_suggested` 作为事实性触发位。
- 生产反馈默认 record-only；enqueue 必须由调用方显式开启。

## 6. 测试

- `tests/test_experiment_store.py`：study/trial CRUD、路径安全、损坏记录不覆盖、确定性列表、lineage（深度/悬挂父节点/环）、trigger 去重与更新、保留清理保护 active。
- `tests/test_drift.py`：profiling/图像元数据、stable/watch/drift/insufficient_data、NG 率与指标/PSI 驱动、JSON 可序列化、零方差事实报告。
- `tests/test_transfer.py`：一致/乐观/悲观/方向反转/数据不足、部分重叠、candidate_id 回退、kind/component/objective warnings、缺失 report 的结构化错误。
- `tests/test_production_feedback.py`：retune 触发与新增 NG 幂等、dataset refresh 幂等、baseline 漂移输入、record-only 默认、显式 enqueue 与失败回退、缺失时间戳、校验错误、无推荐字段。

## 7. CLI

```powershell
# study / trial / lineage
python -m vision_cli experiment study create --name tune-2026 --project Demo `
  --algorithm 斑点分析工具 --dataset-fingerprint <ds> --tag baseline --json
python -m vision_cli experiment study list --project Demo --json
python -m vision_cli experiment trial add <study_id> --run-id <tune_run_id> --status succeeded --json
python -m vision_cli experiment trial link <study_id> <tune_run_id> --trial-id <trial_id> --json
python -m vision_cli experiment lineage <study_id> --json

# decision / drift / transfer
python -m vision_cli experiment decision <run_id> --baseline-run <baseline_run_id> --json
python -m vision_cli experiment drift --baseline baseline.json --recent records.json --json
python -m vision_cli experiment transfer <isolated_run_id> <live_run_id> --json

# production feedback (record-only by default)
python -m vision_cli experiment trigger evaluate --project Demo --from-buffer Demo `
  --baseline baseline.json --min-samples 20 --json
python -m vision_cli experiment trigger list --project Demo --json
```

`experiment decision` 只复用 tune run 与报告结论；`trigger evaluate --from-buffer` 直接读取 ring buffer，不需要先导出 records。默认只记录触发，不生成 argv、不启动宿主、不推荐具体下一步实验。

## 8. 后续集成（非本任务范围）

- `state gc` 可调用 `sweep_studies()` 统一清理终态 study；目前该函数自带 `apply` 语义。
- daemon 侧可提供一个 `enqueue` 适配器：把 job 描述映射为 `POST /v1/jobs`，仍由调用方显式传入 `allow_enqueue=True`。
