# CLI 工程管理：`project`

## 1. 命令总览

```text
project list
project new
project info
project validate
project acceptance
project resources
project sync
project blueprint-apply
project blueprint-export
project diff
project backup
project restore
project rename
project delete
project brief
project share
project share-import
```

实现：`vision_cli/domains/project.py`。

## 2. `project list`

```powershell
python -m vision_cli project list --json
```

读取 `project_dir/*.xml`，输出：

```text
project_dir
projects[].name
projects[].path
projects[].size
projects[].verify_ok
projects[].components
```

只读，C3。

## 3. `project new`

```powershell
python -m vision_cli project new demo --from test --apply --json
python -m vision_cli project new demo --apply --json
python -m vision_cli project new demo --with-webapi --port 8090 --apply --json

# 干净最小运行环境（无任何 Project 模板）直接生成相机链路脚手架
python -m vision_cli project new cam_demo --with-camera dahua --with-detector --apply --json
python -m vision_cli project new cam_hik --with-camera hik --camera-name CCD1 --apply --json
python -m vision_cli project new cam_generic --with-camera generic --apply --json
```

职责：

- 从空骨架或模板工程创建 XML（默认纯原生内核，不再强制注入 `WebApi服务`；兼容模式下传 `--with-webapi` 可显式附加）；
- 重新计算 VerifyFileLen；
- 通过严格校验后再写盘。

`--with-camera {hik|dahua|generic}` 由 `vision_cli/component_templates.py` 生成最小 `通用相机组件`（工厂 + 实例 + `图像发送槽` / `软触发接收槽`）：

- `hik` -> `参数描述文件=HikPara.xml`；`dahua` -> `DahuaPara.xml`；`generic` 留空；
- `选择相机设备` 默认留空，可用 `--camera-name` 预填，或后续用 `cam configure --bind-project` 绑定；
- `连接相机=false`，并自动把 `HKDriver` / `DHDriver` 追加到 `组件管理器的已使用的库文件`；
- `--with-detector` 追加 `图像检测器` + `斑点分析工具`，有相机时通过既有 `route`/`set_route` 逻辑建立 `通用相机组件-<n>:图像发送槽 -> 图像检测器-<m>:图像接收槽` 路由并创建 `槽位连接线`；
- 静态预检参数文件（**不打开相机**）：检查 `<bin_dir>/<para_file>` 是否存在，以及是否包含必需键 `图像宽度`、`图像高度`、`图像格式`、`触发模式`、`触发源`；结果写入返回值的 `para_preflight`（含 `exists` / `missing_keys` / `warnings`）并在 `warnings` 中汇总。预览同样执行预检且不写盘。

生成块使用 MVP 全局实例编号（`xml_store.next_free_id`），不同组件类型之间的 `-N` 不重复；全部写入仍经过 `ProjectDocument.commit` 的持有进程检查、备份与严格校验。没有 `--apply` 时只生成预览，不创建最终工程文件。

`--with-webapi` 在找不到供体工程时使用 `vision_cli/component_templates.py` 的内置最小模板：`组件管理器` + `WebApi服务` 工厂/实例，默认端口 `8090`（可用 `--port` 覆盖），`启动服务=true`，并在 `已使用的库文件` 中登记 `BasePackage;PowerCV;WebApi;`。因此干净最小运行环境（`<bin_dir>/Project` 为空、无任何模板 XML）也能直接生成；存在供体工程时仍优先复制供体（优先匹配 `webapi.xml`）。原生 18066 通道本身不要求工程挂载 `WebApi服务`。

## 4. `project info`

```powershell
python -m vision_cli project info <project> --json
```

输出工程结构摘要，包括组件、工具、路由、资源和工作区相关信息。它是 UI、Harness 和人工排查的主要离线数据源。

## 5. `project validate`

```powershell
python -m vision_cli project validate <project> --strict --json
python -m vision_cli project validate <project> --strict-para --json
```

