# 搜索空间与搜索策略（L5 基础）

本页描述 **库层** 的调参基础能力，命令层尚未新增开关：

- `vision_cli/search_space.py`：类型化 / 条件化参数空间、网格展开、采样、校验、指纹。
- `vision_cli/search_strategies.py`：grid / random / coordinate / TPE（可选 log 空间）/ GP / evolution 建议器，早停与多保真度计划。

两个模块都不访问宿主、不读写工程、不依赖第三方库（无 numpy/scipy），可作为 auto-tune / live-tune 的下一步候选生成器。所有参数值统一返回字符串，便于沿用现有 CLI 契约。

```powershell
python -m unittest discover -s tests -p "test_search_space.py" -v
python -m unittest discover -s tests -p "test_search_strategies.py" -v
```

## 1. 参数空间 schema

### 1.1 兼容旧格式

旧参数的 `{param: [values...]}` 映射仍然可用，会被归一化为 categorical：

```json
{"mode": ["basic", "advanced"], "threshold": ["0", "5", "10"]}
```

空字符串会被过滤，重复值按首次出现顺序去重，参数名按字典序排序以保证网格与指纹稳定。

### 1.2 类型化 schema

```json
{
  "params": {
    "mode": {"type": "categorical", "values": ["basic", "advanced"]},
    "threshold": {
      "type": "int",
      "min": 0,
      "max": 10,
      "step": 5,
      "when": {"param": "mode", "op": "==", "value": "advanced"}
    },
    "gain": {"type": "float", "min": 0.0, "max": 1.0, "step": 0.1},
    "blur": {"type": "float", "min": 0.0, "max": 3.0},
    "lr": {"type": "float", "min": 0.0001, "max": 1.0, "points": 5, "log_scale": true},
    "enabled": {"type": "bool", "default": true}
  },
  "conditions": [
    {
      "name": "advanced_needs_threshold",
      "when": {
        "any": [
          {"param": "mode", "op": "==", "value": "basic"},
          {"param": "threshold", "op": ">=", "value": 5}
        ]
      }
    }
  ]
}
```

| 字段 | 说明 |
|---|---|
| `type` | `categorical` / `bool` / `int` / `float`；省略时按 `values` 或 `min/max` 推断 |
| `values` | 离散候选值；categorical/bool 必填，数值类型可与 `min/max` 二选一 |
| `min` / `max` / `step` | 数值范围；int 默认 `step=1`，float 省略 `step` 表示连续区间 |
| `points` / `grid_points` | 仅数值参数，且与 `step` 互斥：在 `min/max` 上取 N 个含端点的均匀值；int 四舍五入、float 规范化格式，结果直接写入 `values`，因此可网格展开。`grid_points` 是别名，两者同时给出时必须一致 |
| `log_scale` | 仅数值参数的建模提示（`true`/`false`/"auto"）。TPE/GP 在正数范围跨度 ≥ 100x 时默认使用 log 空间；显式 `true/false` 可覆盖。不影响采样/网格值 |
| `default` | 默认值，必须属于候选值或数值范围；`validate_params(..., apply_defaults=True)` 可补齐缺失的激活参数 |
| `description` | 参与空间指纹 |
| `unsafe` / `locked` | 当前仅作为元数据保留，不改变搜索语义 |
| `when` | 条件树；为 false 时该参数不激活、不出现在展开/采样结果中 |

归一化结果固定为：

```python
{
  "schema_version": 1,
  "kind": "vision_search_space",
  "params": {name: {type, values, min, max, step, continuous,
                    default, description, unsafe, locked, when,
                    # 仅在提供时出现：
                    # points, log_scale
                    }},
  "conditions": [{when, name, description}, ...],
}
```

`points` / `log_scale` 只在输入显式提供时写入归一化结果，因此旧 schema 的指纹保持不变；`grid_points` 会被规范化为 `points`。

### 1.3 条件语义

- **`when`（参数级）**：决定参数是否激活。未激活的参数不应出现在参数赋值中；`validate_params` 默认拒绝 inactive 参数，`expand_values` / `sample_params` 不生成它们。
- **`conditions`（全局）**：完整赋值必须全部满足的约束。网格展开会过滤不满足组合；采样会重试；`validate_params(require_all=True)` 会报 `CONDITION_UNMET`。
- 条件树支持：
  - 叶子：`{"param": "mode", "op": "==", "value": "advanced"}`，`op` 省略时为 `==`。
  - 组合：`{"all": [...]}`、`{"any": [...]}`、`{"not": {...}}`。
  - 运算符：`==`、`!=`、`<`、`<=`、`>`、`>=`、`in`、`not_in`、`exists`、`missing`。
