# MVP cli-anything 适配器 SOP

## 目标

把已有 VisionCLI 暴露为 Agent 可发现、可解析的外层命令，同时保留 VisionCLI 对 MVP/PCP/QApp 的领域契约。

## 后端边界

适配器只调用现有 VisionCLI：只读查询请求 `python -m mvpcli ... --json`，写操作调用结构化白名单命令并附加 `--apply`（不强制 `--json`，以兼容不接受该参数的写命令）。

它不直接读取或写入 MVP XML，不直接操作 `Com_dll`，不直接点击 MVPlatform，也不复制 `projectops`、`mvpops` 的逻辑。

## 后端接口清单与缺口

VisionCLI 现在提供只读的后端接口报告，以及必须显式确认的实验性 Native 探针：

```powershell
mvpcli mvp backend inventory --json
mvpcli mvp backend commands --gaps --json
mvpcli mvp backend gaps --json
mvpcli mvp backend probe --json
mvpcli mvp backend native local-flag --call --json
mvpcli mvp backend native initial --local --licence-path C:\MVP_LIC\ --project D:\vision_work\bin_win64\Project\cli_apply_auto_tools_20261127.xml --call --check-local-flag --tree --json
```

默认清单是 `MVP_Backend_Interfaces.json`，也可用 `--file` 指定副本。报告将主 SDK、C++ 用户对象、22 个组件子命令、通讯命令号、运行时发现入口和当前 CLI 覆盖状态分开列出。`partial` 表示 WebApi/XML/图像等近似能力，不表示 Native ABI 已完成；`not_exposed` 表示当前没有安全封装；`unknown` 表示资料存在但覆盖关系未登记。清单的 `runtime_execution_verified=false` 必须原样保留。

`backend probe` 仅静态读取本机 PE 导出表，不加载 DLL、不执行 DllMain、不调用 SDK。当前运行目录的 `MVP_BaseLib.dll` 已报告 835 个导出，清单中的 28 个主 SDK 导出全部匹配；这仍不等于 ABI 或运行时语义验证成功。

`backend native local-flag --call` 在隔离子进程中尝试无参 `MVP_GetLocalFlag`，不会初始化工程或写盘；当前本机实测出现 `access violation reading 0x0000000000000000`，因此该接口仍未通过真实 ABI 验证。后续 Native bridge 不得绕过这个失败证据。

`backend native initial --local --call` 会在隔离子进程中调用 `MVP_Initial(true, "local", false)`，成功后调用 `MVP_Clear`；`--licence-path` 会按源码顺序尝试许可证初始化；`--project` 通过组件管理器的 `当前工程名称` 属性设置副本路径，但**不执行** MVPlatform 的 `OpenDocumentFile`，因此不代表副本已加载；`--check-local-flag` 在同一会话中读取本地模式，`--tree` 复制 `MVP_GetComponentTree` 的 `MSG_HEAD` 后只输出长度、消息码、分段数和摘要。它仍不代表业务链路验证成功。

目前不应仅凭头文件或 C++ 修饰导出实现 Native bridge。内存属性 101/102、组件管理器 200–210、IO/PCP 300–303、Native 图像 304/305、轮廓 400/401、原生事件回调、任意槽位逐包订阅和完整 HTTP 合同仍需在当前 Windows MVP 宿主中逐项验证；共享缓冲区、GBK、二进制长度和图像指针生命周期是硬性边界。
计划是 JSON 数据，不是 shell 脚本。使用：

```powershell
cli-anything-mvp plan validate plan.json
cli-anything-mvp plan preview plan.json
```

计划支持的操作：

- `project.new`
- `component.add`（可选 `auto_tools` 自动迁移模板工具依赖）
- `component.set`
- `tool.add`
- `route.set`
- `project.validate`
- `project.resources`

计划校验会检查版本、顶层工程名、操作名、必填字段、来源互斥、工程名一致性和路径片段。`preview` 对写操作只生成不带实际执行的命令，对校验和资源检查才调用现有 VisionCLI。

## 第一阶段命令

| 适配器命令 | VisionCLI 后端 | 副作用 |
| --- | --- | --- |
| `status` | `status --json` | 无 |
| `state` | `mvp state --json` | 无 |
| `catalog list` | `mvp cat list --json` | 无 |
| `catalog show` | `mvp cat show --json` | 无 |
| `catalog live` | `mvp cat live --json` | 只读查询当前 WebApi；需宿主运行 |
| `backend inventory/commands/gaps/probe` | `mvp backend ... --json` | 只读接口/导出发现；probe 不加载 DLL |
| `backend native local-flag` | `mvp backend native local-flag --call --json` | 实验性隔离调用；必须显式 `--call`，当前验证失败 |
| `backend native initial` | `mvp backend native initial --local --project <副本> --call --json` | 隔离 Native 初始化/清理；仅设置工程名称属性，不执行宿主 `OpenDocumentFile`，实验性，不写盘 |
| `project list` | `project list --json` | 无 |
| `project validate` | `project validate ... --json` | 无 |
| `project resources` | `mvp resources ... --json` | 无 |

## 输出契约

```json
{
  "ok": true,
  "returncode": 0,
  "command": ["mvpcli", "project", "validate", "demo", "--json"],
  "visioncli_root": "...",
  "result": {},
  "stdout": "",
  "stderr": ""
}
```

`result` 是底层 VisionCLI 的 JSON；底层不是 JSON 时保留在 `stdout`，避免静默丢失诊断信息。

## 当前阶段

- 查询、JSON 契约和计划预览已完成；
- `plan apply --confirm` 已接入受限写入路径，只允许结构化计划编译出的白名单操作；
- 每个写操作仍由 VisionCLI 原有 `--apply`、备份、持有者检查、VerifyFileLen 和严格校验负责；
- 多操作计划按顺序执行，失败后停止，但当前不提供跨操作自动回滚；
- 已在副本工程完成一次真实 apply smoke test：新建工程、添加图像检测器、清理模板工具引用、添加颜色统计工具、创建画布路由，并通过 strict 校验和资源检查；
- 已新增 `component.add.auto_tools`：组件跨工程复制时可在同一次受保护写入中复制缺失工具、重写工具列表并合并源工程库；路由仍需根据已核实的端点和坐标显式规划。

## 后续阶段

1. 继续在副本工程验证不同组件、工具、路由组合；
2. 将写入后的 `validate --strict` 和 `resources` 固定为 apply 验收步骤；
3. 运行任务必须调用现有 `accept`，不能把进程启动成功当作验收成功；
4. 在完成宿主实际加载/运行验收后，再决定是否允许对用户指定的实际工程执行 apply。
