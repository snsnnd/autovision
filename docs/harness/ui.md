# Harness Web UI、REST API 与 SSE

## 1. 服务模型

```powershell
python -m harness ui --host 127.0.0.1 --port 8765 --no-browser
```

`HarnessWebServer` 同时提供：

```text
/index.html
/styles.css
/app.js
/api/*
```

实现：`harness/server.py -> HarnessWebServer` / `RunManager`。

前端是同源静态 JavaScript，不是独立 npm/Vite 项目。

### 界面与交互约束

- **引擎固定与精简工作台**：底部输入框固定底层为 Pi（无多引擎切换下拉框，不显示冗余 `引擎: Pi` 徽标），仅保留工程目标/模型/思考深度/执行模式。
- **三视图切换与只读节点检视**：顶栏支持 `对话 / MVP / 图像` 切换；`MVP` 内置画布点击节点仅展示**只读节点检视**网格与「`让 Pi 调整`」快捷按钮（点击预填 `#input-goal` 并切回对话模式），不在前端复制 MVPlatform 属性表单；`图像` 视图保留按图像源+步骤查看与可拖动 ROI 框。
- **右侧栏 3 页签**：`需求与改动`（AI 提炼需求与方案要点+人工改写+热重载感知，精简掉冗余简报/系统提示词按钮）、`监控诊断`（探测在线 WebApi + 远程服务器监控上报开关，精简掉运行四段式诊断按键）、`复核固化`；不再展示 `组件库` 页签或弹窗。
- **设置弹窗 5 页签**：`通用策略`、`MVP 位置管理`（支持内联重命名；当位置数 > 1 时任一位置包括主目录均可移除；无冗余「切换」按钮）、`外观主题`、`Pi 智能体`（4 分组全量能力 + 原生同步）、`流程与提示词`（阶段排序/子步骤开关 + 对应注入点提示词合并编辑）。

## 2. API 分区

### 环境和工程

```text
GET /api/overview
GET /api/locations
POST /api/locations
POST /api/locations/scan
POST /api/locations/{id}/rename
DELETE /api/locations/{id}
GET /api/projects
GET /api/projects/{project}
```

### 项目工作区和画布

```text
GET /api/projects/{project}/hot-reload
POST /api/projects/{project}/hot-reload/sync
POST /api/projects/{project}/workspace
POST /api/projects/{project}/ai-analyze
POST /api/projects/{project}/prop
GET /api/snap
POST /api/projects/{project}/share
```

### 诊断（后端/按需）

```text
GET /api/diagnose/{project}
```

### Pipeline/Agent/Telemetry

```text
GET/POST /api/agents
GET /api/harness/config
POST /api/harness/pipeline
POST /api/harness/prompts
GET/POST /api/telemetry/config
POST /api/telemetry/check
POST /api/telemetry/push
```

### Runs/SSE

```text
GET /api/runs
POST /api/runs
GET /api/runs/{id}
GET /api/runs/{id}/events
POST /api/runs/{id}/approve
```

### Artifact

```text
GET /api/artifact?path=...
```

## 3. 前后端契约

前端通过 `app.js` 的 `api()` 使用 JSON：

```text
HTTP 非 2xx + data.error → throw Error
HTTP 2xx → 返回 JSON data
```

新增 API 必须定义：

```text
method/path
query/body
success JSON
error status/error
是否写入
是否需要 loc_id
是否允许 live
```

## 4. SSE 事件契约

运行事件：

```text
event: step
data: {"stage":"...", ...}
```

结束事件：

```text
event: finished
data: {"status":"...", ...}
```

客户端不能只等待 HTTP 请求结束；必须处理：

```text
running
pending_human_review
approved
blocked
error
```

## 5. 写接口安全

以下接口有副作用：

```text
/api/projects/{project}/prop
/api/runs/{id}/approve
/api/locations
/api/agents
/api/harness/pipeline
/api/harness/prompts
/api/telemetry/*
```

当前服务定位为本机开发服务。新增写接口前必须考虑：

- 认证/授权；
- CSRF/Origin；
- 路径边界；
- body 大小；
- 并发和取消；
- 审计；
- 敏感信息脱敏。

## 6. 前端扩展

前端页面状态位于 `harness/ui_assets/app.js`。增加 API 调用时应同时更新：

```text
state
加载态
错误态
Unknown 态
成功 toast
```

不要在前端复制 verifier、XML 或权限逻辑。
