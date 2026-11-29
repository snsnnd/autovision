# QApp CLI 设计草案

> 范围：`mvpcli qapp ...` 与 `mvpcli qapp sim ...`。
> 本文第 2 章为文档/代码/实测事实，其余为设计推导；标注「待验证」的条目实现前必须先跑一次。

---

## 1. 定位与边界

QApp（`MVP_QApp.exe`）是给操作员用的运行界面，本身不参与“工程结构编辑”（那属于 MVP）。
因此 CLI 对 QApp 的目标是三条，而不是“点得出来”：

1. **能查**：界面文件、脚本、绑定关系、运行日志都能被 agent 读到。
2. **能验**：不启 GUI 就能判断“这个工程能不能跑起来、绑定有没有断”。
3. **能驱动**：通过 `QAppSimulator` 的 JSON 协议触发信号/读写属性/读控件，验证逻辑结果。

不做：模拟鼠标点击、截图比对、Qt Designer 的可视化编辑。界面增删控件仍交给 Designer / `ui sync`。

---

## 2. 事实基础

### 2.1 进程与配置（实测）

| 项 | 值 |
| --- | --- |
| 进程名 | `MVP_QApp`（关闭时用 `WM_CLOSE`） |
| 可执行 | `bin_win64/MVP_QApp.exe`，cwd 必须是 `bin_win64` |
| 配置 | `bin_win64/MVP_QApp.cfg` |
| 配置编码 | **GBK 的 XML**，`<MainConfig>` 段；文件内注释明确“修改前先退出 MVP_QApp.exe” |
| 关键键 | `AotuLoadProject`（拼写就是 Aotu）、`StartProject`（带 `.xml` 后缀）、`AutoRun`、`PythonSupport`、`FullScreen`、`MVPServerIP` |
| 生效条件 | `StartProject` **只有 `AotuLoadProject=true` 时才自动装载**；`AutoRun` 决定装载后是否直接运行 |

`mvpcli qapp start --project X` 已自动写 `StartProject=X.xml` + `AotuLoadProject=true`（见 `cli._plan_cfg`）。

### 2.2 工程结构（实测 `Project/demo800_600`）

```
Project/<工程名>.xml           MVP 工程（组件、槽位、工具链都在这里）
Project/<工程名>/
    main.py                    QApp 脚本入口（可缺省）
    main.pyc                   编译缓存（QApp 自己生成）
    ui/*.ui                    Qt Designer 界面文件（工具页 + s_*.ui 弹窗）
    <其它组件>.xml              PCP 接口组件等附属文件
```

- 工具页命名与 MVP 组件**基名**对应：`工具页 ui/斑点分析工具.ui` ↔ 组件 `斑点分析工具-12`。
- 弹窗/补充界面用 `s_*.ui`，由脚本 `MVP.LoadUi("s_Xxx.ui")` 加载。
- `ui/` 由 `UITemplate/sync_mvp_ui.py` 生成/刷新（`mvpcli qapp ui sync` 已封装，要求 MVP/QApp/Designer 全部退出）。

### 2.3 脚本运行时（文档 + 实测）

- QApp 用 **PythonQt + 内嵌 Python**，语义按 **Python 3.5**：不能用 f-string、类型注解、`dict` 顺序保证等新特性。
- 入口 `main.py`，模块顶层直接执行（不是 `if __name__`）；`stdout/stderr` 由平台接管。
- 常用导入：`PythonQt.QtGui/QtCore`、`PythonQt.MVP_QApp`、`MVP_UILib`、`MVP_Base`、`ImageBrowser`（后三个在 `pyLib/`）。
- 核心对象 `MVP`（CMVPWrap）：

| 方法 | 用途 | 备注 |
| --- | --- | --- |
| `MVP.findWidget(objName[, parent])` | 找控件 | 找不到返回 `None` |
| `MVP.LoadUi("x.ui")` | 加载 `ui/` 下界面 | 子控件按 objectName 变成属性 |
| `MVP.getMVPAttrVal("组件名-1.属性")` | 读属性 | 不存在返回 `""`，不抛异常 |
| `MVP.setMVPAttrVal("组件名-1.属性", "值")` | 写属性 | 返回 bool |
| `MVP.MVPCommand(com, id, QByteArray())` | 命令通道 | 返回 QByteArray，`.data().decode('utf-8')` |
| `MVP.SendMessage(sender, msgID, data)` / `MVP.connect("sigRecvMesssge(...)")` | 消息 | 信号名有拼写错误：**Messsge 三个 s** |
| `MVP.getProjectPath()/getProjectUiPath()/getSubProjectPath()` | 路径 | — |

