# Vision CLI 专项审查：工程搭建、调优、分布式控制与输出

日期：2026-12-13｜对象：当前工作区（含未提交源码）｜性质：审查报告，建议项尚未实施。

**首要结论：先让退出码准确表达现场结果，再精简输出。** 当前两条调优路径都可能在回滚失败后返回成功。如果 Agent 只读退出码或最佳参数，就可能在现场状态未知时继续执行。

## 1. 审查依据

上轮阅读了文档和源码，并在临时目录验证了工程锁、任务启动故障以及 Flow 的兼容行为。本轮沿 `commands → domains → XML/运行时 → CommandResult → envelope` 核对，另追踪了 Hub 客户端、Runner 和桌面端。下文用源码符号定位，区分复现结果、静态判断与改造建议。

本轮用 `tests/test_auto_tune.py` 的 `FakeSession` 和 `tests/test_live_tune.py` 的模拟运行时做故障注入；用实际 CLI 解析器检查参数，用实际 `emit_json()` 测量响应。未连接生产宿主、相机或 Hub，未审查独立 Hub 服务端或现场网络配置，未运行全量测试。模拟结果证明本地控制流，不代表真机性能或网络可达性。

## 2. 优先修复的行为

| 优先级 | 发现与证据 | 建议及验收条件 |
|---|---|---|
| P0 | **离线搜索跨入在线写入时没有拦住验证失败。** `vision_cli/domains/algo.py → algo_auto_tune()` 在已有 `best` 时允许进入 `apply`，未以 `validation.status` 为前置条件。模拟验证图评估失败，仍调用 `attr_set` 一次。 | 允许保留搜索最优解。用户指定验证集且验证执行失败时，阻止应用，返回失败原因；测试断言零次宿主写入。没有验证集要标明未验证，不伪称通过。验证执行成功与指标达标也要分开。 |
| P0 | **应用失败可能报成功。** 同一函数捕获写入异常并将错误存入 `apply`，返回码仍取决于 `best`。模拟写入和回滚均抛异常，得到 `returncode=0, phase=ok, partial=false`；运行记录也按 `best` 判断状态。 | 显式请求应用却未成功，应非零退出。区分已恢复和恢复失败，后者标记现场状态未知，保留检查点。CLI、运行记录、Flow 和 Job 对同一结果的判定一致。 |
| P0 | **在线试参恢复失败仍可能报成功。** `vision_cli/tuning_live.py` 的 `finally` 捕获恢复异常，运行记录状态设为 `rollback_failed`，但返回码看有无 `best`。模拟 `apply_best=False` 且回滚失败，得到 `0 / ok / partial=true / restored.ok=false`。 | 恢复失败优先于搜索成功；返回非零，给出组件、检查点、错误及当前状态是否已确认。验证自动化不会沿成功分支继续。 |
| P1 | **单独指定自动回滚可能无效。** 实际解析 `attr set X.a=1 --rollback-on-failure` 并拦截 handler，得到 `checkpoint=False, rollback_on_failure=True`。`vision_cli/commands/runtime.py` 未将该选项计入建检查点条件；`domains/runtime.py → attr_set()` 需要检查点且异常为 `CliError` 才尝试回滚。 | 请求自动回滚即创建检查点；与 `--no-checkpoint` 同用时在写入前报参数冲突。分别测试可预期业务错误和非预期异常，确认恢复结果可见。 |
| P1 | **持久化目标确认晚于在线写入。** `attr_set()` 先执行 `set_attributes_verified`，再解析 `--persist` 目标并入队。工程名无法取得或队列写入失败时，内存可能已改。`algo_auto_tune()` 仅在 `apply` 分支使用 `persist`。 | 能预检的目标和参数组合在写前验证；拒绝单独 `auto-tune --persist`。入队失败时明确报告已写运行态、未入队、是否恢复；不能把排队说成已写 XML。 |
| P1 | **批量设置可能只改了一部分。** `vision_cli/domains/tool.py → tool_set()` 对每个属性只要求有一个工具命中；其他缺属性的目标跳过，未给出完整跳过清单。 | 预览列出匹配、可写、跳过数与原因。保留兼容的部分匹配模式，增加要求全部命中的严格模式；严格模式缺一个目标就不提交。 |
| P1 | **提交后仍可能因查询失败而报错。** `domains/algo.py → algo_add()` 在 `doc.commit()` 后再次调用 `catalog.show_type()`，显式模板路径也会进入该查询。此项为静态风险。 | 提交前解析并缓存模板和 Schema 证据；提交后补充信息失败只作为警告。故障注入验证不会提示调用者盲目重试已提交的新增操作。 |

