# CLI 产品边界与可实施优化路线

> 状态：设计基线
>
> 目标：在不削弱 Agent 自动化能力的前提下，收敛 `vision_cli` 的产品边界、运行时路由、Flow 执行语义和文档/能力发现机制。

## 1. 产品定位

`vision_cli` 不是单纯的 XML 编辑器、宿主启动脚本或 WebApi 包装器。它的目标是：

> 为外部 Agent 提供一个可发现、可验证、可回滚、可审计的工业视觉工程控制面。

核心闭环为：

```text
远程发现现场
  → 理解工程
  → 构建/修改工程
  → 配置算法
  → 自动测试/调优
  → 启动运行
  → 采集运行态
  → 诊断异常
  → 验证结果
  → 保存、交付与复盘
```

因此，功能广度本身不是问题；必须收敛的是：

- 每个能力属于哪条生命周期；
- 命令操作哪一种状态；
- 命令是否产生副作用；
- 命令使用哪种运行时通道；
- Agent 如何发现能力和判断结果；
- 失败后如何恢复、回放和继续。

## 2. 产品分层

### 2.1 核心工程域

核心域直接服务于视觉工程生命周期：

```text
project   工程 XML、蓝图、校验、备份、分享
algo      算法发现、参数、bench、auto-tune、模板
comp      顶层组件结构
tool      检测器内部工具链
route     槽位、图像源、拓扑和连线
host      MVPlatform 宿主生命周期
attr      在线属性、命令、checkpoint、rollback
snap      运行态图像和结果快照
```

### 2.2 Agent 编排域

```text
onboard   首轮环境态势和工作建议
recipe    常见任务配方
skill     渐进式能力文档
flow      跨域步骤编排
history   调用审计和回放索引
memo      工程经验和现场红线
```

### 2.3 现场和平台扩展域

```text
field:
  cam     网卡、GigE 相机和触发参数
  comm    串口、TCP、平台通讯自检
  diagnose 现场综合诊断

platform:
  hub     知识库、工程发布、依赖和 Runner

maintenance:
  daemon  常驻执行和 Native Session
  collect 后台采集
  buffer  环形缓冲和样本回放
  state   `.state` 检查点和磁盘回收
```

扩展域不应削弱核心域契约；它们必须通过统一 JSON、能力发现、审计和副作用声明接入。

## 3. 状态边界

命令必须明确读写哪一种状态，不能把不同状态的成功混为一谈。

| 状态 | 内容 | 典型命令 |
|---|---|---|
| Project State | XML、组件、工具、属性、LinkAttr、路由、模板、脚本 | `project`、`comp`、`tool`、`route` |
| Host State | 宿主进程、当前工程、运行/停止、WebApi | `host` |
| Runtime State | 在线属性、算法结果、Shape、帧、采样指标 | `attr`、`snap`、`collect` |
| Device State | 网卡、相机、串口、TCP、设备通讯 | `cam`、`comm` |
| Session State | daemon、Native Session、事件订阅、任务 | `daemon`、`buffer` |
| Remote State | Hub 资产、Runner、部署任务、远程诊断 | `hub` |

修改命令的回执必须至少能区分：

```text
previewed
applied_to_host_runtime
queued_persist
applied_to_disk
rolled_back
partial
```

`ok=true` 只表示命令处理成功，不代表目标状态已经持久化或达成业务目标。

## 4. 运行时路由模型

当前 `native`、`http`、`local`、`daemon` 并非完全同一维度。推荐拆成三个字段。

### 4.1 transport：访问协议

```text
native   原生 MVP 18066 / native bridge
http     历史 WebApi 兼容通道
auto     优先 native，按能力和策略回退 http
```

### 4.2 execution：执行位置和会话模式

```text
direct   当前 CLI 进程直接执行
daemon   经常驻 daemon RPC 执行，共享 Native Session
auto     根据命令和现场状态选择
```

### 4.3 target：操作目标

```text
host      运行中的真实宿主/工程
sandbox   隔离本地无头 MVP 内核
auto      根据命令选择
```

推荐的显式接口为：

