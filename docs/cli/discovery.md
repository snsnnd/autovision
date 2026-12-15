# CLI 发现、目录与诊断

## 1. `doctor`：环境自检

### 用途

检查 MVP 运行目录、工程目录、DLL、日志、配置和工程持有进程。

```powershell
python -m vision_cli doctor --json
```

### 输出

```text
checks[]
state_dir
ok
native_bridge_ready / native_bridge_path
native_18066_online            # 仅 TCP 可达，不代表内核就绪
native_kernel_ready            # 需要显式 --native-probe 且 probe/tree/许可证据成立
native_health                  # bridge_path/tcp_open/probed/mvp_initial/license_ok/tree_ok/capabilities
```

默认 `doctor` 只做文件与端口等轻量检查，**不会初始化 MVP_BaseLib**。显式运行：

```powershell
python -m vision_cli doctor --native-probe --json
```

`--native-probe` 连接已有 18066 宿主并执行 `probe`；连接模式无法验证许可证时输出 `license_ok=null`，不得伪造成 `true`。`port_18066_open=true` 与 `native_kernel_ready=true` 是不同证据层级。

每个 check 至少包含：

```json
{
  "name": "com_dll_dir",
  "ok": true,
  "required": true,
  "detail": "..."
}
```

### 耦合

- C1：`RuntimeConfig`。
- C3：本机 `bin_dir`、`Project`、`Com_dll`、`log`。
- C4：进程枚举。

## 2. `catalog`：组件目录（统一分类与精简汇总）

```powershell
python -m vision_cli catalog list --summary --json
python -m vision_cli catalog list --category camera --compact --json
python -m vision_cli catalog list --ready-only --names-only --min-json
python -m vision_cli catalog list --search "检测" --compact --json
python -m vision_cli catalog list --kind factory --json
python -m vision_cli catalog show "图像检测器" --compact --json
python -m vision_cli catalog native-refresh --type "海康相机设备" --json
```

统一 9 类分类：`camera | detector | preprocess | locate | measure | inspect | script | flow | comm`。

- `--summary`：仅返回各大类计数与就绪数量（`<500 B` 极简首跳）。
- `--category` / `--search`：按大类或名称/DLL 关键词过滤。
- `--ready-only` / `--names-only`：仅筛选已就绪可挂载组件，或仅输出名称数组（`algo list --names-only` 同理）。
- `--compact`：`catalog list` 只保留 `name/kind/category/status/library_dlls/has_ui_schema`；`catalog show` 仅保留核心 `ui_schema` 与最佳模板（省略全量历史工程 `templates[]`）。

扫描来源（优先扫描当前 `cfg.project_dir`，缺失模板与 `WebApi服务` 时只读回退扫描 `<bin_dir>/Project/*.xml`，不写入安装目录）：

```text
<project_dir>/*.xml（工作区优先）
<bin_dir>/Project/*.xml（只读模板回退）
user_def_com.desc
UITemplate/template_ui/*.ui
Project/*/ui/*.ui
Com_dll/*.dll
```

主要输出字段：

```text
name
kind
status
libs
library_dlls
missing_libs
has_ui_schema
template
template_count
children
```

实现：`vision_cli/catalog.py`。

目录不是运行时安装动作；它只描述可发现的类型、库和模板。

## 3. `algo`：算法发现和挂载

```powershell
python -m vision_cli algo list --category locate --compact --json
python -m vision_cli algo list --lib PowerCV --search "二值" --compact --json
python -m vision_cli algo info "颜色统计工具" --compact --json
python -m vision_cli algo info "颜色统计工具" --with-doc --compact --json
python -m vision_cli algo info "颜色统计工具" --live --json
python -m vision_cli algo info "斑点分析工具" --native-schema --compact --json
python -m vision_cli algo bench "斑点分析工具" --image .\sample.bmp --param "二值化上限值=255" --sweep "二值化下限值=80,120,160" --out-dir .\bench_out --json
python -m vision_cli algo add <project> <detector> "颜色统计工具" --apply --json
```

职责：

