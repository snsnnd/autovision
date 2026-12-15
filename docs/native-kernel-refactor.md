# 原生内核化重构与性能/体验优化实施规范

> 状态：实施设计文档
>
> 适用仓库：`D:\vision_work\harness`
>
> 目标读者：负责重构 `vision_cli`、`mvp_bridge.exe`、daemon、运行时采集、算法 bench、脚本工具和现场诊断的编码 Agent。
>
> 本文是原生内核重构的实施基线。除非后续文档明确覆盖，所有接口、兼容策略、安全边界、测试要求和完成定义均以本文为准。

---

## 0. 执行摘要

当前仓库已经具备原生 MVP 链路，但还没有完成从“WebApi 兼容层”到“原生运行时控制面”的架构迁移。

当前实际形态：

```text
Python CLI
  ├─ native://18066（部分 tree/attrs/get/set/snap）
  ├─ HTTP WebApi（完整历史兼容路径）
  ├─ XML/UI/DLL 静态扫描（目录和模板兜底）
  └─ win_ui.py（宿主 GUI 生命周期）

native:// 调用：
  Python → subprocess.run(mvp_bridge.exe)
         → 每次 MVP_Initial()
         → 执行一次命令
         → MVP_Clear()
         → 进程退出
```

目标形态：

```text
Python CLI / Agent
  → transport-neutral runtime client
      ├─ native session（首选）
      │   ├─ 常驻 bridge worker
      │   ├─ 组件/属性/槽位/Schema
      │   ├─ 原子 frame bundle
      │   ├─ event callback queue
      │   ├─ script command
      │   ├─ topology/device/comm diagnostics
      │   └─ native save
      └─ HTTP WebApi fallback（兼容）

daemon
  ├─ Python CLI RPC
  ├─ native session registry
  ├─ event queue
  ├─ multi-camera collectors
  └─ durable collector jobs
```

重构必须达到以下目标：

1. **安全**：非图像算子不能进入图像沙盒；所有原生返回值、消息长度、图像缓冲区和结构体都要校验。
2. **正确**：native 与 HTTP 的读写、错误、readback、图像格式和同步语义一致。
3. **高性能**：同一 bench/sweep/session 不重复冷启动 `MVP_BaseLib.dll`。
4. **低 Token**：默认输出结构化指标、shape、差异和错误；图片只在明确需要时生成。
5. **可回退**：native 能力缺失时透明或明确回退 HTTP；不得把 fallback 伪装成 native 成功。
6. **可验证**：每个阶段都有 unit、stub、bridge、真实 native、隔离目录和回归验收。
7. **可维护**：CLI 按需导入，stdin 输入统一，旧兼容逻辑有能力标记和弃用路径。

---

# 1. 约束、边界和不可违反的规则

## 1.1 目录保护边界

以下目录只允许只读检查，禁止直接修改、备份、生成临时工程或写测试证据：

```text
D:\vision_work\bin_win64
```

外部界面源码当前实际位置为：

```text
D:\vision_work\bin_win64\VisionCLI\MVP_MutiOS2.5界面源码(1)
```

用户提供的：

```text
D:\vision_work\MVP_MutiOS2.5
```

在当前环境中不存在，不要假设该路径存在。

所有开发、编译、测试、临时工程、备份和证据必须写入：

```text
D:\vision_work\harness\.state\
```

或其他明确隔离目录，例如：

```text
.state\native_bridge_build\
.state\native_runtime\
.state\native_tests\
.state\replays\
```

禁止：

- 修改 `bin_win64` 中的既有 XML、DLL、EXE、配置、脚本或 UI；
- 在 `bin_win64\Project` 中直接创建测试工程；
- 使用真实生产工程验证写入行为；
- 把 `.state` 临时数据、密钥、许可证或绝对路径提交到 Git。

## 1.2 写入安全不变量

任何离线写入必须保持：

```text
默认预览
→ 显式 --apply
→ assert_no_holders()
→ baseline 校验
→ 写前备份
→ 原子写入
→ ProjectDocument.commit()
→ 写后严格 validate/readback
```

任何原生在线写入必须保持：

```text
显式命令
→ Schema/类型/范围预校验
→ MVP_SetAttributeVal 或 MVP_ComponentCommand
→ 独立 readback
→ values_equal
→ 失败时 partial/error，不得假报成功
```

任何 C 脚本写入必须保持：

```text
MVPScriptTest 预编译
→ 显式 --apply 或 --live
→ holder 检查
→ 备份
→ 原子/原生写入
→ 运行态验证
→ 失败回滚或明确保留 pending 状态
```

## 1.3 运行中的宿主不允许被 Connect-Only 采集启停

`collect` 和后台采集只能：

- 连接已有运行宿主；
- 读取 native/HTTP 状态；
- 读取事件或抓取快照；
- 监听旁路目录。

不得在 `ConnectOnlyCollector` 内调用：

```text
win_ui.start_host
win_ui.stop_host
```

## 1.4 “原子帧”不能由 Prompt 或后验猜测定义

以下状态不能直接等同为原子同帧：

```text
counter_before == counter_after
native frame id 属性前后相同
capture_window_stable
```

只有 native bridge 一次返回，并且明确来自同一个内核结果对象的以下字段，才可以标记：

```text
atomic=true
sync_status=exact
frame_tier=native_atomic
```

## 1.5 所有未知能力必须显式标记

输出中必须区分：

```text
source=project_xml
source=ui_schema
source=static_dll
source=webapi_live
source=native_live
source=native_atomic
```

并根据证据设置：

```text
confidence=low|medium|high|none
```

不得把静态 UI 推断标记成厂商原生 Schema；不得把 WebApi 窗口稳定标记成 native atomic。

---

# 2. 外部原生接口基线

本节记录已经在外部源码中确认的 API。编码 Agent 不得再凭名称猜测这些接口；实现前必须以实际头文件和库版本构建验证。

## 2.1 `UI_Interface.h`

路径：

```text
D:\vision_work\bin_win64\VisionCLI\MVP_MutiOS2.5界面源码(1)\inc\UI_Interface.h
```

已确认导出：

```cpp
bool MVP_Initial(bool bLocal, char *pcServerIP = NULL, bool bParaTruingMode = false);
void MVP_Clear(void);
void MVP_RegiseterEventCallback(FUN_ON_REPORT FunOnReport, void *User_Data);
bool MVP_InitialLicence(char* pcFilePath = NULL, void* pCallBakcFun = NULL);

MSG_HEAD *MVP_GetComponentTree();
MSG_HEAD *MVP_GetComponentAttrInfo(char *szComponentName, int iFilter = ATTR_FILTER_ALL);
MSG_HEAD *MVP_GetComponentSlotInfo(char *szComponentName);
PROC_IMAGE_RESULT *MVP_GetProcImageResult(char *szComponentName);

bool MVP_SetAttributeVal(char *szComName, char *szAttrName, char *AttrVal);
bool MVP_SetAttributeLink(char *szComName, char *szAttrName, char *szFullLinkAttrName);
bool MVP_ModifyStrList(char *szComName, char *szAttrName, int OpCode, char *Item, int index=-1);
MSG_HEAD *MVP_GetAttrInfo(char *szComponentName, char *szAttrName);
char *MVP_GetAttrVal(char *szComponentName, char *szAttrName);
char *MVP_GetAttrRealVal(char *szComponentName, char *szAttrName);
char *MVP_GetAttributeLink(char *szComponentName, char *szAttrName);
char *MVP_AddNewComponent(char *szFactroyName, char *szNewComName);
bool MVP_DelComponent(char *szComponentName);
char *MVP_GetInspectorByImageObj(char *szImageObjName);

char *MVP_ComponentCommand(
    char *szComName,
    int CommandID,
    void *pInData,
    int InDataSize,
    int *pOutDataSize = NULL
);
```

