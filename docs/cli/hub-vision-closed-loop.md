# Vision 工程远程闭环：Hub + Runner + MVPlatform

> 状态：本地闭环演练已验证（2026-12-07）
>
> 目标：把视觉工程的校验、发布、部署、运行态健康检查和诊断证据，纳入 `D:\hub` 的 Job/Release/Environment/Deployment 体系。

## 1. 闭环结构

```text
开发机 / Agent
  └─ vcli project validate / script test / algo bench
  └─ Hub repository（标准工程快照 + .hub pipelines）
        └─ Hub build Job
              └─ build runner（linux-x64 或 windows-x64）
                    └─ vcli project validate + artifact 报告
        └─ Release（不可变快照）
              └─ Environment（target platform/labels）
                    └─ deploy Job
                          └─ 现场 Windows Runner
                                └─ vcli host verify / attr get / snap / diagnose
                                      └─ health_check
```

Hub 负责固定 commit、Job/lease/fencing、Release、Environment、Deployment 和日志/制品；Runner 以**整台工控机**为单位注册、上报和领取任务，在本机实例注册表中选择目标任务实例后执行 argv 步骤；`vcli` 负责工程校验、宿主生命周期、运行态读写与诊断。无实例选择时默认主实例 `main`；任务/pipeline 可用 `instance_id`/`target_instance`/`instance` 指定实例，步骤环境变量和 `${INSTANCE_*}` 占位符由 Runner 按所选实例注入。

## 2. 工程快照与环境快照的边界

Hub 仓库保存的是**工程快照**：

```text
project/<Project>.xml
project/<Project>/pin_pitch.c
project/<Project>/ui/*.ui
project/<Project>/main.py
project/<Project>/*.mem
project/<Project>/*.db
```

它不保存完整 MVP 运行时。MVP 安装目录还包含：

```text
MVPlatform.exe / MVP_Console.exe
MVP_QApp.exe / MVP_QApp.dll / QAppSimulator.exe / QAppScriptTest
MVP_ParaTuning.exe / MVPScriptTest.exe / MVPUserManager.exe
Com_dll/*.dll（算法、相机驱动、通讯、脚本）
Com_depend/、Qt DLL、UITemplate、MVP_Help.chm、Project、项目、Lib、DLLs 等
```

因此：

- **工程快照**：进 Hub Git 仓库；
- **依赖声明**：`env.manifest.json` 记录需要哪些 `Com_dll` 及 SHA-256；
- **可选完整环境文件清单**：`hub publish --env-root <本地目录>` 预览 `env_inventory`，`--apply` 才将 `env.inventory.json` 写入仓库（全部分类/路径/大小/SHA-256/警告，无文件内容，省略易变扫描时间）；它不是运行时备份或 Hub Environment 实体；
- **依赖二进制**：通过 `hub deps-publish` / `deps-sync` 管理，不默认塞进工程仓库；
- **QApp/ParaTuning/ScriptTest/Qt**：属于 MVP 运行环境，应由环境基线/安装包管理，而不是每个工程重复保存；
- **项目 UI**：如 `ui/f_mainFrame.ui`、属性页 `.ui`、`main.py` 属于工程伴生文件，应随工程快照保存。

本轮 `board_pins_cli` 恢复演练只覆盖工程 XML + `pin_pitch.c`，`env.manifest.json` 为空；它证明工程快照可恢复，不代表整个 MVP 二进制环境已纳入 Hub。

## 3. 仓库快照约定

```text
<vision-repo>/
├── project/
│   ├── <ProjectName>.xml
│   └── <ProjectName>/          # 伴生脚本、.mem、UI、模板等
├── env.manifest.json
├── BRIEF.md
├── scripts/
│   └── validate_project.py     # 训练/构建阶段的可执行校验脚本
└── .hub/
    ├── pipeline.json           # build Job
    ├── deploy.json             # deploy Job + health_check
    ├── knowledge/
    │   └── overview.md
    └── pipelines/
        ├── deploy.json         # vcli hub deploy 使用的现场导入/校验流程
        └── diagnose.json       # vcli hub remote-diagnose 使用的诊断流程
```

`project/` 只包含工程快照；运行时目标工程仍由现场 `--project-dir` 指向。不要让 Hub Job 直接修改 `D:\vision_work\bin_win64` 中的生产 XML。

## 4. 最小 build pipeline

```json
{
  "version": 1,
  "platform": "linux-x64",
  "labels": {"toolchain": "python"},
  "steps": [
    {
      "executable": "python3",
      "args": ["scripts/validate_project.py"],
      "timeout_seconds": 120
    }
  ],
  "artifact_paths": ["reports/validate.json"]
}
```

`scripts/validate_project.py` 示例：

```python
from __future__ import annotations
import json, subprocess, sys
from pathlib import Path

root = Path(__file__).resolve().parents[1]
reports = root / "reports"
reports.mkdir(exist_ok=True)
proc = subprocess.run(
    [sys.executable, "-m", "vision_cli", "--project-dir", str(root / "project"),
     "project", "validate", "demo_auto", "--strict", "--json"],
    cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace",
)
(reports / "validate.json").write_text(proc.stdout, encoding="utf-8")
print(proc.stdout)
raise SystemExit(proc.returncode)
```

Runner 需要能 import `vision_cli`（安装包、`PYTHONPATH` 或同目录 `vcli` 均可）。

## 5. 最小 deploy + health_check