- 接口绑定类 `CMVP_ComUi`：**控件 `whatsThis` 写 `组件名-编号.属性名` 就自动双向绑定**，无需代码；刷新方法名是 `RefeshAttrVal()`（**故意少一个 r**，写成 `RefreshAttrVal` 会 AttributeError）。
- 可触发信号：`sigRecvImage(QString)`（参数检测器名）、`sigRefreshData`、`sigAsyncAddWorkInfo`。

### 2.4 模拟器协议（文档 + 已封装）

`QAppSimulator.exe` 是纯控制台进程，stdin/stdout 一行一条 UTF-8 JSON；被测脚本的输出走 **stderr**。

| 命令 | 参数 |
| --- | --- |
| `runScript` | `script`（绝对路径）、`project`（工程目录） |
| `triggerSignal` | `signal`、`inspector`、`msg_level`、`content` |
| `sendMessage` | `sender`、`id`、`data` |
| `getAttr` / `setAttr` | `key`（`组件名-1.属性`）、`value` |
| `getWidget` / `getTableData` | `name`（objectName） |
| `getPyVar` | 脚本模块级变量名 |
| `humanVerify` | `question`、`timeout`(ms) |
| `quit` | — |

返回 `{"status":"ok","data":...}` 或 `{"status":"error","message":...}`；控件信息含 `visible/x/y/width/height/windowTitle/text`，表格含 `rowCount/colCount/rows`。

**坑（实测）**：`pyLib/QAppSimulator.py` 的 helper 关闭时只等 5 秒，模拟器实际退出更慢 → 会抛 `TimeoutExpired` 并留孤儿进程。`qappops._close()` 已按 wait15→terminate→kill 逐级收尾。

### 2.5 日志（实测）

| 文件 | 内容 | 编码 |
| --- | --- | --- |
| `log/<YYYYMMDD>.log` | MVP 平台运行日志（含组件加载、WebApi 启动等） | GBK，行为 `* HH-MM-SS-mmm  消息` |
| `log/<YYYYMMDD>.csv` | **QApp 操作日志**（登录、操作员动作），tab 分隔：时间 / 模块 / 用户 / 内容 | GBK |

`logops` 已能读三软件的 log/csv，QApp 侧只需补一个按模块名（`CUserManagementUi` 等）筛的入口。

---

## 3. 现状盘点（已实现）

| 能力 | 命令 | 状态 |
| --- | --- | --- |
| 生命周期 | `qapp start/stop/status/cfg` | 可用（`--project` 自动写 cfg） |
| 工程复刻 | `qapp clone` | 可用（筛选复制 + 缺库/残留名检查 + 写后自检） |
| 一键复刻 | `qapp bootstrap <新> --from <模板> [--sync] [--apply]` | 可用（复刻 + 可选重建界面 + 界面/脚本/交叉三项自检汇总，任一失败退出码 4） |
| 工程对比 | `qapp diff` | 可用（组件/画布/库 + ui 控件与绑定 + main.py 常量/函数） |
| 交叉校验 | `qapp link` | 可用（whatsThis 四类语义 + 脚本引用 + 启动链路，FAIL/WARN 分级） |
| 界面盘点 | `qapp ui list / widgets` | 可用（控件、whatsThis 绑定） |
| 控件树/属性 | `qapp ui show` | 可用（树 + 单控件全属性） |
| 控件编辑 | `qapp ui edit` | 可用（text/whatsThis/geometry/visible/enabled/styleSheet/任意属性） |
| 页面复刻 | `qapp ui copy` | 可用（可改 class/windowTitle） |
| 界面自检 | `qapp ui check [--json]` | 可用（`--json` 给 findings 列表 + fail/warn 计数） |
| 脚本自检 | `qapp script check [--json]` | 可用（同上，`findings[]` 带 kind） |
| 界面生成 | `qapp ui sync [--apply]` | 可用（默认 `--layout preserve`，调 UITemplate，需三程序全退） |
| 界面编辑 | `qapp ui edit <工程> <页> <控件> …` 或 `--batch <JSON数组\|文件>` | 可用（批量一次改多控件；同值重复写不改文件，幂等） |
| 结构新增 | `qapp ui add <工程> <页> <类名> [--parent/--layout/--text/--whats-this/--geometry/--row/--col/--prop]` | 可用（容器只有单布局时自动进布局；网格自动取「最后一行+1」；绝对布局自动放到最下方且不越界） |
| 结构删除 | `qapp ui del <工程> <页> <控件> [--apply]` | 可用（连外层 `<item>` 一起删，清理 tabstop，XML 校验） |
| 生成预览 | `qapp ui plan` | 可用（直接调 `Generator`，JSON：inspectors/outputs/待改文件/告警） |
| 日志读取 | `qapp log csv / tail` | 可用（操作日志按模块/用户/正则过滤，`--json`；平台日志复用 `logops`） |
| 脚本盘点 | `qapp script list` | 可用 |
| 脚本编辑 | `qapp script set-var / append` | 可用（写前编译检查） |
| 模拟器 | `qapp sim run-script/trigger/send-msg/get-attr/set-attr/widget/table/pyvar/human-verify/batch` | 可用，但**每条命令都冷启动一次模拟器** |
| 自省 | `qapp api <类名> / api --dir / doc / pylib` | 可用 |