对应仓库中当前 bridge 使用情况：

```text
tools/native_bridge/mvp_bridge.cpp
```

已使用：

```text
MVP_Initial
MVP_Clear
MVP_GetComponentTree
MVP_GetComponentAttrInfo
MVP_GetAttrVal
MVP_GetAttrRealVal
MVP_SetAttributeVal
MVP_SetAttributeLink
MVP_GetAttributeLink
MVP_AddNewComponent
MVP_ModifyStrList
MVP_GetProcImageResult
```

尚未接入但本次重构需要接入：

```text
MVP_RegiseterEventCallback
MVP_GetComponentSlotInfo
MVP_GetInspectorByImageObj
MVP_ComponentCommand
MVP_DelComponent
```

## 2.2 `MVP_CCommandList.h` 命令 ID

路径：

```text
D:\vision_work\bin_win64\VisionCLI\MVP_MutiOS2.5界面源码(1)\inc\MVP_CCommandList.h
```

已确认命令：

```cpp
MVP_EXPROPSET = 100;
MVP_SETMEMATTR = 101;
MVP_GETMEMATTR = 102;

COMMANAGER_GETALLCOM = 200;
COMMANAGER_CHECKIMGDEVICESTATUS = 201;
COMMANAGER_GETALLTAG = 202;
COMMANAGER_DELETETAG = 203;
COMMANAGER_GETFILELIST = 204;
COMMANAGER_GETIMGFILEDATA = 205;
COMMANAGER_READFILE = 206;
COMMANAGER_WRITEFILE = 207;
COMMANAGER_DELETEFILE = 208;
COMMANAGER_GETPATHINFO = 209;
COMMANAGER_BATCHSETATTR = 210;

IOD_GETXMLDATA = 300;
IOD_SETXMLDATA = 301;
PCP_GETCOMLIST = 302;
PCP_GETATTRLIST = 303;
ISP_GETCURRENTIMAGE = 304;
IPO_GETOUTPUTIMAGE = 305;

PRE_PROC_GET_CONTOUR = 400;
PRE_PROC_GET_CONTOUR_REGION = 401;
```

注意：

- `MVP_ComponentCommand()` 返回值可能是字符串、结构体或二进制缓冲区；必须使用 `pOutDataSize`；
- 不得对所有返回值使用 `strlen()`；
- 不得假设返回缓冲区由调用者释放；应按现有 SDK 约定消费并立即深拷贝；
- `IOD_SETXMLDATA` 属于写操作，必须使用 `--apply` 和完整写入护栏；
- `PRE_PROC_GET_CONTOUR` / `PRE_PROC_GET_CONTOUR_REGION` 的具体 payload/返回 ABI 仍需用当前 SDK 版本实测，不能由 Python 猜测。

## 2.3 事件回调

已确认：

```cpp
typedef void (*FUN_ON_REPORT)(BYTE *pData, int len, void *UserData);
```

事件结构：

```cpp
typedef struct T_EVENT_INFO {
    unsigned int preamble;
    int SegLen;
    uint64 hWnd;
    uint64 hDev;
    unsigned int MajorEventID;
    unsigned int MinorEventID;
    int DataSize;
    char szComponentName[MAX_NAME_LEN];
    BYTE Data[2];
} EVENT_INFO;
```

事件类别：

```text
EVENT_MAJOR_PROJECT_FILE = 2
EVENT_MAJOR_LIB_FILE = 3
EVENT_MAJOR_PROJECT_COMPONENT = 4
EVENT_MAJOR_IMAGE_COMPONENT = 5
EVENT_MAJOR_ATTRIBUTE = 6
EVENT_MAJOR_INSPECTOR_IMAGE = 7
EVENT_MAJOR_OTHERS = 8
EVENT_MAJOR_SUB_PROJECT = 9
EVENT_MAJOR_DEV_OUTPUT = 10
```

回调实施要求：

1. C++ 回调只做内存复制和轻量解析；
2. 不在回调线程调用 Python；
3. 不在回调线程执行磁盘 IO；
4. 将事件放入有界线程安全队列；
5. 队列满时记录 drop counter，不得静默丢失；
6. `MVP_Clear()` 前停止接收并 drain/关闭队列；
7. 事件必须带 session_id、component、major/minor、received_at；
8. 没有明确 frame/inspection ID 时，不能标记 exact。

## 2.4 `PROC_IMAGE_RESULT` 和 shape

`MVP_Common.h` 已确认：

```cpp
typedef struct T_PROC_IMAGE_RESULT {
    IMAGE_REPORT_DATA OutputImage;
    SHAPE_REPORT_DATA StdShape;
    SHAPE_REPORT_DATA ActualShape;
    SHAPE_REPORT_DATA RegionShape;
    STRING_REPORT_DATA Msg;
} PROC_IMAGE_RESULT;
```

`SHAPE_REPORT_DATA` 支持：

```text
line
rect
circle
coord
polygon
ellipse
lines
```

`IMAGE_REPORT_DATA` 包含：

```text
left/top/right/bottom
ImageType
ImageSize
m_bOK
DrawMethod
pImageBuff
```

实施要求：

- `pImageBuff` 是进程内指针，不能直接传出 Python；
- 第一次拿到 `PROC_IMAGE_RESULT*` 后必须立即深拷贝；
- 复制 shape union 时必须先检查 `ShapeType`；
- 未知 `ShapeType` 只能输出数字和 `unsupported_shape_type`；
- polygon 点数必须限制在 `MAX_HANDLE_NUM` 内；
- 任何图像复制都必须验证 `ImageSize`、宽高、bpp、stride 和缓冲区边界。

## 2.5 C 脚本文件命令协议

外部 `DlgScriptEdit.cpp` 已确认：

### 读取

```text
输入：文件路径字符串
输出：前 4 字节 int FileLen + FileLen 字节源码
```

### 写入

```text
输入：文件路径 + '\0' + 源码 + '\0'
```

当前源码位置：

```text
...\MVPlatform\DlgScriptEdit.cpp:167-176
...\MVPlatform\DlgScriptEdit.cpp:217-232
```

bridge 实现必须：

