# Harness 扩展指南

## 1. 新增 Harness 功能的选择

| 需求 | 应放置位置 |
|---|---|
| 调用 MVP XML/WebApi/宿主 | `vision_cli`，Harness 通过 CLI 调用 |
| 需求转蓝图 | Agent adapter / Loop prompt |
| 蓝图编译和布局 | `blueprint.py` / `layout.py` |
| 结构或运行时检查 | `verifiers.py` |
| 试验参数和恢复 | `optimizer.py` / `guard.py` |
| 证据和交付 | `evidence.py` / `deployer.py` / `share.py` |
| UI 查询或操作 | `server.py` + `ui_assets` |
| 权限和命令范围 | `gate.py` |

## 2. 新增 Pipeline 阶段

必须添加：

```text
stage id
name/description
enabled/locked
params
substeps
prompt catalog（如需要）
Loop 执行分支
UI 展示
测试
```

阶段不能依赖前一个阶段的 Python 私有变量；使用显式结果对象或事件传递。

## 3. 新增 Verifier

实现统一输出：

```text
VerifyOutcome
status
passed
summary
data
unknowns
evidence
```

必须说明：

- offline/live；
- 是否阻塞部署；
- 失败证据位置；
- Unknown 如何处理。

## 4. 新增 UI API

必须更新：

```text
server.py 路由
UI api() 调用
错误状态
docs/harness/ui.md
Harness UI 测试
```

如果接口写 XML、启动 Agent、启动宿主或访问网络，必须标记副作用，并经过 policy/manager，而不是直接从前端拼命令。

## 5. 新增 Agent

遵循 [agents.md](agents.md)：

```text
AgentAdapter
AgentResponse
AgentRegistry
mock 测试
超时/错误/非法结构测试
```

Agent 不应获得未经 policy 的任意 CLI 或文件系统权限。

## 6. 跨域变更检查

```text
[ ] CLI JSON 字段是否变化
[ ] CliExecutor 是否仍能解析
[ ] policy 是否允许新命令
[ ] evidence 是否保存新结果
[ ] UI 是否处理 Unknown/失败态
[ ] 真实模型是否仍然可选
[ ] 旧工程/旧 state 是否可读
```

## 7. 最小验证命令

```powershell
python -m unittest tests.test_cli_contracts -v
python -m unittest tests.test_harness_build_and_gate -v
python -m unittest tests.test_harness_loop_and_agents -v
python -m unittest tests.test_harness_ui_server -v
```

最终再运行：

```powershell
python -m unittest discover -s tests -v
```