复现要点：离线样例用单张模拟图、下限值 `80/100/120`、目标斑点数 `2`；另设验证图 `v.bmp` 失败。`attr_checkpoint` 返回模拟 ID，`attr_set` 和 `attr_rollback` 分别抛异常。修复时把“验证失败拦截”和“验证通过后应用失败”拆成独立回归用例，避免前一道检查遮蔽后一道错误。

## 3. 工程搭建：哪些命令值得合并

建议按用户意图设置一个首选入口，其他入口先保留兼容。合并实现时仍保留原操作名、参数、JSON 字段和副作用说明，避免破坏已保存的 Flow。

| 现有入口 | 源码所见 | 建议 |
|---|---|---|
| `tool info` / `comp info` | `domains/tool.py → tool_info()` 直接调用 `comp_info()`，没有额外工具检查。 | **直接归并为别名**。文档和 Agent 首推 `comp info`，发现列表可隐藏重复说明。 |
| `route check` / `project validate --strict` | `domains/route.py → route_check()` 直接调用严格工程校验，可能返回非路由问题。 | **直接归并为别名**。首推 `project validate --strict`；若要仅查连线，先实现真正的范围过滤。 |
| `tool add` / `algo add` | 都调用 `ProjectDocument.add_tool()`。前者优先考虑当前工程实例并容忍目录缺项；后者支持 `--param`、`--link` 和 Schema 证据。 | **合并挂载实现**，首推 `tool add`，补齐参数与链接能力后再转别名。明确实例挂载、显式模板、目录模板的解析规则，先做兼容测试。 |
| `comp set` / `tool set` | 单目标都调用 `set_component_prop()`。前者将三段路径解释为槽位，后者只切开第一个点，且支持 `--select/--all`。 | **共用属性解析和修改器**；路径用结构化的组件、槽位、属性表达。保留工具批选入口，不能直接互换含点属性。 |
| `project sync` / `project blueprint-apply` | `domains/project.py` 两者已调用 `_apply_sync_plan()` 并一次提交；蓝图多出节点别名、布局和连线编译。 | **保留两种输入，不再新建批处理引擎**。已有工程精确修改用 sync；由逻辑拓扑生成工程用蓝图。两者共享预览与提交回执。 |
| `comp add` / `tool add` | 创建组件实例与把工具装入检测器工具链是不同操作。 | 保留。`tool move/del` 同样涉及链顺序与卸载，不能直接等同于组件移动或删除。 |
| `comp link` / `route set` | 前者调用 `set_link` 写属性引用；后者调用 `set_route` 写发送槽目标并可生成连接线。 | 保留。帮助中直接写明“属性取值来源”和“槽位触发去向”。 |
| `comp set` / `attr set` | 离线 XML 事务与在线宿主写入读回，持久化时机不同。 | 保留。共享参数校验，禁止根据宿主是否在线自动切换写入目标。 |
| `project validate` / `project acceptance` | 结构检查与部署验收范围不同，后者还涉及工作区与可选运行时。 | 保留。明确“能解析”“资源齐备”“可部署”是不同结论。 |

**推荐搭建路径：** 新建小工程从 `project new` 开始；完整拓扑用 `project blueprint-apply`；已有工程多项变更优先 `project sync`；单点修正使用 `comp/tool/route`。提交前预览变更，提交后先做结构校验，再按部署目标验收。不要将多次独立 `--apply` 当成一次可整体回滚的事务。

## 4. 调优：合并结果契约，保留执行边界

| 意图 | 当前入口 | 关键区别 |
|---|---|---|
| 固定样例或参数扫描 | `algo bench` | 比较给定用例，不要求自动选最佳值。 |
| 在图像集上按目标搜索 | `algo auto-tune` | 默认执行搜索；`--plan-only` 仅规划；`--apply` 会跨入运行中宿主。 |
| 在完整工程上隔离试参 | `algo live-tune --isolated` | 使用隔离工作区和临时宿主；执行要求 `--confirm-live`。 |
| 现场试参 | `algo live-tune` | 默认预览；`--confirm-live` 允许临时写入；`--apply-best` 才请求保留最优值，仍受决策条件约束。 |
| 手工调试与核验 | `attr get/set/sample/checkpoint/rollback` | 直接操作运行态，是调优执行的基础能力。 |