- 使用 GBK/UTF-8 明确转换；
- 严格限制文件路径只能位于当前工程脚本目录或受控内核脚本目录；
- 防止 `..` 路径穿越；
- 使用 `OutDataSize`；
- 限制脚本大小；
- 返回 old_hash/new_hash；
- 写入失败时不得报告成功。

---

# 3. 当前代码基线和问题清单

## 3.1 `native_client.py`

文件：

```text
vision_cli/native_client.py
```

当前能力：

```text
find_native_bridge
native_tcp_alive
run_bridge
get_components
get_component_info
get_attr_values
set_attributes
snap_component_image
eval_sandbox
```

当前问题：

1. `run_bridge()` 每次 `subprocess.run()`；
2. host 实时调用经常传入 `cfg=None`；
3. local sandbox 的 `ensure_project_loaded()` 只是设置组件管理器属性，不是真正加载完整 XML 工程；
4. native snap 只返回组件处理结果，不保证是请求的具体图像属性；
5. 没有通用 `MVP_ComponentCommand()`；
6. 没有 event/session/atomic frame；
7. 没有 shape 输出；
8. 没有脚本文件命令；
9. 没有 native save；
10. 没有 bridge capability health contract。

## 3.2 `host_client.py`

文件：

```text
vision_cli/host_client.py
```

当前 native/HTTP 双路由：

```text
get_components
get_component_info
get_attributes
get_attributes_partial
set_attributes_verified
get_image
```

问题：

1. `discover_base()` 没有传 `RuntimeConfig`；
2. native set 没有独立 readback；
3. `execute_cmd_json()` 无 native 分支；
4. HTTP 二分把所有 `RuntimeFailure` 都当成属性缺失；
5. 无 `attrNames` 的短数组可能静默错位；
6. native image payload 的格式语义与 HTTP 不一致；
7. native 失败没有结构化 fallback；
8. native-only 和 HTTP-only 状态没有统一 capability。

## 3.3 `runtime.py`

文件：

```text
vision_cli/domains/runtime.py
```

当前能力：

```text
attr list/info/get/sample
attr set/cmd/checkpoint/rollback
snap
counter discovery
crop/scale
frame identity tier
```

问题：

1. `snap()` 多次独立读属性/计数器/图像；
2. `atomic=false`，但部分命名可能让调用者误以为是原生原子；
3. `seen_counts` 在 reset/wrap 后可能永久丢帧；
4. `attr sample` 是轮询，不是事件；
5. 默认多个图像源返回 ambiguity；
6. persist plan 仍是主路径；
7. native `--png` 可能重复编码；
8. host eval 可能丢失 snap 的 image diagnostics。

## 3.4 `algo.py`

文件：

```text
vision_cli/domains/algo.py
```

当前能力：

```text
algo list/info/add/bench
single parameter sweep
native baseline 入口
```

问题：

1. 每个 case 冷启动 bridge；
2. 默认每个 case 生成图片；
3. 没有多参数 auto-tune；
4. 没有 objective/constraint/Pareto；
5. 单 case 失败会中止整个 bench；
6. `schema_verified` 仍可能只是 DLL + UI，不是真正 runtime Schema；
7. non-image factory 没有完整门禁。

## 3.5 `catalog.py`

文件：

```text
vision_cli/catalog.py
```

当前来源：

```text
Project XML
user_def_com.desc
.ui
Com_dll 字符串
历史模板
```

问题：

1. 静态 DLL 字符串不是运行时 Schema；
2. UI readOnly/标题推断不等于真实 output；
3. 分类依赖中文关键字；
4. 没有 native factory/schema/slot cache；
5. `algo_info --live` 只能查已有实例，不能为未实例化 factory 创建临时组件。

## 3.6 `project.py` / `blueprint_engine.py`

当前：

```text
project_new with_webapi=True
ProjectBlueprint ensure_webapi=True
project sync 由 plan.ensure_webapi 显式决定
```

建议迁移：

```text
默认原生工程不自动添加 WebApi
--with-webapi 显式添加
--no-webapi 兼容保留
HTTP 作为 fallback，不作为工程前置依赖
```

迁移前必须补测试，避免破坏旧工程和旧 Agent workflow。

## 3.7 `persist_plans`

文件：

```text
vision_cli/domains/runtime.py:565-646
vision_cli/domains/host.py:243-257
```

问题：

1. 宿主提前崩溃时可能无法自动应用；
2. plan 文件不是原子写入；
3. 同一工程并发更新会 lost update；
4. native 通道仍绕回 XML；
5. plan 只保存属性，不保存 session/基线/原始 readback；
6. 多个 pending plan 时没有明确冲突策略。

迁移策略：

```text
native:// → native save + save verification
http://   → persist_plans fallback
```

## 3.8 `win_ui.py`

当前能处理：

```text
启动进程
登录弹窗
ID_FILE_OPEN
CFileDialog Edit 控件
工程加载确认
窗口隐藏/最小化
自动开启名称包含“相机”的组件
```

问题：

1. GUI 时序和控件句柄脆弱；
2. `_auto_start_cameras()` 按名称包含“相机”；
3. project loaded fallback 仍偏向 HTTP；
4. native bridge 没有宿主工程生命周期命令；
5. 不能立即删除。

策略：

```text
native runtime operation 优先
win_ui host lifecycle 作为 fallback
```

不得在没有 native project load/save/start/stop 完整验证前删除 GUI 路径。

## 3.9 `daemon.py` / `buffer_store.py`

当前 daemon 复用的是 Python 进程，不是 native 内核进程。

问题：

1. 每次 native 调用仍启动 bridge；
2. daemon 没有 native session registry；
3. daemon 启动无跨进程锁；
4. collector job 只在内存；
5. daemon 崩溃后任务不恢复；
6. collect 仍单一 `snap_comp`；
7. bypass metrics 不能单独证明 exact；
8. 多相机没有 inspection join。

## 3.10 `script.py`

当前 `script test/bench/write` 主要是离线 `MVPScriptTest.exe`。

不是：

```text
运行中宿主 COMMANAGER_WRITEFILE 热更新
真实图片逐帧处理
编译一次后原生进程批跑
```

额外问题：

- 空 cases 路径使用 `ValidationError` 但可能未导入；
- `--buffer-project` 实际只是把图片路径写入属性；
- `script write` 明确执行 holder 检查，不支持 live reload。

---

# 4. 目标架构

## 4.1 Transport 层

新增或重构为 transport-neutral API：

```python
class RuntimeTransport(Protocol):
    def health(self) -> dict: ...
    def components(self) -> list[str]: ...
    def component_info(self, component: str) -> dict: ...
    def slots(self, component: str) -> dict: ...
    def get(self, keys: list[str]) -> dict: ...
    def set(self, pairs: dict[str, str]) -> dict: ...
    def command(self, component: str, command: str, payload: bytes | str | None) -> dict: ...
    def capture_bundle(self, request: dict) -> dict: ...
    def save(self, project: str | None = None) -> dict: ...
```

实现：

```text
NativeTransport
HttpTransport
FallbackTransport
```

`FallbackTransport` 必须输出：

```json
{
  "requested_transport": "native",
  "actual_transport": "http",
  "fallback": true,
  "fallback_reason": "native_bridge_load_failed"
}
```