---

## 4. 缺口与设计

### 4.0 `qapp clone`：复刻已有工程（P0，已实现）

真实交付里 QApp 很少从零做，都是“拿一个跑通的工程改”。参考工程实测（`项目\bkt\...\bin_V2646-binCCD3\Project\Locator03`）：

- 规模：`Locator03.xml` 86 KB（20 个画布组件）、`main.py` 382 行、`ui/` 上百个文件、2 个牌号 `1.sub`/`2.sub`（各带 `1/`、`2/` 模型子目录）、5 个 C 脚本组件；
- 工程名**不出现在任何工程文件内部**（xml/main.py/ui/.sub/.c 全部 grep 无命中）→ 克隆只需按字节复制，`VerifyFileLen`（= GBK 字节数）天然仍有效；
- 真正会“复制过去跑不起来”的是**依赖库**：`已使用的库文件` 里的 `AuxiliaryTool.dll`、`GenICamDriver.dll` 在本机 `Com_dll` 缺失（客户包里才有）；
- 目录里混着大量 `*.bak_20261120_*`、`*.corrupt_*`、`__pycache__`、`ui_backup_*`、`*.rar`，直接 `copytree` 会把垃圾一起带走。

因此 `clone` = **筛选复制 + 写后自检**，而不是简单 copy：

```
mvpcli qapp clone <新工程名> --from <模板> [--keep-junk] [--set-start] [--apply]
```

- `--from` 支持三种写法：本地工程名（`class2`）、`Project\x.xml`、**外部客户包里的工程目录绝对路径**（`_resolve_project_src`）；
- 复制清单：主 XML + 附属目录全部文件，剔除 `__pycache__`/`*.pyc`/`*.pyo`/`*.bak*`/`*.corrupt*`/`ui_backup_*`/`BackupProject`/`*.rar`/`ui_sync.log`；
- 预览阶段额外给三条判断：**缺依赖库**（扫 `已使用的库文件` 对 `Com_dll`）、**牌号 .sub 清单**、**模板名残留**（有文件正文里出现模板名就逐条列出，克隆后手工改）；
- `--apply` 后自动跑 `project validate` + `qapp ui check` + `qapp script check`；
- `--set-start` 顺带写 `MVP_QApp.cfg`（`StartProject=<新名>.xml` + `AotuLoadProject=true`），等价 `qapp cfg set`。

> 与既有 `mvpcli project new` 的分工：`project new` 是无脑整份复制（含垃圾）；`qapp clone` 面向“拿来就能跑”的交付场景。

**克隆后先 diff，不要假设布局一致**（实测 Locator01 与 Locator03 同方案跨现场：`f_` 保留控件 31/32 个、`main.py` 20 个函数完全重合、5 个组件名常量一字不差，但各有 ~30 个自定义控件、画布尺寸 1322×709 与 1399×777；而 `demo800_600` 与模板差 29 多 / 31 缺）。因此提供：

