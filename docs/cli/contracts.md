# CLI 公共契约：入口、路径、JSON 与错误

## 1. 入口

推荐入口：

```powershell
python -m vision_cli <domain> <action> [options]
```

安装后也可以使用：

```powershell
vcli <domain> <action> [options]
```

注册位置：`pyproject.toml`（`[project.scripts]`）。

主解析器：`vision_cli/cli.py -> build_parser()`。

## 2. 全局参数

所有子命令共享：

```text
--json
--bin-dir <dir>
--project-dir <dir>
--state-dir <dir>
```

配置优先级：

```text
命令行参数
  > VISION_BIN_DIR / VISION_PROJECT_DIR / VISION_STATE_DIR
  > harness.json
  > 默认 D:\vision_work\bin_win64 与仓库 .state
```

实现：`vision_cli/config.py -> RuntimeConfig.load()`。

`RuntimeConfig` 暴露：

```text
bin_dir
project_dir
state_dir
com_dll_dir
log_dir
exe_path
cfg_path
backup_dir
evidence_dir
jobs_dir
```

## 3. JSON 输出契约

所有命令处理器返回 `CommandResult`：

```python
CommandResult(
    data: Mapping[str, Any],
    text: str = "",
    returncode: int = 0,
    phase: str = "ok",
    error: str | None = None,
    partial: bool = False,
)
```

实现：`vision_cli/envelope.py -> CommandResult` / `run_command()`。

`--json` 输出：

```json
{
  "ok": true,
  "returncode": 0,
  "operation": "project.validate",
  "phase": "ok",
  "data": {},
  "error": null
}
```

失败时仍然必须输出一个 JSON 对象，不得输出 traceback。调用方至少检查：

```text
ok
returncode
operation
phase
data
error
partial
```

实现：`vision_cli/envelope.py -> emit_json()` / `run_command()`。

## 4. 退出码

| 类别 | 码 | phase | 含义 |
|---|---:|---|---|
| `CheckFailed` | 1 | check | 命令运行正常，但检查目标不满足 |
| `UsageError` | 2 | parse | 参数、工程名或计划格式错误 |
| `ConflictError` | 3 | conflict | 工程被宿主占用或发生外部修改 |
| `ValidationError` | 4 | validation | XML、资源、Schema、读回或快照校验失败 |
| `RuntimeFailure` | 5 | runtime | WebApi、宿主、文件系统或 OS 失败 |
| 中断 | 130 | cancelled | 用户中断 |

定义：`vision_cli/errors.py`。

## 5. 读取、预览、落盘、在线写入与分层生效回执

### 只读命令

例如：

```text
doctor
project list/info/validate/resources/diff
comp list/info/get
tool list/info
route list/check
host status/state/verify/logs
attr list/info/get
snap
diagnose
```

这些命令不应修改工程 XML。

### 离线修改命令与分层生效标识

默认是预览/内存修改（不写盘）：

```powershell
python -m vision_cli comp set demo "组件-3.属性=值" --json
```

真正写盘必须显式：

```powershell
python -m vision_cli comp set demo "组件-3.属性=值" --apply --json
```

所有修改命令的 `data` 默认附带分层生效字段，调用方不得只看 `ok=true`，而必须核对 `applied` 与 `effect_tier`：

- `effect_tier="previewed"`（`applied=false`, `persisted_to_disk=false`）：仅预览，同时附带 `holders` 提示当前是否有持有进程。
- `effect_tier="applied_to_disk"`（`applied=true`, `persisted_to_disk=true`）：已严格写盘、重读并复检通过。
- `effect_tier="applied_to_host_runtime"`（`persisted_to_xml=false`）：`attr set` 已通过 WebApi 写入宿主内存并读回一致，但未写回 XML。
- `effect_tier="applied_to_host_runtime_queued_persist"`（`persist_queued=true`）：`attr set --persist` 已写入宿主内存并排入待持久化计划，将在 `host stop` 时自动落盘。

```json
"data": {
  "applied": true
}
```

`ok=true` 但 `applied=false` 只表示预览校验通过，不表示磁盘已改变。

### 在线运行时写入

```powershell
python -m vision_cli attr set "组件.属性=值" --strict --json
```

这是 WebApi 写入，不使用离线 `--apply`。它要求：

```text
Schema 预检
→ set-attributes
→ 服务端 OK
→ get-attributes 读回
→ 值比较
```

## 6. 兼容规则

- 中文输出必须保持 UTF-8；重定向输出由 `configure_streams()` 处理。
- JSON 字段新增应向后兼容；不要随意改名或改变已有字段类型。
- 文本输出只用于人工阅读，Harness 必须消费 JSON。
- 新命令必须定义稳定的 `operation`、`phase` 和 `data` 结构。
- 外部 WebApi 的错误不得被包装成成功的空数据。