不能静默改变 transport。

## 4.2 Native bridge operation 分层

### 基础操作

```text
probe
health
capabilities
tree
attrs <component>
slots <component>
get <component.attr> ...
set <component.attr=value> ...
```

### 通用命令

```text
command
```

参数：

```json
{
  "component": "组件管理器",
  "command_id": 207,
  "input_encoding": "utf8|gbk|binary",
  "input": "..."
}
```

返回：

```json
{
  "ok": true,
  "command_id": 207,
  "output_encoding": "utf8|gbk|binary",
  "output_size": 123,
  "output_base64": "...",
  "text": "..."
}
```

### 运行结果

```text
snap
capture-bundle
shape
contour
```

### 工程/脚本

```text
project-load
project-save
script-list
script-read
script-write
script-delete
```

### 常驻

```text
serve
session-open
session-close
session-reset
```

## 4.3 Native worker 协议

推荐一行一 JSON：

```text
stdin  request JSON
stdout response JSON
stderr diagnostics
```

request：

```json
{
  "id": 1,
  "session": "local-sandbox-abc",
  "op": "eval.prepare",
  "args": {
    "algo": "斑点分析工具",
    "libs": "BasePackage;PowerCV;"
  }
}
```

response：

```json
{
  "id": 1,
  "ok": true,
  "operation": "eval.prepare",
  "data": {},
  "error": null,
  "duration_ms": 12.4
}
```

错误：

```json
{
  "id": 1,
  "ok": false,
  "error": {
    "code": "MVP_SET_ATTRIBUTE_FAILED",
    "phase": "eval.prepare",
    "message": "...",
    "retryable": false,
    "native_return": false
  }
}
```

worker 要求：

- 单 session 请求串行；
- 多 session 可由 Python 管理多个 worker；
- request 有 timeout；
- response 必须带 id；
- stdout 只能输出 JSON，不得输出调试文本；
- bridge 崩溃由 Python 识别为 `bridge_crashed`；
- worker 退出前必须 `MVP_Clear()`；
- pipe/stdin EOF 触发安全清理；
- stderr 写入隔离诊断日志，不进入 JSON stdout。

## 4.4 Session 类型

```text
HostConnectSession
  连接已有 18066 宿主
  不拥有宿主生命周期

LocalSandboxSession
  本地 MVP_Initial(true)
  使用 state_dir/native_runtime
  不修改 bin_win64

CatalogProbeSession
  临时创建 factory
  读取 schema/slot
  删除组件

DaemonNativeSession
  daemon 持有生命周期
  供 collect/bench/capture 使用
```

不同 session 不能共享组件名、当前工程、事件队列或临时 XML。

---

# 5. 详细实施阶段

## Phase 0：桥接器安全加固

### 目标

在新增性能能力前，先消除崩溃、越界、假成功和格式错误。

### 任务清单

- [ ] 修复 `utf8_to_gbk()` 缓冲区分配长度；
- [ ] 修复 `gbk_to_utf8()` 缓冲区分配长度；
- [ ] 所有 `MVP_*` 返回值检查；
- [ ] `MVP_Clear()` 统一放入成功和失败清理路径；
- [ ] eval sandbox subtype 门禁；
- [ ] eval sandbox `frames_sent == 0` 失败；
- [ ] eval sandbox 参数/LinkAttr 失败不继续；
- [ ] `MSG_HEAD`/`DATA_SEG_HEAD` 长度和 NUL 终止检查；
- [ ] `IMAGE_REPORT_DATA` 宽高/bpp/stride/size 检查；
- [ ] `PROC_IMAGE_RESULT` 立即深拷贝；
- [ ] 返回结构化错误 code；
- [ ] Python 每 case 捕获 bridge crash/timeout/runtime failure。

### 错误码建议

```text
BRIDGE_NOT_FOUND
BRIDGE_START_FAILED
MVP_INITIAL_FAILED
MVP_LICENSE_FAILED
MVP_TREE_FAILED
MVP_COMPONENT_NOT_FOUND
MVP_FACTORY_NOT_FOUND
NON_IMAGE_FACTORY
MVP_COMPONENT_CREATE_FAILED
MVP_SLOT_LINK_FAILED
MVP_SET_ATTRIBUTE_FAILED
MVP_SET_LINK_FAILED
MVP_GET_ATTRIBUTE_FAILED
MVP_NO_FRAME
MVP_EMPTY_IMAGE
MVP_INVALID_IMAGE_BUFFER
MVP_INVALID_MESSAGE_SEGMENT
MVP_UNSUPPORTED_SHAPE
MVP_COMMAND_FAILED
BRIDGE_TIMEOUT
BRIDGE_CRASHED
```

### 完成标准

- 非图像 `eval-sandbox` 不再进入 native 图像链；
- 任意 setter 失败都有结构化失败；
- bridge 不输出无法解析的非 JSON stdout；
- 故意传坏参数、空图、非法组件、非法属性不会导致 Python traceback 或 native 崩溃；
- C++ bridge 在隔离目录构建并通过协议测试。

## Phase 1：RuntimeConfig、health 和 transport 修复

### Python 修改

重点文件：

```text
vision_cli/native_client.py
vision_cli/host_client.py
vision_cli/domains/doctor.py
vision_cli/domains/host.py
```

任务：

- [ ] `discover_base(cfg=cfg)`；
- [ ] 所有 native client 调用传 cfg；
- [ ] cfg 路径优先级明确：state bridge → cfg bin bridge → harness dist bridge；
- [ ] `_bridge_env(cfg)` 注入 DLL 搜索路径；
- [ ] 增加 `native_health()`；
- [ ] health 至少包含：
  - bridge path
  - bridge exists
  - mvp initial
  - license
  - tree
  - capabilities
  - dll search paths
- [ ] native 失败时结构化 fallback；
- [ ] 修正 `host_state.webapi_online`；
- [ ] `host verify` 改用 `runtime_transport` 检查名；
- [ ] 兼容保留旧字段但不伪造 true。

### capability contract

```json
{
  "transport": "native_18066",
  "native_online": true,
  "webapi_online": false,
  "capabilities": {
    "tree": true,
    "attrs": true,
    "slots": true,
    "get": true,
    "set": true,
    "command": false,
    "capture_bundle": false,
    "events": false,
    "script_write": false,
    "project_save": false
  }
}
```

## Phase 2：native read/write contract

### `get`

native 和 HTTP 都必须返回：

```json
{
  "values": {},
  "missing": [],
  "errors": {},
  "transport": "native"
}
```

HTTP 二分规则：

- 只对明确 404/attribute-not-found 执行二分；
- 500、timeout、connection reset、malformed JSON 立即失败；
- 无 `attrNames` 的响应必须长度完全匹配；
- 有 `attrNames` 时必须验证无重复、无未请求字段、无错序；
- 返回 `probe_count`。

### `set`

统一流程：

```text
schema preflight
→ set
→ independent get
→ values_equal
→ writes[].readback 使用真实 get
```

