# CLI 扩展指南

## 1. 新增命令的标准流程

1. 确定命令属于哪个 domain。
2. 在 `vision_cli/cli.py` 注册参数。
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
Harness：CliExecutor + mock Agent
```

## 7. 兼容性要求

新增字段向后兼容；破坏性变化必须：

- 更新 Harness 消费方；
- 更新所有 JSON 断言；
- 增加迁移说明；
- 说明旧版 CLI 的对应能力。
