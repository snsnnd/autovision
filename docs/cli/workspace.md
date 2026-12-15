# Workspace：独立本地工作区 CLI

## 职责、入口、依赖与耦合

Workspace CLI 是 `vision_cli.workspace` 核心 API 的独立接入层，负责 parser、路径配置、统一 JSON、`--apply` 硬闸与 holder 检查。**不复制核心物化逻辑**，不访问 Hub、不下载、不激活/启停宿主，也不改写 XML、脚本或绝对资源引用。CLI 不依赖 Harness。

- parser：`vision_cli/commands/workspace.py -> register()`；`vision_cli/cli.py` 只增加 import 和注册调用。
- registry：`vision_cli/commands/registry.py -> WORKSPACE_COMMANDS`（增量，仅 Workspace；不替代旧命令注册）。注册时校验 action、operation、apply/source/inventory/category 参数与类别 choices。
- domain：`vision_cli/domains/workspace.py`。
- 核心：`vision_cli/workspace.py -> build_workspace_manifest/plan_workspace/create_workspace/verify_workspace`。
- 兼容路径：若 `vision_cli.workspace` 本身不存在，接受实现相同 v1 API 的 `vision_cli.workspace_store`。两个模块均缺失时返回结构化 RuntimeFailure；不退回不兼容的整目录复制。核心依赖缺失、版本错误或函数缺失失败关闭，绝不静默绕过。
- 耦合 C1–C3：RuntimeConfig、CommandResult、CliError、Workspace API、文件系统与 `.workspace` 元数据。apply 使用既有保守全局 `assert_no_holders()` 检查，不控制宿主。

## 输入与命令

```powershell
python -m vision_cli workspace plan demo --source .state/split --json
python -m vision_cli workspace create demo --source .state/split --json
python -m vision_cli workspace create demo --source .state/split --apply --json
python -m vision_cli workspace plan demo --source .state/split --category project --category dependencies --json
python -m vision_cli workspace create imported --inventory .state/inventory.json --environment .state/environment.json --apply --json
python -m vision_cli workspace verify demo --json
python -m vision_cli workspace status demo --json
```

公共参数见 `contracts.md`。每个命令接收 `name` 与可选 `--root`，默认目标 `<state-dir>/workspaces/<name>`。名称是 1–80 字符单一路径段，可含 Unicode 字母/数字、下划线、点、连字符，拒绝路径、`..`、尾点与 Windows 设备名。

plan/create 至少提供 `--source` 或 `--inventory`：

- `--source`：核心 split source_root，例如 `split/project/Project/demo.xml`、`split/dependencies/Com_dll/X.dll`、`split/machine_config/MVPlatform.cfg`。物化时去掉类别目录前缀，保留其内部运行时相对路径，不把整个 split 目录原样复制。
- `--inventory`：env_snapshot v1 inventory JSON。默认使用其 `root`；同时提供 `--source` 时显式覆盖 inventory 的 root，不按 split 布局再解释。
- `--category`：可重复；choices 为 `project/dependencies/machine_config/evidence/unknown`。不指定时由核心默认选择前三类；evidence/unknown 必须显式选择。类别过滤、冲突合并、哈希与 manifest_id 都由核心定义。
- `--environment`：可选 JSON 环境声明，只写入 Workspace 交付元数据，不执行安装、激活、宿主启动或 Hub 操作。可包含 `runtime`、`architecture`、`required_files` 等由上层定义的字段。核心同时生成不依赖本地源路径的 `delivery_id`，用于内容交付身份；它不代表运行时已经启动验证。

plan 只读预检与报告 holders；create 默认调用 **plan 而不是核心 create**，不创建任何目录/清单。只有 `create --apply` 写入。verify 固定调用 `verify_workspace(..., apply=False)`；status 只读 `.workspace/manifest.json` 与 `state.json`，不计算哈希、不扫描源、不连接宿主。

## JSON 契约与错误

沿用公共 envelope，operation 为 `workspace.plan/create/verify/status`，成功 phase 为 `ok`。argparse 错误仍是既有 `cli.parse`，domain UsageError 保留 Workspace operation。

所有成功 data 增加：

