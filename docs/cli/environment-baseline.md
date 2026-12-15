# 完整 MVP 现场环境基线与恢复：`env_snapshot`

## 1. 职责与边界

`env_snapshot` 为**完整 MVP 现场环境**（含 `Project/`、`Com_dll/`、`Com_depend/`、运行时 DLL/EXE、Qt4/Python2.7/TCC、机器配置、CamData/地图与 Log/Crash/BackupProject）提供只读 inventory 与隔离 restore 能力，用于 Hub 环境纳管、现场清理前后的差异校验与证据留存。

- 只读扫描：不启动宿主、不修改 `source_root`、不调用 `hub`/`cli`。
- 不依赖真实 `bin_win64`：单元测试全部使用临时目录。
- 不替代 `hub publish` / `hub pull` / `hub deps-*`：它是这些流程之前的**本地事实清单**。
- 实现模块：`vision_cli/env_snapshot.py`。
- 测试：`tests/test_env_snapshot.py`。
- 耦合：C1（不启动宿主，仅文件系统与 JSON 数据结构）。

## 2. API

```python
from vision_cli import env_snapshot

inventory = env_snapshot.build_inventory(
    root: str | Path,
    *,
    hash_files: bool = True,
    max_hash_bytes: int | None = None,
    role_overrides: Mapping[str, str] | None = None,
) -> dict

plan = env_snapshot.plan_restore(
    inventory: dict,
    categories: str | Iterable[str] | None = None,
) -> dict

result = env_snapshot.restore_inventory(
    source_root: str | Path,
    inventory: dict,
    target_dir: str | Path,
    *,
    categories: str | Iterable[str] | None = None,
    dry_run: bool = True,
    verify_hashes: bool = True,
) -> dict
```

### 2.1 `build_inventory`

返回字段：

| 字段 | 说明 |
|---|---|
| `schema_version` | 清单结构版本（当前 `1`）。 |
| `root` | 被扫描根目录的绝对路径。 |
| `generated_at` | UTC ISO-8601 时间戳。 |
| `hash_files` / `max_hash_bytes` | 本次哈希策略，便于复现。 |
| `totals` | `file_count`、`total_size`、`hashed_count`、`hash_skipped_count`、`warning_count`。 |
| `categories` | 每个类别的 `file_count` / `total_size` / `hashed_count`，始终包含五个类别（可为 0）。这是历史恢复分类，保持兼容。 |
| `runtime_roles` | `runtime`、`dependencies`、`unknown` 三类运行时角色汇总；与 `category` 独立，避免把 `MVPlatform.exe` 的 legacy `dependencies` 分类误解为核心运行时。 |
| `files[]` | `path`（相对 POSIX 路径）、`size`、`sha256`、`category`、`reason`、`runtime_role`、`runtime_role_reason`、`hash_status`。 |
| `warnings[]` | `{path, code, message}`，含 `symlink_skipped`、`unreadable_*`、`hash_failed` 等。 |

- `max_hash_bytes=None` 表示不限制；超过上限的文件仍会入库，但 `sha256=None`、`hash_status="skipped_size"`。
- `hash_files=False` 时所有文件 `hash_status="disabled"`。
- 符号链接不跟随：不会递归进入链接目录，链接文件记录 warning 并跳过；Windows junction 等重解析点也不跟随，记录 `reparse_point_skipped`。
- 不可读文件/目录记录 warning，不中断整次扫描。

### 2.2 `plan_restore`

默认 `categories=("project", "dependencies", "machine_config")`，即**默认排除 `evidence`，且不复制 `unknown`**。返回：

- `selected_files[]`（`path`/`size`/`sha256`/`category`）与选中总数/总大小；
- `by_category` 与 `excluded_by_category` 汇总；
- `unknown[]`：所有未识别文件，单独列出，绝不静默并入其他类别。

### 2.3 `restore_inventory`

- 默认 `dry_run=True`：只校验并返回 `would_copy[]`，不创建 `target_dir`。
- 实际复制时使用独占创建（`"xb"`）：不覆盖任何已存在文件。
  - 目标文件已存在且内容一致：记录 `already_present` 并跳过；
  - 目标文件已存在但内容不同：记录 `target_exists` 错误，原文件保持不变。
- 可验证时在复制前校验源文件 SHA-256，复制后再校验副本 SHA-256；副本校验失败会移除该副本并报错。
- 源树只读：任何情况下都不删除、不改名、不写入 `source_root`。
- 拒绝绝对路径、盘符路径（`C:`）、`..`、NUL、含冒号或 Windows 尾随点/空格的路径分量。
- 拒绝 `target_dir` 与 `source_root` 互相包含，避免“恢复覆盖现场”。
- `source_root` 中的符号链接、解析后越出根目录的路径、缺失文件均记录为逐文件错误，不中断其他文件。

## 3. 分类规则

分类必须显式，优先级固定；未命中任何规则即 `unknown`，不做猜测。

