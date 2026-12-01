# Agent 任务路由与最小阅读集

本文件是给编码 Agent 的第一入口。目标是：先判断任务边界，再只读取对应模块，避免全量扫描 `vision_cli` 和 `harness`。

## 任务路由表

| 任务描述 | 先读 | owner source | 主要测试 |
|---|---|---|---|
| 新增/修改 CLI 命令 | `docs/cli/contracts.md`、对应功能域文档 | `vision_cli/cli.py`、`vision_cli/domains/<domain>.py` | `tests/test_cli_contracts.py`、`tests/test_cli_subcommands.py` |
| 修改 XML 校验/写入/备份/工程管理 | `docs/cli/write-and-batch.md`、`docs/cli/projects.md` | `vision_cli/xml_store.py`、`vision_cli/domains/project.py` | `tests/test_cli_contracts.py`、`tests/test_cli_subcommands.py`、`tests/test_harness_build_and_gate.py` |
| 修改 WebApi 属性、cmd 或取图帧一致性 | `docs/cli/runtime.md` | `vision_cli/host_client.py`、`vision_cli/domains/runtime.py` | `tests/test_cli_contracts.py`、`tests/test_cli_subcommands.py` |
| 修改宿主启动/停止/状态汇总 | `docs/cli/host.md` | `vision_cli/win_ui.py`、`vision_cli/domains/host.py` | `tests/test_cli_subcommands.py` |
| 维护 Pi 智能体与原生扩展 | `docs/harness/agents.md` | `harness/agents.py`、`.pi/extensions/vision_cli.ts`、`harness/mcp_server.py` | `tests/test_harness_loop_and_agents.py`、`tests/test_harness_ui_server.py` |
| 修改蓝图/工程编译 | `docs/harness/build.md` | `harness/blueprint.py`、`harness/layout.py` | `tests/test_harness_build_and_gate.py` |
| 修改闭环阶段、子步骤与提示词注入 | `docs/harness/pipeline.md` | `harness/loop.py`、`harness/pipeline.py` | `tests/test_harness_loop_and_agents.py`、`tests/test_harness_ui_server.py` |
| 修改校验/验收/优化 | `docs/harness/verification.md` | `harness/verifiers.py`、`acceptance.py`、`optimizer.py` | `tests/test_harness_build_and_gate.py` |
| 修改 Web UI/API/SSE | `docs/harness/ui.md` | `harness/server.py`、`harness/ui_assets/*` | `tests/test_harness_ui_server.py` |
| 修改证据/共享包/监控 | `docs/harness/delivery.md` | `harness/evidence.py`、`share.py`、`observability.py` | UI、loop、build 测试 |
| 修改权限/写入边界 | `docs/harness/policy.md`、`docs/cli/write-and-batch.md` | `harness/gate.py`、`executor.py`、`guard.py` | PolicyGate、WriteGuard 测试 |

## 修改边界规则

### 只改 CLI

如果任务只涉及 XML、WebApi 或宿主：

- 不要修改 `harness/loop.py`；
- 不要把 Harness 逻辑塞入 `vision_cli/domains/*`；
- 保持 JSON envelope 和退出码不变；
- Harness 通过 `CliExecutor` 消费 CLI，不要反向依赖 Harness 内部状态。

### 只改 Harness

如果任务只涉及编排、Agent、UI 或验收：

- 优先调用 CLI，不要复制 XML 修改逻辑；
- 不要在 `harness` 中重新实现 `set-attributes`、XML 校验或 WebApi 协议；
- 所有有副作用的 CLI 调用必须经过 `ExecutionPolicy`。

### 跨域修改

只有以下情况允许同时改 CLI 和 Harness：

- CLI 新增了 Harness 必须消费的命令/字段；
- CLI JSON 契约发生不兼容变化；
- 新增运行时验证能力需要 CLI 和 `HarnessObserver` 协作。

跨域修改必须同时更新：

1. CLI 契约文档；
2. Harness 接口文档；
3. `CliExecutor` 或调用方；
4. 对应 Stub/集成测试。

## Agent 执行前检查清单

```text
[ ] 我知道任务属于哪个功能域
[ ] 我只读了该域 L2 文档和 owner source
[ ] 我确认了输入/输出 JSON 契约
[ ] 我知道是否会写 XML、启动宿主或访问网络
[ ] 我知道最小测试命令
[ ] 我没有把模型提示词当作安全边界
[ ] 我没有绕过 ExecutionPolicy/WriteGuard
```

## 不要混淆的概念

- `--json`：输出机器可读结果，不代表写入。
- `--apply`：离线工程/配置修改的实际落盘开关。
- `attr set`：在线 WebApi 写入，使用严格读回确认，不使用离线 `--apply`。
- `ProjectBuilder`：蓝图编译器，不等于 Agent。
- `VisionHarnessLoop`：编排 Agent 和验证阶段，不等于 CLI。
- `AgentAdapter`：模型进程适配器，不是安全策略。