严格校验包括：

- `<Val>` 与 `<LinkAttr>` XML 实体语法检查（禁止未转义 `<` 与悬空 `&`；写入时自动转义 `& < >`，同时兼容 MVPlatform `CMarkupPlus` 原生带括号标签如 `<定时间隔(ms)>`）；
- `VerifyFileLen`；
- 全局实例编号；
- 工厂登记；
- 画布组件；
- 工具链引用（含 `图像处理对象列表`、`工具列表`、`结果图像显示工具列表` 与非占位符 `选择结果显示图像工具`）；
- LinkAttr；
- 路由与连线；
- 正交线坐标；
- 聚合器槽位；
- **相机参数文件静态检查**：遍历所有含 `<参数描述文件>` 的相机组件（多相机逐个检查，不在首个错误处停止），在 bin 目录检查文件存在性及必需键 `图像宽度`、`图像高度`、`图像格式`、`触发模式`、`触发源`；默认仅作为 `camera_para` 中的 warnings 与顶层 warnings，不改变 `ok`；传 `--strict-para` 时这些警告升级为 errors 并使校验失败。全程不打开相机；
- **伴生文件一致性**：解析组件属性中的 `.c` / `.mem` / `.ui` 引用（`组件源代码文件`、`模板列表` / `*-模板图像` 约定的 `<组件>-<槽位>.mem`、以及显式 `.ui` 路径），依次在工程同名伴生目录、bin 目录与 `Com_dll` 中查找；缺失的 `组件源代码文件` 仍计入必需资源，模板 `.mem` 与属性页 `.ui` 缺失仅作为告警（模板数据可能内嵌于 XML `<Val>`），全程只读、不改写 XML；
- 并自动汇总外部资源可用性提示（不因缺失外部 DLL 覆盖结构成功判定，但明确区分运行就绪度）。

输出（区分结构合法性与运行就绪度）：

```text
path
strict
strict_para
ok
syntax_valid
mvp_structure_valid
resources_ready
missing_resources
companion                 # {ok, entries[], missing[], warnings[]}
camera_para               # {ok, components[], files[], warnings[]}（多相机逐组件/逐文件）
runtime_ready
ready_for_deploy
readiness                 # 含 readiness.companion
errors
warnings
stats
```

## 6. `project acceptance`

只读执行当前工程的部署前验收，不启动或停止宿主：

```powershell
python -m vision_cli project acceptance demo_auto --json
python -m vision_cli project acceptance demo_auto --workspace .state/workspaces/demo_auto --live --json
python -m vision_cli project acceptance .state/workspaces/demo_auto/Project/demo_auto.xml --workspace .state/workspaces/demo_auto --json
```

默认检查工程结构和必需资源；`--workspace` 同时将指定的 assembled Workspace 作为**静态资源根目录**并额外检查清单文件：

- 库名在 `<workspace>/Com_dll` 下检查（保留 WebApi.dll 可选的兼容语义）；相对图像目录以 `<workspace>` 为根。
- 相对脚本、描述文件和配置规则依次查找 XML 同名伴生目录、`<workspace>`、`<workspace>/Com_dll`，命中首个文件。不回退到本机默认安装目录，避免用机器已有依赖掩盖 Workspace 缺资源。
- 绝对路径仍按原值检查，不按文件名重定位；XML、脚本、清单和 RuntimeConfig 均不改写。migration 始终扫描原始 XML，已存在的外部绝对路径仍会产生 `MACHINE_PATHS_REQUIRE_MIGRATION`，不能因资源可见就通过迁移门禁。
- 未传 `--workspace` 时，保持原有 RuntimeConfig 的 bin_dir/com_dll_dir 与工程伴生目录解析规则；不根据 XML 所在位置自动推断工作区。独立 `project validate` CLI 仍使用该规则，可用已有 `--bin-dir <workspace>` 指定静态运行目录。领域 API `project_validate(..., workspace=...)` 供 acceptance 显式传递静态资源上下文，不增加 CLI 参数或更改 JSON 字段。

