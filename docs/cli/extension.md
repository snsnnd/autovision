# CLI 扩展指南

## 0. 先问：能否做成外挂插件（`plugin`）？

如果只是现场运维/诊断小工具（查询或修改防火墙、查看串口、TCP 收发/监听、系统信息等），优先使用 [外挂小工具插件](plugins.md)：把 `plugin.json` + 脚本放进 `<state_dir>/plugins` 或 `%LOCALAPPDATA%\AutoVisionEdge\plugins`，即可同时被 `vcli plugin run ...` 和 Edge「现场小工具」页面发现，无需修改 CLI/Edge 源码。

只有需要复用核心 XML/宿主/在线写入安全栅栏、或需要成为稳定的一等 CLI 命令（被 flow/recipe/文档/Registry 索引）时，才按下面流程正式新增命令。

## 1. 新增命令的标准流程

1. 确定命令属于哪个 domain。
2. 在 `vision_cli/cli.py` 注册参数（Workspace 采用独立 `vision_cli/commands/workspace.py` 注册，由 CLI 最小挂入；其增量 registry 与 generated index 见 `workspace.md`）。
3. 在 `vision_cli/domains/<domain>.py` 实现业务函数。
4. 返回 `CommandResult`，不要直接打印 JSON。
5. 明确是否只读、预览、`--apply` 或在线写入。
6. 补充 JSON、退出码和错误 phase。
7. 添加单元/Stub/端到端测试。
8. 更新 `docs/cli` 对应文档和 `docs/agent/README.md`。

## 2. 领域函数规范

领域函数应接收：

```text
RuntimeConfig
业务参数
```

并返回：

```text
CommandResult
```

不应：

- 直接读取环境变量；
- 自行拼默认路径；
- 在领域函数内调用 Agent；
- 把 XML 字符串复制到多个模块；
- 在 JSON 模式直接 print 非 envelope 内容。

## 3. 新增只读命令

必须定义：

```text
operation
返回 data schema
错误 phase
退出码
是否允许通过 Harness read_only policy
```

如果是只读命令，应加入 `harness/gate.py` 的 `_READ_ONLY_COMMANDS`，否则 MCP/Harness 可能拒绝它。

## 4. 新增写命令

必须定义：

```text
默认是否 preview
--apply 语义
backup
baseline
holder check
post-write validation
partial 语义
```

优先复用：

```text
ProjectDocument
ProjectDocument.commit
atomic_write_bytes
backup_file
validate_text
```

## 5. 新增运行时命令

优先复用：

```text
host_client.discover_base
host_client.get_component_info
host_client.get_attributes
host_client.set_attributes_verified
host_client.get_image
```

不要直接使用 `urllib` 重复实现 WebApi 协议。

## 6. 测试分层

```text
纯解析/格式化：单元测试
XML 编辑：临时目录 + backup + conflict 测试
WebApi：本地 Stub HTTP server
宿主：明确标记 Windows live test
端到端 CLI：CLI 子命令与 flow 编排集成测试
```


## 8. 命令元数据与能力发现

每个 operation 必须在 `vision_cli/command_registry.py` 有唯一静态声明。元数据至少包括：

```text
operation / domain / action / command / summary / owner
mutating / effect_tier / state / side_effects
supports_preview / supports_apply / supports_rollback
capability.requires_host / requires_native / supports_native / supports_http
```

注册表是 parser、`onboard`/`recipe`、Skill/文档索引和测试矩阵的共同事实源。元数据描述潜在副作用和支持路径，不代表本次执行已经成功，也不代表现场资源实际可用。

```python
from vision_cli.command_registry import (
    get_command_spec,
    list_capabilities,
    validate_parser_registry,
)
```

新增命令时必须同时：

1. 添加 registry 记录；
2. 运行 parser/registry 一一对应校验；
3. 声明副作用和 transport/session/target 能力；
4. 更新对应测试；
5. 仅在场景说明、安全语义或故障处理有变化时手工补充设计文档。