| 字段 | 含义 |
|---|---|
| `backend` | 核心为 `workspace` / 兼容核心 `workspace_store`；status 为 `workspace_metadata` |
| `applied`, `persisted_to_disk` | bool；仅本次 create apply 成功为 true，包括幂等重试更新核心 state 的情况 |
| `effect_tier` | 本次未写 `previewed`，创建成功 `applied_to_disk` |
| `hub_connected`, `host_activated` | 本期固定 false |

其余字段直接保留核心结果：

- plan / preview：`ok/status/dry_run/schema_version/manifest_id/delivery_id/environment/manifest/target_dir/files/errors/totals/link_mode`；CLI 加 `holders:list[str]`。`files` 是核心条目列表，含类别、相对路径、大小、SHA-256 和 action（`copy` / `hardlink` / `already_present`），不是旧式 path->hash map。
- create apply：另含 `copied/hardlinked/already_present/actions/fallbacks/state/verification`；`verification_scope="manifest_listed_files"`。`copied` 只含真正复制的文件，`hardlinked` 只含成功硬链接的文件，`actions` 是 path -> 最终 action；`fallbacks` 记录从 hardlink 降级为 copy 的单文件原因。
- verify：`ok/status/dry_run/manifest_id/target_dir/verified/errors`，同样标注 `verification_scope`。
- status：`path/exists/managed/integrity_checked=false/state`。state 为 `missing/unmanaged/partial/unverified`；有清单时附加 `schema_version/manifest_id/file_count/categories`，有 state 时给出 `recorded_status`（历史值，不代表当前已复检）。不存在是成功观察。

退出码：参数/输入清单错误 2；计划阻塞或冲突 3；verify/写后校验失败、部分物化失败 4；文件系统或核心不可用/不兼容 5。core create 返回失败并有 copied/state 时，`partial=true` 且 data 保留完整核心结果。创建成功但 CLI 追加复检失败时，`partial=true`、data 含 `target_dir` 与 `applied=true`。不要看到失败就删除既有工作区。

## 幂等、安全与副作用

- CLI 硬拒绝目标位于默认受保护安装目录或当前 cfg.bin_dir 内；检查现有祖先符号链接/junction，防止 resolve 隐藏越界。
- 拒绝显式 source/target 重叠。inventory source 的边界校验由核心执行。
- **保留核心幂等语义**：同 manifest / 同内容的已存在文件保留；不同内容、不同 manifest 或非法路径拒绝覆盖。CLI 不额外禁止已有目录，不提供 force。
- apply 先只读完整预检，再检查 holders，再显式调用 `create_workspace(..., apply=True)`。核心负责独占文件写入、基线复检、清单/state、物化后 SHA-256 校验（copy 与 hardlink 均校验）；CLI 再做一次只读 verify。CLI 当前不透传 `link_mode`，保持既有 `workspace create` 默认整份复制；隔离调参通过核心 API 显式选择。
- 不调用核心 `verify(..., apply=True)`，只允许 create 的显式写闸。
- 不编辑原始 XML/脚本，因此不绕过 ProjectDocument/MVPScriptTest 去做文本重定位。未来若增加 XML/脚本变换，必须接入已有 commit/baseline/backup/预编译链。
- verify **仅检查 manifest 列出的文件**；额外文件、空目录、ACL/权限、时间戳与 NTFS alternate streams 不在证明范围内。成功不等于 XML 语义正确、资源引用可运行或宿主激活。清单也不是签名认证。
- 核心失败可保留已复制文件与 failed state，供同清单幂等重试；不承诺目录整体原子发布，不擅自备份/删除既有目标。
- 本次不扩展 Harness/MCP 只读白名单；CLI 可独立使用，不自动获得 Harness 权限。

## Link mode（大文件硬链接，默认关闭）

大运行时依赖（约 900 MB）每次隔离调参都整份复制代价高。核心新增 **opt-in** `link_mode`：

```python
build_workspace_manifest(..., link_mode="hardlink")  # 可选；默认不写入该字段
plan_workspace(manifest, target_dir, link_mode="hardlink")
create_workspace(manifest, target_dir, apply=True, link_mode="hardlink")
```