### `attr cmd`

- native 支持后走 `MVP_ComponentCommand`；
- 未支持时返回 `NATIVE_COMMAND_UNSUPPORTED`；
- 不得把 native URL 交给 HTTP `urllib`；
- HTTP 双/三层 JSON 解包只在 HTTP transport 中执行。

## Phase 3：常驻 session 和 batch

### `NativeSession` Python 类

建议接口：

```python
class NativeSession:
    def open(self) -> dict: ...
    def request(self, op: str, **args) -> dict: ...
    def close(self) -> None: ...
    def reset(self) -> None: ...
```

要求：

- context manager；
- request lock；
- deadline；
- worker restart；
- session fingerprint；
- stderr 日志；
- crash counter；
- operation latency。

### `algo bench`

目标流程：

```text
open LocalSandboxSession
→ prepare camera/detector/algo 一次
→ for case:
     preflight params
     set params
     independent readback
     send one/more frame
     read outputs/shapes/metrics
     optional render
→ close session
```

默认输出不带图片：

```json
{
  "case": 1,
  "ok": true,
  "params": {},
  "frames_sent": 1,
  "outputs": {},
  "metrics": {},
  "shapes": {},
  "image": null
}
```

图片选项：

```text
--render-all
--render-best
--render-failures
--out-dir
```

单 case 失败不能丢弃前面结果。结果状态：

```text
ok
validation_failed
runtime_failed
no_frame
timeout
bridge_crashed
```

## Phase 4：atomic capture 和 shape

### `capture-bundle` 返回契约

```json
{
  "component": "斑点分析工具-1",
  "source_component": "海康相机设备-1",
  "camera_id": "cam-top",
  "frame_id": 12345,
  "hardware_timestamp": 0,
  "inspection_id": null,
  "atomic": true,
  "sync_status": "exact",
  "attrs": {
    "检测结果": "通过",
    "当前斑点个数": "2"
  },
  "image": {
    "path": "...",
    "format": "png",
    "width": 1920,
    "height": 1080,
    "sha256": "..."
  },
  "shapes": {
    "standard": null,
    "actual": null,
    "region": null
  },
  "message": ""
}
```

如果没有原生 frame ID：

```json
{
  "atomic": false,
  "sync_status": "capture_window_stable"
}
```

不能伪造 `exact`。

### shape JSON

统一：

```json
{
  "type": "circle|rect|line|coord|polygon|ellipse|lines|unknown",
  "raw_type": 5,
  "bbox": [0, 0, 100, 100],
  "center": [50, 50],
  "radius": 20,
  "angle": 0,
  "points": [],
  "lines": []
}
```

默认只输出摘要；`--full-shape` 才输出完整点集。

## Phase 5：事件系统

C++：

```text
MVP_RegiseterEventCallback
→ EVENT_INFO 校验
→ owned event copy
→ bounded queue
```

Python daemon：

```text
native event queue
→ event dispatcher
→ collectors
→ buffer_store
```

事件输出：

```json
{
  "event_id": "evt-...",
  "session_id": "sess-...",
  "major": 7,
  "minor": 0,
  "component": "图像检测器-1",
  "frame_id": 123,
  "received_at": "...",
  "dropped_before": 0
}
```

队列要求：

- 有界；
- 丢失计数；
- session 隔离；
- stop 时安全关闭；
- callback 不做阻塞 IO；
- 事件没有 frame_id 时 sync_status 只能是 unknown/event_received。

## Phase 6：Schema 和 catalog cache

### native schema probe

流程：

```text
MVP_Initial(true)
→ 加载指定 DLL
→ MVP_GetComponentTree
→ MVP_AddNewComponent(factory)
→ MVP_GetComponentAttrInfo(ATTR_FILTER_ALL)
→ MVP_GetComponentSlotInfo(instance)
→ 读取真实属性/默认值/类型/只读/输出/LinkAttr/槽位
→ MVP_DelComponent(instance)
→ MVP_Clear
```

缓存：

```text
.state/native_catalog_cache.json
```

cache key：

```text
MVP_BaseLib.dll sha256
Com_dll/*.dll sha256
kernel version
factory
```

记录：

```json
{
  "schema_source": "native_runtime",
  "verified_at": "...",
  "factory": "斑点分析工具",
  "kernel_fingerprint": "...",
  "attributes": [],
  "slots": [],
  "warnings": []
}
```

静态 catalog 仍保留，但必须标记：

```text
source=static_dll|ui_schema|project_xml
verified=false
```

## Phase 7：多相机 topology

### source 模型

```json
{
  "camera_id": "cam-top",
  "component": "海康相机设备-1",
  "factory": "海康相机设备",
  "counter": "海康相机设备-1.采集帧数",
  "image_attrs": ["输出图像", "图像"],
  "status_attr": "设备状态",
  "upstream_of": ["图像检测器-1"],
  "confidence": "native"
}
```

### topology trace

```text
target algorithm
→ detector tool list
→ detector component
→ image receive slot
→ route line
→ image source send slot
→ camera/device
```

多个候选时：

- 有 topology evidence：选择对应源；
- 无 topology evidence：返回 ambiguity；
- 不得按名字随机选择。

### collector

从单个：

```text
snap_comp
```

扩展为：

```json
{
  "sources": [
    {
      "camera_id": "cam-top",
      "snap_comp": "图像检测器-1",
      "counter": "海康相机设备-1.采集帧数"
    },
    {
      "camera_id": "cam-bottom",
      "snap_comp": "图像检测器-2",
      "counter": "海康相机设备-2.采集帧数"
    }
  ]
}
```

buffer 关联键：

```text
camera_id
source_sequence/frame_id
inspection_id
run_id
```

## Phase 8：脚本 live/deploy 和 batch

### 先修离线 batch

- [ ] 导入 `ValidationError`；
- [ ] `limit > 0`；
- [ ] 空 cases 结构化失败；
- [ ] 每 case 独立错误；
- [ ] 输出 `execution_mode=offline_compile`；
- [ ] `--buffer-project` 明确为路径属性仿真；
- [ ] 不再声称已经逐图处理。

### live script write

只有显式：

```text
script write ... --live --apply
```

才允许 native 写入。

事务：

```text
读取/校验脚本
→ MVPScriptTest 预编译
→ 确认宿主工程身份
→ holder/权限检查
→ 读取旧源码并计算 hash
→ COMMANAGER_WRITEFILE
→ 读取回新源码并计算 hash
→ 等待下一次脚本事件/帧
→ 校验输出
→ 成功提交
```

失败：

```text
尝试写回旧源码
→ 验证旧版本
→ 返回 rollback 状态
```

如果内核只支持文件更新、不支持脚本热装载，则改成：

```text
script deploy/reload
```

执行：

```text
编译
→ holder 检查
→ 备份
→ 停止宿主
→ 写文件
→ 重新打开/启动工程
→ 运行验证
```

不得把“写入文件成功”报告成“运行态热更新成功”。

## Phase 9：native save 和 persist 迁移

### native save

bridge 增加：

```text
project-save
```

执行：