- 发现 DLL 中的算法类型；
- 读取 UI Schema（传 `--with-doc` 时一并附带 CHM/文档说明摘要）；
- 显示输入、LinkAttr、输出和模板，并区分证据等级：
  - `schema_verified` / `verified`：只有真实 runtime Schema（`--native-schema` 探测或在线 `--live` 实例）才为 `true`；
  - `schema_static_available`：DLL + `.ui`/模板等静态证据存在，但不等于厂商运行态 Schema；
  - `schema_source`：`native_runtime | ui_schema | static_dll | project_xml | none`；
  - `property_validation`：`native_runtime | static_evidence | syntactic_only`；
- `algo info <type> --native-schema`：在隔离本地内核中临时创建 factory 实例，读取真实属性/槽位后删除；删除失败会报错，不静默泄漏临时组件；
- `algo bench`：通过 `mvp_bridge.exe serve` 启动**一次**隔离无头内核，`eval.prepare` 一次后复用同一 session 跑全部 case（失败自动回退 one-shot）；每个 case 有独立 `status`（ok/no_frame/runtime_failed/timeout/bridge_crashed），单 case 失败保留前面结果；默认**不产图**，仅在 `--out-dir`/`--render-all|failures|best` 时渲染；
  - 启动 session 前先做图像预检（Pillow 解码 + SHA-256）：返回 `dataset`（`total/valid/invalid/duplicates/images[]`，每项含 `path/ok/width/height/format/sha256/error/duplicate_of`）；损坏/缺失图像默认抛 `ValidationError`，`--allow-invalid-images` 继续；重复哈希仅告警；
  - 预检结果缓存于 `<state_dir>/cache/image_hash_cache.json`：按“解析后路径 + size + mtime_ns + 首尾 4KB 采样哈希”复用 `sha256/width/height/format/ok/error`，只有 size、mtime_ns 与采样哈希同时匹配才命中，文件变化会自动重新读取/哈希并更新条目；采样哈希用于识别“同大小、同 mtime 但内容被替换”的极端情况；写入采用临时文件 + 原子替换，缓存 JSON 损坏时直接忽略并重建，不会中断预检；`dataset.cache` 返回 `enabled/file/hits/misses` 便于度量缓存收益。缓存只影响预检读取，不改变运行、写入或安全边界；
  - 默认写入运行记录（见下方“运行记录”），返回 `run_id`/`run_dir`/`metrics`；`--no-run-record` 关闭；`metrics.case_durations_ms` 保留逐 case 耗时用于趋势对比；