- 合法值：`"copy"`（默认）与 `"hardlink"`。显式参数优先于 manifest 中的 `link_mode` 提示；两者都未给出时为 `copy`。旧 manifest 不含该字段，仍按 `copy` 解释。
- **安全边界（硬编码，不靠调用方自觉）**：只有 `dependencies` / `machine_config` / `unknown` 类别允许硬链接；`project` 与 `evidence` 永远复制。项目 XML 及其 companion 文件因此始终是独立副本，隔离区内的 XML/脚本改写不可能穿透到源工程。
- **额外前提**：仅普通文件；源与目标须在同一卷（`st_dev` 一致）。`st_dev` 不可判定时仍尝试一次链接，由失败回退兜底。
- **回退**：跨卷（`EXDEV`）、权限不足、文件系统不支持、竞态或链接后校验不符时，逐文件删除本次尝试创建的链接并改为复制；最终 action 记为 `copy`，原因写入 `fallbacks`。链接失败不会让整个工作区失败。
- **写后校验**：每个文件（无论 copy 还是 hardlink）都复检大小与 SHA-256；硬链接还尽力用 `os.path.samefile` 确认与源确为同一文件。校验不符视为链接失败并回退复制；复制也不符才整体失败。
- **幂等**：目标已存在且内容/大小一致时记为 `already_present`，不会因为换用 link mode 而重建或覆盖。
- **收益与代价**：`hardlink_count` / `hardlink_size` 表示零字节拷贝的量，`copy_count` / `copy_size` 表示实际复制量。硬链接目标与源共享数据块：运行时**只能读**这些文件；删除工作区只删除目录项，不影响源文件。若隔离宿主可能写 `machine_config` 等类别，请保持默认 `copy`。
- 删除/保留工作区不改变源文件；`state gc --keep-tune-workspaces` 同理。

## 核心 API 与合并点

```python
SCHEMA_VERSION = 1
class WorkspaceError(ValueError): ...
def build_workspace_manifest(source_root=None, *, inventory=None, directories=None, categories=None, environment=None, link_mode=None) -> dict: ...
def plan_workspace(manifest, target_dir, *, link_mode=None) -> dict: ...
def create_workspace(manifest, target_dir, *, apply=False, link_mode=None) -> dict: ...
def verify_workspace(target_dir, *, manifest=None, apply=False) -> dict: ...
```

核心模块与 CLI 增量独立合并。CLI 优先导入 `vision_cli.workspace`；兼容模块 `workspace_store` 必须显式暴露同名 public API，不靠捕获 TypeError 重试写入。

目前核心没有 status API：CLI 只读公开 `.workspace` v1 元数据，作基本 schema/manifest_id 一致性检查，不调用核心 private 函数。潜在后续合并点是核心增加只读 `status_workspace`、统一 WorkspaceError 的可机读错误分类、metadata schema 版本迁移、holder 作用域与重定位策略。本期错误映射保守，不解析英文错误文本。

## Registry / generated index 与测试

`docs/cli/generated/workspace-index.json` 由 registry 导出，只覆盖本域。生成命令（仓库根目录）：

```powershell
python -c "import json; from pathlib import Path; from vision_cli.commands.registry import workspace_index; Path('docs/cli/generated/workspace-index.json').write_text(json.dumps(workspace_index(), ensure_ascii=False, indent=2)+'\n', encoding='utf-8')"
python -m unittest discover -s tests -p test_cli_workspace.py -v
python -m unittest discover -s tests -v
```

`tests/test_cli_workspace.py`：stub 验证核心调用、preview 硬闸、apply/holder、分类/inventory、错误/partial 映射、status 不写、路径保护、JSON/subprocess、registry/parser/generated index；核心存在时另跑真实 split/inventory/幂等/冲突/校验范围集成。核心未合并时仅这两项集成测试跳过；核心依赖错误不会被跳过或吞掉。所有文件复制使用临时目录。

`tests/test_workspace_link_mode.py`：真实临时目录验证 hardlink/copy 分类、project 文件始终复制、跨卷/链接不可用时逐文件回退、hash/size 校验、幂等重建、默认 copy 不变，以及隔离调参 `link_mode` 透传与 plan/data/run record 计数。文件系统不支持硬链接时相关断言跳过，回退路径仍覆盖。