```text
MVP_SetAttributeVal(
  "组件管理器",
  "保存当前工程",
  save_path
)
```

随后：

```text
读取工程文件
→ 验证存在
→ VerifyFileLen
→ ProjectDocument.validate(strict=True)
→ 关键属性 readback
```

### persist fallback

```text
native transport:
  native set
  native readback
  native save
  native save verify

HTTP transport:
  HTTP set
  HTTP readback
  queue persist plan
  host stop apply plan
```

persist plan 必须：

- 原子写入；
- 文件级锁；
- 版本号；
- updated_at；
- previous hash；
- merge/conflict 检查；
- 宿主已退出时明确处理 pending。

## Phase 10：doctor/diagnose/comm

### doctor

保留轻量默认：

```text
文件存在
端口开放
```

新增显式：

```text
--native-probe
```

native probe：

```text
MVP_Initial
license
component tree
capabilities
MVP_Clear
```

### diagnose

增加：

```text
transport
native_probe
license_ok
component_tree_ok
loaded_libraries
capabilities
runtime_topology
device_status
comm_status
```

错误优先级：

```text
bridge unavailable
→ kernel unavailable
→ device offline
→ topology disconnected
→ frame stalled
→ process error
→ output/PLC mapping error
```

### comm

现有裸 TCP/COM 自检保留，新增 native 子命令：

```text
comm platform-list
comm platform-attrs
comm image-device-status
comm xml-data
```

底层映射：

```text
PCP_GETCOMLIST
PCP_GETATTRLIST
COMMANAGER_CHECKIMGDEVICESTATUS
IOD_GETXMLDATA
```

`IOD_SETXMLDATA` 必须走写入安全流程。

## Phase 11：CLI lazy import 和 stdin

### lazy import

当前 `cli.py:12-34` 一次导入全部 domain。

实施步骤：

1. 保留 parser 结构和命令契约；
2. handler 使用 `importlib.import_module()` 延迟加载；
3. 分类和 task choices 放入轻量 `command_specs.py`；
4. daemon client/server 分离；
5. history/memo/buffer/script/MVS 只在实际命令时加载；
6. 用 `python -X importtime` 对比启动时间；
7. 保证 handler、错误 envelope、history 记录完全兼容。

### stdin

新增统一：

```python
read_json_input(value, stdin=False, label="JSON 输入")
```

支持：

```text
-          stdin
path       文件
JSON       内联
--json-stdin 显式 stdin
```

只给复杂输入命令加选项，不把 stdin 读取变成隐式行为。

daemon forwarding 必须识别：

```text
-
--from-stdin
--json-stdin
xxx=-
```

## Phase 12：Token/输出契约

默认输出原则：

```text
结构化指标 > shape > changed attrs > error > image
```

新增/扩展：

```text
attr info --changed-only
attr info --outputs-only
project info --compact
algo bench --render-failures
algo bench --render-best
snap --shape-only
snap --full-shape
```

默认不输出：

- 全量默认属性；
- 全量历史模板；
- 每个 sweep case 图片；
- 2000×2000 背景图；
- 大段日志原文。

默认保留：

- changed/non-default 属性；
- outputs；
- frame identity；
- source/camera；
- error code；
- compact metrics；
- shape summary。

图片只有在以下条件生成：

```text
显式 --out
显式 --render
失败复核
最终 best case
```

---

# 6. auto-tune 设计

`auto-tune` 必须在常驻 batch session 后实现，不应先把低效冷启动循环包装成一个命令。

## 6.1 输入

```json
{
  "algo": "斑点分析工具",
  "cases": [
    {
      "params": {
        "二值化下限值": 80,
        "二值化上限值": 255
      },
      "image": "sample.bmp"
    }
  ],
  "objective": {
    "metric": "当前斑点个数",
    "goal": "target",
    "target": 2,
    "tolerance": 0
  },
  "constraints": [
    {
      "metric": "检测结果",
      "eq": "通过"
    },
    {
      "metric": "处理时间(us)",
      "max": 5000
    }
  ]
}
```

## 6.2 状态机

```text
load schema
→ validate parameter space
→ generate candidates
→ native batch evaluate
→ independent output read
→ reject failed/no-frame/low-confidence
→ calculate score
→ rank/Pareto
→ output recommendation
→ default preview only
→ --apply 前 checkpoint
→ apply best
→ verify
→ failure rollback
```

## 6.3 搜索策略

第一版只实现：

```text
grid
coordinate descent
random bounded
```

后续再实现 Bayesian。必须保留：

- candidate id；
- input params；
- outputs；
- score；
- failure reason；
- duration；
- frame/sync status；
- image path optional。

---

# 7. 测试和验收规范

## 7.1 Python 单元测试

必须补：

### native config

- bridge 在自定义 `bin_dir`；
- bridge 在自定义 `state_dir`；
- PATH 注入；
- 默认 bridge 和 cfg bridge 优先级。

### native read/write

- native set 后独立 get；
- readback 不一致失败；
- native command unsupported；
- native/HTTP fallback；
- native PNG 可被 PIL 打开。

### partial attributes

- 404 才二分；
- 500 不二分；
- timeout 不二分；
- connection reset 不二分；
- 无名短数组失败；
- 错序/重复字段失败。

### synchronization

- counter reset；
- counter wrap；
- `1/1.0/01` 标准化；
- capture window unstable；
- atomic 与 non-atomic 明确区分。

### persistence

- 原子写入；
- 并发 merge；
- 宿主已退出；
- 多 pending plan 冲突；
- native save verify。

### daemon

- 并发 start 单例；
- stale state；
- daemon crash 后 job restore；
- collector 不重复 ingest；
- native session shutdown。

### script

- 空 cases；
- limit 非法；
- offline batch；
- native script read/write mock；
- write failure rollback；
- live 未显式 `--live` 时拒绝。

### multi-camera

- 两路 source 独立 counter；
- 一路停帧；
- 多路 snap；
- camera_id/source_sequence/inspection_id join；
- ambiguity 不猜测。

## 7.2 C++ bridge contract tests

必须覆盖：

- 纯 ASCII 路径；
- GBK 中文组件名；
- UTF-8 中文组件名；
- 长路径；
- 空字符串；
- invalid UTF-8；
- message segment 越界；
- image size 越界；
- unknown shape type；
- unsupported factory subtype；
- setter false；
- command binary output；
- script read/write length；
- `MVP_Clear()` after every error。

## 7.3 真实 native 集成测试

使用隔离目录：

```text
.state/native_tests/<run_id>/
```

不得修改：

```text
D:\vision_work\bin_win64
```

真实测试至少包含：

1. native probe；
2. tree；
3. attrs；
4. slots；
5. get/set/readback；
6. shape；
7. sandbox non-image rejection；
8. single bench；
9. batch bench；
10. frame bundle；
11. script read/write preview/live mock；
12. native save to isolated project；
13. event callback；
14. multi-source topology。

如果依赖外部 DLL、许可证、端口或硬件，测试必须：