- 比较时优先按布尔、再按数值、最后按字符串处理，因此 `"5"`、`5`、`5.0` 可互比；缺失参数对除 `missing` 外的条件均为 false。
- 参数级 `when` 的依赖关系会做拓扑排序并检测环；引用未知参数在 `validate_space` 中报错。

### 1.4 值与指纹

- bool 归一化为 `"true"` / `"false"`；int 归一化为整数字符串；float 使用 12 位有效数字的紧凑形式。
- categorical 值保持字符串；空字符串被忽略。
- `points=N` 生成的 int 值会去重（小整数范围可能少于 N 个不同值）；float 值保留精确端点 min/max。
- `space_fingerprint(schema)` 对归一化 schema 做规范 JSON 的 SHA-256，不包含时间戳，描述、条件、`points`、`log_scale` 变化会产生新指纹。归一化是幂等的：`normalize_space(normalize_space(x)) == normalize_space(x)`。

## 2. `search_space` API

```python
normalize_space(spec) -> dict
validate_space(schema, *, raise_on_error=True) -> dict
expand_values(schema, *, max_values=10000,
              continuous_points=10) -> list[dict[str, str]]
iter_values(schema, *, continuous_points=10) -> Iterator[dict[str, str]]
sample_params(schema, rng=None, *, active_only=True) -> dict[str, str]
sample_candidates(schema, n, seed=0) -> list[dict[str, str]]
sample_value(spec, rng) -> str
param_names(schema) -> list[str]                 # 拓扑顺序
param_values(schema, name) -> list[str]
active_param_names(schema, params) -> list[str]
params_active(schema, params) -> bool
condition_holds(condition, params) -> bool
conditions_ok(schema, params) -> bool
validate_params(schema, params, *, require_all=True,
                reject_inactive=True, apply_defaults=False,
                raise_on_error=True) -> dict
space_fingerprint(schema) -> str
legacy_to_schema(space) -> dict
schema_to_legacy(schema) -> dict
value_to_string(value) -> str
```

要点：

- `expand_values` 只展开激活参数，默认上限 10000；超限抛 `SPACE_TOO_LARGE`（`UsageError`）。`iter_values` 是同样的惰性版本，不做上限检查。
- **连续参数网格**：连续数值参数（有 `min/max`、无 `step`/`values`）默认按 `continuous_points=10` 生成含端点的均匀值后参与展开；传 `continuous_points=5` 可自定义；传 `continuous_points=None` 恢复旧的 `GRID_UNBOUNDED`。`points` 显式字段在归一化阶段生成 `values`，因此不受 `continuous_points` 影响。值过多（超过 `MAX_GENERATED_VALUES`）的离散数值范围仍抛 `GRID_UNBOUNDED`。
- `sample_candidates` 生成唯一、确定性、满足全局条件的候选；空间较小时可能少于 `n`。
- `validate_params` 检查未知参数、类型、范围、候选集、条件激活与全局条件；默认抛 `ValidationError`，错误列表在 `details.errors` 中。
- `params_active` 判断赋值是否恰好包含当前激活参数集合。
- 错误码包括 `SPACE_INVALID`、`SPACE_EMPTY`、`SPACE_VERSION_UNSUPPORTED`、`PARAM_INVALID`、`PARAM_UNKNOWN`、`PARAM_TYPE_INVALID`、`PARAM_RANGE_INVALID`、`PARAM_VALUE_INVALID`、`PARAM_MISSING`、`PARAM_INACTIVE`、`CONDITION_INVALID`、`CONDITION_UNKNOWN_PARAM`、`CONDITION_CYCLE`、`CONDITION_UNMET`、`SPACE_TOO_LARGE`、`GRID_UNBOUNDED`。

## 3. 搜索策略

### 3.1 通用接口与 history

```python
class Suggester:
    def suggest(self, history: list[dict], count: int = 1) -> list[dict[str, str]]: ...
```