```
mvpcli qapp diff <A基线> <B目标> [--only project|ui|script] [--json]
```

三层比较，全部只读：工程 XML（组件/画布/依赖库）、`ui/`（文件集合 + 共有页面的 objectName 与 whatsThis 差异）、`main.py`（行数/函数名/顶层常量）。A 也支持外部客户包路径，用来“拿现场工程对标本地模板”。

> 实现坑（已修）：`.ui` 的 widget 开标签会带额外属性（`<widget class="QWidget" name="widget_2" native="true">`）或直接自闭合（`<widget ... name="pageObjParaWidget"/>`）。只按 `class + name` 两属性匹配会漏掉这些控件并让 `</widget>` 错配，导致控件树层级整体错位；现在解析兼容任意属性与自闭合，编辑自闭合控件时会先展开成成对标签。

### 4.0b 结构化编辑 `.ui` / `main.py`（P0，已实现）

UITemplate 的边界（读源码后确认）：它**按工程 XML 重建** `f_mainFrame.ui` 与全部 `auto_*` 页面（模板 `template_ui/` + 布局修复 + 契约校验），只改它自己管理的控件；它**不提供**“改某个已有控件的一句话/绑定/坐标”“复制一个页面”“改 main.py 常量”的能力——而这正是 agent 微调模板工程时最高频的操作。

补的是**文本级最小编辑**（不引入 XML 整体序列化，避免打乱 Designer 的格式与 `notr`/`customwidgets`）：

| 命令 | 作用 |
| --- | --- |
| `qapp ui show <工程> <文件> [控件]` | 无控件名 → 控件树（类名/objectName/depth/text/whatsThis）；给控件名 → 该类直接属性全列 |
| `qapp ui edit <工程> <文件> <控件> --text/--whats-this/--geometry X,Y,W,H/--visible/--enabled/--style-sheet/--prop N=V[:kind]` | 只改该控件的直接属性；已存在则原位替换（保留 `notr="true"`），不存在则插到开标签后 |
| `qapp ui copy <工程> <源文件> <新文件> [--class C] [--title T]` | 复刻页面；可改 `<class>` 与根 `windowTitle` |
| `qapp script set-var <工程> <变量> <值>` | 改 `main.py` 模块级字符串常量（保留 `u` 前缀与引号风格） |
| `qapp script append <工程> --code/--file` | 末尾追加代码，写前整文件 `compile()` |

共同约束：**默认只预览**，`--apply` 才写；写前要求平台进程全退（`project_guard` 同款持有检查）、自动备份到 `.backups/`；`.ui` 写前用 `ElementTree` 校验合法性，`main.py` 写前 `compile()` 校验语法（兼容 Python 3.5 语义的检查仍由 `script check` 负责）。

已知边界：改 `geometry` 对**在布局里**的控件无效（Qt 布局会覆盖），这类调整要在 Designer 里做或改 `layoutStretch`；`ui edit` 不动 `f_` 保留控件的契约要求（由 `ui sync` 的契约校验兜底）。

### 4.1 `qapp link`：MVP ↔ QApp 交叉校验（P1，已实现）

回答一个问题：**这个 QApp 界面挂到该 MVP 工程上，会不会有断链。**

**关键修正**：`whatsThis` 不是只有一种含义。实测 demo800_600 的 179 个非空 `whatsThis` 里，只有 30 个是真正的属性绑定，其余分四类，**按绑定去校验会产生 96% 误报**：

| 形态 | 例子 | 含义 | 处理 |
| --- | --- | --- | --- |
| `组件名-编号.属性名` | `检测结果综合-7.检测总数` | 属性绑定 | 校验组件 + 属性 |
| `misc` | `f_runInfoFrame` | 页面标记（混合页/自动页） | 跳过 |
| `link@…` | `link@位置参考`、`link@是否循环发送` | 控件间关联 | 跳过 |
| 裸名 | `启停开关`、`曝光时间` | 页面局部参数，组件由所在页在运行时决定 | 仅对「工厂页 + `auto_*` 控件」校验 |
| 裸名（cfg 键） | `AutoRun`、`FullScreen`、`ShowProjectDialog` | `f_uiParaDlg.ui` 绑的是 `MVP_QApp.cfg` 的键 | 与 cfg 键名比对 |

