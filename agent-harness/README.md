# cli-anything-mvp 外层适配器

这是 VisionCLI 的 cli-anything 适配层，不替换 VisionCLI 的领域核心。

## 当前范围

第一阶段暴露无副作用的查询命令：

```powershell
cli-anything-mvp status
cli-anything-mvp state
cli-anything-mvp catalog list
cli-anything-mvp catalog show 图像检测器
cli-anything-mvp project list
cli-anything-mvp project validate cli_gray_acceptance_20261127 --strict
cli-anything-mvp project resources cli_gray_acceptance_20261127
```

第二阶段增加只预览的结构化计划：

```powershell
cli-anything-mvp plan validate plan.json
cli-anything-mvp plan preview plan.json
```

`plan preview` 只编译命令，实际执行计划中的 `project.validate` 和 `project.resources` 只读检查；所有会写盘的操作只显示将要执行的命令，不会调用 `--apply`。

第三阶段增加受限写入：

```powershell
cli-anything-mvp plan apply plan.json --confirm
```

`plan apply` 只接受结构化计划中的白名单操作，并由适配器自动附加 `--apply`；没有 `--confirm` 时绝不写盘。多操作计划逐条执行，失败后停止但不跨操作自动回滚。首次验证应使用临时/副本工程；已使用副本工程完成包含组件、自动工具依赖和路由的 apply smoke test。`component.add` 可在计划中设置 `"auto_tools": true`。


## 安装

在 `agent-harness` 目录执行：

```powershell
python -m pip install -e .
```

如果不安装，也可以从仓库根目录执行：

```powershell
$env:PYTHONPATH = "$PWD\agent-harness"
python -m cli_anything.mvp --help
```

适配器通过 `python -m mvpcli` 调用已有 VisionCLI。可用 `VISIONCLI_ROOT` 指定仓库根目录；只有 `plan apply --confirm` 可以进入受限工程写入路径。

## 安全边界

所有写操作仍必须经过 VisionCLI 的备份、持有进程检查、VerifyFileLen、严格校验和验收链路。适配器不直接修改 XML，不绕过 VisionCLI 的 `--apply` 门禁；实际工程 apply 前必须先完成副本工程 smoke test。