- `algo auto-tune`：在同一个 warm session 中执行参数搜索，按 `--objective` 打分、`--constraint` 过滤，输出每个候选的参数/输出/score/失败原因与 best；默认仅预览，`--apply --apply-component <实例>` 先 checkpoint，写入失败自动 rollback；**搜索成功 ≠ 写回成功**：显式请求 `--apply` 而写回失败时退出码为 4（`phase=validation`、`partial=true`、`error` 带原因，`data.apply.applied=false`），运行记录 `status=apply_failed`，不再按「找到 best」报成功；
  - 参数空间二选一：兼容旧格式 `--space '{"二值化下限值":[80,100,120]}'`，或类型化/条件化 `--space-schema`（`categorical/bool/int/float`、`min/max/step/default`、参数级 `when` 与全局 `conditions`）。归一化后的 schema 与 `space_fingerprint` 会写入 plan、返回 data 和运行记录；旧 `--space` + `grid/random/coordinate` 行为保持不变；
  - 搜索策略 `--strategy`：`grid`/`coordinate`/`random`（旧行为）；`tpe`（`bayesian` 为同一实现的别名）与 `evolution` 会按已评估 history 顺序推荐候选，不再预生成全部候选；若搜索模块暴露 `gp` 也会自动加入 choices 与顺序自适应循环（未暴露时命令行不显示）；`successive_halving`/`hyperband` 使用图像比例做多保真度搜索；
  - `--image` 支持单文件或目录；目录会按图片扩展名排序评估，`--image-limit` 限制张数。提供 `--dataset-manifest` 时 `--image` 可省略；
  - 数据集 manifest：`--dataset-manifest` + `--dataset-search-split`（默认 `train`）/`--dataset-validation-split`（默认 `validation`，传空字符串禁用）/`--dataset-test-split`（默认不评估）。搜索只读 search split；best 在 validation split 上复评；test split 可选。请求的 split 没有可用图片时在启动 session 前抛 `ValidationError`。`fingerprint`/`dataset_id`/各 split 计数写入 plan 和运行记录，不复制图像、不写工程 XML；不使用 manifest 时 `--validation-image` 保持原有语义；
  - validation/test 预检：启动 session 前对 validation split 与（请求的）test split 执行与搜索集相同的 `_preflight_image_dataset`（同一 `--allow-invalid-images` 与哈希缓存）。缺失/损坏图像默认在会话启动前抛 `ValidationError`；加 `--allow-invalid-images` 才继续。plan/data/运行记录写入 `validation_dataset`/`test_dataset` 摘要（`total/valid/invalid/duplicates/warnings/fingerprint/cache`），`manifest_info` 中同样包含；
  - 早停：`--early-stop-patience N`（0 禁用，默认 0）与 `--min-delta`（默认 0，score 越低越好）；顺序策略按候选评估判断，多保真度策略在**每一轮完整结束后**用该轮最佳分数（`metric="round_best_score"`，同轮同 fidelity）判断，不在轮中或仅凭单个候选停止。返回 `early_stop{stop,reason,no_improvement,remaining_budget,...}`、`early_stopped`、`early_stop_reason`、`no_improvement`；若在完整保真度轮之前停止且没有可用的 `fidelity=1.0` 候选，则选择当前最佳可用候选并标记 `best_fidelity<1`、`early_stopped_without_full_fidelity=true`；
  - 多保真度：`--halving-rounds`（默认 3）与 `--reduction-factor`（默认 2，必须 > 1）。每行记录 `round`、`fidelity`（0–1 图像比例）与 `images_evaluated`；被晋级候选会在更大图像子集上复评，最终 winner 优先取 `fidelity=1.0`（完整 search split）的候选。`--max-evals` 对顺序/自适应策略是候选评估次数；对 `successive_halving`/`hyperband` 是**总评估硬上限（含晋级复评）**：successive halving 选取满足“各轮候选数之和 <= max_evals”的最大首轮候选数（必要时减少轮数，仍保证最后一轮完整保真度）；hyperband 按顺序为每个 bracket 在剩余预算内拟合，放不下的 bracket 跳过并记入 `skipped_brackets`。plan/data 报告 `budget_mode="total"`、`requested_max_evals`、`allocated_evaluations`、`evaluations_used`、`budget_truncated`、`budget_remaining`、`insufficient_budget`；`--plan-only` 与执行使用同一拟合函数，估计与实际轮次一致；
  - `--objective` 支持旧单目标，或 `{"aggregate":"weighted_sum","terms":[{"metric":"当前斑点个数","goal":"target","target":5,"tolerance":3,"weight":1,"stat":"mean","normalize":{"min":0,"max":30}}]}` 组合目标；`stat` 可选 `mean/std/min/max`；
  - 或安全表达式目标 `{"expression":"0.7*target_diff(metric('当前斑点个数'),5,3)+0.3*normalize(metric('处理时间(us)'),0,10000)"}`；支持 `metric(name[,stat])`、`abs/min/max/sqrt/log/exp/pow/clamp/normalize/target_diff`，拒绝属性访问、导入、下标和未授权函数；
  - 或受信任评分脚本 `{"script":"score.py","timeout_seconds":5,"args":{...}}`：stdin 接收 `{outputs,stats,params,images,args}`，stdout 返回 `{"score":<number>,"terms":...}`；脚本以调用者权限运行，无沙箱；
  - `{"aggregate":"weighted_sum","pareto":true,"terms":[...]}` 额外输出 `pareto_front`、每候选 `pareto_rank/dominated`；`best` 仍按加权总分；
  - `--plan-only` 只校验图像/候选/目标并输出计划（含归一化 schema、fingerprint、策略、候选/评估估计、`fidelity_plan`、dataset split 摘要、validation/test 预检摘要与 budget 字段），不启动 session、不执行候选；
  - 候选行包含 `term_scores`、`per_image`、`aggregate_stats`、`images_evaluated`，多保真度还包含 `round/fidelity`，供 Agent 分析；
  - 启动 session 前同样对搜索集做图像预检并返回 `dataset`；损坏/缺失图像默认抛 `ValidationError`，加 `--allow-invalid-images` 继续（重复哈希仅告警）；`--plan-only` 也包含 `dataset`；validation/test split 使用同一规则并在会话启动前失败；
  - 默认写入运行记录并返回 `run_id`/`run_dir`/`metrics`；`--no-run-record` 关闭；`metrics` 含 `total_candidate_ms/mean_candidate_ms/best_candidate_ms` 与 best 参数，便于跨运行比较；
