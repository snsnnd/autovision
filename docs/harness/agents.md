# Harness Agent 接入与 MCP

## 1. `AgentAdapter` 契约

实现：`harness/agents.py -> AgentAdapter`。

适配器必须提供：

```python
name: str

run_json(
    prompt: str,
    schema: Mapping[str, Any],
    *,
    cwd: Path,
    mcp_server_argv: list[str] | None = None,
    timeout_s: float = 180.0,
) -> AgentResponse
```

`AgentResponse` 字段：

```text
ok
agent
structured_output
raw_text
session_id
duration_ms
cost_usd
error
diagnostics
```

新增 Agent 不应改变 Loop 消费的结构化响应格式。

## 2. 固定 Pi 引擎与 `AgentRegistry`

工作台和生产流水线底层**固定为 `PiAgent`（`pi`）**，`resolve_pi_bundle()` 支持桌面端打包内核路径（`<HARNESS_ROOT>/runtime/pi/cli.js`）并回退本机安装：

- **默认暴露（`inspect_agents(..., include_legacy=False)`）**：仅返回 `pi`，分组暴露全量 Pi CLI 与 `~/.pi/agent/settings.json` / `auth.json` 配置（模型与推理、工具与扩展、上下文压缩与网络重试、会话/路径/提示词）；GET 接口严格脱敏，**绝不回显 `api_key` 或原生密钥**，仅支持密码框单向写入并按需同步 `~/.pi/agent/`。
- **Pi 原生集成**：自动加载 `skills/vcli/SKILL.md` 与原生 TypeScript 扩展 `.pi/extensions/vision_cli.ts`（注册 `vcli_skill` / `vcli_read` 只读工具，避免使用 `--approve` 等无效参数）。
- **兼容适配器**：`ClaudeCodeAgent`（`cc`）和 `OpenCodeAgent`（`opencode`）仅在 `AgentRegistry` 保留用于兼容已有回归单测，不在前端暴露。

注册和创建逻辑在 `harness/agents.py`。Agent 具体命令行、模型参数、会话和运行时路径都应封装在适配器内部。

Loop 不应该拼接 Agent 的原生命令行参数。

## 3. Agent 的职责边界

Agent 负责：

```text
理解需求
读取只读能力
生成结构化蓝图
生成修复建议
生成优化候选
```

Agent 不应直接负责：

```text
任意 XML 写入
绕过 ExecutionPolicy
自行启动宿主
自行修改 state
伪造验证结果
```

所有写入必须由 Loop/Builder/Deployer 通过 policy 和 CLI 完成。

## 4. MCP

`harness/mcp_server.py` 暴露精简只读工具：

```text
vcli_skill
vcli_read
```

`vcli_skill`：

```text
list
show
context
```

`vcli_read`：

```json
{
  "argv": ["algo", "list", "--category", "locate"]
}
```

MCP Server 必须使用 `ExecutionPolicy.read_only`。新增 MCP 工具前必须证明：

- 是否真的需要写权限；
- 是否可以由 Harness 内部完成；
- 是否会扩大 Agent 的文件/网络能力；
- 是否有 schema 和拒绝测试。

## 5. Prompt 与权限分离

Prompt 可以告诉 Agent：

```text
先读取算法 schema
不要猜槽位
输出结构化 JSON
```

但 Prompt 不能保证：

```text
不写文件
不启动宿主
不访问其他工程
不外传数据
```

这些必须由：

```text
ExecutionPolicy
CliExecutor
MCP allowlist
Agent subprocess 参数
```

实现。

## 6. 新增 Agent 的最小测试

必须覆盖：

```text
registry.available 包含新名称
create() 返回适配器
命令参数正确
超时返回 AgentResponse(ok=false)
非法 JSON 返回结构化错误
模型返回错误不会伪造 blueprint
MCP 参数正确传递
```

真实模型测试应单独标记为 live test，不得让离线测试依赖 API Key。

## 7. 配置与敏感信息

Agent 配置可来自 UI/native config/state，但 API key 不应进入普通日志、返回 payload 或进程命令行。任何配置字段新增都需要同步：

- `inspect_agents()`；
- 保存/加载逻辑；
- UI 字段元数据；
- 脱敏测试。