- 明确 skip 原因；
- 不把 skip 当 pass；
- 输出 capability report；
- 不能因真实环境缺失而伪造成功。

## 7.4 全量回归

修改 Python 或 CLI 契约后执行：

```powershell
python -m unittest discover -s tests -v
```

执行前必须确认：

- `state_dir` 指向隔离目录；
- `project_dir` 指向临时工程目录；
- 没有运行中的生产宿主 holder；
- 没有写入 `bin_win64`；
- `.state` 不会被 Git 跟踪。

当前已知基线曾出现：

```text
87 tests
6 failures
9 errors
3 skipped
```

后续每个阶段必须记录：

```text
baseline failure
new failure
fixed failure
environment skip
```

---

# 8. 文档、CLI 和兼容迁移要求

新增或变更命令/字段时必须同步：

```text
docs/cli/*.md
skills/vcli/SKILL.md
skills/vcli/topics/*.md
docs/agent/README.md
对应 tests
```

## 8.1 transport 字段

建议所有在线结果都提供：

```json
{
  "transport": "native_18066|http_webapi|local_sandbox",
  "fallback": false,
  "capabilities": {},
  "source": "native_live|webapi_live|static"
}
```

## 8.2 旧字段兼容

以下字段可以暂时保留，但不得继续伪造：

```text
webapi_online
native_online
native_verified
persisted_to_xml
```

迁移期间增加：

```text
runtime_online
runtime_transport
atomic
sync_status
persistence_mode
```

## 8.3 默认 WebApi 迁移

迁移步骤：

1. 先补测试，锁定现有行为；
2. 添加 `--with-webapi`；
3. `--no-webapi` 保持兼容；
4. 文档标记旧默认行为 deprecated；
5. 默认改为不注入 WebApi；
6. 旧工程和显式 `ensure_webapi=true` 仍保留；
7. skill/recipe 全部移除不必要的 `--ensure-webapi`。

---

# 9. 不要做的事情

1. 不要把所有 `MVP_ComponentCommand` 都实现成字符串命令；
2. 不要把 shape union 未知类型强行解析；
3. 不要把 HTTP 窗口稳定命名成 atomic frame；
4. 不要在 Python 中猜 contour ABI；
5. 不要因为 native bridge 存在就删除 WebApi fallback；
6. 不要直接删除 `win_ui.py`；
7. 不要让 `script write` 默认热写运行宿主；
8. 不要给所有 CLI 命令默认读取 stdin；
9. 不要把 metrics 单独标记为 exact；
10. 不要在 `bin_win64` 中做实验；
11. 不要用 Prompt 代替 `--apply`、holder、baseline、backup、verify；
12. 不要为了追求 Token 数字而丢失错误证据、frame identity 或 source provenance。

---

# 10. 最终 Definition of Done

只有全部满足以下条件，才可以宣称“原生内核重构完成”：

## 安全

- [x] 非图像 factory 永远不能进入 image sandbox；
- [x] C++ 所有返回值和长度有校验；
- [x] bridge 崩溃不会破坏宿主或生产工程；
- [x] 所有写入仍有显式 apply/live；
- [x] 不修改 bin_win64 既有文件；
- [x] script/project/native save 都有备份和 readback。

## 正确性

- [x] native set 有独立 readback；
- [x] native/HTTP 图像格式契约一致；
- [x] native attr cmd 有明确支持/不支持语义；
- [x] atomic 与 window-stable 区分；
- [x] counter reset/wrap 不永久丢帧；
- [x] 多相机不会跨源误配。

## 性能

- [x] batch bench 不重复 MVP_Initial；
- [x] daemon 可复用 native session；
- [x] 采样不依赖固定 sleep 才能处理事件；
- [x] 默认不渲染所有 sweep 图片；
- [x] CLI 未加载无关 heavy modules。

## Agent 体验

- [x] compact/changed-only/outputs-only 可用；
- [x] project compact topology 可用；
- [x] shape JSON 可用；
- [x] stdin JSON 可通过本地和 daemon；
- [x] 错误包含阶段、code、transport、source 和 retryable；
- [x] 仅在必要时输出图片。

## 现场能力

- [x] native probe 能区分 port open 与 kernel ready；
- [x] 真实相机状态可读取；
- [x] 相机触发配置可安全保存/恢复；
- [x] topology 可追踪上游 image source；
- [x] comm/PLC 组件状态可从 native 获取；
- [x] daemon 并发启动不会产生重复实例；
- [x] collector job 可恢复。

## 测试

- [x] Python 全量测试通过；
- [x] bridge contract tests 通过；
- [x] 真实 native tests 在具备依赖时通过；
- [x] 不具备依赖时有明确 skip reason；
- [x] 多相机、事件、脚本、shape、save、fallback 均有测试；
- [x] 所有 CLI 契约和 skills 文档同步。

---

# 11. Agent 执行模板

每个实施任务必须按以下格式开始：

```text
任务：<单一明确目标>
所属阶段：Phase <N>
允许修改：<仓库相对路径>
禁止修改：D:\vision_work\bin_win64\...
输入契约：<现有 JSON/CLI>
输出契约：<新增/兼容字段>
安全护栏：<apply/holder/baseline/backup/readback>
测试：<最小测试 + 全量测试>
回滚：<如何恢复>
```

每个任务必须按以下顺序执行：

```text
1. 读对应 L2 文档和 owner source
2. 读取当前测试和契约
3. 写最小设计/兼容方案
4. 修改隔离目录或仓库文件
5. 添加/更新测试
6. 执行最小测试
7. 执行全量测试
8. 检查 git diff/status
9. 确认没有 .state/密钥/外部绝对路径进入版本控制
10. 输出实际完成项、失败项、跳过项和剩余风险
```

禁止把以下内容写成“已完成”：

```text
有 mvp_bridge.exe
端口 18066 可连接
存在某个 .ui
存在某个 DLL 字符串
WebApi 返回 HTTP 200
```

只有经过对应协议、读回、运行态、事件或真实 native 测试验证，才能把能力标记为：

```text
verified
native_verified
atomic
production_ready
```

---

# 12. 本仓库实施状态（2026-12-07）

## 12.1 已验证（unit + 真实 native 内核）