`--live` 只按原始 RuntimeConfig 读取当前宿主状态并探测已有 Native/WebAPI，不负责启动宿主，也不会因静态工作区改变而切换在线目标。结果按 `static`、`workspace`、`runtime` 分层，`deployable` 只有在请求 live 且所有阶段通过时才为 true。静态资源可见不代表 DLL 可加载或运行时可部署；Workspace 完整性检查仍仅覆盖清单列出的文件。

测试：`tests/test_project_acceptance.py` 使用临时 split/assembled 工作区验证真实清单与 DLL 可见性、无本机依赖回退、相对资源与伴生目录优先级、绝对路径不重定位且保留 migration、只读与宿主零启停。

## 7. `project resources`

```powershell
python -m vision_cli project resources <project> --json
```

只检查显式资源，不启动宿主：

```text
Com_dll 库
图像目录
脚本源文件
其他工程资源
```

资源存在不等于运行时加载成功；在线加载需要 `host verify` 或 Harness 的 live verifier。

## 7. `project sync`

若 `host native-save` 报告缺失 `VerifyFileLen`，将 `data.repair_plan` 单独保存为 `repair.json`（内容 `{"repair_verify_len":true}`）。执行 `project sync demo --plan repair.json --verbose` 预览。确认原文件及目标路径，停机后加 `--apply`，再执行 `project validate demo --strict --with-resources`。此计划只接受以组件管理器开头、缺少长度标签的导出文件，不能混用其他编辑。保留正文，按 GBK 字节数补齐标签，沿用持有进程检查、基线比对、备份、原子写入及严格复检。

严格校验及事务提交拒绝图像检测器 `用户注释` 上的 `LinkAttr`。已有异常工程可用 `comp link demo 图像检测器-3.用户注释 --clear` 预览清除，核对后再 `--apply`。

```powershell
python -m vision_cli project sync demo --plan plan.json --json
python -m vision_cli project sync demo --plan - --apply --min-json
python -m vision_cli project blueprint-apply --spec - --apply [--verbose] --min-json
```

说明：
- `--plan -`、`--spec -`、`--spec-json -` 支持直接从标准输入 `stdin` 读取 JSON，规避 Windows PowerShell 5.1 多重引号转义问题；
- `project sync` 与 `project blueprint-apply` 在 `--apply` 成功时默认静默精简输出（保留 `actions_count`、`validation_ok` 与关键映射 `instance_map`），传 `--verbose` 或失败/预览时展开完整 `actions`。

计划支持：

```json
{
  "create_blank": false,
  "ensure_webapi": true,
  "webapi_port": 8090,
  "components": [],
  "slots": [],
  "tools": [],
  "props": [],
  "links": [],
  "routes": []
}
```

执行模型：

```text
打开一个 ProjectDocument
→ 按计划在内存中修改（对已存在的 slots[].as 幂等跳过；跨工程克隆组件时自动剥离源工程 `<LinkAttr>` 及源检测器的工具链/显示工具引用）
→ 一次严格校验
→ --apply 时一次提交
```

这是**单个 XML 文件级**的事务，不包含宿主内存、多个 XML 或外部文件的全局事务。

## 8. `project diff`

```powershell
python -m vision_cli project diff <project_a> <project_b> --json
```

进行语义对比，不只比较字节：

```text
组件
工具
属性
LinkAttr
路由
库
```

适合模板验收、构建回归和 Harness compare 阶段。

## 9. `project backup / restore / rename / delete`

四个工程级安全管理命令均遵循「默认预览、显式 `--apply` 生效、写前持有进程检查 + 自动备份」契约，并自动联动伴生脚本目录（`<project>/`）及待固化计划文件（`.state/persist_plans/`）。