`commands/discovery.py` 中离线和在线搜索默认预算分别为 32 和 8。差异有成本依据，应统一预算含义而非强制相同数值。`algo bench` 与 `script bench` 可共享用例读取与结果摘要，但脚本仍需独立的 MVPScriptTest 执行路径。

建议统一 `evaluated_count`（离线当前为 `candidates_evaluated`）、`valid_count`、最佳参数、基线比较、验证状态、应用状态、恢复状态及 `run_id`。不要用 `best != null` 代替整条命令成功。应用决策独立于搜索：先输出建议，再确认目标工程、组件与验证结果，最后写入并读回。在线临时试参与最终保留必须继续分别确认。

## 5. 本机、Hub、工控机：谁发起，谁控制

**常规部署是中心协调、Runner 主动拉取、结果双向流动。控制权有方向，连接也有方向，两者不同。**

| 通道 | 谁发起请求 | 控制与反馈 |
|---|---|---|
| 本机 → Hub | 本机 CLI | `hub deploy`、`remote-diagnose` 经 `hub_bundle.launch_and_track_job()` 创建 Job；`job-cancel` 请求取消。本机查询任务、日志和制品。未 `--wait` 的提交成功不能解释为部署成功。 |
| 工控机 → Hub | Runner | `hub_runner.run_loop/run_once()` 主动 `claim_job`、下载源码并启动步骤。任务内容从 Hub 返回工控机，普通路径不要求 Hub 主动连入工控机。 |
| 工控机 ↔ Hub | Runner 发起心跳和上报 | `heartbeat_attempt()` 响应可带 `cancel_requested`；Runner 上传日志、制品、完成结果。取消请求到实际停止之间存在延迟。 |
| 本机 ↔ Hub 的资产 | CLI 发起 | `hub publish/pull`、`runtime-publish/runtime-pull` 等可双向搬运资产；这不等于自动双向同步。 |
| 本机 → 目标环境 | 本机 `hub ssh` | `domains/hub.py → hub_ssh()` 解析目标及凭据后，由 `hub_ssh.execute_ssh()` 启动本机 SSH 客户端。它是独立交互路径，需要目标可达，不代表已有反向隧道。 |
| 本机作为执行节点 | 本机 Runner | `client/bridge.py` 支持配置并启动本机 Runner。本机也能领任务，取决于凭据和调度；这不是工控机直接获得本机控制权。 |

本次未在上述 Runner 路径发现工控机可直接反向调用本机任意命令，或两端默认建立常驻对等控制连接。`domains/daemon.py → daemon_run()` 默认监听回环地址，不能由本地 Daemon 能力推断跨机可达。Hub 服务端的授权、调度策略与现场额外通道需另验。

**建议：** 给部署回执分开显示 `job_id`、目标环境、实际 Runner、阶段、最后心跳、制品摘要。界面明确区分“已提交、已领取、执行中、已请求取消、已停止、已完成”。在需要前先复用现有回传通道。

## 6. 输出精简：现在能做什么

`cli.py → _output_settings/_apply_agent_profile` 与 `envelope.py → emit_json/run_command` 已支持：

- `--min-json`：去缩进、裁剪空项；不会主动删除非空候选、图片列表等大字段。
- `--fields`：对 `data` 做字段投影，隐含 JSON；字段路径不写 `data.`。连失败响应也可能被投影，不能漏掉写入和恢复证据。
- `--profile agent`：默认紧凑 JSON，部分检查成功静默，Flow 和 diagnose 有额外过滤；不会自动把调优结果变成摘要。实测 `project validate Demo --profile agent --fields validation` 仍解析为 `quiet=True`。
- `--compact`：部分命令的业务摘要，如 `project info`、`comp info`、`algo tune-runs show`。`--quiet` 适合仅需要成功退出码的调用。

**当前可直接使用的示例**（示例名替换为实际名称）：

