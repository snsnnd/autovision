# Harness Pipeline、Loop 与 Prompt

## 1. Pipeline 阶段

默认阶段由 `harness/pipeline.py` 定义：

```text
plan_build
compare
verify_live
optimize
human_review
deploy_share
```

每个阶段包含：

```text
id
name
description
enabled
locked
params
substeps
```

默认阶段与提示词配置由 `harness/pipeline.py` 定义，持久化到 `.state/harness_pipeline.json` 与 `.state/harness_prompts.json`。UI 在设置弹窗的单一 **「流程与提示词」** 页签中统一读取和保存（通过 `/api/harness/config`、`/api/harness/pipeline`、`/api/harness/prompts`）。

每个阶段除 `enabled`/`locked`/`params` 与执行顺序（`↑`/`↓`）外，还包含可单独勾选开关的内部子步骤 `substeps`，并在该阶段卡片下直接内嵌绑定对应提示词（标注精确注入时机 `injection_point`）：

- `plan_build`（必选核心）：子步骤含 `inject_skill_context`（注入 VisionCLI 目录与参考工程摘要）、`auto_repair_loop`（失败回注重试）；绑定 `blueprint_system`、`repair_feedback`、`pi_append_system`。
- `compare`：比对节点/工具与槽位/`LinkAttr` 差异。
- `verify_live`：子步骤含 `verify_host_webapi`（`HostVerifier` 核验）、`evaluate_samples`（`SampleEvaluator` 采图）。
- `optimize`：子步骤含 `grid_search`（候选网格）、`pi_guided_tune`（Pi 引导调参）；绑定 `optimizer_tune`。
- `human_review`：生成软约束报告与快照并暂停等待人工批准。
- `deploy_share`：子步骤含 `persist_xml`、`generate_monitoring`（生成监控配置与 QApp 绑定）。
- 独立前置触发项 `workspace_analyze`：绑定右侧「需求与改动 -> AI 提炼理解与约束」的系统提示词。

## 2. `VisionHarnessLoop`

Loop 负责：

- 组装阶段提示词；
- 调用 Agent；
- 解析 Blueprint；
- 构建和验证；
- 在失败时生成 repair prompt；
- 触发 compare/live/optimize；
- 生成 advisory；
- 根据人工批准状态部署。

实现：`harness/loop.py`。

Loop 不应直接承担：

- HTTP 路由解析；
- XML 字符串编辑；
- Agent 原生命令拼接；
- 绕过 `ExecutionPolicy`。

## 3. Prompt Catalog

每个 Prompt 必须登记：

```text
key
stage_id
injection_point
title
usage
placeholders
default
value
```

当前核心提示词：

```text
blueprint_system
repair_feedback
pi_append_system
optimizer_tune
workspace_analyze
```

新增 Prompt 时要说明：

- 注入阶段；
- 是否影响 Agent 输出 schema；
- 可用占位符；
- 是否会影响安全判断；
- 默认值和恢复默认方式。

## 4. 失败修复循环

推荐流程：

```text
Agent 生成 blueprint
→ Builder/Verifier 失败
→ 记录 stage/error/details
→ 生成 repair_feedback
→ 下一 iteration
```

修复提示词只能提供诊断信息，不能直接修改工程或声明校验通过。

## 5. RunManager 与 SSE

`RunManager` 负责：

```text
创建 RunSession
选择位置和工程
注入 workspace/hot-reload 上下文
启动后台 worker
保存事件
更新状态
```

`RunSession` 事件通过：

```text
GET /api/runs/{run_id}/events
```

发送：

```text
event: step
data: {...}

event: finished
data: {...}
```

事件必须可 JSON 序列化，并包含 stage、时间和错误详情。

## 6. 配置耦合

- C1：Prompt/Stage 数据模型。
- C2：Loop 调用 CLI。
- C3：state 目录保存配置和 session。
- C4：Agent、宿主、WebApi、Telemetry。

## 7. 修改阶段时的检查

```text
[ ] stage id 是否被 UI/测试引用
[ ] locked 阶段是否仍然不可停用
[ ] params 是否有默认值
[ ] substeps 是否有稳定 id
[ ] Prompt Catalog 是否同步
[ ] Loop 是否处理 disabled 阶段
[ ] SSE 是否仍然发出可识别事件
```