所有写盘路径（`ProjectDocument.commit(apply=True)` 以及 `project restore / rename / delete`）还持有按工程绝对路径生成的**跨进程写锁**：锁文件位于用户级目录 `~/.vision_cli/.locks/`（与 `--state-dir`/备份目录无关，因此不同 `--state-dir` 的 CLI 对同一工程仍互斥），基于 OS 级文件锁实现（Windows `msvcrt` / POSIX `flock`），进程异常退出时由内核自动释放；超时（默认 10s）返回 `ConflictError`（退出码 3），并在 `finally` 中释放。锁不会跨越长时间网络/桥接探测，仅在「持有进程检查 → 备份 → 原子写入 → 读回复检」链条内持有。

```powershell
# 备份工程 XML、伴生脚本目录与 sha256/md5 指纹到 state/backups
python -m vision_cli project backup demo --tag pre_tune --apply --json

# 从备份目录或备份 XML 恢复（含伴生脚本目录；恢复前先自动备份当前文件并严格校验）
python -m vision_cli project restore demo --from-backup .state/backups/<bak_dir> --apply --json

# 安全重命名（校验通过 + 备份旧文件 + 原子迁移 XML、伴生脚本目录及 persist 计划）
python -m vision_cli project rename demo demo_v2 --apply --json

# 安全删除（删除前强制先备份 XML 与伴生脚本目录到 state/backups，再一并清理）
python -m vision_cli project delete demo_v2 --apply --json
```

提示：当通过 `--project-dir` 切换到隔离目录离线建工程时，`comp add`、`algo add`、`tool add`、`project new --from` 等命令的供体模板名仍会自动回退解析 `<bin-dir>/Project/<name>.xml`。

干净最小运行环境没有供体实例时，可用内置最小模板（`vision_cli/component_templates.py`）替代：

```powershell
python -m vision_cli comp add cam_demo 通用相机组件 --blank --apply --json
python -m vision_cli comp add cam_demo 图像检测器 --blank --apply --json
python -m vision_cli comp add cam_demo 斑点分析工具 --blank --apply --json
```

`--blank` 仅支持 `通用相机组件`、`图像检测器`、`斑点分析工具`；其他类型仍会返回明确的“请指定 --from-project 供体工程”错误，不会静默生成不完整组件。

## 10. 语义经验笔记（`memo`）与本地/便携分享（`project brief / share / share-import`）

```powershell
# 记录或更新工程/全局经验笔记（--key 幂等覆盖，--text - 从 stdin 读取）
python -m vision_cli memo set --project U203 --tag warning --key thresh_cap --pin --text "二值化阈值别高于160" --json
python -m vision_cli memo list --project U203 --json
python -m vision_cli memo del m_12345678 --apply --json

# 生成本地工程交接简报（融合拓扑、伴生脚本/.mem、memo 经验与最近 history）
python -m vision_cli project brief U203 --out BRIEF.md --json

# 导出便携分享包（含 XML + companion/ + blueprint.json + memos.json + history_recent.json + BRIEF.md + share_manifest.json）
python -m vision_cli project share U203 --zip --json

# 校验 SHA-256 与 XML 严格格式后导入（默认预览，加 --apply 写入，自动合并经验笔记）
python -m vision_cli project share-import .state/shares/U203_xxx.zip --as U203_Line2 --apply --json
```

实现：`vision_cli/memo_store.py`、`vision_cli/domains/memo.py`、`vision_cli/share_bundle.py`。

## 11. 共享数据模型和依赖

核心实现：

```text
RuntimeConfig
  → ProjectDocument
      → xml_store.validate_text
      → ProjectDocument.commit
```

上层调用方不应自行拼 XML。新增工程编辑动作应加入 `ProjectDocument` 或领域模块，并补充：

- 预览测试；
- `--apply` 写入测试；
- 冲突测试；
- 写后校验测试。
