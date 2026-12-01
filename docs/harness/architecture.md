# Harness 总体架构与生命周期

## 1. 命令入口

```text
python -m harness run
python -m harness approve
python -m harness share
python -m harness build
python -m harness verify
python -m harness compare
python -m harness ui
python -m harness telemetry
```

入口：`harness/__main__.py:25-266`。

## 2. 子系统关系

```text
RunManager / CLI main
  ├─ VisionHarnessLoop
  │    ├─ AgentAdapter
  │    ├─ ProjectBuilder
  │    ├─ ProjectVerifier
  │    ├─ AcceptanceSpec/SampleEvaluator
  │    ├─ ParameterOptimizer + WriteGuard
  │    └─ ProjectDeployer
  ├─ CliExecutor + ExecutionPolicy
  ├─ Workspace/HotReload
  ├─ Evidence/Share/Observability
  └─ HarnessWebServer + SSE
```

## 3. 生命周期阶段

### 3.1 Plan/Build

Agent 输出结构化蓝图，`ProjectBuilder` 解析、补全模板、分配实例编号、自动布局和布线，然后调用 CLI 生成工程。

### 3.2 Compare

可选地将生成工程与 reference project 做语义比较，关注组件、工具、属性、LinkAttr 和路由。

### 3.3 Verify Live

允许时启动宿主，检查工程身份、WebApi、组件树和样本。

### 3.4 Optimize

根据 AcceptanceSpec 和 SampleEvaluator 进行候选参数试调；在线写入必须经 `WriteGuard`。

### 3.5 Human Review

生成 advisory report、图像和候选参数，默认暂停在 `pending_human_review`。

### 3.6 Deploy/Share

批准后通过 `ProjectDeployer` 固化参数，生成监控绑定、证据和共享包。

## 4. 关键状态

```text
running
pending_human_review
approved
blocked
error
```

`LoopResult` 和 `RunSession` 都必须保持状态可序列化，UI/SSE 不应依赖 Python 对象内部细节。

## 5. 耦合等级

- C1：Blueprint、verifier、evidence 等纯 Python 组件。
- C2：`CliExecutor` 调用 CLI JSON。
- C3：工程 XML、state、evidence、share 目录。
- C4：宿主、WebApi、Agent、Windows、Telemetry。

## 6. 设计原则

- Harness 编排，不复制 CLI 的 XML 协议。
- Agent 生成建议，不直接拥有写入权限。
- Prompt 不是安全边界；`ExecutionPolicy` 才是安全边界。
- 自动验证和软约束优化不能替代人工批准。
- 每个阶段输出可追踪事件和证据。
