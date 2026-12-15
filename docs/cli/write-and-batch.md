# CLI 写入、`--apply` 与批操作设计

## 1. `--apply` 的真实含义

`--apply` 不是校验开关，而是离线修改的落盘开关。

不带 `--apply`：

```text
读取工程
→ 内存修改
→ VerifyFileLen 重算
→ 严格校验
→ 返回预览
→ 不写磁盘
```

带 `--apply`：

```text
读取工程
→ 内存修改
→ 严格校验
→ 检查宿主持有进程
→ 检查 baseline
→ 备份
→ 原子写入
→ 读回磁盘
→ 写后严格校验
```

实现：`vision_cli/xml_store.py -> ProjectDocument.commit()`。

调用方不得只看 `ok=true` 判断写入成功，必须检查 `applied`、`persisted_to_disk` 与 `effect_tier`：

```json
{
  "data": {
    "applied": true,
    "effect_tier": "applied_to_disk",
    "persisted_to_disk": true,
    "holders": [],
    "backup_dir": "..."
  }
}
```

- 预览模式（未传 `--apply`）：返回 `effect_tier="previewed"` 与实时 `holders` 列表。
- 在线 `--persist` 延迟落盘：`attr set --persist` 先验证并写入宿主内存（`effect_tier="applied_to_host_runtime_queued_persist"`），随后在 `host stop` 自动应用并经过同一 `ProjectDocument.commit()` 链条写盘。

## 2. 写入安全链

### 2.1 进程占用检查

`assert_no_holders()` 会检查 MVPlatform、Console 等持有工程的进程。发现占用时返回 `ConflictError`，避免平台覆盖或回写 XML。

### 2.2 baseline 冲突

`ProjectDocument.open()` 保存打开时的原始文本。提交前再次读取，如果磁盘内容已经变化，则拒绝提交，防止覆盖人工或其他进程修改。

### 2.3 备份

写入既有工程前创建唯一备份目录，保存：

```text
工程 XML
manifest.json
原始 fingerprint
```

fingerprint 包含：

```text
sha256
md5
size
mtime_ns
```

### 2.4 原子写入和写后校验

写入使用临时文件/原子替换路径；写入后重新读取并执行严格校验。写入成功只表示磁盘 XML 已确认，不表示宿主内存已加载。

## 3. `project sync` 的事务边界

`project sync` 是单个 XML 文件级事务：

```text
components
slots
tools
props
links
routes
```

全部在同一个 `ProjectDocument` 中完成，最后只 commit 一次。

它不保证：

```text
多个工程同时提交
宿主运行时配置回滚
WebApi 属性回滚
外部图片/脚本回滚
共享包和证据目录的全局回滚
```

## 4. 多条命令不是事务

以下调用不是一个事务：

```powershell
comp add ... --apply
comp set ... --apply
tool add ... --apply
route set ... --apply
```

中间命令失败时，前面的命令可能已经写入。单 XML 内多步修改请优先使用 `project sync` 或 `project blueprint-apply`。

## 5. 在线写入与离线写入不同

### 离线 XML

```text
comp/tool/route/project sync --apply
```

校验重点：XML 结构、资源、备份、baseline、写后校验。

### 在线 WebApi

```text
attr set ... --strict
```

校验重点：

```text
属性 Schema
类型/枚举/数值范围
set-attributes 返回 OK
get-attributes 读回
请求值与读回值比较
```

在线写入不使用 `--apply`，因为它直接改变宿主运行时状态。

## 6. 建议的调用者状态机

```text
planned
  ↓
validated
  ↓ --apply
backup_created
  ↓
applied_to_disk
  ↓
verified_on_disk
  ↓ 可选 host reload/verify
loaded_by_host
  ↓ 可选 WebApi readback
verified_runtime
```

当前 CLI 原生保证主要到 `verified_on_disk`；Harness 负责把后面的宿主/运行时验证拼起来。

## 6.5 跨域任意组合编排：`flow`

对**跨域步骤组合**（如 `algo template-make` → `project blueprint-apply` → `algo template-attach` → `host eval` → `snap --crop`，或 `attr checkpoint` → `attr set` → 失败自动 `attr rollback`），可使用通用编排命令 `flow`（`vision_cli/domains/flow.py`）：

