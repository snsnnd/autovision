# AGENTS.md — vision_harness 仓库开发规范与入口

## 1. 必读入口（渐进式加载）

1. 先读 [docs/README.md](docs/README.md) 了解 `vision_cli` 与 `harness` 的分层与耦合等级（C0–C4）。
2. 再读 [docs/agent/README.md](docs/agent/README.md) 按任务路由，**仅加载对应子域 L2 文档和 owner source**，避免全量扫库。
3. 本目录 `skills/vcli/` 是**运行时供 Pi 智能体按需读取的 CLI Skill**（非仓库开发规范）；若增删或改动 CLI 命令/返回值，须同步更新 `docs/cli/*` 与 `skills/vcli/`。

## 2. 硬性开发边界

- **禁止修改 `D:\vision_work\bin_win64` 既有工程或程序文件**：所有开发测试、临时工程、备份和证据统一使用隔离目录或 `.state/`。
- **CLI 与 Harness 职责分离**：
  - `vision_cli/` 不依赖 `harness/`（不读取 Harness 会话、Prompt 或 UI 状态）。
  - `harness/` 不复制 XML 解析/修改或 WebApi 协议细节，统一通过 `CliExecutor` 调用 `python -m vision_cli ... --json`。
- **安全边界在代码不在 Prompt**：任何写盘、宿主启停或在线属性写入必须经过 `ExecutionPolicy` / `WriteGuard` / `--apply` 与持有进程检查，严禁靠提示词代替闸门。
- **密钥与工作台约束**：前端固定底层为 `PiAgent`，`GET /api/agents` 绝不回传 `api_key` 或原生密钥；画布节点检视保持只读 +「让 Pi 调整」，不把 MVPlatform 属性编辑器复制进前端。

## 3. 环境与验证命令

- Windows PowerShell 5.1 **不支持 `&&`**：串行命令使用 `; if ($LASTEXITCODE -eq 0) { ... }`。
- 修改前端 `harness/ui_assets/app.js` 后必须执行语法检查：
  ```powershell
  node --check harness/ui_assets/app.js
  ```
- 修改 Python 代码、CLI 契约、Pipeline 或 UI 后，运行全量测试并确认全部通过：
  ```powershell
  python -m unittest discover -s tests -v
  ```
- 提交前确认未把 `.state/` 临时数据或密钥写入版本控制（仓库远端：`autovision` `main`）。
