# Harness 功能索引

`harness` 是建立在 `vision_cli` 之上的编排层，负责把需求、Agent、蓝图、工程构建、验证、调优、人工复核、部署、证据和 Web 工作台串成闭环。

入口：

- `harness/__main__.py`：命令行入口。
- `harness/__init__.py`：公开 Python API。
- `harness/server.py`：UI/API/SSE 服务。

## 功能分区

| 功能域 | 文档 | owner source | 耦合 |
|---|---|---|---|
| 总体架构与生命周期 | [architecture.md](architecture.md) | `harness/__main__.py`、`loop.py` | C1-C4 |
| 权限、CLI 执行与写保护 | [policy.md](policy.md) | `gate.py`、`executor.py`、`guard.py` | C1-C3 |
| 蓝图、自动布局、工程构建 | [build.md](build.md) | `blueprint.py`、`layout.py` | C1-C3 |
| Agent 接入与 MCP | [agents.md](agents.md) | `agents.py`、`mcp_server.py` | C1-C4 |
| Pipeline、Loop、Prompt | [pipeline.md](pipeline.md) | `loop.py`、`pipeline.py` | C1-C4 |
| 验证、验收和参数优化 | [verification.md](verification.md) | `verifiers.py`、`acceptance.py`、`optimizer.py` | C1-C4 |
| 可观测性、工作区、监控 | [observability.md](observability.md) | `observer.py`、`workspace.py`、`observability.py` | C1-C4 |
| Web UI、REST、SSE | [ui.md](ui.md) | `server.py`、`ui_assets/*` | C1-C4 |
| 证据、部署、共享和 Telemetry | [delivery.md](delivery.md) | `evidence.py`、`deployer.py`、`share.py`、`telemetry.py` | C1-C4 |
| 扩展和兼容性 | [extension.md](extension.md) | 全部公共模块 | C1-C4 |

## 核心生命周期

```text
需求 goal
  ↓
RunManager / CLI harness run
  ↓
AgentAdapter 生成结构化 ProjectBlueprint
  ↓
ProjectBuilder 编译 JSON plan
  ↓
vision_cli project sync --apply
  ↓
ProjectVerifier / HostVerifier / SnapshotVerifier
  ↓
AcceptanceSpec / ParameterOptimizer
  ↓
pending_human_review
  ↓
ProjectDeployer
  ↓
Evidence + monitoring + share bundle
```

## 关键边界

- Harness 通过 `CliExecutor` 调用 CLI，不复制 XML 编辑逻辑。
- Agent 只能通过结构化输出、MCP 只读工具和受控适配器影响流程。
- `ExecutionPolicy` 是代码级安全边界，不能用 Prompt 替代。
- `WriteGuard` 保护在线参数试调，`ProjectDocument` 保护离线 XML 写入。
- UI 是同一 Python 进程提供的静态资源和 API，不是独立前端构建项目。
- `--auto-approve`、`allow_apply`、`allow_live` 是不同层级的授权，不能混为一谈。
