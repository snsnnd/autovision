# Harness 证据、部署、共享与 Telemetry

## 1. Evidence

`EvidencePackageWriter` 用于保存一次构建/验证/优化的可追踪结果。

建议包含：

```text
report.json
工程校验结果
资源结果
快照
参数试验
日志摘要
monitoring/
```

证据目录必须与工程 XML 分离，便于失败回溯和清理。

## 2. ProjectDeployer

部署职责：

```text
读取最终 blueprint
读取 advisory report
应用人工批准参数
严格校验
写入 XML
生成监控文件
生成 share bundle
```

部署不是 Agent 行为，也不是 UI 直接改 XML 的替代路径。UI approve 应调用 RunManager/ProjectDeployer。

## 3. Share

导出：

```powershell
python -m harness share <project> --out <dir>
```

共享包通常包含：

```text
PROJECT_BRIEF.md
share_manifest.json
工程 XML
monitor_profile.json
qapp_monitor_bindings.json
输出显示_推荐.txt
辅助脚本/资源（如有）
```

导入共享包时必须校验：

```text
manifest
工程名称
路径边界
文件大小
XML 结构
辅助文件类型
```

不要直接信任共享包中的绝对路径或可执行文件。

## 4. Telemetry

Telemetry 分为：

```text
公网探测
采集工程/宿主/监控数据
向 server_url POST
```

入口：

```powershell
python -m harness telemetry <project> --no-live
```

UI 接口：

```text
/api/telemetry/check
/api/telemetry/config
/api/telemetry/push
```

当前默认应视为可选外发能力。新增字段必须考虑：

- 是否包含工程名/路径；
- 是否包含日志错误；
- 是否包含实时属性；
- 是否包含 API key 或代理信息；
- 目标 URL 是否可信。

## 5. 耦合

- C1：证据和 manifest 数据结构。
- C2：调用 CLI 验证结果。
- C3：state/evidence/share 文件。
- C4：宿主、网络、Telemetry receiver。

## 6. 部署成功定义

不要只使用 `ok=true`。部署完成至少应区分：

```text
xml_applied
xml_verified
monitoring_written
share_written
runtime_loaded
runtime_verified
```

其中最后两项需要宿主/WebApi live 验证，不能由静态 XML 校验推断。