判定分级（避免把“可能由 C 脚本/运行时提供”的属性判死）：

- **FAIL**：绑定的组件在工程里**不存在**（任何宏都造不出组件）；`main.py` 的 `findWidget` 名字在所有 `.ui` 里都没有；`LoadUi` 的文件不存在。
- **WARN**：组件存在但属性不在 XML 里（可能是运行时属性，如 `组件管理器.当前时间`、`虚拟相机设备-1.启停开关`）；cfg 键失效；`StartProject` 与所校验工程不一致。
- 运行时属性白名单直接复用 UITemplate 的 `PLATFORM_RUNTIME_ATTRS`（`检测结果综合:{检测总数,不合格数,当前用时}`、`组件管理器:{当前工程名称,当前牌号名称}`），不另维护一份。

三条链路：界面绑定 / `main.py` 引用（`findWidget`、`LoadUi`、`get/setMVPAttrVal`）/ 启动配置。输出 `OK/WARN/FAIL` 逐行 + 结论 + 退出码（0 通过 / 4 有 FAIL），`--json` 给机器读。

**实测产出（这就是价值所在）**：
- `demo800_600`：0 个问题、9 条提醒，其中 `f_uiParaDlg.ui` 的 `ShowProjectDialog` 是**已失效的死控件**（cfg 里早已改名 `AotuLoadProject`），勾选不会有任何效果；
- `Locator03`（客户包）：**1 个真断链** —— `f_uiUserManagement.ui:f_LoginIdentity` 绑 `图像检测器-3.图像自动保存策略`，而该工程里 `图像检测器-3` 出现 0 次（只有 `黑白格标定的图像检测器-2/19`），这个登录页控件永远不会刷新。

落地要点：复用 `mvp_project_lib.components()` 解析工程；属性名取组件块的**直接子节点**（自写深度扫描，避免把 `<Val>/<Show>` 误判成属性）。

### 4.2 `qapp sim session`：常驻模拟器（**已隐藏**，代码保留）

> 默认不注册到 CLI：sim 依赖的 `QAppSimulator.exe` 内部是 MockMVP，对真实工程几乎无验证价值。需要时设环境变量 `MVPCLI_SIM=1` 再启用。以下为实现记录，供将来有真模拟器时参考。

原方案想用“CLI 直连模拟器的 stdin/stdout”，但 Pipe 属于父进程，CLI 一退出管道就断。实际做法是加一个**中转守护进程** `mvpcli/simbroker.py`：

```
CLI ──TCP(127.0.0.1:随机端口)──> broker ──stdin/stdout──> QAppSimulator.exe
```

- `session start` 以 `DETACHED_PROCESS` 拉起 broker，broker 再拉起模拟器，状态写 `.jobs/sessions/sim-<id>.json`（broker pid、模拟器 pid、端口、启动时间）；
- 每次 `exec` 只是一次本机短连接：发一行 JSON、收一行 JSON，不再冷启动；
- `exec` 接受协议对象或数组文件，例如 `'{"cmd":"getWidget","name":"f_labelInfo"}'`（与 `sim batch` 同格式）；
- `stop` 先发 `quit`，无响应则 terminate broker；`status --json` 给 pid/端口/ping；
- 空闲 `--idle`（默认 1800 秒）自动退出，退出时删状态文件。

**两个必须照抄的启动细节**（否则模拟器拿不到真 MVP，所有查询都返回空）：
1. `cwd` 必须是 `bin_win64`（模拟器按相对路径找 cfg / Com_dll）；
2. 第二个命令行参数要传 `pyLib` 目录（与 `pyLib/QAppSimulator.py` 的 helper 一致）。

实测：start → ping ok → exec 3 条 → stop，全程只有 1 个 `QAppSimulator` 进程；停止后进程 0、状态文件已删、broker 无残留。

**重要发现（比原来的判断更准确）**：`QAppSimulator.exe` 内部是 **MockMVP**，不是真的 MVP。它的 stderr 会打印