```text
--transport auto|native|http
--execution auto|direct|daemon
--target auto|host|sandbox
```

兼容期间可以继续支持 `--local`、`--via-daemon`，但它们应映射为：

```text
--local       execution=direct，必要时 target=sandbox
--via-daemon  execution=daemon
```

最终结果必须同时返回请求策略和实际策略：

```json
{
  "requested": {
    "transport": "auto",
    "execution": "auto",
    "target": "auto"
  },
  "actual": {
    "transport": "native_18066",
    "execution": "daemon",
    "target": "host"
  },
  "fallback": false
}
```

`local` 和 `daemon` 不能被误认为视觉协议；HTTP 在兼容迁移完成前不能直接删除；sandbox 结果不能冒充真实宿主运行态。

## 5. Flow 设计目标

`flow` 是 Agent 的组合层，不应退化为无约束的脚本执行器。建议分阶段建设：

### 5.1 校验阶段

```text
flow validate
```

只检查：

- DSL/JSON 格式；
- 步骤和 operation 是否存在；
- 参数是否完整；
- `${vars.*}` 和 `${steps.*}` 引用是否有效；
- 依赖和条件是否可解析；
- 副作用和能力要求是否声明。

### 5.2 计划阶段

```text
flow plan
```

不执行写入，输出：

- 展开的步骤；
- 变量解析结果；
- 每一步的 operation；
- required capabilities；
- requested/actual transport 策略；
- 预期副作用；
- 可用 checkpoint 和回滚边界。

计划结果必须能回答：

```text
将修改哪些工程文件？
将写入哪些运行态属性？
是否会启动/停止宿主？
是否会访问网络或现场设备？
哪些步骤不可回滚？
```

### 5.3 执行阶段

```text
flow run
flow run --apply
```

默认遵守各步骤自己的 preview/apply 规则；`--apply` 不能绕过底层安全校验。

### 5.4 逐步和恢复阶段

后续支持：

```text
flow run --step
flow run --until <step-id>
flow inspect <run-id>
flow resume <run-id>
flow cancel <run-id>
```

这不是优先建设图形化调试器，而是先提供：

```text
validate → plan → step → pause/resume → checkpoint → replay/rollback
```

`finally` 默认只允许只读和清理操作；如果需要写入，必须显式声明并进入审计。

## 6. Agent 能力和扩展边界

CLI 不应把 Agent 限制在固定命令集合中。能力分三层：

### 高层任务 API

```text
build-project
tune-algorithm
run-inspection
diagnose-site
deploy-and-verify
```

### 稳定领域 API

```text
project / algo / host / attr / snap / diagnose
```

### 专家和扩展 API

```text
flow
attr cmd
native command
raw schema
plugin capability
```

高层 API 提供稳定和安全的常见路径；底层 API 保留新组件、新命令和未知现场能力的扩展空间。所有底层扩展仍必须经过类型、超时、响应大小、权限、审计和写入校验。

Prompt 只能提供使用建议，不能作为安全边界。安全约束必须在 CLI、bridge、宿主和持久化层实现。

## 7. 命令元数据与单一事实源

命令元数据应成为以下内容的共同来源：

```text
argparse 注册
→ capability discovery
→ onboard/recipe
→ docs 命令索引
→ skills/vcli 命令索引
→ history operation 校验
→ 测试矩阵
```

建议的最小元数据：

```text
operation
domain
action
summary
mutating
effect_tier
supports_preview
supports_apply
supports_rollback
requires_host
requires_native
supports_http
supports_direct
supports_daemon
supports_sandbox
```

第一阶段不要求一次性重写所有 parser。可以先建立 registry 并由测试校验：

- parser operation 与 registry 一一对应；
- operation 名称唯一；
- mutating 和实际副作用一致；
- transport/session/target 能力声明完整；
- `skill list`、`onboard` 不再维护重复命令列表。

自动生成适用于命令摘要、参数摘要、能力矩阵；设计文档仍保留人工维护的场景、安全和故障说明。

## 8. 分阶段小目标和验收标准

### Phase A：边界和契约基线