`history` 行至少包含：

```python
{"params": {"mode": "advanced", ...}, "score": 0.82, "status": "ok", "fidelity": 1}
```

- 只有 `score` 为有限数字且 `status` 属于成功集合（默认 `ok/completed/success/valid/done/finished`；缺省 status 视为成功）的行参与建模。
- `status=failed`、`score=None`、缺少 `params` 或非对象的行会被静默忽略，绝不向搜索循环抛异常。
- 默认 **score 越低越好**；构造参数 `lower_is_better=False` 可切换。
- 建议器会排除 history 中已评估的参数组合，并在多次 `suggest` 调用之间记住已建议组合。

### 3.2 策略语义

| 策略 | 语义 |
|---|---|
| `GridSuggester` | 按参数名字典序 + 候选值顺序做笛卡尔积，惰性消费；空 history 下与旧 `_generate_candidates(space, "grid", limit, seed)` 完全一致 |
| `RandomSuggester` | 持久化 `random.Random(seed)`，按参数逐轴 `choice`；空 history 下与旧 random 实现一致（同样 `count * 50` 次尝试与唯一性检查） |
| `CoordinateSuggester` | 空 history 且无条件下复现旧 coordinate 流（起点 + 两轮单轴扫描，包含旧实现的重复项）；有 scored history 后从最佳点重启，只生成唯一、条件合法的单轴邻居 |
| `TPESuggester` | 简单 TPE：按 score 分位数切分 good/bad，categorical 用平滑计数，连续/大数值域用高斯核密度；按 good/bad 密度比挑选候选。正数跨度 ≥ 100x（或 `log_scale=True`）时在 log 空间建模并反变换；带宽使用 Silverman/Scott + IQR 稳健尺度，并带 `span/(n+4)` 下限避免零方差/窄带塌缩 |
| `GPSuggester` | 纯 stdlib 高斯过程 BO：数值参数 min-max（大跨度自动 log）编码、bool 0/1、低基数 categorical one-hot；Matern 5/2 核 + 小噪声 Cholesky；UCB 或 EI 采集；确定性候选池。条件空间/高基数/维度过高/样本不足时回退 TPE |
| `EvolutionSuggester` | tournament + elite 选择、可选 crossover、逐参数 mutation；子代必须唯一且通过 `validate_params` |

工厂：`create_suggester(space, strategy, **kwargs)`，支持 `grid/random/coordinate/tpe/gp/evolution`（`gp` 目前仅库层可用，命令层尚未接入）。

TPE 启动期（有效样本少于 `n_startup`，默认 10）会委托随机策略探索；构造参数 `gamma`（默认 0.25）、`n_startup`、`n_candidates`（默认 24）、`prior`（默认 0.5）、`sample_good_prob`（默认 0.5）、`log_scale`（`None`/自动、`True`、`False`）均可经 `create_suggester(..., strategy="tpe", ...)` 透传。Evolution 默认 `population_size=8`、`elite_fraction=0.25`、`tournament_size=3`、`mutation_rate=0.2`、`crossover_rate=0.5`。

GP 构造参数：`n_startup`（默认 6）、`n_candidates`（默认 160）、`n_local`（默认 64）、`length_scale`（默认 0.35）、`noise`（默认 1e-4）、`beta`（UCB 默认 2.0）、`acquisition`（`"ucb"`/`"ei"`）、`max_categorical_cardinality`（默认 8）、`max_dims`（默认 24）、`log_scale`（`None`/自动、`True`、`False`）。

### 3.3 GP 建议器语义与回退

`GPSuggester`（`name="gp"`）是一个**小型、确定性、纯 stdlib** 的高斯过程优化器：