```
[MockMVP] project path: "...\Project\demo800_600"
[MockMVP] getAttr: "组件管理器.当前工程名称" => ""
[MockMVP] findWidget: not found: "f_listMarkImage"
```

所以 `getAttr` 一律返回空串、`findWidget` 一律找不到——`ImageBrowser` 里的 `dateEditMarkImg` 也因此是 None 才抛 `AttributeError`。**不是 demo800_600 的脚本有问题，也不是会话的问题**。结论：`sim` 适合验证“纯逻辑/信号回调/表格数据”这类不依赖真实控件树的脚本；依赖真实 UI 的必须用 `qapp start` 起真界面。

模拟器的 stderr 写在 `.jobs/sessions/sim-<id>.stderr.log`（`paths.SESSIONS_DIR`，即 `VisionCLI\.jobs\sessions`），排查时直接看这个文件最快。

### 4.3 `qapp script` 模板能力（P2，未实现）

- `qapp script new-page --name 参数设置`：生成 `ui/s_参数设置.ui` 骨架 + 往 `main.py` 追加 `on_open_参数设置()` 槽函数与连接代码；
- 现状：先由 `qapp ui copy` 复刻现有页面，再用 `qapp script append` 追加槽函数，可覆盖大部分场景；
- 默认预览，`--apply` 才备份并写入；写入前跑 `script check` 保证编译通过；
- 模板要遵守 Python 3.5 与 `RefeshAttrVal` 拼写坑，注释里写明。

### 4.4 日志入口（已实现）

- `qapp log csv [--date] [--module] [--user] [--grep] [--tail N] [--json]`：读 `log/<YYYYMMDD>.csv`，GBK、tab 分隔（时间 / 模块 / 用户 / 内容），**无表头**。
- `qapp log tail [--date] [--lines N] [--grep]`：读 `log/<YYYYMMDD>.log`，复用 `logops`（GBK、`* HH-MM-SS-mmm`）。

**坑（实测）**：`log/` 目录里的 `*.csv` 不止一种。除了操作日志 `20261026.csv`，还有数据保存组件的输出 `数据保存组件-12_2026-10-26.csv`（逗号分隔、带表头 `时间,检测结果,位置,`）。所以只认**文件名是 8 位数字**的 csv，否则会把业务数据当操作日志。

实测：`--date 20261022 --grep 失败` 命中 4 行（`CUserManagementUi / 空 / 用户登录失败..`）；`--module CUserManagementUi --json` 返回 `{total, matched, rows[]}`。

### 4.4b 复刻场景的三条硬约束

目标是「快速复刻交付」时，比“能改”更容易出事的是“改完被覆盖”：

1. **`ui sync` 默认 `--layout preserve`**。`standard` 会重排控件位置——在新建工程时是修布局，在已交付工程的复刻里就是把客户排版打乱。
2. **`auto_*` 页面/控件由 UITemplate 托管**：手改会在下次 `ui sync` 时被重新生成覆盖，所以 `ui edit` / `ui del` 命中这类目标时先打 WARN。
3. **删控件不删脚本引用**：`ui del` 只动 `.ui`，`main.py` 里的 `findWidget("x")` 会留成悬空调用；命令末尾提示，`script check` 负责报出来。
4. **布局内不要给坐标**：`ui add` 插入布局时会忽略 `--geometry`（Qt 由布局接管），并明确提示；绝对布局才用坐标，省略时自动放在容器内最下方并夹在容器高度内。

### 4.4c 批量编辑（agent 的主要入口）

```json
[
  {"widget": "label_5", "text": "总检测数(个):", "whatsThis": "检测结果综合-7.检测总数"},
  {"widget": "label_6", "text": "错误数:", "visible": true},
  {"widget": "label_5", "props": {"styleSheet": "color:red"}}
]
```

- `--batch '<JSON>'` 或 `--batch 路径.json`；字段白名单 `text/toolTip/whatsThis/geometry/visible/enabled/styleSheet/props`，写错字段直接报错并列可用项（不静默忽略）。
- 同一控件可多次出现，按顺序累加；任一控件不存在则**整批不写盘**。
- `--json` 输出 `{file, changed, ops:[{widget,changes:[{name,from,to,changed}]}], written}`，agent 可直接比对。
- **幂等**：同值重复写不改文件（第二次输出“无改动”）。这一点是 agent 敢反复重试的前提，也修掉了此前“每写一次缩进加 4 空格”的累积 bug。

