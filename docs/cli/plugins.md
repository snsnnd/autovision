# 外挂小工具插件（`plugin`）

`plugin` 是面向现场运维/诊断小工具的 **drop-in 插件机制**：把插件目录放进约定位置即可同时出现在 `vcli` 和 AutoVision Edge 的「现场小工具」页面，不需要每次修改 CLI 或 Edge 源码。

## 职责与入口

- 发现/执行引擎：`vision_cli/plugins.py` -> `list_plugins()` / `validate_plugins()` / `run_action()`
- CLI 命令处理：`vision_cli/domains/plugin.py` -> `plugin_list()` / `plugin_show()` / `plugin_validate()` / `plugin_run()`
- 命令注册：`vision_cli/commands/plugin.py` -> `register()`
- Edge 接口：`client/bridge.py` 的 `GET /api/ipc/plugins`、`POST /api/ipc/plugins/run`
- Edge 页面：`client/web/src/pages/ToolsPage.tsx`（顶部导航「现场小工具」）

## 插件目录约定

按以下顺序扫描，同名插件/动作以先发现者为准（重复会在 `errors` 中告警）：

1. 环境变量 `VCLI_PLUGIN_DIRS`（`os.pathsep` 分隔，可加多个目录）
2. `<state_dir>/plugins`（按实例隔离）
3. `<state_dir>/../plugins`
   - 源码运行默认即仓库 `plugins/`
   - Edge 安装默认即 `%LOCALAPPDATA%\AutoVisionEdge\plugins`
4. `%LOCALAPPDATA%\AutoVisionEdge\plugins`（Windows，多实例共享）
5. 仓库根目录 `plugins/`（源码运行兜底）

每个插件一个目录：

```text
plugins/
  firewall/
    plugin.json
    main.py
```

插件目录放在安装目录之外（或 `AutoVisionEdge\plugins`）可以跨 Edge 版本更新保留；每次 `plugin list` / Edge 刷新都会重新扫描，修改插件文件后无需重启 Edge，但 Python 插件代码修改后建议重新执行动作确认。

## `plugin.json` 清单

```json
{
  "schema_version": 1,
  "id": "firewall",
  "name": "防火墙小工具",
  "version": "1.0.0",
  "description": "查看状态、按端口放行、临时关闭与恢复",
  "category": "系统运维",
  "runtime": {"type": "python", "entry": "main.py"},
  "actions": [
    {
      "id": "status",
      "name": "查看防火墙状态",
      "description": "只读查询各网络配置文件的启用状态",
      "handler": "firewall_status",
      "mutating": false,
      "admin": false,
      "danger": "low",
      "timeout_seconds": 15,
      "params": {
        "type": "object",
        "properties": {},
        "required": []
      }
    },
    {
      "id": "allow-port",
      "name": "按端口放行",
      "description": "创建入站允许规则（优先于整机关闭防火墙）",
      "handler": "firewall_allow_port",
      "mutating": true,
      "admin": true,
      "danger": "medium",
      "confirm": "将修改 Windows 防火墙入站规则，确定继续吗？",
      "timeout_seconds": 30,
      "params": {
        "type": "object",
        "properties": {
          "port": {"type": "integer", "title": "端口", "default": 8081, "minimum": 1, "maximum": 65535},
          "protocol": {"type": "string", "title": "协议", "enum": ["TCP", "UDP"], "default": "TCP"}
        },
        "required": ["port"]
      }
    }
  ]
}
```

字段约定：

| 字段 | 说明 |
|---|---|
| `schema_version` | 固定为 `1` |
| `id` | 小写字母/数字/`_`/`-`/`.`，全插件唯一；动作完整 id 为 `<plugin id>.<action id>` |
| `version` | 字符串，显示与审计用 |
| `category` | Edge 分组/展示用，默认 `通用` |
| `usage` | 可选 Markdown 使用说明/演示步骤，在 Hub 插件详情页展示（≤32 KiB） |
| `runtime` | `{"type":"python","entry":"main.py"}`（入口必须在插件目录内）或 `{"type":"command","command":["{python}","main.py"]}` |
| `actions[].id` | 小写字母/数字/`_`/`-`，插件内唯一 |
| `actions[].handler` | `python` 运行时必填，入口 `.py` 顶层函数名 |
| `actions[].mutating` | 默认 `false`；`true` 时 CLI 必须显式 `--apply`，Edge 必须二次确认 |
| `actions[].admin` | 默认 `false`；`true` 时要求当前进程具备管理员权限，否则报 `ElevationRequiredError` |
| `actions[].danger` | `low` / `medium` / `high`，默认 mutating 为 `high`，只读为 `low` |
| `actions[].confirm` | Edge 二次确认文案（可选） |
| `actions[].timeout_seconds` | 默认 30，范围 0.1–600；超时返回失败（命令运行时强制终止子进程） |
| `actions[].params` | JSON Schema 子集：`properties` 支持 `string/integer/number/boolean/array/object`、`enum`、`default`、`minimum/maximum`、`title/description/placeholder/format`；`required`、`additionalProperties` |