```text
vcli project info Demo --compact --min-json
vcli comp info Demo 检测器1 --compact --min-json
vcli algo tune-runs list --limit 3 --min-json
vcli algo tune-runs show RUN_ID --compact --min-json
```

给现有 `algo auto-tune` 命令追加以下选项，可减少候选明细并保留应用对象。故障诊断时应查看完整返回，尤其当失败信息不在这些字段内时。

```text
--min-json --fields run_id,candidates_evaluated,valid_count,best.params,best.score,validation.status,apply
```

### 同一成功样例的输出实测

使用一次模拟搜索的 `CommandResult` 构造标准成功信封，由 `emit_json()` 序列化。单图、3 个候选、未请求应用。大小为 UTF-8 字节数，不含末尾换行。

| 格式 | 字节 | 相对完整 JSON 缩减 |
|---|---:|---:|
| 完整 JSON | 11,445 | — |
| 紧凑 JSON | 5,988 | 47.7% |
| 紧凑 JSON + 上述字段 | 236 | 97.9% |

这是单一样例的标准输出体积，不是所有命令的平均改善，也不代表执行时间、内存或网络开销同比下降。`emit_json()` 投影时业务层已经构造完整结果。

### 建议的摘要规则（尚未实现）

沿用已有 `--compact` 表示业务摘要，`--min-json` 只管序列化。先让调优和写入命令支持摘要，再通过版本化的 Agent 配置启用。保持现有 JSON 默认契约和 Flow 内部完整结果。

| 操作 | 首屏保留 | 按需展开 |
|---|---|---|
| 工程搭建 | 工程、预览/提交、变更数、关键变更、校验、阻塞项、备份引用 | 全部 actions、节点映射、完整结构 |
| 参数写入 | 目标、旧值/新值或读回值、失败与跳过、写入层级、是否入队、恢复状态 | 详细 Schema、完整检查点 |
| 调优 | 运行 ID、有效/总数、最佳参数与分数、基线差异、验证、应用、恢复、关键警告 | 候选行、逐图输出、搜索空间、重复预算与指标 |
| Hub 任务 | 任务 ID、目标、执行节点、阶段、错误、制品数 | 完整日志、制品清单 |

`algo_auto_tune()` 同时返回 `results/best/recommendation/metrics`，预算同时展开并嵌套；在线结果还含基线及候选观测。摘要只保留一次决策信息。文本模式也应默认省略逐候选行。`project.py → _compact_sync_outcome()` 已压缩提交结果，但预览仍保留全量；预览摘要必须保留破坏性操作和警告。

失败、部分成功、回滚失败不能被默认摘要隐藏。建议显式 `--fields` 优先于配置隐含的静默，显式 `--quiet` 仍优先。`--no-run-record` 时不能承诺事后可按 ID 查看明细；需要完整证据时应直接返回或另存。若调整契约，同步更新 CLI 文档、运行时 Skill、Agent 路由与回归测试。

## 7. 实施顺序与上轮问题

1. **先修 P0**：验证失败不写、写入失败非零退出、恢复失败不可误判。分别检查本地 CLI、Flow、Daemon Job 的最终状态。
2. **再整合搭建入口**：两个纯别名先从 Agent 首选列表去重；统一工具挂载与参数解析。用同一隔离工程比较旧入口与新入口的 XML、工具顺序、链接、备份和预览副作用。
3. **再做摘要**：用成功、部分成功、失败、无记录四类固定样例测输出体积，同时验证检查点与恢复错误可见、Flow 字段引用不变。
4. **最后联调三端**：验证提交、领取、取消、断网恢复、制品回传及本机作为 Runner 的行为，分别记录任务与连接方向。

上轮另有三项跨域问题应继续跟踪：`xml_store.project_write_lock()` 使用备份根目录定位锁，同一工程不同状态目录可以同时持锁；`job_manager._execute_claimed()` 在启动事件落盘失败后可能遗留运行标记并阻塞队列；`domains/flow.py` 默认兼容执行允许部分规划失败继续运行，已有测试 `test_finally_mutation_is_enforced_only_by_strict_plan` 记录这一行为。前两项上轮在隔离目录复现，第三项通过既有测试确认。它们分别影响多工作区写入、调度恢复及自动化约束，宜先于扩大并发处理。