```powershell
# 执行前先校验/生成计划（不执行任何 handler，不启宿主、不写工程）
python -m vision_cli flow validate --spec flow.json --json
python -m vision_cli flow plan --spec flow.json --json

# 从 stdin 传入任意步骤规格，并通过 --var 注入变量
Get-Content flow.json -Raw | python -m vision_cli flow run --spec - --var proj=Demo --min-json

# 受控执行：严格计划、停在指定步骤或限制步数
python -m vision_cli flow run --spec flow.json --strict-plan --min-json
python -m vision_cli flow run --spec flow.json --stop-after build --min-json
python -m vision_cli flow run --spec flow.json --max-steps 3 --min-json

# 只输出问题：省略成功步骤 data，返回失败步骤与精简摘要（别名 --errors-only）
python -m vision_cli flow run --spec flow.json --problems-only --min-json
python -m vision_cli flow inspect <run_id> --problems-only --json

# 运行记录：每次 run 持久化到 <state_dir>/flow_runs/<run_id>.json
python -m vision_cli flow inspect <run_id> --json
python -m vision_cli flow resume <run_id> [--verbose] --json
python -m vision_cli flow cancel <run_id> --json
python -m vision_cli flow runs --limit 20 --json

# 保存/管理可复用自定义宏（存放于 <state_dir>/flows/<name>.json，默认预览需 --apply）
python -m vision_cli flow save u203_build --spec flow.json --apply --json
python -m vision_cli flow list --json
python -m vision_cli flow run --name u203_build --var proj=Demo --min-json
```

关键契约：
- **单 XML 修改仍优先用 `project sync` / `blueprint-apply`**：`flow` 在同一进程/daemon 内依次调度各子命令，但不替代单 XML 文件的原子 `ProjectDocument.commit()` 事务；
- **先计划后执行**：`flow validate` 只校验结构、引用、条件、参数和副作用元数据；`flow plan` 额外输出展开步骤、`mutating`、`effect_tier`、required capabilities、副作用摘要、checkpoint 和不可回滚步骤。两者都不会调用 handler；
- **执行回执**：`flow run` 在真正执行前生成静态计划，输出 `run_id`、`plan_summary`（步骤数、mutating、capabilities、副作用、警告）；计划失败默认只记录 `plan_error` 并继续旧行为，`--strict-plan` 则直接以 validation 失败且不执行任何步骤；
- **受控暂停**：`--stop-after <step_id>` 在指定顶层步骤后暂停，`--max-steps N` 限制执行步数；剩余步骤标记 `skipped`，输出 `paused/pause_reason/next_step/completed_steps`，`finally` 仍执行，`on_error` 不因暂停触发；
- **运行持久化与恢复**：`flow run` 每步后原子更新 `<state_dir>/flow_runs/<run_id>.json`（schema_version、status、vars、step_results、completed_steps、next_step、plan_summary 等）；损坏记录不会被静默覆盖。`flow resume` 只接受 paused 记录，从 `next_step` 继续且不重跑已完成步骤，已执行的 `finally` 不重复；`flow cancel` 标记非终态记录为 cancelled，运行中的 `flow run` 会在下一个顶层步骤/循环迭代/长 sleep 边界轮询该记录并停止调度（协作式，不强制杀死当前步骤）；
- **协作式暂停/取消（daemon Job 控制面）**：`flow run` 经 daemon/持久 Job 执行时，会在每个顶层步骤前、每个循环迭代前和长 `sleep_ms` 的切片边界调用 `progress_channel.checkpoint()`：`pause` 在边界阻塞、`resume` 继续、`cancel` 停止调度后续步骤。取消时当前步骤标记 `cancelled=true`（`returncode=130`、`phase=cancelled`），剩余步骤标记 `skipped` 且 `reason=cancelled`，run 记录为 `cancelled`；`on_error`/`compensate` 不因取消触发，声明式 `finally` 仍会执行（控制上下文临时挂起，清理不会被立即再次取消）。`host start|stop` 与工作区整份物化属于不可中断的临界区：取消在操作完成后的下一个边界生效，不会在启动/复制中途留下半状态；本地 CLI（无控制上下文）行为不变；
- **变量引用与条件分支**：支持 `${vars.<k>}` 与 `${steps.<id>.data.<path>}`（含数组下标 `[i]` 与带点/中文键如 `['颜色统计工具-5.实际均值']`），以及 step 内嵌 `stdin`/`stdin_json`、`when`/`assert`（`==`/`!=`/`>=`/`<=`/`>`/`<`/`contains`/`not`）、`delay_ms`/`sleep_ms`、`retry`/`retry_delay_ms`、`continue_on_error`、`on_error` 错误处理块、`compensate` 反向补偿块与 `finally` 清理块；
- **可选 `gate` 原语**：步骤可声明只读 `gate` 条件树（支持 `all`/`any`/`not` 与 `==`/`!=`/`>`/`>=`/`<`/`<=`/`contains`/`exists`/`not_exists`），无需写任何策略文件。它是普通只读步骤，不会自动插入、不会强制审批，也不会被任何 profile 启用；详见 6.5.2；
- **默认省 Token**：结果只暴露失败步与标记 `"expose": true` 的步骤 `data`，传 `--verbose` 可全量展开；
- **`--problems-only`（别名 `--errors-only`）**：`flow run` / `flow inspect` 仅返回 `run_id`、`status`、`ok`、`returncode`、`steps_total`、`executed_steps`、`failed_steps[]`（`id`/`operation`/`phase`/`returncode`/`error`）、`problems`（`total`/`shown`/`messages` 前 5 条）以及计划失败时的 `plan_error`；省略成功步骤 `data`、完整 `results` 与 `plan_summary`。`ok`/`returncode`/`operation`/`phase`/`error` 等 envelope 字段与默认模式一致，不改变执行语义，也不做逐步骤额外校验；
- **跨域补偿 `compensate`**：顶层步骤可声明失败后执行的补偿步骤数组；补偿仅对已成功完成的步骤按逆序执行，结果单独记录在 `compensation_results`/`compensation_errors`，不掩盖原始错误。详见 6.5.1；
- **安全门禁（CLI 内置）**：禁止在 `flow run` 内部嵌套调用 `flow run` 或 `daemon run|start|stop|exec`；各子步骤仍受其自身命令的 `--apply`、`assert_no_holders()`、`MVPScriptTest` 预编译与写后读回等硬门禁保护。

