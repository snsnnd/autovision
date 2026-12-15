# Vision CLI (`vcli`)

面向 MVPlatform 工业视觉工程的结构化 CLI（`vision_cli` + 原生 C++ 桥接器 `mvp_bridge.exe`），优先通过**原生 `MVP_BaseLib.dll` 内核通道（TCP `18066` 在线直连 + 无头 `--local` 沙盒）**进行运行态控制、单算子评测/调优与热重载，保留 HTTP WebApi 兼容回退；同时聚焦**声明式建工程、C 脚本预编译/热写、`.mem` 模板制作挂载、后台宿主控制、常驻 `daemon` + 旁路/事件融合环形缓冲采集，以及 `flow` 跨域编排**。不修改 `D:\vision_work\bin_win64` 既有文件，所有备份与证据均隔离存储在 `.state/`。

## 快速使用

```powershell
cd D:\vision_work\harness

# 1. 环境自检（JSON 输出；可选 --native-probe 显式连接 18066 探测）
python -m vision_cli doctor --json

# 2. 查看可用组件/刷新原生 Schema 缓存、单算子无头沙盒评测与自动调参
python -m vision_cli catalog list --summary --json
python -m vision_cli catalog native-refresh --type "海康相机设备" --json
python -m vision_cli algo bench "斑点分析工具" --image .\sample.bmp --sweep "二值化下限值=80,120" --render-failures --json
python -m vision_cli script test pin_pitch.c --project board_pins_cli --compact --json

# 3. 工程静态校验、拓扑追踪与对比
python -m vision_cli project validate test --strict --json
python -m vision_cli route trace test --json
python -m vision_cli project diff proj_a proj_b --json

# 4. 后台宿主控制、原生 18066 读写/采图与现场自检
python -m vision_cli host start --project cli_gray_round2_20261127 --window minimized --run --json
python -m vision_cli attr info "颜色统计工具-5" --changed-only --compact --json
python -m vision_cli snap "颜色统计工具-5" --shape-only --compact --json
python -m vision_cli cam native-status --json
python -m vision_cli host stop --discard --json

# 5. 声明式建工程、任意跨域组合编排与工程对比
python -m vision_cli project blueprint-apply --spec bp.json --apply --min-json
Get-Content flow.json -Raw | python -m vision_cli flow run --spec - --var proj=new_proj --min-json
python -m vision_cli project diff new_proj reference_proj --json
```

## 文档入口

文档采用分层式结构，供人和编码 Agent 按功能域加载：

- [文档总入口](docs/README.md)：总体架构、L0-L3 阅读层级和 C0-C4 耦合标记。
- [Agent 任务路由](docs/agent/README.md)：按任务定位 owner source、接口和最小测试集。
- [CLI 功能索引](docs/cli/README.md)：命令分类、公共契约和 CLI 子域文档。
- [性能报告查看器](docs/cli/perf-report-viewer.md)：`mask_perf_monitor` 仅保存 JSON/CSV，`tools/perf_report_viewer.py` 提供可拖拽/缩放的交互式波形查看与 EXE 打包。
- [Tune Lab SSE 客户端](docs/cli/tune-lab-sse.md)：`tools/tune_lab_sse.py` 通过 daemon `/v1/events` 实时查看活动请求，并支持 Pause/Resume/Cancel。
- [vcli Agent Skill](skills/vcli/SKILL.md)：渐进式 L1 索引与按需 L2 Topic。

文档描述当前设计和接口边界；不代表真实宿主、模型或外部 Telemetry 已在每个环境中启用。涉及写入、启动宿主或外发数据的操作，仍需按文档中的授权和验证流程执行。

## 打包 CLI 与 Skills

使用 PowerShell 打包当前 `vision_cli`、`skills/vcli/`、CLI 文档和便携启动器：

```powershell
powershell -ExecutionPolicy Bypass -File scripts/package_vcli.ps1
```

产物位于 `.state/packages/`：

- `vision_cli_with_skills_<时间戳>.zip`：可复制分发的 CLI + Skill 包；
- 同名目录：解压前的暂存内容，包含 `manifest.json` 和 SHA-256 文件清单；
- `vcli.ps1` / `vcli.cmd`：从包内 `src/` 启动 CLI；
- `skills/vcli/SKILL.md`：Pi 智能体按需读取的 CLI Skill。

包内不包含 Harness 会话、`.state` 证据、密钥或 `bin_win64` 文件。使用前按包内 `INSTALL.md` 安装 Python 依赖。

如果需要不依赖 Python 环境的 Windows CLI EXE，先编译原生内核桥接器再使用 PyInstaller 打包（Skills、CLI 文档与 `mvp_bridge.exe` 会一并打入发行目录）：

```powershell
powershell -ExecutionPolicy Bypass -File tools\build_native_bridge.ps1
powershell -ExecutionPolicy Bypass -File tools\build_exe.ps1 -Mode onedir
```

生成文件：

```text
dist\mvp_bridge\mvp_bridge.exe
dist\vcli_onedir\vcli.exe
```

验证：

```powershell
.\dist\vcli_onedir\vcli.exe --version
.\dist\vcli_onedir\vcli.exe --local doctor --min-json
.\dist\vcli_onedir\vcli.exe skill list --json
```

EXE 优先通过内置 `mvp_bridge.exe` 直连目标机器上的 `MVP_BaseLib.dll` / TCP `18066`（不强制依赖 `WebApi.dll`）；Skills 与文档均已内置在发布包中。