- `algo live-tune`：在**运行中的宿主**上直接搜索组件参数（复用 `attr checkpoint` / `attr set --strict` / `attr sample` / `attr rollback`），适合依赖完整工程链路的组件：
  - `python -m vision_cli algo live-tune --project <工程> --component <组件> --space '{"二值化下限值":[80,100]}' --objective '{"metric":"当前斑点个数","goal":"target","target":2}' --metric 当前斑点个数 --frames 3 --confirm-live --json`
  - **写确认只有 `--confirm-live`（没有 `--apply`）**：不加时仅返回 `requires_confirmation/plan/context/candidates/metrics`，不写宿主、不建 checkpoint、不写运行记录；
  - 写入前先用 `attr get 组件管理器.当前工程名称` 校验宿主工程与 `--project`（`Path(...).stem` 大小写不敏感）一致，并用 `attr info` 校验组件；不一致时在任何写入前抛 `ValidationError`；
  - 第一个候选前**总是**创建 `attr checkpoint`（返回 `checkpoint_id`，无 `--no-checkpoint` 逃生口）；默认结束后 `attr rollback` 恢复基线并在 `restored` 返回结果，`--apply-best` 则保留最佳参数（`applied_best=true`，必要时重放 best）；`--apply-best` 默认要求最佳候选统计显著优于重新采样的基线，否则恢复 checkpoint 并返回 `apply_blocked=true`/`decision`（`--no-require-significance` 放宽、`--force-apply` 显式覆盖）；**基线回滚失败时退出码为 4（`phase=validation`、`partial=true`）**，即使存在 best 也不报成功（运行记录 `status=rollback_failed`），因为宿主可能仍停留在候选参数上；
  - 每候选按 `--frames/--warmup-frames/--interval/--settle-ms` 采样并聚合打分；单个候选失败记为 `status/failure_reason` 后继续，宿主消失则记录结构化失败、停止后续候选并仍尝试回滚；
  - 默认 `--max-evals 8`（在线写入较慢）；`--metric` 可重复，`expression`/`script` 目标必须显式提供；`--constraint` 可重复；运行记录写入 `<state_dir>/tune_runs/`（`kind=live-tune`），`--no-run-record` 关闭；
  - 参数空间同样支持 `--space-schema`（与 `--space` 二选一）；`--strategy` 支持 `tpe`/`bayesian`/`evolution`/`gp`，按已评估 history 顺序建议候选（`gp` 在条件/高基数空间自动回退）；`--early-stop-patience`/`--min-delta` 在候选边界停止搜索，但仍执行基线重采样、checkpoint 回滚和显著性 apply 门禁；
  - 跨候选数据：`project/component/algo/context/metrics/results/best/recommendation/checkpoint_id/restored/applied_best/run_id/run_dir`，`execution_mode="live_host"`；
  - **隔离工程模式 `--isolated`**（实现：`vision_cli/tuning_isolated.py`）：当组件依赖完整工程链路、但不宜直接写入源宿主时，按 `env_snapshot` inventory + Workspace core 从 `--source-bin-dir`（默认 `--bin-dir`）物化可运行副本到 `--workspace-root`（默认 `<state_dir>/tune_workspaces`），默认类别 `project/dependencies/machine_config/unknown`；再从该副本启动临时宿主，复用同一 live-host 候选/评分/校验核心，返回 `execution_mode="isolated_project"` 与 `isolated{source_bin_dir,workspace_dir,host_started,host_state,host_stop,discarded,duration_ms}`：
    - **源宿主必须已停止**：原生 `18066` 与工程 WebApi 端口固定，源宿主仍在运行会在复制前直接 `ConflictError`（端口冲突）；
    - 不加 `--confirm-live` 仍为 plan-only：只返回 workspace/candidate 计划（`execution_mode="isolated_plan"`），不复制文件、不启动宿主、不写入；
    - `--isolated` 不接受 `--apply-best`（临时宿主停止后不会回写生产工程）；写入只发生在隔离副本内；支持 `--space-schema`、`tpe`/`evolution`/`gp`/早停，但不支持多保真策略（搜索发生在临时宿主上，不做图像比例分层）；
    - 临时宿主在 `finally` 中停止（必要时按隔离副本 exe 路径尽力结束）；默认保留工作区证据，`--discard-workspace` 在宿主停止后删除副本；
    - 运行记录写入 `<state_dir>/tune_runs/`（`kind=isolated-tune`），`--no-run-record` 关闭；
