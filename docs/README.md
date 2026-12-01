# Vision Harness 文档入口

本目录是 `vision_cli` 与 `harness` 的功能文档和 Agent 工作索引。文档采用渐进式披露：先读索引，再按任务只读一个子域，避免把整个工程一次性加载进上下文。

## 阅读层级

| 层级 | 文件/目录 | 用途 |
|---|---|---|
| L0 | `docs/README.md` | 总体架构、文档导航、Agent 阅读规则 |
| L0 | `docs/agent/README.md` | 按任务定位需要阅读和修改的模块 |
| L1 | `docs/cli/README.md` | CLI 命令域、公共契约、耦合关系 |
| L1 | `docs/harness/README.md` | Harness 生命周期、子系统和接口 |
| L2 | `docs/cli/*.md` | CLI 各功能域详细设计 |
| L2 | `docs/harness/*.md` | Harness 各功能域详细设计 |
| L3 | `skills/vcli/SKILL.md` 与 `skills/vcli/topics/*.md` | 面向 Agent 的运行时操作知识；只在需要执行 MVP 操作时加载 |

## 按任务加载文档

1. 先阅读 `docs/agent/README.md`，判断任务属于 CLI、Harness 或跨域。
2. 阅读对应的 L1 索引。
3. 只加载一个相关 L2 文档；除非涉及跨域接口，不要全量阅读。
4. 查看文档列出的 owner source 和 tests。
5. 修改前确认输入/输出契约没有被其他域依赖。
6. 修改后运行对应文档中的最小测试集，再运行全量测试。

## 全局分层架构

```text
CLI 入口
  └─ vision_cli.cli
       └─ domains/*
            ├─ xml_store          离线 XML 文档和事务写入
            ├─ host_client        WebApi HTTP 协议
            ├─ win_ui             Windows 宿主/配置/窗口
            └─ config/envelope    路径、配置、JSON 信封、错误码

Harness
  ├─ CliExecutor + ExecutionPolicy   受控调用 CLI
  ├─ ProjectBlueprint/ProjectBuilder 声明式构建
  ├─ VisionHarnessLoop               Agent 驱动闭环
  ├─ Verifiers/Acceptance/Optimizer   校验、验收、调优
  ├─ Evidence/Share/Observability     证据、监控、交付
  └─ RunManager/HarnessWebServer      UI/API/SSE
```

## 耦合标记

文档中的耦合等级统一使用：

- **C0：无运行时耦合**：纯解析、格式化或静态数据结构。
- **C1：模块契约耦合**：依赖 Python 类/函数或 JSON 数据结构，但不启动宿主。
- **C2：CLI 契约耦合**：通过 `python -m vision_cli ... --json` 交互。
- **C3：工程文件耦合**：依赖 MVP XML、DLL、模板工程或 `.state`。
- **C4：宿主/外部系统耦合**：依赖 MVPlatform、WebApi、Windows API、Agent 或外部网络。

## 文档维护规则

- source 路径写仓库相对路径加函数/类符号（例如 `vision_cli/xml_store.py -> ProjectDocument.commit()`），避免硬编码易漂移的行号。
- 每个功能文档必须包含：职责、入口、输入、输出、依赖、耦合、写入/副作用、测试、扩展点。
- 新增命令或 UI 接口必须同步更新：CLI/Harness 功能文档、JSON 契约、Agent 路由索引与测试清单。
- 不把临时实验、真实密钥、运行时生成的绝对路径写入文档。