目标：不改变现有命令行为，建立统一术语和元数据。

交付：

- 命令域分层表；
- Project/Host/Runtime/Device/Session/Remote 状态定义；
- 副作用和 transport 字段定义；
- command registry 初版；
- 对应契约测试。

验收：

- 每个已注册 operation 都有 owner 和副作用声明；
- 现有 JSON 输出向后兼容；
- 全量测试通过。

### Phase B：运行时路由收敛

目标：区分 transport、execution、target，兼容旧参数。

交付：

- `--transport`、`--execution`、`--target`；
- `--local`、`--via-daemon` 的兼容映射；
- requested/actual/fallback 输出；
- native、HTTP、sandbox、daemon 的能力矩阵。

验收：

- 不会把 sandbox 当成 host runtime；
- 不会把 HTTP fallback 标记成 native 成功；
- 所有路由失败都有结构化错误。

### Phase C：Flow 计划与可恢复执行

目标：让 Agent 在产生副作用前看见完整计划。

交付：

- `flow validate`；
- `flow plan`；
- 副作用摘要；
- step/run-id/checkpoint 基础模型；
- finally 写入限制。

验收：

- `flow plan` 不启动宿主、不写 XML、不写运行态；
- `flow run` 的每一步都有 operation、输入、输出、transport 和 effect；
- 失败时能够区分已完成步骤和未执行步骤。

### Phase D：Agent 能力发现和文档生成

目标：消除命令、文档、Skill、recipe 漂移。

交付：

- registry 驱动的 capability list；
- Skill 命令摘要生成或校验；
- CLI 文档命令索引生成或校验；
- onboard/recipe 从 registry 获取可用能力。

验收：

- 新增命令缺少 registry 元数据时测试失败；
- registry 中不存在的命令不能出现在能力发现结果；
- 文档摘要和 argparse 帮助信息可对比。

### Phase E：远程自动化闭环

目标：围绕减少出差和现场人力形成可执行闭环。

交付：

- 远程现场态势采集；
- 自动工程验证；
- 自动算法 bench/tune；
- 运行态 checkpoint/rollback；
- 诊断证据包；
- 可恢复的部署和验证 flow。

验收：

- 常见现场任务可以不依赖人工 GUI 操作完成；
- 每次写入都有前后状态和证据；
- 失败后可定位、回滚或明确需要人工介入的原因；
- 生成的报告可供下一次 Agent 会话继续使用。

## 9. 非目标

当前阶段不追求：

- 删除所有 HTTP 兼容能力；
- 立即重写全部 CLI parser；
- 用一个命令覆盖所有现场业务；
- 用 Prompt 替代硬安全边界；
- 一开始建设完整图形化 Flow IDE；
- 把所有新组件都包装成专用顶层命令。

优先保持能力开放，同时让状态、路由、副作用、恢复和能力发现变得明确。

## 10. 当前实施状态

已完成：

- 统一命令注册表 `vision_cli/command_registry.py`（operation/domain/summary/owner/mutating/effect_tier/side_effects/capability）；
- parser ↔ registry 一一对应校验；
- `skill list --commands` 及 `--domain`/`--mutating`/`--capability`/`--effect-tier` 过滤；
- `onboard --compact` 附带 `command_capability_summary`；
- 自动生成 `docs/cli/commands.generated.md`；
- `RuntimeRoute` / `RouteResolution` / `RoutedResult`、`current_route()` / `use_route()`；
- CLI 全局 `--transport`/`--execution`/`--runtime-target`，兼容 `--local`/`--via-daemon`；
- host_client 路由感知发现：显式 native 不回退、显式 http 跳过 native、sandbox 提前拒绝、auto 保留显式 fallback 证据；
- `flow validate` / `flow plan`，静态展开、副作用/能力/checkpoint 摘要；
- `flow run` 执行回执（`run_id`、`plan_summary`）、`--strict-plan`、`--stop-after`、`--max-steps`；
- `<state_dir>/flow_runs/` 原子持久化与 `flow inspect`/`resume`/`cancel`/`runs`；
- Flow 步骤级 `--transport`/`--execution`/`--runtime-target` 覆盖（未指定时继承外层 route）；
- registry 自动生成 CLI 文档与 Skill `commands` topic，并校验 recipe 与 registry 的域一致性。