| 能力 | 证据 |
|---|---|
| Phase 0 bridge 安全 | `mvp_bridge.cpp` 有界消息/字符串解析、owned 图像快照、尺寸/stride/溢出检查、RAII `MVP_Clear`、编码缓冲区修正、fail-closed 参数/槽位写入；`tools/build_native_bridge.ps1` 构建通过 |
| eval sandbox 门禁 | 非 `COM_SUBTYPE_IMGRROC_OBJ` factory 拒绝；`frames_sent==0` 报 `MVP_NO_FRAME`；setter/link/保存失败停止 |
| Phase 1 transport | `discover_base(cfg)` 优先 state→bin→dist；`native_health` 区分 TCP/初始化/许可/tree；`doctor --native-probe` 显式探测 |
| Phase 2 读写契约 | native `set` 后独立 `get` readback（不再用 setter 返回值）；HTTP partial 仅对 404 二分并校验数组；native `attr cmd` 返回 `NATIVE_COMMAND_UNSUPPORTED` |
| Phase 4 同步 | `_CounterTracker` 相邻比较、`1/1.0/01` 归一、reset/wrap 不再永久丢帧；polling/capture_window 均 `atomic=false` |
| Phase 4 shape 摘要 | native snap 输出 standard/actual/region 摘要；未知 shape 只报 `raw_type` |
| Phase 5 事件 | C++ 按 `MSG_HEAD + EVENT_INFO` 段解析（与厂商 QApp 一致），有界队列 + drop 计数 + 停止标志；Python `NativeEventQueue` 会话隔离；`serve events.poll` 与一次性 `listen-events` 均可运行 |
| Phase 6 runtime Schema | bridge `schema-probe` 临时创建 factory → attrs/slots → 删除；`algo info --native-schema` 真实探测 70 个属性；同一 `serve` 内核可连续探测多个 factory |
| Phase 3 常驻 worker | C++ `serve` 实现 JSONL 协议、`session-open/close`、tree/attrs/get/set、schema-probe、project-save、events.poll、script read/write/delete/reload、component.command、`eval.prepare/run/close`；`NativeSession` 真实内核测试：一次 prepare 后连续跑两组 case、事件轮询、保存、关闭 |
| Phase 3 bench 复用 | `algo bench` 默认使用常驻 session（一次 `MVP_Initial` + 一次 prepare），失败自动回退 one-shot；逐 case 状态、失败保留、默认不产图，`--render-*` 按需渲染 |
| Phase 8 live script | bridge `script-read/write/delete` 使用 `COMMANAGER_READFILE/WRITEFILE/DELETEFILE`（路径限制在显式 root 单层文件、GBK、1MB、写后读回、换行/NUL 归一）；`script write --live --apply --live-comp` 先编译校验、工程身份校验、备份、原生写入、重设 `组件源代码文件`；`--live-expect 组件.属性=值` 轮询运行态读回，达成才标 `runtime_effect_verified=true`，否则回滚并失败 |
| Phase 7 daemon 可靠性 | daemon 文件锁单实例（活 PID 拒绝、stale 回收）；collector job 持久化到 `.state/collector_jobs/`，重启后 `restore_jobs()` 恢复 running 任务；`NativeSessionRegistry` + `/v1/native/open/request/close/status` 提供常驻内核 session |
| Phase 9 native save | bridge `project-save` 仅在文件存在且非空时成功；`host native-save` 与 `NativeSession.save_project` 真实保存到隔离工程 |
| Phase 9 persist plan | `persist_store.py` 原子写入、跨进程锁、version/hash、并发合并/冲突 pending、损坏不覆盖、失败项保留 |
| Phase 8 离线 script bench | `limit>0`、空/坏 cases 结构化失败、逐 case 隔离、`execution_mode=offline_compile` |
| Phase 7 topology/多源 | `route trace <project>` 沿槽位路由回溯相机，多候选报 ambiguity；collector 支持显式 `sources[]`（camera_id 必填），逐源隔离失败并写入 camera_id/source_sequence |
| Phase 10 comm/诊断 | `comm platform-list/platform-attrs/image-device-status/xml-data/xml-set` 映射 302/303/201/300/301；`host native-state/open/save/start/stop/path` 使用真实内核属性；`doctor --native-probe` |
| Phase 4 远程图像 | bridge connect 模式使用 `IPO_GETOUTPUTIMAGE(305)` / `ISP_GETCURRENTIMAGE(304)` 的“头+像素”缓冲；Python `parse_image_report` 严格校验 48 字节头、格式、像素长度 |
| auto-tune | `algo auto-tune` 支持 grid/coordinate/random、objective/constraint、warm session、逐候选状态；`--apply` 先 checkpoint，失败自动 rollback |
| Phase 11 lazy import | 顶层重模块改为按需加载；`import vision_cli.cli` 446ms→144ms；新增 loader 与 registry 一致性测试 |
| Phase 8.3 WebApi 可选 | `project resources/validate` 将缺失 `WebApi.dll` 标为 `optional-missing`，`project_new` 默认 `with_webapi=False`（保留 `--with-webapi` / `--no-webapi` 兼容） |
| Phase 10 diagnose 原生化 | `diagnose` 新增 `transport`、`native_probe`、`license_ok`、`component_tree_ok`、`loaded_libraries`、`capabilities`、`runtime_topology`、`device_status`（`COMMANAGER_CHECKIMGDEVICESTATUS`）、`comm_status`（`PCP_GETCOMLIST`）与分层故障优先级 |
| Phase 6 catalog 原生缓存 | `catalog` 新增 `native_catalog_cache.json` 持久化与 `catalog native-refresh`；`algo info --native-schema` 自动回填缓存，`catalog show` / `algo info` 明确以 `source=native_schema_cache`（`schema_verified=false`）兜底 |
| Phase 12 & 错误契约 | `errors.py`/`envelope.py` 透出 `code`/`transport`/`source`/`retryable`；新增 `attr info --changed-only` 与 `snap --shape-only`（HTTP 明确拒斥不伪造） |
| Section 10 `cam` 原生相机 | 新增 `cam native-status`（读触发/曝光/设备运行态）、`cam trigger-save` 与 `cam trigger-restore`（默认预览，`--apply` 严格读回校验） |
| Phase 5/7 collector 事件 | `ConnectOnlyCollector` 在 `native://18066` 接入 `NativeSession` `events.poll`，命中组件图像/输出/属性事件时立即触发采样，退出时安全关闭 session |
| `PRE_PROC_GET_CONTOUR_REGION (401)` | 对照厂商 `SetImageAttrUi.cpp` 修正为直接面向工厂 `"图像预处理工具"`（必要时回退），真实 MONO8 64x64 隔离测试返回 `command_id=401` 与合法灰度图，RGB 输入正确拒绝 |
| `script write --live` 事件 join | `script_write` 在重载窗口通过 `NativeSession` `events.poll` 自动收集并匹配 `EVENT_MAJOR_ATTRIBUTE` 返回 `event_join`，保留 `--live-expect` 读回与失败回滚 |

真实 native 测试在 Windows Python 下执行，涵盖上述全部 unit、bridge 与隔离沙盒真内核集成测试（不具备外部依赖时明确 skip）。

## 12.2 外部 DLL 二进制 ABI 边界

| 项目 | 原因与现状 |
|---|---|
| 原子 capture bundle | 厂商 `MVP_BaseLib.dll` 的 `PROC_IMAGE_RESULT` 与 `EVENT_INFO` 二进制结构体不含帧号/检测序号字段，未对外宣称 `atomic=true`；只有显式同源旁路 sidecar（或未来重编内核结构体）时才允许 `exact` |
| `PRE_PROC_GET_CONTOUR (400)` | 随包 `PowerCV.dll` 中恒返回 `-1`，明确标为 unsupported（由已验证通过的 `401 contour-region` 覆盖轮廓需求） |

这些项目在具备相应证据前，不得标记为 verified/native_verified/production_ready。