| 优先级 | 类别 | 规则 |
|---|---|---|
| 1 | `evidence` | 路径中任一父目录为 `Log` / `Crash` / `BackupProject`（大小写不敏感）；或扩展名为 `.rar` / `.log`。目录证据优先于其他规则，因此 `Project/BackupProject/...` 仍是证据。 |
| 2 | `project` | 顶层 `Project/` 下的工程 XML 与全部伴生内容（子目录脚本、UI、`.mem`、`.db`、`.sub` 等）。 |
| 3 | `dependencies` | 目录 `Com_dll/`、`Com_depend/`、`UITemplate/`、`tcc/`、`Lib/`、`DLLs/`、`Qt/`、`VisionCLI/`、`AgentToolkit/`、`LocatorWrap/`、`pyLib/`；以及名称前缀 `MVP_BaseLib.dll`、`MVP_ImgProcLib.dll`、`MVP_Help.chm`、`MVPlatform.exe`、`MVP_Console.exe`、`MVP_QApp*`、`QAppSimulator`、`QAppScriptTest`、`MVP_ParaTuning*`、`MVPScriptTest`、`MVPUserManager`、`PCPlatform`、`Qt*.dll`、`PythonQt*`、`python*.dll`、`lua*`、`qtlua`、`opencv*`、`libtcc*`、`SciLexer`、`Scintilla`、`ImageConvert`、`LibStereoCamera`、`PWBasesLibrary`、`PWIPL`、`PWLocator`、`MvsShowAerialView`、`FreeImage`、`PCPH_User`。 |
| 4 | `machine_config` | `LIC/`；`*.cfg`、`*Para.xml`、`ConfigRule*.xml`、`HW_Response.bin`、`CamData.map`、`Camhcv.map`、`storage-*`、`anchoring-*`、`UserImages.bmp`、`Microsoft.DTfW*.manifest`。 |
| 5 | `unknown` | 其余文件（本轮真实目录仅剩 `aaa.jpg` 与两个 `删除debug文件*.bat`；未命中规则不猜测）。 |

显式优先级示例：`MVP_QApp.cfg` 命中依赖前缀 `MVP_QApp*`，因此归入 `dependencies` 而不是 `machine_config`。若需要调整，只能修改规则表并在文档和测试中同步说明，不能依赖隐式猜测。

### 3.1 Runtime role（运行时核心 / dependencies）

`category` 是历史恢复分类，不能直接回答“哪些 DLL 属于核心 runtime”。清单同时提供独立的 `runtime_role`：

| `runtime_role` | 默认规则 | 典型内容 |
|---|---|---|
| `runtime` | 根目录核心入口、核心库和配置 | `MVPlatform.exe`、`MVP_BaseLib.dll`、`MVP_ImgProcLib.dll`、`MVP_QApp.*`、`MVPlatform.cfg` |
| `dependencies` | 依赖目录或既有依赖命名规则 | `Com_dll/`、`Com_depend/`、Qt/Python/TCC、非根目录核心文件 |
| `unknown` | 未命中规则 | 必须人工确认，不能自动上传、恢复或删除 |

`runtime_role_reason` 记录命中原因。对版本特殊或现场定制文件，可在调用 `build_inventory(..., role_overrides={"path": "runtime|dependencies|unknown"})` 时显式覆盖；覆盖会在每个文件中标记为“显式规则”。这不会改变旧的 `category`，也不会自动把文件上传到 Hub。


现场环境不是“一个 Git 仓库”能完整承载的，建议按以下层次纳管：

| 层 | 内容 | 建议去向 |
|---|---|---|
| `project` | `Project/` 下工程 XML、脚本、UI、`.mem`、`.db` 等 | Git：沿用 `hub publish` 的标准仓库布局（`project/` + `env.manifest.json` + `.hub/knowledge/`）；`.mem` 等二进制按现有仓库策略决定是否附件化。 |
| `dependencies` | `Com_dll/`、`Com_depend/`、Qt/Python/TCC 运行时 DLL/EXE | `Com_dll` 走现有 `hub deps-publish` / `hub deps-sync` 附件与 SHA 清单；`Com_depend` 及 Qt/Python/TCC 等**目前不在 deps 清单范围内**，需要后续显式的依赖清单/制品流程，不能假定已被 Hub 覆盖。 |
| `machine_config` | `*.cfg`、`*Para.xml`、`ConfigRule*.xml`、`LIC/`、CamData/地图、storage/anchoring 等 | 现场配置包（按机型/工位/相机参数版本化），存入 Hub 附件或受控配置仓库；包含许可证/密钥时按敏感资料单独授权。 |
| `evidence` | `Log/`、`Crash/`、`BackupProject/`、`.rar`、`.log` | 默认不进入恢复计划；作为诊断报告/附件短期留存，按保留策略清理。 |

> 现状说明：`hub publish` 发布的是工程快照与知识/流水线元数据，`hub deps-publish` 当前面向公共 `Com_dll` 附件；**本模块不会把运行时二进制上传 Hub，也不声称现有 Hub 已存储完整运行时目录或机器配置**。`env_snapshot` 只负责生成可校验的本地清单，为后续 Hub 纳管/清理提供事实依据。

