# CLI 宿主控制：`host`

## 1. 命令总览

```text
host status
host state
host verify
host start
host stop
host logs
host cfg get
host cfg set
```

实现：

- `vision_cli/domains/host.py`
- `vision_cli/win_ui.py`
- `vision_cli/host_client.py`

## 2. `host status`

```powershell
python -m vision_cli host status --json
python -m vision_cli host status --target console --check --json
```

输出：

```text
target
running
pids
exe
exe_exists
listening_ports
```

`--check` 会在未运行时返回失败码，适合脚本健康检查。

## 2.5 `host state`

```powershell
python -m vision_cli host state --json
```

汇总宿主进程（`running`/`pids`/`listening_ports`）、WebApi 连通性（`webapi_online`/`base`）、当前加载工程与工作状态（`project`/`work_state`/`components_count`），以及 `.state/persist_plans/` 下待固化的属性计划计数（`pending_persist`）。`host start` 与 `host stop` 完成时也会自动随回执附带轻量的 `host_state` 摘要。

## 3. `host start`

```powershell
python -m vision_cli host start \
  --project <project> \
  --window minimized \
  --run \
  --ensure-webapi \
  --json
```

窗口模式：

```text
normal
minimized
hidden
```

职责：

- 检查 exe 和目标工程；
- 检查宿主冲突；
- 启动 MVPlatform 或 Console；
- 打开目标工程；
- 可设置运行状态；
- 可确保 WebApi 服务；
- 处理非焦点运行。

`--dry-run` 只输出启动计划，不启动宿主。

## 4. `host verify`

```powershell
python -m vision_cli host verify --project <project> --json
```

验证：

```text
进程存在
目标工程存在
工程身份匹配
WebApi 可访问
组件树可访问
```

静态工程通过但宿主未运行时，`host verify` 仍然应失败。这是运行时检查，不是工程 XML 检查。

## 5. `host stop`

```powershell
python -m vision_cli host stop --discard --json
python -m vision_cli host stop --save --json
python -m vision_cli host stop --force --json
python -m vision_cli host stop --discard --no-persist --json
```

默认要求明确选择保存或放弃；`--force` 只在优雅停止超时后使用。

若此前执行过 `attr set ... --persist`，`host stop`（未传 `--no-persist` 且非 `--save` 时）会在停稳宿主后**自动**把待固化属性写回工程 XML 并校验，结果写入返回体的 `persisted_plan` 字段。

## 6. `host logs`

```powershell
python -m vision_cli host logs --tail 50 --errors --json
```

读取并解码平台日志，返回：

```text
path
exists
lines
error_count
```

日志诊断是观测证据，不等于故障归因；归因由 `diagnose` 和 Harness verifier 完成。

## 7. `host cfg`

```powershell
python -m vision_cli host cfg get --json
python -m vision_cli host cfg get StartProject --json
python -m vision_cli host cfg set StartProject=demo --apply --json
```

配置文件修改必须考虑：

- 目标宿主；
- 编码；
- 宿主是否运行；
- 是否需要备份；
- 修改后是否需要重启才生效。

## 8. 耦合

- C1：宿主命令解析。
- C2：JSON 契约。
- C3：工程 XML 和 cfg 文件。
- C4：Windows 进程、窗口、WebApi、宿主行为。

不要在纯离线测试中假设 `host verify` 通过；在线测试必须明确标记真实宿主、Stub 或 mock。
