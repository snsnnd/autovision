# Vision CLI 文档入口

本目录是 `vision_cli` 的功能文档和 Agent 工作索引。文档采用渐进式披露：先读索引，再按任务只读一个子域，避免把整个工程一次性加载进上下文。

**下一版设计（未实施）：** [重构设计入口](refactor/README.md) · [L0 本机 MVP 一页使用说明](refactor/l0/README.md)。当前版本行为仍以 `docs/cli/` 为准。

## 阅读层级

| 层级 | 文件/目录 | 用途 |
|---|---|---|
| L0 | `docs/README.md` | 总体架构、文档导航、Agent 阅读规则 |
| L0 | `docs/agent/README.md` | 按任务定位需要阅读和修改的模块 |
| L1 | `docs/cli/README.md` | CLI 命令域、公共契约、耦合关系、各能力页的已验证/未验证状态 |
| L2 | `docs/contracts/write-semantics.md` | 写入五态（`Unchanged`/`Verified`/`Rejected`/`Mismatch`/`Unknown`）与现有 `effect_tier` 映射、铁律与待改造项 |
| L2 | `docs/acceptance/README.md` | 验收台账：现有测试能证明什么、未验证边界 |
| L2 | `docs/cli/*.md` | CLI 各功能域详细设计 |
| L2 | `docs/skills-prompts-and-cli-splitting.md` | 渐进式 Skills 与 CLI 发现命令分层拆分设计 |
| L2 | `docs/native-kernel-refactor.md` | 原生 MVP 内核、bridge、session、事件、shape、脚本、采集与迁移的完整重构规范 |
| L2 | `docs/cli/product-boundaries-and-roadmap.md` | CLI 产品边界、状态/路由模型、Flow 演进、Agent 能力和分阶段实施目标 |
| L2 | `docs/client-design.md` | 桌面客户端（`vision-client` / `vcli ui`）核心设计规范：只读透视与产线总控台定位、非目标、防闪烁与引擎解耦 |
| L3 | `skills/vcli/SKILL.md` 与 `skills/vcli/topics/*.md` | 面向外部智能体的运行时操作知识；只在需要执行 MVP 操作时加载 |

## 按任务加载文档

1. 先阅读 `docs/agent/README.md`，判断任务属于哪个 CLI 功能域。
2. 阅读 `docs/cli/README.md`。
3. 只加载一个相关 L2 文档；除非涉及公共契约，不要全量阅读。
4. 查看文档列出的 owner source 和 tests。
5. 修改前确认输入/输出 JSON 契约兼容。
6. 修改后运行对应测试集，再运行全量测试。

## 分层架构

```text
CLI 入口
  └─ vision_cli.cli (按域惰性加载 + command_specs.py)
       └─ domains/*（flow 编排、daemon/collect/buffer、algo bench/auto-tune、diagnose 等）
            ├─ xml_store / blueprint_engine        离线 XML 文档、蓝图编译与事务写入
            ├─ native_client / native_session / native_events
            │                                      MVP_BaseLib 原生 18066 / 无头 worker 与事件队列（首选）
            ├─ host_client                         传输中立路由（Native 18066 优先，HTTP WebApi 兼容回退）
            ├─ win_ui / mvs_client                 Windows 宿主/网卡/MVS GigE/通讯
            └─ config/envelope/persist_store       路径、配置、JSON 信封、错误码、持久化状态
```

## 耦合标记

文档中的耦合等级统一使用：

- **C0：无运行时耦合**：纯解析、格式化或静态数据结构。
- **C1：模块契约耦合**：依赖 Python 类/函数或 JSON 数据结构，但不启动宿主。
- **C2：CLI 契约耦合**：通过 `python -m vision_cli ... --json` 交互。
- **C3：工程文件耦合**：依赖 MVP XML、DLL、模板工程或 `.state`。
- **C4：宿主/外部系统耦合**：依赖 MVPlatform、原生 18066 内核桥接（`mvp_bridge.exe` / `MVP_BaseLib.dll`）、可选 HTTP WebApi、Windows API 或外部硬件。

## 文档维护规则

- source 路径写仓库相对路径加函数/类符号（例如 `vision_cli/xml_store.py -> ProjectDocument.commit()`），避免硬编码易漂移的行号。
- 每个功能文档必须包含：职责、入口、输入、输出、依赖、耦合、写入/副作用、测试、扩展点。
- 新增命令或 JSON 契约变更必须同步更新：`docs/cli/*`、`skills/vcli/`、`docs/agent/README.md` 与对应测试。
- 修改或新增写命令时，必须同步：本页能力矩阵的「已验证 / 未验证」、[写入语义契约](contracts/write-semantics.md) 的映射表、[验收台账](acceptance/README.md) 的用例行；三者由 `tests/test_command_docs.py` 校验。
- 仅凭 `ok=true` 不得宣称写入成功；写入结论一律按五态给出，无法证明未变更时判 `Unknown`。
- 不把临时实验、真实密钥、运行时生成的绝对路径写入文档。
