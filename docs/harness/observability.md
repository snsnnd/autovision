# Harness 可观测性、工作区与监控

## 1. `HarnessObserver`

观察器把 CLI、宿主和 WebApi 数据转换为：

```text
Observation
StateContext
TruthValue
```

TruthValue 用于区分：

```text
True
False
Unknown
```

Unknown 不能被静默当成 False 或 Pass。

实现：

- `harness/observer.py`
- `harness/state.py`

## 2. 工程可视化数据

`fast_project_summary()` 为 UI 提供：

```text
canvas_nodes
wire_lines
routes
detectors
tool_details
tool_rois
image_sources
environment_bindings
workspace
hot_reload
```

这些数据来自 XML 和 workspace state，不应由前端自行解析 XML。

## 3. 四阶段监控

监控阶段固定为：

```text
capture
process
aggregate
output
```

`analyze_project_observability()` 生成：

```text
monitor_profile.json
qapp_monitor_bindings.json
输出显示_推荐.txt
```

每个阶段应有：

```text
probe component
probe attributes
failure symptom
next action
```

## 4. Workspace 与 Hot Reload

workspace 保存：

```text
requirements_text
plan_notes
system_prompt
confirmed
changelog
AI 来源
人工来源
```

Hot Reload 检测：

```text
磁盘 XML 与 baseline 的差异
新增/删除组件
属性变化
新增/删除边
```

检测到人工修改时，下一次 Loop 必须把磁盘最新状态作为事实基准。

## 5. 耦合

- C1：state/observation 数据结构。
- C2：CLI project/diagnose/snap。
- C3：`.state/baselines`、`.state/workspaces`、monitoring 文件。
- C4：live host、WebApi、图像采集。

## 6. 前端使用规则

前端只消费 summary 和 monitoring JSON：

```text
不要在 app.js 重新解析 XML
不要自行推断路由真相
不要把缺失数据渲染为健康
```

如果字段缺失，UI 应显示 Unknown/Unavailable，而不是显示 Pass。