1. **编码**：数值参数按 `[min,max]` 归一化到 `[0,1]`；严格正且跨度 ≥ 100x 时自动用 log 归一化（`log_scale` 可覆盖）。bool 映射为 0/1。categorical 使用 one-hot（基数 ≤ `max_categorical_cardinality`，默认 8）。
2. **模型**：Matern 5/2 核（长度尺度默认 0.35，核距离按维度归一化）+ 对角小噪声（`noise=1e-4` + 1e-8 jitter），用 Cholesky 分解求解后验。目标一律转换为“越低越好”的标准化分数。
3. **采集**：`acquisition="ucb"`（默认，`beta=2.0`，最小化下置信界）或 `"ei"`（期望改进）。
4. **候选**：确定性候选池 = 均匀随机点 + 围绕历史最优/历史点的局部高斯扰动；按采集值排序，去重后取前 `count` 个。相同 seed + 相同 history 结果可复现。
5. **回退**：以下情况自动委托 `TPESuggester`（其内部再按需随机探索），并保证不抛异常：
   - 空间含参数级 `when` 或全局 `conditions`（`fallback_reason="conditional"`）；
   - categorical 基数 > `max_categorical_cardinality`（`"high_cardinality"`）；
   - 编码维度 > `max_dims`（`"too_many_dimensions"`）；
   - 无法编码的数值域（`"unsupported"`）；
   - 有效观测 < `n_startup`（运行期 `last_fallback_reason="startup"`）；
   - 任何数值/线性代数失败（`last_fallback_reason="numerical"`）。

`enabled` 属性表示是否启用原生 GP；`fallback_reason` 是静态回退原因（`None` 表示可用）；`last_fallback_reason` 记录最近一次 `suggest` 的实际回退原因。注意：回退目标是 TPE，而不是完整的条件 GP；GP 也不会自动调长度尺度或核超参。

## 4. 早停

```python
should_early_stop(history, *, patience=0, min_delta=0.0,
                  lower_is_better=True) -> dict
```

返回：

```python
{
  "stop": bool,
  "reason": "patience_exhausted" | "patience_pending"
            | "patience_disabled" | "no_valid_evaluations",
  "best_score": float | None,
  "best_params": dict | None,
  "best_index": int | None,
  "no_improvement": int,
  "evaluations": int,
  "valid_evaluations": int,
  "invalid_evaluations": int,
  "patience": int,
  "min_delta": float,
  "lower_is_better": bool,
}
```

- `patience=0` 表示禁用早停。
- 只有超过当前最佳值 `min_delta` 才算改进；等分、失败行、无效行都不会重置计数器。
- 失败行计入 `invalid_evaluations`，但不参与最佳值判断。

## 5. 多保真度计划

### 5.1 Successive Halving

```python
successive_halving_plan(initial_candidates, *, rounds=3,
                        reduction_factor=2,
                        fidelity_levels=None) -> list[dict]
```

`initial_candidates` 可以是候选数量或候选列表。默认 fidelity 按几何增长且最后一轮为 `1.0`：

```python
successive_halving_plan(100, rounds=3, reduction_factor=2)
# [
#   {"round": 1, "candidates": 100, "keep": 50, "fidelity": 0.25, "fidelity_fraction": 0.25},
#   {"round": 2, "candidates": 50,  "keep": 25, "fidelity": 0.5,  "fidelity_fraction": 0.5},
#   {"round": 3, "candidates": 25,  "keep": 1,  "fidelity": 1.0,  "fidelity_fraction": 1.0},
# ]
```

`fidelity_levels` 可传图像数（如 `[8, 16, 32]`）或比例；必须为有限正数且单调不减，`fidelity_fraction` 按最大值归一化。候选预算每轮至少为 1 且不会增加。

### 5.2 Hyperband（可选）

```python
hyperband_plan(*, max_resources=81, eta=3, min_resource=1) -> dict
```

返回 `kind="hyperband"`、`s_max` 与多个 bracket；每个 bracket 内含若干 successive-halving 轮次（候选数单调不增、fidelity 单调不减）。Successive Halving 是主路径，Hyperband 仅作为多 bracket 编排模板，不依赖 numpy。

## 6. 确定性

- 所有随机策略使用显式 `seed` 构造独立 `random.Random`。
- 参数名、候选值、集合遍历、TPE 的生成顺序都按稳定排序；不存在依赖进程 hash 随机化的集合迭代。
- 指纹不含时间戳；相同 schema 在任意进程得到相同结果。
- 同一 seed + 同一 history 的建议序列可复现（TPE / Evolution 在空 history 时同样确定）。

## 7. `algo auto-tune` 接入方式

`algo auto-tune` 已直接消费本页两个模块（`vision_cli/domains/algo.py:algo_auto_tune`）：

