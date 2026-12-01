# CLI 发现、目录与诊断

## 1. `doctor`：环境自检

### 用途

检查 MVP 运行目录、工程目录、DLL、日志、配置和工程持有进程。

```powershell
python -m vision_cli doctor --json
```

### 输出

```text
checks[]
state_dir
ok
```

每个 check 至少包含：

```json
{
  "name": "com_dll_dir",
  "ok": true,
  "required": true,
  "detail": "..."
}
```

### 耦合

- C1：`RuntimeConfig`。
- C3：本机 `bin_dir`、`Project`、`Com_dll`、`log`。
- C4：进程枚举。

## 2. `catalog`：组件目录

```powershell
python -m vision_cli catalog list --json
python -m vision_cli catalog list --kind factory --json
python -m vision_cli catalog show "图像检测器" --json
```

扫描来源：

```text
Project/*.xml
user_def_com.desc
UITemplate/template_ui/*.ui
Project/*/ui/*.ui
Com_dll/*.dll
```

主要输出字段：

```text
name
kind
status
libs
library_dlls
missing_libs
has_ui_schema
template
template_count
children
```

实现：`vision_cli/catalog.py`。

目录不是运行时安装动作；它只描述可发现的类型、库和模板。

## 3. `algo`：算法发现和挂载

```powershell
python -m vision_cli algo list --json
python -m vision_cli algo list --category locate --lib PowerCV --json
python -m vision_cli algo info "颜色统计工具" --json
python -m vision_cli algo info "颜色统计工具" --live --json
python -m vision_cli algo add <project> <detector> "颜色统计工具" --apply --json
```

职责：

- 发现 DLL 中的算法类型；
- 读取 UI Schema；
- 显示输入、LinkAttr、输出和模板；
- 把工具挂载到检测器工具链；
- 可在严格校验后应用属性和链接。

算法工具必须进入检测器的工具列表，不是顶层画布组件。

### 耦合

- C1：`catalog`、XML 解析。
- C3：模板 XML、DLL、UI Schema。
- C4：`--live` 时访问 WebApi。

## 4. `skill`：渐进式能力上下文

```powershell
python -m vision_cli skill list --json
python -m vision_cli skill show algorithms --json
python -m vision_cli skill context --json
python -m vision_cli skill context --project <project> --json
```

设计目标是给 Agent 小范围、按需的知识：

```text
L1：topic 名称和 CLI 摘要
L2：算法、工程构建、宿主运行、验收优化指南
动态 context：当前 DLL、算法、宿主和工程状态
```

它只提供知识和状态，不应该隐式执行写入。

## 5. `diagnose`：阶段化诊断

```powershell
python -m vision_cli diagnose <project> --json
python -m vision_cli diagnose <project> --live --json
```

输出阶段：

```text
capture
process
aggregate
output
```

同时输出：

```text
static_ok
host
log_errors
monitor_profile
qapp_bindings
triage_rules
```

### 耦合

- C2：CLI JSON 契约。
- C3：工程 XML、日志、监控配置。
- C4：`--live` 时需要宿主和 WebApi。

## 6. 修改扩展点

- 新增目录扫描：优先修改 `catalog.py`，不要在 `cli.py` 内复制扫描逻辑。
- 新增算法分类：修改算法归类逻辑和对应测试。
- 新增 Skill topic：新增 `skills/vcli/topics/*.md`，并更新 `skill` 索引。
- 新增诊断阶段：同时更新诊断输出、监控 profile、triage 规则和 UI 消费方。