### Python 运行时

入口模块通过 `importlib` 从插件目录加载；动作函数接收 `(ctx, params)`，返回 JSON 兼容字典：

```python
def firewall_status(ctx, params):
    # ctx: plugin_id / action_id / plugin_dir / state_dir / project_dir /
    #      bin_dir / apply / is_admin / platform
    return {
        "data": {"enabled": True},
        "text": "防火墙状态已读取",
    }
```

### 外部命令运行时

适合直接复用已有的 PowerShell、EXE 或脚本（不依赖 Edge 内嵌 Python 的模块集合）。`command` 不使用 shell，参数通过 stdin 传入 JSON，stdout 必须输出一个 JSON 对象：

```json
{
  "runtime": {
    "type": "command",
    "command": ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", "firewall.ps1"]
  }
}
```

保存到 `{python}` 会替换为当前解释器路径，`{plugin_dir}` / `{state_dir}` 同理。stdin JSON 结构：

```json
{
  "schema_version": 1,
  "plugin_id": "firewall",
  "action_id": "firewall.status",
  "action": "status",
  "params": {},
  "apply": false,
  "context": {"state_dir": "...", "project_dir": "...", "bin_dir": "...", "is_admin": true, "platform": "win32"}
}
```

环境变量同时提供 `VCLI_PLUGIN_ID` / `VCLI_PLUGIN_ACTION` / `VCLI_PLUGIN_DIR`。

## 返回协议与写入五态

动作返回字典可包含：

| 键 | 说明 |
|---|---|
| `data` | 结果负载（Edge/CLI JSON 的 `data` 内容） |
| `text` | 人类可读摘要（CLI 文本模式；Edge 会放在 `_summary`） |
| `ok` / `error` / `returncode` / `phase` | 失败时返回结构化错误（`ok:false` 或非空 `error`） |
| `write_state` | `unchanged` / `verified` / `rejected` / `mismatch` / `unknown`；只读动作默认 `unchanged`，mutating 动作默认 `unknown` |
| `effect_tier` | 可选，必须是回执词表内的 tier（如 `applied_to_system`） |

**写命令必须如实报告状态**：只读动作固定 `unchanged`；mutating 动作只有在自己完成独立读回校验后才可以返回 `write_state:"verified"`，否则保留默认 `unknown`。禁止仅凭执行成功就声称 `verified`。

## CLI 用法

```powershell
# 查看所有插件/动作与校验告警（只读）
python -m vision_cli plugin list --json

# 查看单个插件或动作的参数 schema
python -m vision_cli plugin show firewall --json
python -m vision_cli plugin show firewall.allow-port --json

# 校验清单、入口文件和 handler 声明（只读，不执行插件代码）
python -m vision_cli plugin validate --json

# 执行只读动作
python -m vision_cli plugin run firewall.status --json
python -m vision_cli plugin run quick-autostart.status --json

# 执行 mutating 动作：必须显式 --apply
python -m vision_cli plugin run firewall.allow-port --param port=8081 --apply --json

# 参数也可整体用 JSON（`-` 从 stdin 读取）
python -m vision_cli plugin run firewall.allow-port --params-json '{"port":8081}' --apply --json
```

- 没有 `--apply` 调用 mutating 动作会在进入 handler 前被拒绝（`write_state=rejected`）；
- `admin:true` 动作在非管理员 CLI 进程会抛 `ElevationRequiredError`，配合公共 `--elevate` 或管理员终端使用；
- 插件动作可通过 Hub Runner 任务执行：`{"executable":"vcli","args":["plugin","run","firewall.status","--json"]}`；插件文件需先放到目标机器插件目录。

## Edge 接入（通用，无需新增页面）

- `GET /api/ipc/plugins`：返回目录、插件/动作元数据、参数 schema 和加载告警；
- `POST /api/ipc/plugins/run`：body `{"action":"firewall.status","params":{},"apply":false}`；mutating 动作需 `apply:true`，否则返回 400；
- 顶部导航「现场小工具」由 `ToolsPage.tsx` 根据 schema 自动渲染表单、只读/修改标识、确认弹窗与结果 JSON；新插件出现后刷新即可，不需要改 React 代码；
- 长耗时动作请设置合理的 `timeout_seconds`，Edge 页面同步等待并在超时后显示失败；不要把无限循环放进同步动作，需要后台持续采样时拆成 `start/status/stop` 多个动作或走 daemon Job 机制。