## 5. 与现有 `hub publish` / `pull` / `deps-*` 的关系

1. `build_inventory` 先给出完整现场事实：哪些是工程、依赖、机器配置、证据和未识别文件。
2. `hub publish` 仍按标准仓库布局发布工程与元数据；可用 inventory 做发布前完整性检查（尤其是 `Project/` 伴生文件是否齐全）。
3. `hub deps-publish` / `hub deps-sync` 只覆盖其声明的 `Com_dll` 依赖；inventory 可以指出 deps 清单之外仍存在的运行时文件，避免“依赖已同步”的误判。
4. `hub pull --with-deps --apply` 落盘前的备份、`assert_no_holders()` 和写后校验仍由 Hub 流程负责；`restore_inventory` 只做隔离副本，不替代现场导入。
5. CLI 已接入：
   ```powershell
   python -m vision_cli env inventory <MVP根目录> --json
   # 版本特殊文件可显式覆盖角色（JSON 对象：相对路径 -> runtime/dependencies/unknown）
   python -m vision_cli env inventory <MVP根目录> --role-overrides roles.json --json
   python -m vision_cli env plan <inventory.json> --category project --category dependencies --json
   python -m vision_cli env restore <inventory.json> --to <隔离目录> --category project --category dependencies --json
   # 实际复制必须显式 --apply
   python -m vision_cli env restore <inventory.json> --to <隔离目录> --apply --json
   ```
   `env restore` 默认 dry-run；`--apply` 才复制；不覆盖不同内容的既有目标，不删除源文件。
6. Hub 已提供可选的 metadata baseline 接入：`hub publish <project> --repo <repo> --env-root <MVP根目录> --json` 返回 `env_inventory` / `env_inventory_path`；加 `--apply` 才将 `env.inventory.json` 写入仓库。清单沿用完整 inventory 结构（仅省略 `generated_at` 防止重复发布抖动），不上传所列文件内容，不改变 `env.manifest.json` 或依赖同步。详见 [hub.md](hub.md)。当前 Hub 尚未自动存储完整运行时二进制集。

## 6. 清理前校验清单

1. 在**只读**前提下生成 inventory，并保存 JSON 证据（含 `sha256`）。
2. 运行 `plan_restore`，确认 `project` / `dependencies` / `machine_config` 的数量与大小符合预期。
3. 先执行 `restore_inventory` 的 dry-run，检查 `errors`、`unknown` 与排除项。
4. 实际恢复到隔离目录（不得指向现场根目录或其子目录），并核对：
   - 选定文件全部复制且 SHA-256 一致；
   - `evidence` 与 `unknown` 未被误复制；
   - `target_exists` / `hash_mismatch` / `path_traversal` 为 0。
5. 确认现场宿主已停止或由既有 `assert_no_holders()` 流程保护，先备份再清理。
6. 清理后再次生成 inventory，与清理前对比类别、数量和哈希差异。
7. `unknown` 文件在归类或批准前不得批量删除；`machine_config` 不得在未确认工位参数的情况下清理。

## 7. 安全边界

- 所有恢复路径必须位于 `source_root` 内，目标路径必须位于 `target_dir` 内。
- 符号链接不跟随、不复现；inventory 跳过，restore 拒绝。
- 默认 dry-run；实际复制只新增文件，不覆盖、不删除源文件。
- 大文件哈希可通过 `max_hash_bytes` 限制；未哈希文件在恢复时标记为未验证（`unverified`），不会伪造校验结果。
- 该模块不读取或写入 Hub 令牌、`.state/hub/` 凭据，也不触碰 `D:\vision_work\bin_win64` 的既有程序文件。

## 8. 依赖与扩展点

- 依赖：仅 Python 标准库（`hashlib`/`os`/`shutil`/`pathlib`），不依赖 `psutil`、宿主进程、Hub 客户端或 `bin_win64`。
- 扩展点：
  - 分类规则集中在 `vision_cli/env_snapshot.py` 的目录集合、前缀表和 `_match_machine_config()`；新增规则必须同步测试与本文档。
  - `CATEGORIES` / `DEFAULT_RESTORE_CATEGORIES` 控制类别与默认恢复范围。
  - 后续 CLI/Hub 接入应复用 `build_inventory`/`plan_restore`/`restore_inventory`，并保持默认 dry-run 与只读扫描；接入层不得在 `restore_inventory` 之外隐式删除现场文件。

## 9. 测试

```powershell
python -m unittest tests.test_env_snapshot -v
```

覆盖：分类优先级、SHA-256、哈希上限、`hash_files=False`、默认/自定义恢复计划、dry-run 不落盘、实际复制、哈希不一致阻断、路径穿越与绝对路径拒绝、目标已存在拒绝覆盖、源文件缺失、源/目标重叠拒绝、符号链接警告与恢复拒绝。