- 本地隔离 Hub 闭环演练：build Job → Release → Environment → Deployment → Windows Runner → `host verify`/`attr get`/health_check（详见 `docs/cli/hub-vision-closed-loop.md`）；
- `.hub/pipelines/diagnose.json` → 诊断 Job → `diagnose.json` + NG 拼图 + `field_diagnose` 报告作为 artifacts；
- `board_pins_cli` 工程 + 环境恢复演练：删除 staging 源后从 Hub clone，validate 通过，SHA-256 与 build manifest 一致；
- `algo auto-tune` 真实算法验证（斑点分析工具，NativeSession，目标命中，约 0.16–0.17 s/候选）；
- `algo auto-tune` 组合目标（weighted_sum + normalize）、安全表达式目标（`metric()` + 数学函数组合）、受信任外部评分脚本、Pareto 非支配前沿、多图 mean/std 聚合、`--image-limit`、`--plan-only`、`--validation-image`；
- Hub tune pipeline：`scripts/tune_demo.py` → `reports/tune_plan.json`/`tune.json`/`best.json` 作为 Job artifacts（推荐下限 240，validation ok）；
- CLI parser 拆分：`cli.py` 约 485 行，domain 注册移至 `vision_cli/commands/*`，195 个 operation 保持不变；
- 环境基线：`env_snapshot.py` + `env inventory/plan/restore`，按 project/dependencies/machine_config/evidence/unknown 分类；真实 `bin_V2646-binCCD3` 只读扫描 906 文件，隔离恢复 455 文件（project+deps+machine_config）并校验哈希；
- 外部变更哨兵：`watch status/scan/run`，XML 参数级 Diff、before/after 快照、`external.change` history 事件；真实测试识别 WebApi 服务端口 8090→8091；
- Hub Runner 本地故障测试：heartbeat STALE_ATTEMPT/401/410、lease 丢失、cancel、断网重试、制品上传失败；
- Pillow <9.1 兼容修复（NG 拼图 Resampling 回退）。

尚未完成（后续阶段）：

- 真实生产工程的全量替换式部署与现场相机/PLC/通讯长时间验证；
- Runner 真实断网/lease/凭证轮换与 manual reconcile 现场验证（本地故障测试已完成）；
- 顶层命令的产品命名空间收敛（core/agent/field/platform/maintenance）；
- 全量 transport/session/target 行为矩阵的现场验证（尤其真实 18066、WebApi fallback、sandbox 与 daemon）；
- Flow 的图形化单步调试/断点 UI（CLI 已有 validate/plan/stop-after/resume）；客户端可视化暂缓；
- capability 数据面覆盖更多真实命令输出（当前主要在 discovery 元数据与路由错误回执中）；
- 自动调参 `--apply-component` 在线写回验证（本次启动测试宿主失败，未完成；Hub tune pipeline 与组合目标/多图评估已完成）；
- Hub 自动存储完整运行时二进制（Qt/QApp/ParaTuning/ScriptTest/Com_dll/Com_depend/UITemplate/CHM）；当前 env 模块可 inventory/隔离恢复，Hub 尚未自动附件化运行时。

## 11. 相关入口

- `docs/README.md`：总体架构和 C0-C4 耦合等级
- `docs/agent/README.md`：按任务路由 owner source 和测试
- `docs/cli/README.md`：CLI 功能索引
- `docs/cli/contracts.md`：JSON、错误、写入和 effect tier
- `docs/cli/write-and-batch.md`：事务、flow 和批操作
- `docs/cli/runtime.md`：native、HTTP、运行态和快照
- `docs/cli/daemon-and-buffer.md`：daemon、采集和缓冲
- `docs/client-design.md`：桌面客户端只读透视与产线总控台设计规范（90% 看清 + 10% 拍板，0% 底层编辑）
- `docs/native-kernel-refactor.md`：原生内核迁移基线
