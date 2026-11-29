# cli-anything-mvp 第二阶段测试计划

## 测试清单

- `test_backend.py`: 适配器根目录发现、JSON 外壳、只读门禁、编码和超时处理（8 项）
- `test_cli.py`: argparse 命令解析、只读命令映射、动态目录、计划命令、受限 apply 和退出码（10 项）
- `test_plan.py`: 计划 schema、来源互斥、工程一致性、命令编译、preview 只读门禁和 apply 确认门禁（13 项）
- Windows subprocess smoke test：安装后的 `cli-anything-mvp --help` 和真实只读查询（在 Windows Python 环境执行）

## 单元测试重点

- 环境变量和适配器路径解析不依赖当前工作目录。
- 底层 JSON 可以完整进入 `result`。
- UTF-8 和 GBK 输出都不能产生替换字符。
- 非 JSON 输出保留到 `stdout`，不能静默丢诊断。
- 非零退出码映射为 `ok=false`。
- `--apply` 和不在第一阶段白名单内的命令被拒绝。
- 计划中缺少来源、存在冲突来源、工程名不一致或路径穿越时拒绝。
- 计划 preview 对写操作只生成命令，不执行并且不附加真实 `--apply`。
- 超时返回运行时错误，不继续执行下一步。

## 真实验收

在 Windows 环境、MVP/PCP/QApp 全部关闭时执行：

1. `cli-anything-mvp --help`
2. `cli-anything-mvp status`
3. `cli-anything-mvp catalog list`
4. `cli-anything-mvp project validate cli_gray_acceptance_20261127 --strict`
5. `cli-anything-mvp project resources cli_gray_acceptance_20261127`
6. 使用测试计划执行 `cli-anything-mvp plan validate plan.json`
7. 使用测试计划执行 `cli-anything-mvp plan preview plan.json`

验收只读、副作用为零，并核对 JSON `ok/returncode/result` 字段以及计划中的 `executed` 标志。

## 2026-11-27 实际结果

- VisionCLI 全量回归：276 项通过。
- 适配器单元测试：33 项通过。
- 离线 WebApi：`mvp attr get ... --json` 输出单一 JSON，`returncode=5`，不会把未发现监听端口伪装成空属性成功。
- 受限 apply smoke：副本工程 `cli_apply_complete2_20261127` 成功执行新建工程、组件添加、工具添加、路由创建；随后 `project validate --strict` 通过（30/30 Component，3 条真实路由与画布线一致），`mvp resources` 通过（库文件和图像目录存在）。
- apply 写操作不再强制追加 `--json`；非 JSON 写命令的 stdout/stderr 保留在统一适配器 envelope 中。
- `component.add.auto_tools` smoke：副本工程 `cli_apply_auto_tools_20261127` 仅用组件添加的 `auto_tools=true` 自动复制 `颜色统计工具-3` 为目标工程的 `颜色统计工具-9`，随后路由、strict 校验和资源检查均通过。
