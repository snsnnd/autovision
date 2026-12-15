# 自动跟随规则（automation）

声明式“命令 X 成功后，可选执行命令 Y”的**用户/现场规则**。它不是 shell hook：不经过 shell、不创建子进程、不调用 `cli.main`，而是在当前进程内复用现有 argparse parser/handler 执行。内置安全护栏（`--apply`、持有进程检查、baseline、读回校验、脚本预编译等）仍由各命令域硬编码，本引擎不能替代它们。

## 职责与入口

- 引擎：`vision_cli/automation.py` -> `load_rules()` / `apply_after()` / `automation_list()` / `automation_validate()`。
- 命令注册：`vision_cli/commands/automation.py` -> `register()`。
- 执行钩子：
  - 本地：`vision_cli/cli.py` -> `_local_handler()`（handler 与 memo hints 之后）。
  - daemon RPC：`vision_cli/daemon.py` -> `execute_cli()`（`args.handler(args)` 之后、构建 `res_data` 之前）。

## 规则文件

默认路径 `<state_dir>/automation/rules.json`，可用公共参数 `--automation-rules PATH` 覆盖。`--no-auto` 或环境变量 `VCLI_NO_AUTO=1` 禁用全部规则。

文件缺失、JSON 非法或 schema 不合法时**整份规则不生效且不报错**；只有 `automation validate` 会输出错误/警告。`enabled:false` 同样整体禁用。

```json
{
  "version": 1,
  "enabled": true,
  "rules": [
    {
      "id": "para-after-cam-config",
      "on": {"op": "cam.configure"},
      "when": {"returncode": 0},
      "run": {
        "command": "cam para-check",
        "args": ["--serial", "${data.camera.serial}"]
      },
      "apply": "never",
      "on_error": "report",
      "allow_mutating": true
    }
  ]
}
```

字段：

| 字段 | 必填 | 说明 |
|---|---|---|
| `version` | 是 | 固定为 `1`。 |
| `enabled` | 否 | 默认 `true`；`false` 时整份文件禁用。 |
| `rules[].id` | 是 | 非空且文件内唯一。 |
| `rules[].on.op` | 是 | 父命令 operation 精确匹配；支持 `"*"`。不会对 `automation.*` / `daemon.*` 父命令触发。 |
| `rules[].when` | 否 | 点路径到父信封上下文 `{operation, returncode, ok, phase, data, error}`，按 JSON 值精确相等。省略时等价于 `{"returncode": 0}`。 |
| `rules[].run.command` | 是 | 已注册的 CLI 命令 token，例如 `"cam para-check"`；不得包含 shell 元字符。 |
| `rules[].run.args` | 否 | 字符串数组；支持 `${path}` 插值。 |
| `rules[].apply` | 否 | `"never"`（默认）或 `"inherit"`；`"always"` 会被拒绝。 |
| `rules[].on_error` | 否 | `"report"`（默认）或 `"ignore"`；只影响回执是否标记为需上报，不影响父命令退出码。 |
| `rules[].allow_mutating` | 否 | 默认 `false`；目标是 `mutating` operation 时必须显式设为 `true`。 |

## 匹配与插值

- `on.op` 与父 operation 精确匹配，或使用 `"*"`。
- `when` 中的路径从父上下文解析，支持字典键与列表数字下标，例如 `data.camera.serial`、`data.items.0.state`。
- `run.args` 中的 `${path}` 使用同一上下文替换；标量按 JSON 文本渲染（`true`/`null`/数字），数组/对象按紧凑 JSON 渲染。任一路径缺失时该规则记为 `skipped` 并写入 `reason`，不抛异常。

## 安全边界

- **无 shell**：`run.command` 拆分为 token，`run.args` 必须是字符串数组；拒绝 `| & ; < > \`` 与换行，绝不调用 shell。
- **不自动 apply**：`apply:"never"` 永不注入 `--apply`；`apply:"inherit"` 仅当父 argv 本身含 `--apply` 且目标命令声明 `supports_apply` 时才转发；`apply:"always"` 非法，`run.args` 也不得夹带 `--apply`（必须通过 `apply` 字段表达）。
- **mutating 护栏**：目标 operation 由 `command_registry` 解析；`mutating` 目标必须 `allow_mutating:true`，否则整份文件校验失败。
- **目标域拒绝**：禁止自动执行 `daemon.*`、`remote.*`、`ui.*`、`automation.*`。
- **递归限制**：thread-local 深度守卫，自动化子命令不会再次触发规则（深度 1）。
- **故障隔离**：规则加载/执行/子命令解析的异常都不会改变父命令退出码；子命令 `data` 保留，庞大的 `text` 不写入回执。
- **配置一致**：子命令 argv 注入与父命令相同的 `--bin-dir` / `--project-dir` / `--state-dir`，直接在当前进程内调用 handler。

成功执行的规则会附加到父结果 `data.automation.rules[]`；每条回执包含 `id`、`op`、`ok`、`returncode`、`phase`、`skipped`、`reason`、`duration_ms`，失败时 `on_error:"ignore"` 额外记录 `reported:false`。

## CLI

```text
vcli automation list       # 规则、来源、enabled、校验错误（只读）
vcli automation validate   # schema / operation / allowlist 校验；有错误时退出码 4
```

两者均只读，不修改规则文件。

## 示例

`cam.configure` 成功后按相机序列号检查参数描述文件：

```json
{
  "id": "para-after-cam-config",
  "on": {"op": "cam.configure"},
  "run": {"command": "cam para-check", "args": ["--serial", "${data.camera.serial}"]},
  "apply": "never",
  "allow_mutating": true
}
```

`cam.para-check` 在 registry 中被保守声明为 `device`/mutating（它可能访问相机），因此即使 `apply:"never"` 也必须显式 `allow_mutating:true`；不加 `--apply` 时它仍走自身的只读预览路径。

只读的现场规则（例如工程列表变化后刷新本地目录）：

```json
{
  "id": "catalog-after-project-new",
  "on": {"op": "project.new"},
  "when": {"returncode": 0},
  "run": {"command": "catalog list", "args": ["--compact"]},
  "apply": "never",
  "allow_mutating": false
}
```

`host.start` 之后的静态检查通常不需要规则：启动命令自身已执行宿主/工程/窗口校验；需要组合多个步骤时优先用 `flow run`，本引擎只适合“单条命令后的轻量用户规则”。

## 依赖与耦合

- 依赖：`config.RuntimeConfig`、`envelope.CommandResult`、`command_registry`、`errors.CliError`、标准库 `json`/`re`/`threading`。
- 耦合：C1-C2。加载与校验为 C1；实际执行子命令时耦合级别取决于目标命令本身（可能到 C3/C4）。
- 写入/副作用：`automation list/validate` 无写入；规则执行是否写盘完全由目标命令及其 `--apply` 语义决定。
- 测试：`tests/test_automation_rules.py`（加载/校验、匹配、插值、执行、递归、apply 继承、daemon 钩子）。

## 扩展点

- 新增 `when` 上下文键：在 `vision_cli/automation.py` 的父上下文构建处扩展。
- 新增操作符/条件语法前，优先复用当前“点路径 + 精确相等”模型，保持安全默认值。
- 规则只应由用户/现场配置维护；不要把内置安全校验迁移成规则文件。
