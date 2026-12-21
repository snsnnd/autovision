# Agent 任务路由与最小阅读集

本文件是给编码 Agent 的第一入口。目标是：先判断任务边界，再只读取对应模块，避免全量扫描 `vision_cli`。

## 任务路由表

仅在讨论或实施下一版底层重构时，从 [L0 设计索引](../refactor/README.md) 按问题选读，源码映射与待验收项见 [迁移与验收](../refactor/l0/05-acceptance.md)。不要把设计示例当作当前可用的 CLI 契约。

| 任务描述 | 先读 | owner source | 主要测试 |
|---|---|---|---|
| 新增/修改 CLI 命令、通用信封或输出 profile | `docs/cli/contracts.md`、对应功能域文档 | `vision_cli/cli.py`、`vision_cli/envelope.py`、`vision_cli/domains/<domain>.py`、`vision_cli/domains/onboard.py` | `tests/test_cli_contracts.py`、`tests/test_cli_subcommands.py`、`tests/test_agent_ready_cli.py`、`tests/test_output_profile.py` |
| 修改写入语义 / 判断"到底改没改" / 新增写命令 | `docs/contracts/write-semantics.md`、`docs/cli/write-and-batch.md`、`docs/acceptance/README.md` | `vision_cli/envelope.py`、`vision_cli/xml_store.py`、`vision_cli/domains/runtime.py`、`vision_cli/persist_store.py` | `tests/test_online_write_safety.py`、`tests/test_default_gates.py`、`tests/test_command_docs.py` |
| Workspace 本地隔离复制 / 核心适配 | `docs/cli/workspace.md` | `vision_cli/commands/workspace.py`、`vision_cli/commands/registry.py`、`vision_cli/domains/workspace.py` | `tests/test_cli_workspace.py` |
| 修改 XML 校验/写入/备份/工程管理/蓝图 | `docs/cli/write-and-batch.md`、`docs/cli/projects.md` | `vision_cli/xml_store.py`、`vision_cli/blueprint_engine.py`、`vision_cli/layout.py`、`vision_cli/domains/project.py` | `tests/test_cli_contracts.py`、`tests/test_cli_subcommands.py`、`tests/test_agent_ready_cli.py` |
| 修改任意步骤编排器（`flow`）/可组合 gate/基础 recipe | `docs/cli/write-and-batch.md`、`docs/cli/discovery.md`、`docs/cli/contracts.md` | `vision_cli/domains/flow.py`、`vision_cli/domains/onboard.py`、`vision_cli/progress_channel.py`、`vision_cli/cli.py` | `tests/test_flow_domain.py`、`tests/test_flow_problems_only.py`、`tests/test_flow_run_store.py`、`tests/test_flow_compensation.py`、`tests/test_flow_control.py`、`tests/test_flow_gate.py`、`tests/test_recipe_run.py` |
| 修改 L5 实验数据/统计/注册表/漂移/迁移/触发（`experiment`） | `docs/cli/experiment-data.md`、`docs/cli/experiment-decision.md`、`docs/cli/experiments.md` | `vision_cli/experiment_data.py`、`vision_cli/experiment_stats.py`、`vision_cli/experiment_decision.py`、`vision_cli/experiment_store.py`、`vision_cli/drift.py`、`vision_cli/transfer.py`、`vision_cli/production_feedback.py`、`vision_cli/domains/experiment.py`、`vision_cli/commands/experiment.py` | `tests/test_experiment_data.py`、`tests/test_experiment_stats.py`、`tests/test_experiment_decision.py`、`tests/test_experiment_store.py`、`tests/test_drift.py`、`tests/test_transfer.py`、`tests/test_production_feedback.py`、`tests/test_experiment_cli.py` |
| 修改 CLI 产品边界、命令元数据、能力发现或 transport/session/target 路由 | `docs/cli/product-boundaries-and-roadmap.md`、`docs/cli/contracts.md`、`docs/cli/runtime.md` | `vision_cli/command_registry.py`、`vision_cli/runtime_route.py`、`vision_cli/cli.py`、`vision_cli/commands/*`、`vision_cli/host_client.py`、`vision_cli/native_client.py`、`scripts/generate_command_index.py` | `tests/test_command_registry.py`、`tests/test_command_docs.py`、`tests/test_cli_split.py`、`tests/test_runtime_route.py`、`tests/test_cli_routing.py`、`tests/test_cli_contracts.py` |
| 修改声明式自动跟随规则（`automation`） | `docs/cli/automation.md` | `vision_cli/automation.py`、`vision_cli/commands/automation.py`、`vision_cli/cli.py`（`_local_handler`）、`vision_cli/daemon.py`（`execute_cli` 钩子） | `tests/test_automation_rules.py` |
| 新增/修改外挂小工具插件（`plugin`，drop-in 防火墙/串口/TCP 等） | `docs/cli/plugins.md` | `vision_cli/plugins.py`、`vision_cli/domains/plugin.py`、`vision_cli/commands/plugin.py`、`client/bridge.py`（`/api/ipc/plugins*`）、`client/web/src/pages/ToolsPage.tsx`、`plugins/firewall/`、`plugins/quick-autostart/` | `tests/test_plugin_system.py` |
| 修改完整 MVP 环境基线（inventory/分类/隔离恢复） | `docs/cli/environment-baseline.md` | `vision_cli/env_snapshot.py`、`vision_cli/domains/env.py`、`vision_cli/commands/env.py` | `tests/test_env_snapshot.py` |
| 修改外部工程变更哨兵（快照/参数 Diff/external.change） | `docs/cli/change-sentinel.md` | `vision_cli/change_sentinel.py`、`vision_cli/domains/watch.py`、`vision_cli/commands/watch.py`、`vision_cli/history_store.py` | `tests/test_change_sentinel.py` |
| 修改 CLI 使用记录、性能统计与跨会话记忆（`history`） | `docs/cli/contracts.md`、`docs/cli/performance.md` | `vision_cli/history_store.py`、`vision_cli/domains/history.py`、`vision_cli/domains/onboard.py` | `tests/test_history_domain.py`、`tests/test_perf_instrumentation.py` |
| 修改经验笔记（`memo`）与工程分享（`brief`/`share`） | `docs/cli/projects.md` | `vision_cli/memo_store.py`、`vision_cli/domains/memo.py`、`vision_cli/share_bundle.py`、`vision_cli/domains/project.py` | `tests/test_memo_and_share.py` |
| 修改 Hub 知识库/工程发布拉取/依赖同步与远程 Runner/部署（`hub`，含 `publish --env-root` 可选清单） | `docs/cli/hub.md`、`docs/cli/hub-vision-closed-loop.md`、`docs/cli/ops-readiness.md`、`docs/cli/contracts.md`；环境清单另读 `docs/cli/environment-baseline.md` | `vision_cli/hub_client.py`、`vision_cli/hub_bundle.py`、`vision_cli/hub_runner.py`、`vision_cli/env_snapshot.py`、`vision_cli/commands/hub.py`、`vision_cli/domains/hub.py` | `tests/test_hub_domain.py`、`tests/test_env_snapshot.py`、`tests/test_hub_runner_and_jobs.py`、`tests/test_ops_fault_matrix.py` |
| 修改桌面客户端工作台（`vcli ui` / `client/`）或 Tune Lab SSE 客户端 | `docs/client-design.md`、`docs/cli/README.md`、`docs/cli/hub.md`、`docs/cli/tune-lab-sse.md` | `client/bridge.py`、`client/desktop_app.py`、`client/web/src/`、`vision_cli/domains/ui.py`、`tools/tune_lab_sse.py` | `tests/test_client_edge.py`、`tests/test_tune_lab_sse.py` |
| 修改 `.state` 磁盘回收与检查点管理 | `docs/cli/runtime.md`、`docs/cli/README.md` | `vision_cli/domains/state.py`、`vision_cli/domains/runtime.py` | `tests/test_state_and_checkpoints.py` |
| 修改算法/模板制作（`.mem`）、在线/隔离调参（`live-tune`/`tune-runs`）与本地文档（`doc`）/C脚本 | `docs/cli/discovery.md`、`docs/cli/tuning-runs.md`、`docs/cli/workspace.md` | `vision_cli/catalog.py`、`vision_cli/template_mem.py`、`vision_cli/image_dataset.py`、`vision_cli/tune_run_store.py`、`vision_cli/tune_analytics.py`、`vision_cli/tuning_live.py`、`vision_cli/tuning_isolated.py`、`vision_cli/domains/algo.py`、`vision_cli/domains/script.py`、`vision_cli/domains/doc.py` | `tests/test_script_domain.py`、`tests/test_agent_ready_cli.py`、`tests/test_auto_tune.py`、`tests/test_live_tune.py`、`tests/test_tuning_isolated.py`、`tests/test_tune_runs_cli.py`、`tests/test_tune_progress.py`、`tests/test_image_dataset.py`、`tests/test_tune_run_store.py`、`tests/test_tune_analytics.py`、`tests/test_workspace_link_mode.py` |
| 原生 MVP bridge、serve/session、Schema、shape、事件、脚本/命令或 native/HTTP 迁移 | `docs/native-kernel-refactor.md`、`docs/cli/runtime.md` | `vision_cli/native_client.py`、`vision_cli/native_session.py`、`vision_cli/native_events.py`、`vision_cli/host_client.py`、`vision_cli/domains/runtime.py`、`vision_cli/domains/algo.py`、`vision_cli/domains/script.py`、`vision_cli/domains/comm.py`、`vision_cli/domains/host.py`、`vision_cli/domains/diagnose.py`、`tools/native_bridge/mvp_bridge.cpp` | `tests/test_native_bridge.py`、`tests/test_native_session.py`、`tests/test_native_refactor_gaps.py`、`tests/test_runtime_synchronization.py`、`tests/test_auto_tune.py`、`tests/test_host_native.py`、`tests/test_comm_native.py`、`tests/test_topology_trace.py`、`tests/test_native_refactor_script.py` |
| 修改 daemon 单实例锁/collector job 持久化/native session registry/SSE 事件流/控制面/持久 Job 队列（`/v1/jobs`） | `docs/cli/daemon-and-buffer.md` | `vision_cli/daemon.py`、`vision_cli/event_bus.py`、`vision_cli/progress_channel.py`、`vision_cli/job_store.py`、`vision_cli/job_manager.py`、`vision_cli/buffer_store.py`、`vision_cli/native_session.py` | `tests/test_daemon_and_buffer.py`、`tests/test_daemon_events.py`、`tests/test_daemon_control.py`、`tests/test_daemon_maintenance.py`、`tests/test_daemon_jobs.py`、`tests/test_job_store.py`、`tests/test_job_manager.py`、`tests/test_native_session.py` |
| 修改 `--persist` 计划存储、原子写入/并发冲突 | `docs/native-kernel-refactor.md` Phase 9、`docs/cli/runtime.md` | `vision_cli/persist_store.py`、`vision_cli/domains/runtime.py` | `tests/test_persist_store.py` |
| 修改 CLI 启动性能/lazy import/轻量命令常量 | `docs/native-kernel-refactor.md` Phase 11 | `vision_cli/cli.py`、`vision_cli/command_specs.py` | `tests/test_command_specs.py` |
| 修改运行态属性（`native 18066` 优先 / WebApi 回退）、cmd、取图帧一致性或性能采样/报告查看 | `docs/cli/runtime.md`、`docs/cli/perf-report-viewer.md` | `vision_cli/host_client.py`、`vision_cli/native_client.py`、`vision_cli/domains/runtime.py`、`vision_cli/evidence.py`、`tools/mask_perf_monitor.py`、`tools/perf_report_viewer.py`、`scripts/build_perf_report_viewer.ps1` | `tests/test_cli_contracts.py`、`tests/test_cli_subcommands.py`、`tests/test_online_write_safety.py`、`tests/test_mask_perf_monitor.py`、`tests/test_perf_report_viewer.py`、`tests/test_native_bridge.py` |
| 修改宿主启动/停止/原生状态汇总 | `docs/cli/host.md`、`docs/cli/session.md` | `vision_cli/win_ui.py`、`vision_cli/domains/host.py`、`vision_cli/session_runner.py`、`vision_cli/ui_scripts.py` | `tests/test_cli_subcommands.py`、`tests/test_host_login_and_start.py`、`tests/test_host_native.py`、`tests/test_default_gates.py`、`tests/test_session_and_host_diag.py` |
| 修改 Windows OpenSSH 引导、远程会话/客户端打包设计 | `docs/cli/remote.md`、`docs/cli/packaging.md` | `vision_cli/ssh_bootstrap.py`、`tools/ssh_bootstrap.ps1` | `tests/test_ssh_bootstrap.py` |
| 修改常驻 daemon、后台采集或环形缓冲区 | `docs/cli/daemon-and-buffer.md`、`docs/cli/contracts.md` | `vision_cli/daemon.py`、`vision_cli/buffer_store.py`、`vision_cli/domains/daemon.py`、`vision_cli/domains/buffer.py` | `tests/test_daemon_and_buffer.py`、`tests/test_native_refactor_gaps.py` |
| 修改/扩展现场网卡、MVS GigE、原生相机触发快照或通讯自检 | `docs/cli/field-tools.md` | `vision_cli/mvs_client.py`、`vision_cli/domains/cam.py`、`vision_cli/domains/comm.py` | `tests/test_script_domain.py`、`tests/test_comm_native.py`、`tests/test_native_refactor_gaps.py` |