### 4.6 外挂监控（已实现，`qapp monitor`）

定位：**随 QApp 部署的只读旁路**。不改任何 QApp 文件、不注入、不依赖平台的扩展点；崩了不影响主程序。原日志保持不变，监控自己的记录写在 `bin_win64/monitor/`。

四条数据源：

| 源 | 说明 | 判定 |
| --- | --- | --- |
| 数据保存 csv `*_<日期>.csv` | 生产心跳（时间/检测结果/位置），每落一条即“还在出结果” | 静默超时、NG 率 |
| `log/<日期>.log` | 平台日志（GBK） | 关键字命中（错误/异常/超时/失败） |
| 操作 `log/<日期>.csv` | 登录失败等 | 由 `log_patterns` 覆盖 |
| 进程 + WebApi | psutil 取内存；WebApi 取内存态属性 | 进程不在、内存超限、WebApi 不可达 |

profile 是普通 JSON（`monitor/profile.json`），**agent 直接改阈值，无需重启**（每轮重读）：

```json
{"interval_s": 5,
 "expect": {"process": ["MVP_QApp"], "data_silence_s": 60, "ng_rate_max": 0.3,
            "ng_values": [], "ng_regex": "",
            "log_patterns": ["错误", "异常", "超时", "不能找到", "失败", "拒绝"],
            "rss_mb_max": 3000, "webapi": true,
            "webapi_attrs": ["组件管理器.当前工程名称"]}}
```

**判定标准不写死在代码里**：`ng_values` / `ng_regex` 默认为空 = “还没定义什么叫不合格”，此时 NG 规则不参与判定；`monitor peek --rows N` 把最近 N 条生产记录原样给出（时间/检测结果/其余列），agent 看完再决定往 profile 里填什么（枚举名单或正则都行）。`check` 会同时打印最近取值并提示“规则未定义”。

**自定义判定（放开边界）**：profile 里 `"hook": "hooks/my.py"` 指向一段判定脚本。monitor 每次采样后用**子进程**调用它（15 秒超时），stdin 给 `{"profile":…,"snapshot":…}`，stdout 收 findings 数组。这样 agent 可以写任意逻辑（连续跳变、多源关联、时序），而脚本崩溃/死循环只会降级成一条 `hook_error`/`hook_timeout`，不会带崩监控。`monitor init` 会生成 `monitor/hooks/example.py` 作模板。

**实测**：造 3 条 NG 记录后，示例 hook 正确输出 `hook_ng_burst 最近 50 条出现 3 次 NG`；不存在的 hook 文件返回 `hook_missing`。

**数值指标**：`expect.metrics` 声明要读的属性与上限（如 `{"key":"图像检测器-3.处理时间","max":200}`），monitor 把它和 `webapi_attrs` 合并成一次 WebApi 请求，超限记一条 `metric`。设计上不写死属性名——不同工程/组件的指标名不一样，由 agent 按现场填。

命令：`init` 生成 profile、`peek` 看原始记录、`check` 采样一次不落盘、`run` 持续监控（异常按 5 分钟冷却去重后追加 `<日期>.jsonl`）、`report` 汇总“几类问题/次数/首末时间/证据行”。

**实测**：MVP 未启动时 `check` 正确报 `process_missing(crit)` + `webapi_down(warn)`；`run --ticks 3` 只在第一轮报 `log_error`（之后按字节偏移只算新增），warn 按 5 分钟冷却去重，crit 每轮都记；`report` 正确分组并带证据行。

**部署**：把 `mvpcli qapp monitor run` 加进启动项或计划任务（开机随 QApp 启动），日志在 `monitor/<日期>.jsonl`，售后只回传这个文件。稳定后可打包成 `QAppMonitor.exe`（客户机不需要 Python）。

---

### 4.5 明确不做

- 不做点击等价（`QTest.mouseClick` 这类需要宿主窗口，模拟器不提供）；
- 不做 `.ui` 的可视化编辑（Designer 的领域）；
- 不在 CLI 里执行 `main.py`（必须经模拟器，避免 Python 版本/导入环境不一致）。

---