1. **计划阶段**：`--space`（旧映射）或 `--space-schema`（类型化/条件化）二选一，统一经 `validate_space()` 归一化；`space_fingerprint` 与归一化 schema 写入 `plan`、返回 `data` 和 `tune_runs` 记录。使用旧 `--space` 时 `grid/random/coordinate` 仍走原 `_generate_candidates`，候选顺序与结果完全一致。
2. **选择策略**：`--strategy` 支持 `grid/coordinate/random/tpe/bayesian/evolution/successive_halving/hyperband`。`bayesian` 是 `tpe` 的别名；`tpe/evolution` 每评估一个候选就把结果写入 history，下一次 `suggest(history, 1)` 再生成一个，不会预生成整个候选列表。
3. **早停**：`--early-stop-patience`（0 禁用）与 `--min-delta`。顺序策略在每次评估后调用 `should_early_stop()`；返回 `early_stop.stop/reason/no_improvement`、`stop_reason`、`no_improvement`。多保真度策略以淘汰预算为准，报告 `not_applicable_multi_fidelity`。
4. **多保真度**：

```powershell
python -m vision_cli algo auto-tune 斑点分析工具 --image D:\data\train ^
  --space-schema '{"params":{"x":{"type":"int","min":0,"max":20}}}' ^
  --objective '{"metric":"当前斑点个数","goal":"target","target":2}' ^
  --strategy successive_halving --max-evals 16 --halving-rounds 3 --reduction-factor 2
```

`successive_halving` 用 `successive_halving_plan(max_evals, rounds, reduction_factor)` 得到每轮候选/保留数与图像比例；`hyperband` 用 `hyperband_plan()` 的多 bracket 编排。每轮只评估 `ceil(len(images) * fidelity_fraction)` 张图（至少 1 张），晋级候选在更大子集上复评，最后一轮 `fidelity_fraction=1.0` 覆盖完整 search split，winner 从最后一轮产生。候选行记录 `round/fidelity/images_evaluated`。`--max-evals` 对顺序策略是评估次数，对 successive halving 是首轮候选预算（总评估数 = 各轮预算之和），对 Hyperband 是每个 bracket 的首轮上限。
5. **数据集 split**：`--dataset-manifest` 时搜索只读 search split（默认 `train`），winner 在 validation split（默认 `validation`，传空字符串可禁用）复评，`--dataset-test-split` 可选 test 复评；请求的 split 无图片会在启动 session 前失败。`fingerprint/dataset_id/split` 计数写入 plan 与运行记录，不复制图像、不写工程 XML。
6. **失败容忍**：每次候选的 `ok/rejected_constraint/invalid_output/runtime_failed` 原样写入 history；建议器只使用成功行，单个坏候选不会中断搜索。
7. **应用候选**：仍由既有的 checkpoint / 读回 / 统计决策门禁决定是否落盘；本模块只生成候选，不写宿主。

## 8. 限制

- 无 numpy/scipy：TPE 是简化 Parzen 估计，不是完整 Hyperopt/OPTUNA 实现；GP 是小型 Matern/Cholesky 实现，不是 BoTorch，也没有自动核超参优化。
- 连续 float 默认按 `continuous_points`（默认 10）近似网格展开；显式 `points` 会直接生成 `values`。`schema_to_legacy` 对没有 `points`/`values` 的连续或超大范围仍抛 `GRID_UNBOUNDED`。
- GP 只对无条件、低基数、低维空间启用原生模型；条件/高基数/高维空间回退 TPE。回退后不再具备 GP 的采集函数语义。
- GP 长度尺度固定、候选池为均匀 + 局部扰动启发式；目标极平滑但预算极小时，随机搜索可能偶然更优（测试固定 seed 与预算）。
- GP 尚未接入 CLI `--strategy`（库层 `create_suggester` 已支持 `"gp"`）。
- `schema_to_legacy` 会丢失 `when` 与全局条件信息，仅用于兼容旧接口。
- `unsafe` / `locked` 目前是元数据，搜索器不会自动排除；需要调用方自行过滤。
- TPE / Evolution 目前把所有成功行视为同等可信度，`fidelity` 仅透传不参与建模；多保真度淘汰由计划函数和调用方的 top-k 负责。
- Coordinate 在空 history 下为保持旧行为会包含重复项；一旦有 scored history 就切换为唯一邻居。
- 小离散空间可能提前耗尽，`sample_candidates` / `suggest` 返回数量可能少于请求值。