## Agent 执行前检查清单

```text
[ ] 我知道任务属于哪个 CLI 功能域
[ ] 我只读了该域 L2 文档和 owner source
[ ] 我确认了输入/输出 JSON 契约（向后兼容）
[ ] 我知道是否会写 XML、启动宿主或访问网络
[ ] 我知道最小测试命令
[ ] 我用五态（`Unchanged`/`Verified`/`Rejected`/`Mismatch`/`Unknown`）描述写入结果，没有拿 `ok=true` 冒充写入成功
[ ] 全量测试使用 Windows PowerShell + Windows Python 执行；不要用 WSL/Linux Python 的失败结果判定仓库状态（SHM/UAC/DLL/路径测试依赖 Windows）
[ ] 我没有把模型提示词当作安全边界（写入必须保留 --apply / assert_no_holders / 预编译护栏）
```

## 不要混淆的概念

- `--json` / `--min-json`：输出机器可读结果，不代表写入。
- `--apply`：离线工程/脚本/宏保存的实际落盘开关。
- `attr set`：在线运行态写入（优先走原生 `18066` 独立 `get` 读回校验，或 HTTP WebApi 回退），不使用离线 `--apply`（加 `--persist` 才排队写入，可配合 `host native-save` 或 `host stop` 落盘）。
- `project sync` / `blueprint-apply`：单 XML 文件原子事务；跨域任意步骤组合请用 `flow run`。
