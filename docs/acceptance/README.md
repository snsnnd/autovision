# 验收台账（当前实现，绑定真实测试）

现场执行入口：[全量实测与压测方案](field-plan.md) · [逐命令测试清单](field-checklist.md)。两份文档为待执行计划，不计入下表的已验证证据。

现场记录：[2026-12-17 第一轮实测与短压测](field-20261217a.md) · [StartProject 冷启动与 bridge 复测](field-20261217a-fixes.md#startproject) · [第二轮双版本和恢复测试](field-20261217b.md)。

本台账回答一个问题：**现在就别的东西，仓库里到底有哪条测试能证明？**

与 [L0 迁移验收](../refactor/l0/05-acceptance.md) 的 W/R/V/O 编号不同：那些编号是**未来设计需求**，明确写着"不是现有测试名"；本台账每一条都必须绑定仓库内真实存在的 `tests/<file>.py::<Class>.<method>`，并且状态只能写 **通过（离线自动化）** 或 **未验证**。

写入状态用词见 [写入语义契约](../contracts/write-semantics.md)（`Unchanged` / `Verified` / `Rejected` / `Mismatch` / `Unknown`）。

## 字段口径

| 字段 | 含义 |
|---|---|
| 输入 | 实际下发的命令或构造的调用参数 |
| 初始状态 | 测试夹具开始前的目标状态（值、锁、队列、宿主） |
| 预期 | 必须观察到的结果，不只 `ok` |
| 写入次数 | 允许发生的"写入调用"次数；0 表示断言未写 |
| 退出码 / phase | `returncode` 与 `phase` |
| 失败语义 / 五态 | 失败时目标应处于什么状态 |
| 绑定测试 | `tests/<file>.py::<Class>.<method>` |

## A · 在线运行时写入（`attr set`）

| ID | 场景 | 输入 | 初始状态 | 预期 | 写入次数 | 退出码 / phase | 失败语义 / 五态 | 绑定测试 | 状态 |
|---|---|---|---|---|---|---|---|---|---|
| A01 | checkpoint 先于写入并附回执 | `attr_set(["A.x=2","A.y=3"], checkpoint=True)` | 无 checkpoint | 调用顺序 `checkpoint → set`，`effect_tier=applied_to_host_runtime`，`persist_queued=false` | 1 | 0 / ok | 成功路径：`Verified`（运行时） | `tests/test_online_write_safety.py::AttrSetSafetyTests.test_checkpoint_runs_before_write_and_adds_receipt_fields` | 通过（离线自动化） |
| A02 | 无安全标志保持旧行为 | `attr_set(["A.x=2"])` | 无 checkpoint | 不调用 checkpoint、不做 postflight，字段不新增 | 1 | 0 / ok | 成功路径：`Verified` | `tests/test_online_write_safety.py::AttrSetSafetyTests.test_without_flags_preserves_legacy_behavior` | 通过（离线自动化） |
| A03 | 写入失败 + 回滚成功 | `attr_set(..., checkpoint=True, rollback_on_failure=True)`，`set` 抛错 | 有 checkpoint | 回滚调用 1 次；抛 `ValidationError` 且保留原始错误与 `details.rollback.ok` | 1 | 4 / validation | 曾写入并回滚：`Mismatch`（**不是** `Unchanged`） | `tests/test_online_write_safety.py::AttrSetSafetyTests.test_write_failure_rolls_back_and_keeps_original_error` | 通过（离线自动化） |
| A04 | 写入失败但未要求回滚 | 同上，不传 `rollback_on_failure` | 有 checkpoint | 不回滚，报错保留 checkpoint 证据 | 1 | 4 / validation | 目标可能已被改：`Unknown` | `tests/test_online_write_safety.py::AttrSetSafetyTests.test_write_failure_without_rollback_flag_does_not_rollback` | 通过（离线自动化） |
| A05 | postflight 多帧一致 | `attr_set(..., verify=[...], verify_frames=2)` | 读回始终一致 | 读回 2 次，`postflight.ok=true`，检查项全通过 | 1 | 0 / ok | 成功路径：`Verified` | `tests/test_online_write_safety.py::PostflightTests.test_postflight_ok_across_frames` | 通过（离线自动化） |
| A06 | postflight 不一致并回滚 | 同上但读回值不符，带 `rollback_on_postflight_failure` | 有 checkpoint | `partial=true`，`details.postflight.ok=false`，回滚 1 次 | 1 | 4 / validation | 写入后复检失败：`Mismatch` | `tests/test_online_write_safety.py::PostflightTests.test_postflight_mismatch_marks_partial_and_rolls_back` | 通过（离线自动化） |
| A07 | `--rollback-on-failure` 不得静默失效（已修缺陷 #3） | CLI `attr set A.x=2 --rollback-on-failure` | 解析期 | handler 收到 `checkpoint=True` 且 `rollback_on_failure=True`；显式 `--no-checkpoint` 仍可关闭 | 0（未执行写） | 0 / ok | 若丢失标志即回归：`Unknown` | `tests/test_online_write_safety.py::AttrSetCliWiringTests.test_rollback_on_failure_implies_a_checkpoint` | 通过（离线自动化） |
| A08 | `--persist` 目标工程在写入前解析（已修缺陷 #4） | `attr_set(..., checkpoint=True, persist=True)`，读不到工程 | 宿主读失败 | 写调用 0 次、checkpoint 0 次，报错提示 `--project` | **0** | 4 / validation | 写前拒绝：`Rejected` | `tests/test_online_write_safety.py::PersistTargetTests.test_unresolvable_project_fails_before_any_write` | 通过（离线自动化） |
| A09 | `--persist` 入队失败仍保留已写回执（已修缺陷 #4） | `attr_set(..., persist=True, project="stub_proj")`，入队抛错 | 写入已成功 | `partial=true`，`details` 保留 `writes` / `effect_tier` / `persist_project` | 1 | 4 / validation | 运行时已改、磁盘未排入：运行时 `Verified` / 磁盘 `Unknown` | `tests/test_online_write_safety.py::PersistTargetTests.test_queue_failure_keeps_the_written_receipt` | 通过（离线自动化） |
| A10 | `--persist` 成功后仍排队 | `attr_set(..., checkpoint=True, persist=True, project="stub_proj")` | 无持久化计划 | `persist_queued=true`，`effect_tier=applied_to_host_runtime_queued_persist` | 1 | 0 / ok | 运行时 `Verified` / 磁盘 `Unchanged`（待落盘） | `tests/test_online_write_safety.py::AttrSetSafetyTests.test_persist_still_queues_after_checkpoint` | 通过（离线自动化） |
| A11 | 信封统一暴露写入五态 | 任意成功/失败命令 `--json` | — | 顶层 `write_state` ∈ 五态；只读命令成功与失败均为 `unchanged`，写命令参数错误为 `rejected`；直连与 daemon 一致 | **0** | — | 推导不得声称 `unchanged`，除非能证明未写 | `tests/test_write_receipts.py::EnvelopeWriteStateTests.test_read_only_success_reports_unchanged`、`tests/test_write_receipts.py::DaemonEnvelopeTests.test_daemon_dispatch_exposes_the_same_write_state` | 通过（离线自动化） |
| A13 | 参数错误可结构化重试 | `--json project validate`（缺参数） | — | `data.issue=missing_required`，`domain`/`action`/`missing` 齐备，`write_state=unchanged` | **0** | 2 / parse | 解析失败可证明未执行任何写 | `tests/test_write_receipts.py::EnvelopeWriteStateTests.test_parse_error_is_structured_for_retry` | 通过（离线自动化） |
| A14 | 预览回执给出可执行下一步 | `--json state gc`（预览） | 存在可回收项 | 顶层 `next.argv` 以 `--apply` 结尾、`reason=apply_preview`；实际执行时不带 `next` | 0 | 0 / ok | 预览 = `Unchanged` 且带 `next` | `tests/test_write_receipts.py::EnvelopeWriteStateTests.test_preview_receipt_hands_over_the_apply_command`、`tests/test_write_receipts.py::EnvelopeWriteStateTests.test_executed_write_has_no_next` | 通过（离线自动化） |
| A15 | 失败回执带错误元数据 | 任意失败命令 `--json` | — | `code` 为标准码，`owner` ∈ 六类，`retryable` 取表值且显式判定优先 | 0 | 非零 | 表外码降级为 `INTERNAL_ERROR` + `unknown_code`，不静默丢弃 | `tests/test_error_codes.py::EnvelopeErrorMetaTests.test_known_code_gets_owner_and_retryable`、`tests/test_error_codes.py::EnvelopeErrorMetaTests.test_unknown_code_collapses_but_is_preserved` | 通过（离线自动化） |

## B · 调参写回（`auto-tune` / `live-tune`）

| ID | 场景 | 输入 | 初始状态 | 预期 | 写入次数 | 退出码 / phase | 失败语义 / 五态 | 绑定测试 | 状态 |
|---|---|---|---|---|---|---|---|---|---|
| T01 | `--apply` 写回失败不得报成功（已修缺陷 #1） | `algo auto-tune --apply`，写回抛错 | 已找到 best | `returncode=4`、`phase=validation`，运行记录 `status=apply_failed`，不得按"找到 best"返回成功 | 1（失败） | 4 / validation | 写回失败：`Unknown`~`Mismatch`，不得声称 `Unchanged` | `tests/test_auto_tune.py::AutoTuneTests.test_apply_write_failure_is_not_reported_as_success` | 通过（离线自动化） |
| T02 | `--apply` 成功保持 0 退出 | `algo auto-tune --apply`，写回成功 | 已找到 best | `returncode=0`，运行记录正常 | 1 | 0 / ok | 成功路径：`Verified` | `tests/test_auto_tune.py::AutoTuneTests.test_apply_success_keeps_zero_exit` | 通过（离线自动化） |
| T03 | live-tune 回滚失败不得报成功（已修缺陷 #2） | `algo live-tune`，`attr_rollback` 抛 `RuntimeFailure` | 已选 best | `returncode=4`、`phase=validation`、`partial=true`，`restored.ok=false`，错误含"回滚基线失败" | 1 | 4 / validation | 回滚失败：`Mismatch` 且仍保留 best 证据 | `tests/test_live_tune.py::LiveTuneTests.test_rollback_failure_is_not_reported_as_success` | 通过（离线自动化） |

## C · 任务队列与写锁

| ID | 场景 | 输入 | 初始状态 | 预期 | 写入次数 | 退出码 / phase | 失败语义 / 五态 | 绑定测试 | 状态 |
|---|---|---|---|---|---|---|---|---|---|
| J01 | Job 启动段异常不得卡死队列（已修缺陷 #6） | `process_next()`，`_update_job(status=running)` 抛错 | 两个同资源 Job 排队 | 第一个 `JOB_START_FAILED`；`_running_id=None`、`_controls={}`、租约释放；第二个可正常成功 | 1（失败） | 异常上抛 / 首个 Job failed | 启动阶段失败：`Unknown`（作业未执行，但状态已持久化） | `tests/test_job_manager.py::StartPhaseFailureTests.test_start_phase_failure_does_not_wedge_the_queue` | 通过（离线自动化） |
| J02 | 工程写锁跨 `--state-dir` 互斥（已修缺陷 #5） | 两个备份根对同一 XML 加锁 | 锁一已持有 | 第二个 `project_write_lock` 抛 `ConflictError`；持有者释放后可重新获取 | 0 | — / conflict | 拒绝进入临界区：`Rejected` | `tests/test_default_gates.py::ProjectWriteLockTests.test_lock_is_shared_across_state_dirs` | 通过（离线自动化） |

## D · 离线写入硬门禁

| ID | 场景 | 输入 | 初始状态 | 预期 | 写入次数 | 退出码 / phase | 失败语义 / 五态 | 绑定测试 | 状态 |
|---|---|---|---|---|---|---|---|---|---|
| F09 | 回滚语义与多作用域覆盖 | `attr set` 写失败后回滚、`live-tune` 回滚失败、`state gc` 预览/执行、`script write --live` | 见各行 | 回执带 `scope_states`；命令明确知道结果时用 `write_state` 覆盖推导（写后回滚 = `mismatch`，绝不是 `unchanged`） | 见各行 | 4 / validation 等 | 写后回滚或回滚失败不得报成未变更 | `tests/test_online_write_safety.py::AttrSetSafetyTests.test_write_failure_rolls_back_and_keeps_original_error`、`tests/test_live_tune.py::LiveTuneTests.test_rollback_failure_is_not_reported_as_success`、`tests/test_state_and_checkpoints.py::StateAndCheckpointsTests.test_checkpoint_list_del_and_state_gc_preserves_memos_and_flows` | 通过（离线自动化） |
| F01 | 预览不产生任何文件 | `project new` 不带 `--apply` | 目标目录为空 | 目标工程与 `.state` 均未被创建 | **0** | 0 / ok | `Unchanged` | `tests/test_project_camera_scaffold.py::CameraScaffoldTests.test_project_new_preview_writes_nothing` | 通过（离线自动化） |
| F02 | 宿主持有工程时拒绝写入 | `workspace create`，工程被持有 | 宿主占用工程 | 返回冲突并给出预览提示，不复制 | **0** | 3 / conflict | `Rejected` | `tests/test_cli_workspace.py::WorkspaceAdapterTests.test_holder_conflict_and_preview_hint` | 通过（离线自动化） |
| F03 | baseline 冲突拒绝覆盖 | 打开后磁盘内容被第三方修改再提交 | 已保存 baseline | 检测到差异并拒绝提交 | **0** | 3 / conflict | `Rejected` | `tests/test_cli_contracts.py::XmlStoreContractTests.test_baseline_conflict_detection` | 通过（离线自动化） |
| F04 | C 脚本预编译失败拒绝写入 | `script write`，`MVPScriptTest` 编译失败 | 目标脚本不存在/原样 | 返回非零 JSON，错误可读，不落盘 | **0** | ≠0 / validation | `Rejected` | `tests/test_script_domain.py::ScriptDomainTests.test_script_test_compile_failure_returns_nonzero_json` | 通过（离线自动化） |
| F05 | 脚本写入预览/GBK/编译门禁/备份 | `script write` 预览与 `--apply` | 目标脚本已存在 | 预览不写；`--apply` 走预编译 + GBK + 备份 | 1（`--apply` 时） | 0 / ok | 成功：`Verified` | `tests/test_script_domain.py::ScriptDomainTests.test_script_write_preview_compile_guard_gbk_and_backup` | 通过（离线自动化） |
| F06 | 原生 IO XML 预览不写、apply 读回校验 | `comm xml-set` 预览与 `--apply` | 宿主在线 | 预览不写运行态；`--apply` 读回验证 | 1（`--apply` 时） | 0 / ok | 成功：`Verified`（运行时） | `tests/test_comm_native.py::NativeCommTests.test_xml_set_preview_does_not_write_and_apply_verifies_readback` | 通过（离线自动化） |
| F07 | 回执 tier 词表不得漂移 | AST 扫描 `vision_cli/**/*.py` 的 `effect_tier` 字面量 | 全仓 | 所有值属于契约词表；注册表潜在效果 tier 走独立白名单 | **0** | — / — | 出现非词表值即失败，避免调用方把未知 tier 当成"未变更" | `tests/test_write_receipts.py::EffectTierVocabularyTests.test_effect_tier_literals_use_the_documented_vocabulary` | 通过（离线自动化） |
| F08 | 状态回收预览与执行口径一致 | `state gc`（预览 vs `--apply`） | 超限 backups/shares/replays/history | 预览报告的 `reclaimed_bytes` 与真实执行一致（含只在 `--apply` 时截断的 history） | 1（`--apply` 时） | 0 / ok | 预览低估即回归 | `tests/test_state_and_checkpoints.py::StateAndCheckpointsTests.test_checkpoint_list_del_and_state_gc_preserves_memos_and_flows` | 通过（离线自动化） |
| F09 | Edge 运行包更新预览/校验/切换与状态保留 | `edge-update --manifest <latest.json>` 预览与 `--apply` | 已有旧 release 与 state，运行包 SHA-256 与路径校验 | 预览不写；`--apply` 验 SHA-256、安全解压、切换 current.txt、保状态/清旧版；坏校验/越界包不破坏旧版 | 1（`--apply` 时） | 0 / ok | 校验失败保留旧 current；不跨版本改写状态 | `tests/test_edge_update.py::EdgeUpdateTests.test_apply_verifies_extracts_switches_and_preserves_state`、`tests/test_edge_update.py::EdgeUpdateTests.test_bad_checksum_and_missing_launcher_leave_installation_unchanged` | 通过（离线自动化） |

## E · 外挂插件动作（`plugin.run`）

| ID | 场景 | 输入 | 初始状态 | 预期 | 写入次数 | 退出码 / phase | 失败语义 / 五态 | 绑定测试 | 状态 |
|---|---|---|---|---|---|---|---|---|---|
| P01 | mutating 动作缺 `--apply` 前置拒绝，带 `--apply` 透传插件写态 | `plugin run demo.set-flag`（无/有 `--apply`）；插件返回 `write_state=verified`；另有返回缺省写态的 mutating 动作 | 动作标记 `mutating:true` | 无 `--apply` 时不进入 handler，`write_state=rejected`；带 `--apply` 成功时采用插件返回的 `verified`，未声明写态时为 `unknown` | 0 / 1 | 2 / parse；0 / ok | 前置拒绝为 `Rejected`；未声明写态不得自动声称 `Verified` | `tests/test_plugin_system.py::PluginSystemTests.test_mutating_action_requires_apply_and_reports_write_state` | 通过（离线自动化） |
| P02 | Hub 插件发布默认预览、`--apply` 上传 | `plugin publish <dir>`（无/有 `--apply`），假 Hub 记录上传包 | 本地插件目录 | 预览不上传且为 `unchanged`；`--apply` 上传一次 ZIP，包 SHA-256 与本地打包一致，`write_state=verified` | 0 / 1 | 0 / ok | 预览为 `Unchanged`；仅成功回执后才声明远程 `Verified` | `tests/test_plugin_system.py::PluginSystemTests.test_market_pack_install_update_uninstall_with_fake_hub` | 通过（离线自动化） |
| P03 | Hub 插件安装/更新原子替换与冲突预览 | `plugin install demo --apply`、同版本重复安装、不同版本无 `--replace`、`plugin update demo --apply` | 目标插件目录不存在/已有旧版本 | 预览不写；安装校验 SHA-256 后落盘；重复版本不重下；不同版本无 replace 返回冲突 `rejected`；update 原子替换并更新 `.installed.json` | 0 / 1 | 0 / ok；3 / conflict | 冲突为 `Rejected`；成功安装/更新为磁盘 `Verified` | `tests/test_plugin_system.py::PluginSystemTests.test_market_pack_install_update_uninstall_with_fake_hub` | 通过（离线自动化） |
| P04 | 插件卸载预览与 `--apply` 删除 | `plugin uninstall demo`（无/有 `--apply`） | 已安装插件目录 | 预览保留目录且 `unchanged`；`--apply` 校验 manifest id 后删除并 `verified` | 0 / 1 | 0 / ok | 预览为 `Unchanged`；删除后独立确认目录不存在 | `tests/test_plugin_system.py::PluginSystemTests.test_market_pack_install_update_uninstall_with_fake_hub` | 通过（离线自动化） |
| P05 | Edge 插件市场浏览/一键安装与 Runner 安装助手 | `GET /api/ipc/plugins/market`、`POST /api/ipc/plugins/market/install`、`hub_runner._process_pending_plugin_install()` | 已绑定 Hub Runner 的 Edge；Hub 安装请求 | 市场列表/安装写入共享插件目录并带 `.installed.json`；Runner 助手领取请求、下载校验并回报成功/失败 | 0 / 1 | 0 / ok | 安装失败不破坏旧版本；Runner 回报 failed+error 不崩溃循环 | `tests/test_plugin_system.py::PluginSystemTests.test_edge_market_browser_install_and_runner_install_helper` | 通过（离线自动化） |

## 未验证边界

以下场景**没有**离线测试能证明，状态一律是"未验证"，不得计入通过率：

| ID | 场景 | 缺什么 |
|---|---|---|
| U01 | 真机宿主上 `attr set` 一次提交 + 独立读回（对应 L0 的 W01/W05） | 真实 MVPlatform + 原生 18066 / WebApi |
| U02 | 相机真实写入：`cam configure` / `cam para-check` / `cam trigger-restore` | 真实 MVS GigE 相机与网卡 |
| U03 | Hub 远端发布/部署/回滚的真实回执与远端读回 | 可达的 Hub 服务、凭据、Runner |
| U04 | 管理员/提权路径：`cam nic-set`、`remote ssh-bootstrap`、`daemon install-autostart`、`upgrade` | 管理员令牌与现场机 |
| U05 | 跨用户/跨机器的工程写锁真实竞争 | 两个真实用户会话或两台机器 |
| U06 | `queued_persist` 在 `host stop` 后确实落盘 | 真机宿主 stop 流程 |
| U07 | Edge 拆分安装器首次部署/升级运行包后的真实管理员启动、登录自启与宿主联动 | 管理员桌面会话、真实安装目录与现场运行时 |
| U08 | 外挂插件执行真实防火墙规则修改、串口持续读取与 TCP 监听/收发 | 管理员令牌、真实 Windows 防火墙、串口与下位机/PLC |
| U09 | Hub 插件市场部署后的真实浏览器上传/下载、Edge 独立窗口新开、外部原生窗口与远程机器插件同步 | 已部署 Hub、Windows 桌面 Edge/Tauri 窗口、现场机管理员会话 |

## 维护规则

1. 新增/修改写命令时，必须在本台账补一行，或显式声明"未验证"及缺什么。
2. 每行必须绑定真实测试名；`tests/test_command_docs.py` 会校验测试文件、类名、方法名存在。
3. 测试被重命名或删除时，同步改台账，否则测试失败。
4. 状态只能写 `通过（离线自动化）` 或 `未验证`；不允许写"应该通过"。
5. 现场验收证据放隔离目录或 `.state/`，不写回仓库。
