# Harness 权限、CLI 执行与写保护

## 1. `CliExecutor`

`CliExecutor` 是 Harness 调用 `vision_cli` 的唯一推荐入口。

职责：

- 组装 `python -m vision_cli ... --json`；
- 注入 bin/project/state 路径；
- 禁止 shell 拼接；
- 捕获 stdout/stderr；
- 解析 JSON；
- 处理 timeout；
- 返回 `ExecutionResult`。

实现：`harness/executor.py -> CliExecutor`。

不要在 Harness 业务模块中直接 `subprocess.run` 调 CLI。

## 2. `ExecutionPolicy`

实现：`harness/gate.py -> ExecutionPolicy`。

策略能力：

```text
allow_apply
allow_lifecycle
allow_runtime_write
allowed_projects
allowed_attributes
```

预置策略：

```python
ExecutionPolicy.read_only(...)
ExecutionPolicy.offline_build(...)
ExecutionPolicy.full(...)
```

检查内容：

- 命令是否 allowlist；
- 是否为宿主生命周期；
- 是否包含 `--apply`；
- 是否为运行时属性写入；
- 工程是否在允许范围；
- 属性是否在允许范围。

## 3. `WriteGuard`

实现：`harness/guard.py`。

在线调参流程：

```text
确认 host identity
→ 读取旧属性
→ 建立 RecoveryAnchor
→ 严格 attr set
→ 读回
→ 试验/采样
→ restore anchor
```

RecoveryAnchor 必须在发送写请求前创建，这样 timeout 或未知读回时仍然知道应恢复的值。

## 4. 安全边界

### CLI 层

负责：

- XML 结构校验；
- holder 检查；
- backup/baseline；
- WebApi Schema 和 readback。

### Harness 层

负责：

- 哪些命令允许执行；
- 是否允许 `--apply`；
- 是否允许宿主生命周期；
- 是否允许在线写入；
- 工程和属性作用域。

### Agent 层

不拥有安全权限。Agent 的 Prompt、工具描述和 JSON 输出都不能替代 policy。

## 5. 修改 policy 时的影响

任何 policy 改动都可能影响：

```text
MCP vcli_read
ProjectBuilder
VisionHarnessLoop
RunManager approve
Agent tool exposure
```

必须运行：

```text
PolicyGateTests
McpServerTests
WriteGuardTests
```

## 6. 当前边界

`ExecutionPolicy` 目前是代码级命令边界，但路径作用域、工程 stem 归一化、UI/API 认证仍需要进一步收紧。新增能力不得假设“本机 HTTP 服务”天然可信。