- **运行记录**（`algo auto-tune` / `algo live-tune` / `algo bench` 共用）：原子写入 `<state_dir>/tune_runs/<timestamp>_<kind>_<shortid>/`，包含 `manifest.json`（run_id/kind/created_at/argv/args/algo/seed/CLI 版本/图像 SHA-256/耗时/结果摘要）、`report.json`（完整指标与结果摘要）、`command.txt`，渲染图存在时复制到 `images/`；目录名含 uuid，永不覆盖既有记录；
- 把工具挂载到检测器工具链；
- 可在严格校验后应用属性和链接。

图像哈希缓存（`algo bench` / `algo auto-tune` 共用）：

- 位置：`<state_dir>/cache/image_hash_cache.json`，仅缓存预检结果（SHA-256 与解码元数据），不缓存图像像素。
- 失效：以“解析后路径 + size + mtime_ns + 首尾 4KB 采样哈希”为键；任一变化都会重新读取并哈希，命中/未命中数量见 `dataset.cache.hits/misses`。采样哈希额外覆盖“尺寸与时间戳都不变、内容被替换”的情况。
- 绕过冷缓存对比：设置 `VCLI_DISABLE_IMAGE_CACHE=1`（本次运行不读也不写缓存），或在直接调用 `inspect_images()` 时不传 `cache_dir`。
- 清理：停止相关命令后删除该缓存文件即可；它是可重建的本地派生数据，损坏或缺失都会被安全忽略。

算法工具必须进入检测器的工具列表，不是顶层画布组件。

### 耦合

- C1：`catalog`、XML 解析。
- C3：模板 XML、DLL、UI Schema。
- C4：`--live` 时访问 WebApi。

## 3.5 `recipe`：可导出/执行的组合工作流示例

`recipe` 返回常见路径的最小 CLI 步骤清单，默认输出与旧版完全一致（人类可读文本 + `data.steps` 命令数组）。它也可以把同一配方物化为普通 `flow` 规格，供 Agent/人类自由复制、修改和组合；这些是**示例**，不是策略或强制门禁。

```powershell
# 保持原有行为：直接返回可复制的命令步骤
python -m vision_cli recipe build --project Demo --json

# 返回可编辑的 flow 规格（data.flow）
python -m vision_cli recipe tune --project Demo --flow --json

# 原子写出一份 flow JSON（显式路径；拒绝写入 bin_dir）
python -m vision_cli recipe build --project Demo --export .state/flows/build.json --json

# 通过 flow 执行；不传 --apply 时保持预览（不注入 --apply，省略显式确认步骤）
python -m vision_cli recipe build --project Demo --run --json
python -m vision_cli recipe build --project Demo --run --apply --json

# 通过 --var 注入/覆盖 flow 变量；--strict-plan/--problems-only 透传给 flow run
python -m vision_cli recipe tune --project Demo --run --var component=图像检测器-3 --var frames=10 --strict-plan --json
```

- `build`：目录发现 -> 可选 `project blueprint-apply`（仅 `--apply` 注入落盘）-> `project validate`/`acceptance` + gate；
- `script`：脚本目录 -> 可选 `script test` -> `project validate` + gate；
- `tune`：可选 `attr checkpoint`（仅 `--apply`）-> `attr info` -> `attr sample` -> 帧数 gate -> 可选 `attr set --strict --persist`；检查点步骤声明 `compensate`，后续失败时自动 `attr rollback`；
- `collect`：可选 `collect start`（仅 `--apply`）-> `daemon status`/`collect status` -> `buffer list`；
- `debug`：`diagnose` -> `host state`/`host logs` -> `project validate`，静态检查失败用 advisory gate 报告但不中断排障；
- `field`：`cam nic-list` -> `cam scan` -> `comm serial-list` -> 可选 `comm tcp-test`（`--var tcp_host=...`）。

