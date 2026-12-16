# AGENTS.md — vision_cli 仓库开发规范与入口

## 1. 必读入口（渐进式加载）

1. 先读 [docs/README.md](docs/README.md) 了解 `vision_cli` 分层与耦合等级（C0–C4）。
2. 再读 [docs/agent/README.md](docs/agent/README.md) 按任务路由，**仅加载对应子域 L2 文档和 owner source**，避免全量扫库。
3. 本目录 `skills/vcli/` 是**运行时供外部智能体按需读取的 CLI Skill**（非仓库开发规范）；若增删或改动 CLI 命令/返回值，须同步更新 `docs/cli/*` 与 `skills/vcli/`。

## 2. 硬性开发边界

- **禁止修改 `D:\vision_work\bin_win64` 既有工程或程序文件**：所有开发测试、临时工程、备份和证据统一使用隔离目录或 `.state/`。
- **安全边界在 CLI 硬代码不在 Prompt**：
  - 离线写 XML / C 脚本 / `.mem` 挂载 / `flow` 宏默认仅预览（`previewed`），必须显式传 `--apply` 并经过持有进程检查（`assert_no_holders()`）、`baseline` 校验、备份与写后严格复检（`ProjectDocument.commit()`）。
  - C 脚本写入必须通过 `MVPScriptTest` 预编译校验（除非显式 `--no-verify`）。
  - 在线 `attr set` 必须通过读回校验；`collect` 严格遵守 Connect-Only 不启停运行中宿主。
- **写入结论按五态**：写入/队列/部署的结论按 [docs/contracts/write-semantics.md](docs/contracts/write-semantics.md) 的 `Unchanged/Verified/Rejected/Mismatch/Unknown` 判定；无法证明目标未变更时不得声称未改动，`ok=true` 不等于写入成功。新增写命令须同步能力矩阵与 [验收台账](docs/acceptance/README.md)。

## 3. 环境与验证命令

- Windows PowerShell 5.1 **不支持 `&&`**：串行命令使用 `; if ($LASTEXITCODE -eq 0) { ... }`。
- 修改 Python 代码或 CLI 契约后，运行全量测试并确认通过：
  ```powershell
  python -m unittest discover -s tests -v
  ```
- 提交前确认未把 `.state/` 临时数据或密钥写入版本控制（仓库远端：`autovision` `main`）。