## 安全与运维边界

- 插件是**受信任的本地代码**，以调用者权限运行，不做沙箱；不要从不可信来源自动下载或执行插件；
- CLI 的 mutating 硬门禁是 `--apply`；Edge 的硬门禁是本地回环 + 修改确认；`admin:true` 仍需真实管理员权限；
- 防火墙类工具优先提供「按端口放行/程序放行/查询状态」，整机关闭应作为显式高风险动作并提供快照与 `restore` 动作；
- 串口持续查看、TCP 收发等工具建议拆分为短动作（带超时/duration），在 Edge 表单里填写 COM 口、波特率、HEX/文本、host/port 等参数；
- 插件不要写入 Edge release 目录（版本更新会替换）；应放在 `AutoVisionEdge\plugins` 或 `<state_dir>\plugins`。

## 内置示例与扩展点

- 示例插件：`plugins/firewall/`（防火墙状态/快速关闭/开启/恢复）与 `plugins/quick-autostart/`（HKCU Run 自启项），可直接复制为模板；`plugin.json` 可用 `usage` 字段提供市场内使用说明 Markdown；
- 测试：`tests/test_plugin_system.py`（发现/schema 校验/mutating 门禁/外部命令运行时/Edge API）、`tests/test_command_registry.py`、`tests/test_command_docs.py`；
- 扩展点：后续可在插件清单中增加权限声明、Hub 插件包同步或 action 级 UI 控件类型；当前不支持的复合控件可继续用 `format:"textarea"` 或 `array/object` JSON 输入。

## 展示元数据 `presentation`

插件根级 `presentation`（可选）：

```json
{"icon": "wrench", "tags": ["运维"], "order": 10}
```

动作级 `presentation`（可选）：

```json
{
  "placement": ["tools", "dashboard"],
  "result_kind": "log",
  "order": 10,
  "button_label": "打开串口监视",
  "hidden": false,
  "window": "detached",
  "width": 960,
  "height": 680
}
```

- `placement`：`tools`（现场小工具页）、`dashboard`（运行总览快捷工具）；
- `result_kind`：`json` / `text` / `log` / `table` / `image`；
- `window`：
  - `inline`（默认）：在 Edge 当前页面表单内执行；
  - `detached`：Edge 打开独立插件窗口 `/plugin-window?action=<id>`，复用同一 bridge/权限/审计；窗口可独立缩放和放副屏；
  - `external`：启动插件自己的外部程序/原生 GUI 窗口，Edge/CLI 立即返回 PID，不等待退出；只允许 `runtime.type="command"`，参数通过环境变量 `VCLI_PLUGIN_PARAMS`（JSON）传入，不阻塞 stdout。
- `width`/`height`：独立窗口初始尺寸（300–3000）；
- 参数 schema 属性可设置 `"sensitive": true` 或 `"format": "password"`：Edge 用密码输入框，执行历史中该参数值记为 `***`。

## 本地执行历史

每次动作实际执行（包括被插件判定为失败或超时/异常）会追加到 `<state_dir>/plugin_runs/runs.jsonl`（单文件 ≥1 MiB 轮换 `runs.1.jsonl`），字段包括：`run_id`、`ts`、`action`、`plugin_id`、`mutating`/`apply`、`ok`/`returncode`/`phase`、`error`、`text`、`write_state`、`applied`、`duration_ms`、脱敏后的 `params`。

- CLI：`vcli history` 仍记录 `plugin.run` 概览；本地插件运行记录供 Edge 页面和排障使用；
- Edge：`GET /api/ipc/plugins/history?limit=50&action=<id>` 返回最近记录，页面「最近执行记录」展示；
- 这些历史**只在本地**，不会自动回传 Hub；插件若要上报结果由自己的动作显式实现（或通过 Hub Runner Job 的 stdout/artifacts 机制上传）。

## Hub 插件市场

插件包是插件目录的 ZIP（根目录或单个顶层目录内包含 `plugin.json`）。Hub 只做校验/存储/分发，不执行插件代码：

- 服务端：`GET /api/v1/plugins`、`POST /api/v1/plugins`（管理员，`Content-Type: application/zip`，≤10 MiB，校验归档路径/解压上限/manifest/入口存在/`window=external` 仅 command）、`GET /api/v1/plugins/{id}`、`GET /api/v1/plugins/{id}/versions/{version}`、`GET .../download`、`DELETE .../versions/{version}`（管理员禁用版本）；
- Hub Web：侧边栏「插件市场」支持搜索/分类、查看动作与权限（只读/修改/管理员/独立窗口）、下载 ZIP、复制安装命令、管理员上传发布与禁用版本；Runner 详情显示上报的已安装插件清单；
- Runner：`build_runner_report()` 在 `plugins` 字段上报本机插件清单（id/name/version/sha256/actions/mutating/admin）供 Hub 展示，不是遥测。