默认没有强制审批、策略 profile 或必须通过的 gate；`--apply` 只影响需要写盘的步骤，且仍受各子命令自身的安全门禁约束。

## 4. `skill`：渐进式能力上下文

```powershell
python -m vision_cli skill list [--compact] --json
python -m vision_cli skill show algorithms --json
python -m vision_cli skill context [--compact] --json
python -m vision_cli skill context --project <project> [--compact] --json
```

（另：`onboard --lite --min-json` 仅返回宿主/工程/daemon/采集心跳态与 `next_actions`，体积 `< 400 B`；`skill list --compact` 省略约 6 KB 的 `index_markdown`，仅返回 topic 列表。）

设计目标是给 Agent 小范围、按需的知识：

```text
L1：topic 名称、选型决策树和 CLI 摘要
L2：algorithms / c-script / project-build / comms-qapp / host-runtime / acceptance-optimize
动态 context：当前 DLL、算法、宿主和工程状态（--compact 仅返回按大类汇总与已就绪名称）
```

它只提供知识和状态，不应该隐式执行写入。

## 4.5 `doc`：Level-3 本地帮助手册按页检索

```powershell
python -m vision_cli doc search "斑点" [--source all|chm|user] [--limit 15] --json
python -m vision_cli doc show "图像检测器" [--source all|chm|user] [--attr <kw>] [--max-chars 4000] [--offset 0] [--head N | --tail N] [--full] --json
```

实现：`vision_cli/domains/doc.py`。

职责与约束：

- 仅做只读检索，读取 `<bin_dir>/AgentToolkit/chm_out/toc.hhc`（`*.htm`）与 `<bin_dir>/文档/**/*.md`；
- 命中 CHM 目录父节点空/短页（如 `斑点分析工具`）时自动聚合其 `<ul>` 子页面（组件描述/输入/输出属性）；`--head`/`--tail` 与 `script read` 一致按**行**截取，同时支持 `--offset`、`--max-chars` 与 `--full` 按字符分页返回 `has_more`/`next_offset`；
- 对 HTML 页面执行规则级去噪清洗（剥离 `<script>/<style>/HTML` 标签与 HelpNDoc 模板页脚，保留表格为 `col1 | col2` 行），**不做 LLM 语义压缩**，确保属性物理含义与单位原文不失真。

## 5. `diagnose`：阶段化诊断

```powershell
python -m vision_cli diagnose <project> [--compact] [--errors-only] --json
python -m vision_cli diagnose <project> --live [--errors-only] --min-json
```

（`--compact` 省略大段 `monitor_profile`/`qapp_bindings`/`triage_rules` 元数据；`--errors-only` 在此基础上进一步移除空错误数组，全绿时极大压缩响应体积。）

输出阶段：

```text
capture
process
aggregate
output
```

同时输出：

```text
verdict          （static_structure | bridge_unavailable | kernel_unavailable | device_offline | topology_disconnected | frame_stalled | output_or_plc_mapping_error | process_error | healthy）
transport        （native_18066 | http_webapi | offline）
native_probe
license_ok
component_tree_ok
loaded_libraries
capabilities
runtime_topology
device_status
comm_status
static_ok
host
log_errors
monitor_profile
qapp_bindings
triage_rules
```

### 耦合

- C2：CLI JSON 契约。
- C3：工程 XML、日志、监控配置。
- C4：`--live` 时优先经原生 `18066`（或兼容 WebApi）采集运行态拓扑、设备与通讯状态。

## 6. `script`：C 语言脚本离线查看与编译仿真