### 6.5.1 跨域补偿 `compensate`（不是分布式事务）

每个**顶层 `steps` 步骤**可选声明 `compensate`：一个与普通步骤同构的步骤数组，只在主步骤失败后执行。

```json
{
  "compensation_stop_on_error": false,
  "steps": [
    {"id": "checkpoint", "args": ["attr", "checkpoint", "--project", "${vars.proj}"]},
    {"id": "apply", "args": ["attr", "set", "--project", "${vars.proj}", "...", "--persist"],
     "compensate": [
       {"id": "rollback", "args": ["attr", "rollback", "--project", "${vars.proj}", "--name", "checkpoint"]}
     ]},
    {"id": "verify", "assert": "${steps.apply.ok}"}
  ]
}
```

语义：

- **触发条件**：仅当 `steps` 中某一步失败（包括 `assert` 失败）时触发。全部成功、步骤被 `when` 跳过、或 `--stop-after`/`--max-steps` 暂停都不会执行补偿；`on_error`/`finally` 自身的失败也不会再次触发补偿。
- **顺序**：先收集所有**成功完成且声明了 `compensate` 的顶层步骤**，再按执行逆序逐个执行其补偿；同一步骤内按 `compensate` 数组声明顺序执行。失败步骤本身没有成功完成，因此不会执行它自己的补偿；被跳过（`when` 为假或暂停）的步骤也不会补偿。
- **时序**：`steps` → `compensate`（仅失败时）→ `on_error` → `finally`。
- **尽力而为**：默认 `compensation_stop_on_error=false`，某个补偿失败后仍继续执行剩余补偿，并把每个失败记录到 `compensation_errors`。设为 `true` 时在首个补偿失败后停止；单个补偿步骤可用 `continue_on_error: true` 显式选择继续。补偿步骤与普通步骤走同一 parser/handler/route，因此仍受各自命令的 `--apply`、holder、baseline、写后校验等硬门禁约束。
- **独立记录、不掩盖原始错误**：`compensation_results` 与 `compensation_errors` 与主流程结果分开返回，并随 flow run 记录持久化。`compensation_errors` 不改变 envelope 的 `returncode`/`phase`/`error`，原始失败始终优先。`--problems-only` 的 `failed_steps` 同时包含原始失败步与补偿失败步，并额外给出 `compensation_failures`（含 `for_step`）。
- **限制**：不支持递归补偿（补偿步骤内不能再声明 `compensate`）；`compensate` 也不允许出现在循环体步骤、`on_error` 或 `finally` 中。静态 `flow plan`/`flow validate` 会校验补偿块的结构，但计划中的 `steps_total` 与副作用摘要只展开 `steps`/`on_error`/`finally`，不把仅在失败时执行的补偿步骤计入。
- **不是分布式事务**：`flow` 不为跨域写入提供原子性、隔离性或自动回滚；补偿只是用户显式声明的反向操作，可能部分成功，也不会撤销未声明补偿的副作用。单个 XML 内的原子修改仍应使用 `project sync` / `project blueprint-apply`。