```json
{
  "version": 1,
  "steps": [
    {
      "executable": "python",
      "args": ["-m", "vision_cli", "host", "verify", "--project", "demo_auto", "--json"],
      "timeout_seconds": 120
    },
    {
      "executable": "python",
      "args": ["-m", "vision_cli", "attr", "get", "检测结果综合-7.检测总数", "--json"],
      "timeout_seconds": 60
    }
  ],
  "health_check": {
    "executable": "python",
    "args": ["-m", "vision_cli", "host", "verify", "--project", "demo_auto", "--json"],
    "timeout_seconds": 120
  }
}
```

Hub 的 deploy spec 只接受 argv（`executable`/`args`/`timeout_seconds`），不接受 shell、环境变量、URL 或任意主机路径。需要更多逻辑时，把逻辑放进仓库内受版本控制的脚本，再由 argv 调用。

## 6. 定向 Runner

```text
build:   platform=linux-x64   labels={toolchain: python}
deploy:  platform=windows-x64 labels={vision: mvp}
```

Environment 使用相同的 platform/labels 语法。Runner 只领取匹配的 queued Job；不匹配的 Job 保持 queued。

## 7. 本地演练命令

```powershell
# 1) 启动隔离 Hub
hub-server --data-dir .state\hub_e2e\data --host 127.0.0.1 --port 18080
hub-admin init --data-dir .state\hub_e2e\data --username admin --password-stdin

# 2) 注册 Runner（示例：Python Runner）
vcli --state-dir .state\hub_e2e\vision_state hub runner-register linux-build `
  --server http://127.0.0.1:18080 --platform linux-x64 --label toolchain=python --save --apply --json

# 3) 创建 build Job、执行 Runner、发布 Release、创建 Environment/Deployment
#    （Job 创建走 Hub API；Runner 执行 vcli hub runner-run --once）
```

## 8. 安全边界

- 运行态写入必须使用 `attr set --strict`，并核对独立读回和 `effect_tier`；
- 部署前后使用 `host verify` 和 `attr get`/`snap` 作为 health_check；
- 不在 deploy 步骤中直接改写生产工程 XML；需要变更时走 `project sync`/`blueprint-apply` 的 `--apply` + holder/baseline/备份/读回链；
- deploy spec 不允许 shell 拼接；Runner 是受信任执行节点，但仍应使用专用账号/节点；
- 现场证据（日志、snap、诊断报告）作为 Job artifacts 或 `.state/evidence` 保存，不把密钥写入仓库。

## 9. 诊断包与恢复演练

`.hub/pipelines/diagnose.json` 可以使用一个仓库内脚本采集三类证据：

```json
{
  "version": 1,
  "platform": "windows-x64",
  "labels": {"vision": "mvp"},
  "steps": [
    {
      "executable": "python",
      "args": ["scripts/diagnose_demo.py"],
      "timeout_seconds": 300
    }
  ],
  "artifact_paths": ["reports"]
}
```

脚本依次执行：

```text
diagnose <project> --json
buffer collage <project> --status ng --out reports/ng_collage.png --json
hub field-diagnose <project> --out-dir reports/field_diagnose --live --no-baseline --json
```

然后把 `reports/` 整体作为 Job artifacts 回传。注意 Runner 会把 `VISION_STATE_DIR` 设成 Job 自己的工作目录；如果诊断需要读取机器上的真实 buffer/日志，必须在步骤中显式传入现场运行态 `--state-dir`。

调参 Job 可以使用同样的方式：

```json
{
  "version": 1,
  "platform": "windows-x64",
  "labels": {"vision": "mvp"},
  "steps": [
    {
      "executable": "python",
      "args": ["scripts/tune_demo.py"],
      "timeout_seconds": 300
    }
  ],
  "artifact_paths": ["reports"]
}
```

脚本先运行 `auto-tune --plan-only`，再运行组合目标 + 多图评估 + `--validation-image`，把
`reports/tune_plan.json`、`reports/tune.json`、`reports/best.json` 作为 artifacts 回传。
本地演练结果：4 个候选全部有效，推荐 `二值化下限值=240`，validation ok。

工程恢复演练：

```text
Hub repo → build Job（validate + source manifest）
→ Release
→ Environment（windows-x64）
→ Deployment Job（restore_project.py 恢复到隔离目录并 validate）
→ 删除本地 staging 源
→ 从 Hub clone → validate → SHA-256 与 build manifest 一致
```

## 10. 已验证与未验证

已验证（2026-12-07，本地隔离 Hub）：

- build Job → artifact → Release；
- Environment（windows-x64/vision=mvp）→ Deployment → Windows Python Runner；
- deploy 步骤执行 `host verify` + `attr get`，health_check 通过，环境 `current_release_id` 切换；
- `.hub/pipelines/diagnose.json` → 诊断 Job → `diagnose.json` + NG 拼图 + `field_diagnose` 报告作为 artifacts；
- `board_pins_cli` 工程 + 环境恢复演练：删除 staging 源后从 Hub clone，validate 通过，SHA-256 与 build manifest 完全一致；
- 运行中的 `demo_auto` 使用 native 18066，18 个组件，采样/抓图/严格写入读回均有证据。

未验证：

- 真实生产工程的全量替换式部署；
- 现场真实相机/PLC/通讯与长时间运行；
- Runner 断网、lease 过期、manual reconcile；
- Windows 原生 C++ `hub-runner`（本轮使用 `vcli hub runner-run` Python Runner）；
- 自动调参的 `--apply-component` 在线写回与 Hub Job 集成。