## 5. 命令树（目标形态）

```
mvpcli qapp
├── start/stop/status/cfg
├── clone  --from <模板> [--keep-junk] [--set-start] [--apply]
├── bootstrap <新工程> --from <模板> [--sync] [--layout preserve|standard] [--apply]
├── diff   <A基线> <B目标> [--only project|ui|script] [--json]
├── ui     list|widgets|show|edit|add|del|copy|check|sync|plan
├── script list|check|set-var|append
├── link   <工程> [--json]
├── log    csv [--date/--module/--user/--grep/--tail/--json] | tail [--date/--lines/--grep]
├── monitor init | peek [--rows N] | check [--json] | run [--interval/--ticks] | report [--date] [--json]
├── sim   （已隐藏；QAppSimulator 是 MockMVP，设 MVPCLI_SIM=1 才注册）
│          run-script|trigger|send-msg|get-attr|set-attr|widget|table|pyvar|human-verify|batch|quit
│          session start [--id] [--idle] | exec '<JSON>' | status [--json] | stop
├── api    [类名]|--dir
├── doc
└── pylib
```

---

## 6. 验收用例

| 用例 | 期望 |
| --- | --- |
| `qapp clone Loc01 --from <客户包>\Project\Locator03` | 预览列出跳过的备份文件、缺 `AuxiliaryTool.dll`/`GenICamDriver.dll`、2 个 `.sub`；`--apply` 后 xml 校验通过 |
| `qapp clone X --from demo800_600` | 复制后无 `__pycache__`/`*.pyc`；`ui check`、`script check` 均通过 |
| `qapp ui show demo800_600 f_mainFrame` | 打出控件树，`f_` 系容器层级正确 |
| `qapp ui edit demo800_600 f_mainFrame <控件> --text 测试` | 预览显示 `旧 -> 新`；`--apply` 后再次 `ui show` 能看到新值，XML 仍合法 |
| `qapp ui copy demo800_600 s_ImageBrowse s_MyDlg --title 我的对话框` | 新文件只改 `<class>`/根 `windowTitle`，其余 objectName 原样 |
| `qapp script set-var demo800_600 cameraComName 通用相机组件-9` | 只改该行字面量，`compile()` 通过，`u` 前缀保留 |
| `qapp ui check demo800_600` | 现有工程通过，缺工具页的工程返回 4 |
| `qapp link demo800_600 --json` | 所有 whatsThis 绑定都能在 MVP 工程里找到组件与属性 |
| 故意把某 `.ui` 的 whatsThis 改成 `不存在组件-99.公差` | `link` 报 FAIL 并指出文件与控件名 |
| `sim session start` + 3 次 `exec` + `stop` | 全程只启动 1 个模拟器进程，退出后无残留 |
| `sim session exec --op widget --name f_labelInfo` | 返回控件文本/可见性；脚本改动立即生效（重新 runScript） |
| `qapp log csv --module CUserManagementUi` | 只出该模块行 |

---

## 7. 分阶段

- **P0（已完成）**：`clone`（复刻模板工程）+ `diff`（三层差异）+ `ui show/edit/copy` + `script set-var/append` + `ui plan`（UITemplate 结构化预览）。这组命令覆盖“拿一个跑通的工程改成新项目”的主流程。
- **P1（已完成）**：`link`（离线交叉校验）。`sim session`（常驻模拟器）仍待做，是“改完能不能跑”的另一半。
- **P2（已完成）**：批量编辑、`bootstrap`、`ui/script check --json`、`log csv/tail`、`sim session`。
- **P3**（可选）：`ui` 增删控件（在指定 layout 里插入/移除 widget）、`link` 对 PCP 接口组件的扩展校验。

## 8. 待验证项（实现前先实测）

1. `whatsThis` 里是否允许 `组件名（无编号）.属性`（如 `组件管理器.xxx`）；现有样本只见到带编号形式。
2. `main.py` 缺失时 QApp 是否只加载自动生成界面（`ui check` 的提示语来自文档，尚未实测）。
3. `sim session` 下二次 `runScript` 是否干净覆盖上一份脚本（模块级全局变量残留）。
4. QApp 操作日志 csv 的列是否会因版本变化（现有样本 4 列，早期样本 5 列）。