CLI 市场命令：

```powershell
# 浏览市场（只读）
vcli plugin market --query firewall --json

# 发布本地插件目录：默认只预览打包；--apply 上传 Hub
vcli plugin publish ./plugins/firewall --apply --json

# 安装/更新：默认只预览；--apply 下载、验 SHA-256、验 manifest 后原子落盘
vcli plugin install firewall --apply --json
vcli plugin install firewall@1.0.0 --dest D:\plugins --apply --json
vcli plugin update firewall --apply --json

# 卸载：默认预览；--apply 删除插件目录
vcli plugin uninstall firewall --apply --json
```

安装目标默认为共享插件目录 `default_install_dir(cfg)`（`<state_dir>/../plugins`，Edge 安装即 `%LOCALAPPDATA%\AutoVisionEdge\plugins`），可用 `--dest` 覆盖。安装后写入 `.installed.json`（id/version/sha256/来源 Hub/安装时间），包内 `id`/`version` 必须与市场元数据一致；已安装不同版本需用 `plugin update` 或 `--replace`。

安装依赖 Hub 配置：`vcli hub auth --server http://... --token ... --apply`，或命令行 `--server`/`--token`/`HUB_URL`/`HUB_TOKEN`；发布需要 Hub 管理员会话，浏览/下载需要已登录用户会话。

## 遥测建议

不做宿主强制的通用遥测。宿主保证本地执行审计（`plugin_runs`）与 Runner 插件清单上报；插件如需上报业务结果/日志/文件，由插件自己通过显式动作写入 `state_dir` 证据或作为 Hub Runner Job 的 stdout/artifacts 上传。这样避免默认收集敏感输出，同时保留可追溯性。

## Edge 插件市场与远程 Runner 下发

- Edge bridge 使用当前本机 Runner 绑定（`hub_server + runner_token + X-Runner-Device-Id`）访问 Hub Runner 插件接口：
  - `GET /api/ipc/plugins/market?q=&category=&limit=&cursor=`：返回 Hub 市场分页、`hub_server` 与本地已安装版本映射；
  - `POST /api/ipc/plugins/market/install`：按 `id + version` 下载（校验 `X-Content-Sha256`）、校验 manifest 并原子安装到 `default_install_dir(cfg)`（`<state_dir>/../plugins`），支持安装/更新；
- Edge「现场小工具」页面提供「本地插件 / Hub 插件市场」切换，市场内可直接搜索、查看动作/权限/独立窗口标记并一键安装/更新，安装完成后本地列表与执行历史自动刷新；
- Hub Web 管理员可在插件详情点击「下发到 Runner」，选择目标节点加入安装请求队列；
- Hub 新增 `plugin_install_requests`（schema 21）与 Runner 接口：
  - `GET /api/v1/runner/plugins`、`GET /api/v1/runner/plugins/{id}/versions/{version}/download`（Runner 凭据）；
  - `POST /api/v1/runner/plugin-installs/claim`（领取待安装请求，无任务返回 204）；
  - `POST /api/v1/runner/plugin-installs/{id}/result`（回报 `ok/error/installed_version`）；
  - 管理员：`POST /api/v1/runners/{id}/plugins/install`、`GET /api/v1/runners/{id}/plugins/installs`；
- Runner 轮询循环每约 5 秒领取一次待安装请求；下载成功后调用同一套 `plugin_market.install_package_bytes`（SHA-256 + manifest 校验 + 原子替换），失败回报 `failed + error` 且不影响任务轮询；下一次 Runner 上报会刷新 Hub 的已安装插件清单。

当前内置示例插件：

- `plugins/firewall/`：`status` 只读，`disable` 高风险（需管理员、确认、关闭前保存快照），`enable`、`restore`；
- `plugins/quick-autostart/`：`status` 只读，`enable`（名称 + 程序/命令写入 HKCU Run 并读回），`disable`（不存在时 unchanged）；
- `plugins/firewall/`：防火墙状态/快速关闭/开启/快照恢复；
- `plugins/quick-autostart/`：HKCU Run 登录自启项查看/添加/移除。

PowerShell 插件脚本以 UTF-8 BOM 保存，兼容 Windows PowerShell 5.1 中文输出；`status` 类只读动作已在 Windows 上实测，写系统状态的动作需管理员/现场确认后执行。
