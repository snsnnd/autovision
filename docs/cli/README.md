# Vision CLI 功能索引

`vision_cli` 是 MVPlatform/MVP 工程的结构化 CLI。它负责：

- 环境和组件发现；
- XML 工程读取、编辑、校验和对比；
- 宿主生命周期与配置；
- WebApi 属性读写和图像快照；
- 为 Harness 提供稳定的 JSON 命令接口。

入口：

- `vision_cli/__main__.py`
- `vision_cli/cli.py`

## 命令分类

| 功能域 | 命令 | 主要作用 | 耦合 |
|---|---|---|---|
| 环境发现 | `doctor`、`catalog`、`algo`、`skill` | 发现 DLL、模板、算法、运行能力 | C0-C3 |
| 工程管理 | `project` | 工程列表、新建、校验、资源、同步、diff | C1-C3 |
| 结构编辑 | `comp`、`tool`、`route` | 组件、检测器工具链、槽位和连线 | C1-C3 |
| 宿主控制 | `host` | 启停 MVPlatform/Console、配置、日志、验证 | C2-C4 |
| 在线运行时 | `attr`、`snap` | WebApi 属性、写入读回、图像和指标 | C2-C4 |
| 健康诊断 | `diagnose` | 静态、宿主、阶段探针和日志归因 | C2-C4 |

## 文档分区

- [contracts.md](contracts.md)：入口、路径、JSON、错误码、公共契约。
- [discovery.md](discovery.md)：doctor/catalog/algo/skill/diagnose。
- [projects.md](projects.md)：project 命令与 XML 语义。
- [editing.md](editing.md)：comp/tool/route 命令。
- [write-and-batch.md](write-and-batch.md)：`--apply`、备份、baseline、事务和批操作。
- [host.md](host.md)：host 启停、配置、日志、身份验证。
- [runtime.md](runtime.md)：attr 与 snap 的 WebApi、读回和帧一致性。
- [extension.md](extension.md)：如何新增命令和保持兼容。

## CLI 与 Harness 的边界

```text
Harness -> CliExecutor -> python -m vision_cli ... --json
```

CLI 不依赖 Harness。Harness 可以替换 CLI 路径和 state/project/bin 目录；CLI 不应该读取 Harness 的运行会话、Prompt 或 Agent 状态。

## 通用调用原则

```powershell
python -m vision_cli <domain> <action> --json
```

修改类操作默认只预览；必须显式使用 `--apply` 才会落盘。在线 `attr set` 是运行时写入，采用 WebApi `OK + readback`，不使用离线 XML 的 `--apply`。
