# 调参统计评估与 apply 决策（experiment stats / decision）

## 职责与边界

L5 评估层为调参候选提供统计显著性与保守的「是否保留应用」判断。

- `vision_cli/experiment_stats.py`：纯标准库（`math`/`statistics`/`random`）统计库，无 scipy/numpy 依赖。
- `vision_cli/experiment_decision.py`：组合统计结果、约束与风险标志，输出 apply / no-apply 决策。
- `vision_cli/tuning_live.py -> algo_live_tune()`：在 `--apply-best` 路径接入决策门禁（默认开启显著性要求）。
- `vision_cli/tune_analytics.py -> build_report()`：在报告中加入 conclusion / confidence / risk / deploy recommendation。

**本层只陈述已有证据，不推荐下一次实验，也不告诉 Agent 下一步该调什么参数。** 报告中不包含 `next_experiment`、`try next` 之类的字段或文案。

## 统计能力（`experiment_stats`）

| 能力 | 函数 | 说明 |
|---|---|---|
| 汇总 | `summarize(values, lower_is_better=True)` | mean/std/min/max/p95/worst_case/median/MAD/CV；`worst_case` 对 lower-is-better 取 max |
| 异常值过滤 | `filter_outliers(values)` | median/MAD（`1.4826*MAD`）过滤；MAD=0 时退回平均绝对偏差；小样本（<4）不过滤 |
| Bootstrap 均值 CI | `bootstrap_mean_ci(values, seed=...)` | 百分位法，固定 seed 结果确定 |
| Bootstrap 差值 CI | `bootstrap_difference_ci(baseline, candidate, seed=...)` | 同时给出 `prob_better`（候选更优的 bootstrap 比例）与区间 |
| Welch t 检验 | `welch_t_test(baseline, candidate)` | 双样本、异方差、双侧 p 值（stdlib 实现正则化不完全 Beta） |
| 置换检验 | `permutation_test(baseline, candidate, seed=...)` | 确定性双侧均值差置换检验 |
| 效应量 | `cohens_d(baseline, candidate)` | `candidate - baseline` 的合并标准差 Cohen's d |
| 综合比较 | `compare_observations(...)` | 汇总以上结果并给出 verdict / confidence / p_value / effect_size / warnings |

观测输入既可以是逐图/逐帧的重复观测列表，也可以是单次 trial 的标量分数（标量会自动变成长度 1 的列表，通常判定为 `insufficient_data`）。

### verdict 规则

| verdict | 条件 |
|---|---|
| `insufficient_data` | 任一侧可用观测数 `< min_samples`（默认 2）或缺失 |
| `worse` | 候选均值比基线差（无论是否显著） |
| `equal` | 均值相同，或候选仅微弱更优且不显著（差值不超过 `equivalence_margin`，默认基线均值的 1%） |
| `better_significant` | 候选均值更优且主 p 值 `<= alpha`（默认 0.05） |
| `better_not_significant` | 候选均值更优但 p 值 `> alpha` |

- 主 p 值优先使用 Welch t 检验；退化情形（两组方差均为 0）直接给出 p=0 或 p=1，且 `t=None`，保证 JSON 不出现 Infinity。
- 置换检验作为交叉检查一并返回；两种检验在 `alpha` 两侧不一致时写入 `tests_disagree` 警告，但 verdict 仍以主 p 值为准。
- `confidence` 为 bootstrap 的 `prob_better`（候选优于基线的比例），0.5 表示无方向证据。
- `warnings` 可能包含：`small_sample`（任一侧 < 5）、`outliers_removed`、`high_baseline_variance`、`high_candidate_variance`、`tests_disagree`、`missing_observations`。

## 决策规则（`experiment_decision.decide`）

输入：基线观测、候选观测、可选约束/风险标志。

| 条件 | `should_apply` | `decision` |
|---|---|---|
| 没有候选观测 | false | `do_not_apply` |
| `force_apply=True`（显式强制） | true | `apply_forced` |
| 约束违例 | false | `do_not_apply` |
| verdict=`insufficient_data` | false | `do_not_apply` |
| verdict=`worse` / `equal` | false | `do_not_apply` |
| verdict=`better_significant` | true | `apply` |
| verdict=`better_not_significant` + `require_significance=True` | false | `do_not_apply` |
| verdict=`better_not_significant` + `require_significance=False` | true | `apply` |

输出字段：

```json
{
  "should_apply": false,
  "decision": "do_not_apply",
  "verdict": "better_not_significant",
  "confidence": 0.62,
  "effect_size": -0.8,
  "p_value": 0.21,
  "risk": {
    "level": "medium",
    "flags": ["few_samples"],
    "few_samples": true,
    "high_variance": false,
    "constraint_violation": false,
    "insufficient_data": false,
    "outliers_removed": false,
    "forced": false
  },
  "reasons": ["baseline_n=4", "candidate_n=4", "verdict=better_not_significant", "..."],
  "n": {"baseline": 4, "candidate": 4},
  "constraints": {"checked": 0, "violations": []},
  "require_significance": true,
  "force_apply": false
}
```