```powershell
python -m vision_cli script list [--project <project>] [--compact] --json
python -m vision_cli script read <script> [--project <project>] [--head N | --tail N | --range START:END] --json
python -m vision_cli script test <script> [--project <project>] [--attr KEY=VAL ...] [--timeout 15] [--compact] --json
python -m vision_cli script write <project> <filename.c> (--content TEXT | --from-file PATH | --from-stdin) [--encoding gbk|utf-8] [--allow-unverified-write] [--live --live-comp COMP [--live-expect K=V]] [--apply] --json
python -m vision_cli script scaffold <project> <filename.c> [--mode image|tool|flow|component|atomic-shm|shm] [--shm NAME] [--link-attr ATTR ...] [--params-json PATH|-|JSON] [--with-ui] [--factory NAME] [--ui-dir DIR] [--main-ui PATH] [--bootstrap-ui] [--apply] --json
python -m vision_cli script ui-bind <project> <factory> [--script NAME | --params-json PATH|-|JSON | --ui-file PATH] [--ui-dir DIR] [--main-ui PATH] [--bootstrap-ui] [--apply] --json
python -m vision_cli script bench <script> [--project <project>] (--cases JSON | --sweep ATTR=V1,V2 | --buffer-project P --image-attr ATTR) --json
```

实现：`vision_cli/domains/script.py` + `vision_cli/script_ui.py`。

职责与约束：

- `script list` / `script read`：只读扫描与自动编码解码（GBK / UTF-8 并剥离文件尾 `\x00` 脏字节）查看 `Com_dll/*.c` 与 `Project/<project>/*.c`（`script list --compact` 去重分组数组；`script read` 支持 `--head`、`--tail` 与 `--range START:END` 分片读取）；`comp info` / `tool info` 挂载 `.c` 脚本时也会静态提取 `ADD_ATTR*` 与初值展示到 `script_attributes`（同时支持 `--compact`）；
- `script test`：以 `cfg.bin_dir` 为工作目录调用 `MVPScriptTest.exe`（Windows 下自动将 `ConsoleCP` 临时对齐 `ACP` 以保留中文属性名），解析 `compile_ok`、`relocate_ok`、`callbacks`、`on_image_proc_passed`、`warnings` 与 `errors`；`--compact` 省略全量逐行日志与初始化后全量属性表，仅保留核心状态与 `[MVP]` 日志；
- `script write --live --apply --live-comp <组件>`：在离线预编译、工程身份校验与备份之后，通过原生内核 `COMMANAGER_WRITEFILE` 写入并重设 `组件源代码文件`（厂商 UI 的重新编译触发）；同时通过 `NativeSession` `events.poll` 监听重载窗口内的 `EVENT_MAJOR_ATTRIBUTE` 事件返回 `event_join`，配合 `--live-expect 组件.属性=值` 轮询运行态读回校验，未达成则回滚旧源码并失败。bridge 的 `script-read/write/delete` 只允许显式 root 下单层文件名、GBK、1MB，并在写入后经 `COMMANAGER_READFILE` 读回校验（换行/NUL 归一）；
- `script write` / `script scaffold` / `script ui-bind`：严格限制写入 `Project/<project>/<filename.(c|h)>`（拒绝路径穿越与工程外路径，支持 UTF-8 转 GBK、`MVPScriptTest` 临时预编译校验通过后再 `--apply` + 备份 + 持有进程检查；`--allow-unverified-write` / `--no-verify` 会标记 `unverified=true` 警告）；声明 `--params-json` + `--with-ui` 时同步生成 `AutoToolPage` 格式 Qt `.ui`（`whatsThis` 一一对齐 `ADD_ATTR*`）并可将工具栏按钮幂等挂载至 `f_mainFrame.ui`（直接写 `<bin_dir>` 时需加 `--apply`，自动做持有进程检查并备份至 `.state/ui_backups/`）。`script test`/`bench` 传入 `--attr` 时会自动在临时副本中同步覆盖 `main()` 内同名 `SET_ATTR_*` 默认值，避免覆盖失效。

## 7. 修改扩展点

- 新增目录扫描：优先修改 `catalog.py`，不要在 `cli.py` 内复制扫描逻辑。
- 新增算法分类：修改算法归类逻辑和对应测试。
- 新增 Skill topic：新增 `skills/vcli/topics/*.md`，并更新 `skill` 索引。
- 新增诊断阶段：同时更新诊断输出、监控 profile、triage 规则和 UI 消费方。