### 6.5.2 可选 `gate` 只读步骤（building block）

`gate` 是普通 flow 步骤的一种，用于把“条件检查”表达成可复用、可记录的结构化原语。它**不会被自动添加**，也没有审批/策略强制；Agent 与人类可随意在任意 `steps`/`on_error`/`finally`/`compensate` 中组合或省略。

```json
{
  "id": "gate_validate",
  "gate": {
    "all": [
      {"from": "${steps.validate.data.ok}", "op": "==", "value": true},
      {"from": "${steps.validate.data.missing_resources}", "op": "not_exists"}
    ]
  },
  "failure": "project validate 未通过",
  "on_fail": "stop"
}
```

语义：

- **结构**：单条件为 `{"from": <value|expr>, "op": <op>, "value": <value|expr>}`；组合条件为 `{"all": [...]}`、`{"any": [...]}` 或 `{"not": {...}}`，可嵌套。`op` 仅支持 `==`/`!=`/`>`/`>=`/`<`/`<=`/`contains`/`exists`/`not_exists`。
- **只读**：`gate` 不得与 `args`/`sleep_ms`/`assert`/循环/`steps` 混用；执行时不调用任何 CLI handler、不访问宿主、不写盘。`from`/`value` 中的 `${vars.*}`、`${loop.*}`、`${steps.<id>.data.*}` 与普通流步骤使用同一套解析规则。
- **缺失值**：`exists`/`not_exists` 把缺失的 `vars`/`loop` 路径视为“不存在”；其余操作遇到缺失引用会记录该叶子失败（不会在步骤边界外抛出未捕获异常）。
- **结果**：步骤结果 `op="flow.gate"`，`data = {"passed": bool, ...}`；成功 `returncode=0`。失败时默认 `returncode=4`、`phase="validation"`，`error` 优先使用 `failure` 文本；`on_fail="continue"` 表示 advisory gate：记录 `passed=false`/`advisory=true` 但流程继续。gate 结果会随 `flow run` 记录持久化，并出现在 `--problems-only` 的 `failed_steps` 中（仅 `on_fail=stop` 失败时）。
- **静态计划**：`flow validate`/`plan` 会校验 gate 结构与引用，并在无需运行时结果时给出 `gate.result`（可静态判定为 `true`/`false`），引用后续步骤或运行时字段时为 `null`（deferred）。

### 6.5.3 `recipe` 导出/执行 flow 规格

`recipe <task>` 默认仍返回原有的可复制命令清单（文本与 `data.steps` 不变）。新增选项把同一配方物化为普通 flow 规格：

```powershell
python -m vision_cli recipe build --project Demo --flow --json          # data.flow
python -m vision_cli recipe build --project Demo --export .state/flows/build.json --json
python -m vision_cli recipe build --project Demo --run --json           # 预览：不注入 --apply
python -m vision_cli recipe build --project Demo --run --apply --json   # 显式允许落盘步骤
python -m vision_cli recipe tune --project Demo --run --var component=图像检测器-3 --var frames=10 --strict-plan --json
```

- `--flow`：在 `data.flow` 返回 flow 规格；`--export PATH`：原子写出规格 JSON（拒绝写入 `bin_dir`）；`--run`：通过 `flow.flow_run` 执行，并透传 `--strict-plan`/`--problems-only`。
- `--var KEY=VALUE`：注入/覆盖规格中的 `vars`；`--project` 仍是预填工程名。
- 安全：不传 `--apply` 时不向任何步骤注入 `--apply`，且需要显式确认的步骤（如 `attr checkpoint`/`attr set`/`collect start`）会被省略，因此 `--run` 保持预览；传 `--apply` 时也只向支持 `--apply` 的步骤注入该标志（如 `project blueprint-apply`）。不会默认启动/停止宿主或写 XML。
- 内置配方只是示例：`build`（目录/validate/acceptance + gate）、`script`（脚本编译/validate + gate）、`tune`（checkpoint/sample/gate/rollback/apply）、`collect`（daemon/collect/buffer）、`debug`（diagnose/host/validate，advisory gate）、`field`（cam/comm）。没有强制审批或策略 profile。

## 7. 扩展规则

新增写入动作时必须回答：

1. 是否预览默认？
2. `--apply` 的作用范围是什么？
3. 是否创建备份？
4. 是否需要 holder 检查？
5. 是否需要 baseline？
6. 是否需要写后读回？
7. 是否会影响宿主内存？
8. 失败时是否允许 partial？

如果无法明确回答，不应直接添加写入命令。