- `constraints` 兼容 `{"ok": bool}`、`{"violated": bool}`、字符串以及列表形式；只有明确违例才计入 `constraint_violation`。
- `risk.level`：有约束违例或数据不足为 `high`；样本少/高方差/强制应用为 `medium`；否则 `low`。
- `reasons` 只列事实（样本数、均值差、p 值、效应量、违例、强制标记等），**不包含下一步建议**。

## 在线调参 `--apply-best` 的行为变化

`algo_live_tune(..., require_significance=True, force_apply=False)`：

1. 在候选循环结束后，用相同 `--frames/--warmup-frames/--interval` 评估一次工程上下文中的 `baseline_params`（写入后采样）。
   - 基线评估在候选循环之后执行，保持既有单候选失败隔离与候选顺序。
   - 无 `baseline_params` 或基线评估失败 → 基线观测为空 → `insufficient_data` → 不自动保留。
2. 对最佳候选与基线做统计比较（逐帧得分作为重复观测；expression/script objective 退回单个聚合分数）。
3. `--apply-best` 仅在决策 `should_apply=true` 时保留最佳参数；否则**恢复 checkpoint / 基线**：
   - `applied_best=false`
   - `apply_blocked=true`
   - `apply_blocked_reason=<判定摘要>`
   - `decision={...}` 完整决策
   - `best` 仍保留最佳候选信息供检查
4. 默认（不加 `--apply-best`）仍然恢复 checkpoint，行为不变；新增的基线评估与 `decision` 字段只是附加信息。
5. 强制应用：`--force-apply`（函数参数 `force_apply=True`）会跳过统计/约束门禁，`decision="apply_forced"`，但 `risk.flags` 保留 `forced_apply` 及所有原始风险。

结果 data 新增/扩展字段：`baseline`、`baseline_observations`、`candidate_observations`、`decision`、`apply_blocked`、`apply_blocked_reason`、`require_significance`、`force_apply`；run record 的 `metrics` 同步记录基线分数、观测、决策与风险，便于 `algo tune-runs report` 生成结论。

### CLI 参数（已接线）

| CLI | 函数参数 | 默认 | 作用 |
|---|---|---|---|
| `algo live-tune --no-require-significance` | `require_significance=False` | True | 允许「更优但不显著」的候选应用 |
| `algo live-tune --force-apply` | `force_apply=True` | False | 显式覆盖统计/约束门禁 |
| `algo tune-runs report --baseline-run <id>` | `baseline_run_id` | None | 指定基线运行并输出结论 |

```powershell
python -m vision_cli algo live-tune --project Demo --component 图像检测器-3 `
  --space space.json --objective objective.json --confirm-live --apply-best --json
# 不显著时返回 applied_best=false、apply_blocked=true、decision=...
python -m vision_cli algo tune-runs report <run_id> --baseline-run <baseline_run_id> --json
python -m vision_cli experiment decision <run_id> --baseline-run <baseline_run_id> --json
```

## 报告结论（`algo tune-runs report`）

`build_report(cfg, run_id, *, baseline_run_id=None, baseline_observations=None)`：

- 基线观测来源优先级：显式 `baseline_observations` → `baseline_run_id` 对应运行记录的候选观测 → 当前记录中的 `baseline_observations` / `baseline_score`。
- 候选观测来源：当前记录的 `candidate_observations` / `best_observations` / `best_score`。
- 数据新增 `conclusion`：`verdict`、`significant`、`confidence`、`effect_size`、`p_value`、`risk`、`deploy_recommendation`、`reasons`、`n`。
- `deploy_recommendation` 取值：`deploy_recommended` / `deploy_not_recommended` / `insufficient_evidence`。
- Markdown 新增 `## Conclusion` 表；原有 Summary/Parameters/Objective/Metrics/Results/Artifacts 与 `--out` 原子写入行为不变。
- 缺失基线或只有标量分数时，结论为 `insufficient_data`，不会猜测或补造数据。

## 权衡与风险

- **小样本显著性**：逐帧观测高度相关时，n 会被高估；默认 `frames` 较小（如 2–3）时结论仅供参考，`small_sample` 警告会显式提示。
- **基线评估成本**：每次 live-tune 多一次写入 + 采样（约一个 `frames * interval` 窗口），这是获得真实对比的必要成本。
- **多重比较**：当前只比较最佳候选与基线，未对候选搜索做多重比较校正；候选很多时 `better_significant` 仍可能偏乐观。
- **零方差退化**：确定性帧会得到 0 方差，Welch 退化为 p=0/p=1；报告中保留 `tests_disagree` 警告以便人工复核。
- **异常值过滤**：median/MAD 过滤可能移除真实极端样本；`outliers_removed` 会在结论中体现，`filter_outliers_enabled=False` 可关闭。

## 测试

- `tests/test_experiment_stats.py`：汇总字段、MAD 异常值过滤、小样本、bootstrap/置换确定性、Welch 退化、effect size、5 种 verdict。
- `tests/test_experiment_decision.py`：显著更优、不显著、更差、相等、缺失基线、样本不足、约束违例、强制应用、风险标志、无下一步建议。
- `tests/test_live_tune.py`：`--apply-best` 被不显著/基线失败阻断并恢复 checkpoint；`force_apply` 强制保留。
- `tests/test_tune_analytics.py`：报告 conclusion（显著/不足）、baseline run 推断、Markdown `## Conclusion` 与无下一步建议。
