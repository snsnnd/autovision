# MVP CLI 完整整理与后端接口交接

日期：2026-11-27。范围：用户提供的mvp.rar与内部testExtDll.rar，以及本次会话后续确认的CLI目标、调用方式、验证方案和CLI-Anything适用判断。

## 阅读结论

**现有工程已经暴露MVP接口，可以围绕这些接口封装主要工程与视觉检测流程的CLI。你只需掌握调用约定，不需要理解或重写内核、算法、相机驱动的内部实现。**

本轮以MVP为主，不把QApp的全部用户界面业务作为前置要求。源码不完整，不等于可调用接口缺失：头文件声明入口，导入库负责链接，DLL和插件执行实际工作。

本包“完整”指所有能从给定归档确认的头文件、主SDK、辅助接口、命令、结构、脚本扩展和符号清单；未出现的插件私有合同仍保持未知，没有杜撰一个全功能REST服务。

## A. 已经确认的事实

| 项目 | 当前证据 |
|---|---|
| 主SDK接口 | UI_Interface.h共28个声明，均匹配到BaseLib导出，含UI_Printf重载 |
| C++用户对象 | CUI_UserBase共21个非构造/析构方法声明，含3个纯虚接口 |
| 通用组件命令 | 22个已知子命令，分为内存/属性、管理器、IO/PCP、图像和轮廓 |
| 通讯命令号 | 23项，含上报和调试消息 |
| 辅助函数 | 主机公共头文件24个辅助声明、平台头文件65个条件性自由函数声明；应按原头文件及平台选择 |
| 宿主脚本函数 | 从mvp.h提取39个宿主注册函数声明，必须在TCC脚本上下文使用 |
| BaseLib二进制 | 835个命名导出，含内部类、构造/析构及数据符号，不等于835个稳定业务动作 |
| 插件 | 21个组件插件DLL的导入导出已整理 |
| QApp附录 | 12个C导出、17个CMVPWrap公开slot；本轮CLI首版不依赖这些界面业务 |
| HTTP | 4个生产JS中使用的POST操作，另见1个图像路由字符串；完整schema待运行时获取 |
| 静态样本 | 703条非空UI绑定、361个演示配置组件块；含重复及非属性项，不代替运行时schema |
| 运行验证 | 本次未在Windows上执行。用户已确认本机软件可用，按后文方案做调用验收 |

原始主解决方案引用29个源项目，仅2个项目文件存在，缺失的内核/插件项目有些仍提供DLL。不能完整重编译原软件，与能否封装已有接口，是两个不同判断。

## B. 软件结构与术语澄清

| 部分 | 用途 | 与CLI关系 |
|---|---|---|
| MVPlatform | MFC工程编辑器：组件图、连线、参数和算法配置 | 源码用于追踪GUI动作怎样调用SDK |
| MVP_BaseLib及插件 | 内核、组件管理、视觉算法、采集、通讯 | 是CLI实际复用的后端 |
| MVP_QApp | Qt用户操作界面、脚本、用户管理、部分数据库操作 | 本轮排除；仅作为调用证据和附录 |
| WebApi | 通过HTTP访问部分MVP能力的组件 | 可选入口；不等于后端本身 |
| QAppSimulator / MVPScriptTest | UI或脚本的模拟测试环境 | 不能代替真实MVP调用验证 |

**“原生后端”主要指MVP内核和插件。“原生接口”主要指SDK/DLL函数。WebApi也是访问入口，但并不是调用MVP的唯一方式。**

**“封装后端接口”只要求把CLI输入变成已有函数的参数，再输出函数结果。它不要求重新编写后端实现。**

## C. 核心功能覆盖

| 目标能力 | 已有调用依据 | 需要验证的边界 |
|---|---|---|
| 新建/打开/保存/关闭工程 | 管理器属性、文件查询、原编辑器调用 | 保存及重载确实保持全部必要配置 |
| 加载插件、枚举/增删组件 | 库列表、组件树、AddNewComponent/DelComponent | 组件依赖、命名、运行状态 |
| 连接槽位 | 接收槽位列表、槽位信息 | 实际数据连接与编辑器连线显示都正确 |
| 属性引用 | SetAttributeLink/GetAttributeLink | 引用目标、取消引用和依赖顺序 |
| 算法管理 | 检测器图像处理对象列表 | 加入/删除及重排的实际依赖规则 |
| 参数/ROI/模板 | 属性元数据、字符串值、101/102内存命令 | 坐标、像素格式、mask、模板中心 |
| 启动/停止 | 启停开关与工作状态 | 区分“请求成功”和“完成状态” |
| 测试图片检测 | 载入图像文件属性 | 确认本次输入已处理，避免读旧结果 |
| 相机抓图 | 相机模型、触发模式、软件触发输入、图像输出 | 实际驱动动作/触发方式及新帧关联 |
| 结果/中间图像 | 输出属性、304/305、PROC_IMAGE_RESULT | 值和图像对应本次检测；拷贝有效数据 |
| 牌号/脚本/IO规则 | 管理器命令及属性、IO/PCP子命令 | 文件与命令的精确二进制格式 |
| 数据流逐包观测 | 内部收发槽位与脚本回调 | 未确认通用外部订阅入口；可验证额外接收者 |

因此，MVP可验证的目标闭环为：**搭建/加载工程 → 设置参数或模板 → 输入图片/采集 → 执行检测 → 获取结果及图像 → 保存并重新加载核对。**

## D. 剩余未知项怎样理解

1. **插件调用细节**：未知的是某些命令号、参数格式、约束或完成语义，不是要求你研究算法实现。已公开的参数可以先运行时发现。
2. **数据流完整监控**：拓扑连接和结果读取已有入口，但不自动等于能从外部订阅任意槽位的每个payload。该能力可以单独验证，不应阻塞主要CLI。
3. **QApp业务缺口**：登录权限、界面配置、SQLite表格和任意界面动作等，属于全部QApp覆盖范围；不作为当前MVP CLI缺口。
4. **环境**：用户本机可用，本轮聚焦调用。参考二进制仅用于识别准确版本，不替代用户现有完整运行目录。

## E. 不能混淆的几个问题

- 头文件里的函数声明加对应DLL，就是可用的接口材料，不要求有实现源码。
- SDK接口不是必须HTTP化。使用WebApi前应单独确认其功能覆盖。
- DLL导出存在不等于调用已经跑通；真实运行成功也不等于发现了所有隐藏命令。
- 能看到中间图像不等于能得到每条槽位消息；输出属性通常只保存当前值。
- 原脚本MVP_Base.py的删除牌号编号205有误，应按C++枚举203核对；205是图像文件读取。
- 原脚本中COMMANAGER_GETALLCOM=200,会得到tuple，不能直接照抄。
- 内核共享返回缓冲区要先复制，避免下次MVP调用覆盖；图像指针不能原样当JSON内容。
- 完成最小验证后再扩大插件覆盖。先记录非必需改进，不引入额外平台或重实现。

## F. 文件入口

| 文件 | 用途 |
|---|---|
| MVP_Backend_Interfaces.hpp | 统一包含现有SDK声明 |
| backend/MVP_Backend_Interfaces.json | 可给agent使用的综合后端接口清单 |
| sdk/include/UI_Interface.h | 28个主SDK原始声明 |
| sdk/include/UI_UserBase.h | C++本地/远程用户对象 |
| sdk/include/MVP_Common.h与MVP_CCommandList.h | 常量、属性/图像/事件结构和命令 |
| sdk/lib/win64/MVP_BaseLib.lib | 原导入库 |
| sdk/runtime_reference/win64/ | 原BaseLib及Console参考文件 |
| backend/WebAPI_Observed.json | 已确认的HTTP片段，未知项明确为null |
| backend/Plugin_Exports_and_Imports.json | 插件入口及依赖/符号 |
| verification/Acceptance_Checklist.csv | 本机验证记录表 |
| handoff/CLI_Anything_Handoff.md | 给后续agent的交接说明 |

下面附完整后端声明说明、验证协议和CLI-Anything适用判断。更深的逐接口解释、每个命令的源码证据、所有原始头文件和导出清单，均在ZIP包中。

---

# MVP 后端接口：现有 SDK、插件与 WebApi

## 1. 本文件中“后端接口”的准确含义

MVP 后端是正在运行的内核及其算法/设备插件。你不需要理解其内部算法、线程调度或存储实现；需要的是入口、参数、数据布局、调用顺序、结果与有效期。

**本包已经有这些入口。封装CLI的工作是调用现有接口，不是重新实现MVP后端。**

| 层次 | 本次提供的文件 | 是现有接口还是新增实现 |
|---|---|---|
| C++ 原生SDK | `sdk/include/UI_Interface.h` 等完整原包头文件 | 现有接口，原始字节保留 |
| C++ 用户对象API | `sdk/include/UI_UserBase.h` | 现有接口；本地与TCP用户对象 |
| 组件通用命令 | `sdk/include/MVP_CCommandList.h` | 现有22个已知组件子命令及23个通讯命令号 |
| 数据/图像/事件结构 | `sdk/include/MVP_Common.h`、`MVP_CCommandList.h` | 原包结构声明，保持原有打包区间 |
| 链接入口 | `sdk/lib/win64/MVP_BaseLib.lib` | 原包Release导入库，不是内核源码 |
| 实现参考 | `sdk/runtime_reference/win64/MVP_BaseLib.dll`、`MVP_Console.exe` | 原包二进制副本，不构成完整独立运行发行包 |
| 统一包含头 | 根目录 `MVP_Backend_Interfaces.hpp` | 仅把现有头文件集中包含；没有新增导出或执行逻辑 |
| 机器可读合同 | `backend/MVP_Backend_Interfaces.json` | 从源码和导出表整理，含证据与未知项 |
| WebApi片段 | `backend/WebAPI_Observed.json` | 当前能确认的HTTP片段，**不是完整OpenAPI规范** |
| 插件入口和二进制符号 | `backend/Plugin_Exports_and_Imports.json` | 从21个插件提取，不代表所有符号都适合直接调用 |
| TCC脚本扩展ABI | `reference/scripts/mvp.h`、`com_fun.h` | 宿主注册的脚本函数；不是通用外部DLL裸函数 |

## 2. 主SDK完整声明

直接以 `sdk/include/UI_Interface.h` 为编译依据。本节为了方便阅读，把其中的28个声明按原顺序列出；完整宏、依赖、默认参数和结构都保存在头文件中。

```cpp
bool MVP_GetLocalFlag();
bool MVP_Initial(bool bLocal, char *pcServerIP = NULL, bool bParaTruingMode = false);
void MVP_Clear(void);
void MVP_RegiseterEventCallback(FUN_ON_REPORT FunOnReport,void *User_Data);
bool MVP_InitialLicence(char* pcFilePath = NULL, void* pCallBakcFun = NULL);
MSG_HEAD *MVP_GetComponentTree();
MSG_HEAD *MVP_GetComponentAttrInfo(char *szComponentName,int iFilter = ATTR_FILTER_ALL);
MSG_HEAD *MVP_GetComponentSlotInfo(char *szComponentName);
PROC_IMAGE_RESULT *MVP_GetProcImageResult(char *szComponentName);
bool MVP_SetAttributeVal(char *szComName,char *szAttrName,char *AttrVal);
bool MVP_SetAttributeLink(char *szComName,char *szAttrName,char *szFullLinkAttrName);
bool MVP_ModifyStrList(char *szComName,char *szAttrName,int OpCode,char *Item,int index=-1);
MSG_HEAD *MVP_GetAttrInfo(char *szComponentName,char *szAttrName);
char *MVP_GetAttrVal(char *szComponentName,char *szAttrName);
char *MVP_GetAttrRealVal(char *szComponentName,char *szAttrName);
char *MVP_GetAttributeLink(char *szComponentName,char *szAttrName);
char *MVP_AddNewComponent(char *szFactroyName,char *szNewComName);
bool MVP_DelComponent(char *szComponentName);
char *MVP_GetInspectorByImageObj(char *szImageObjName);
char *MVP_ComponentCommand(char *szComName,int CommandID,void *pInData,int InDataSize,int *pOutDataSize = NULL);
bool MVP_QryComponentByLibName(char *szLibName);
HANDLE MVP_RegistEvent(HWND hWnd,DWORD MajorEventID,char *szComponentName);
bool MVP_UnRegistEvent(HANDLE hEvent);
void MVP_RegistInfoWnd(HWND hWnd);
void MVP_RegistWorkInfoCallBack(FUN_ON_WORKINFO FunOnWorkInfo,void *UserData);
void UI_Printf(unsigned int iLevel,const char *fmt, ...);
void UI_Printf(const char *fmt, ...);
void UI_PrintLines(unsigned int iLevel,char *MsgLines);
```

所有这些主SDK声明均在所给 `MVP_BaseLib.dll` 中匹配到导出。重载函数按完整C++签名区分。存在导出不等于本次已做Windows运行验收。

## 3. C++用户对象完整方法声明

`CUI_UserBase` 提供了21个非构造/析构的方法声明，包括3个纯虚方法。不能只按方法名用裸C名称查找；纯虚函数通过具体对象的虚表调用。

```cpp
virtual USER_TYPE GetUserType(void) = 0;
virtual MSG_HEAD *DoMVPCommand(MSG_HEAD *pInputMsg) = 0;
virtual void RegiseterReportCallback(FUN_ON_REPORT FunOnReport,void *User_Data) = 0;
MSG_HEAD *GetComponentTree(void);
MSG_HEAD *GetComponentAttrInfo(char *szComponentName,int iFilter);
bool SetAttributeVal(char *szComName,char *szAttrName,char *AttrVal);
bool SetAttributeLink(char *szComName,char *szAttrName,char *szFullLinkAttrName);
bool ModifyStrList(char *szComName,char *szAttrName,int OpCode,char *Item,int index);
MSG_HEAD *GetAttrInfo(char *szComponentName,char *szAttrName);
char *GetAttrVal(char *szComponentName,char *szAttrName);
char *GetAttrRealVal(char *szComponentName,char *szAttrName);
char *GetInspectorByImageObj(char *szImageObjName);
char *GetAttributeLink(char *szComponentName,char *szAttrName);
char *AddNewComponent(char *szFactroyName,char *szNewComName);
bool DelComponent(char *szComponentName);
MSG_HEAD *GetComponentSlotInfo(char *szComponentName);
bool MVP_QryComponentByLibName(char *szLibName);
char *ComponentCommand(char *szComName,int CommandID,void *pInData,int InDataSize,int *pOutDataSize);
PROC_IMAGE_RESULT *GetProcImageResult(char *szComponentName);
static CUI_UserBase *CreateUser(USER_TYPE UserType,const char *szAddr);
static void CloseUser(CUI_UserBase *pUser);
```

头文件注释曾提到 `UI_User.h`，本包实际提供的相关类声明文件名是 `UI_UserBase.h`。应以存在的文件和实际类型为准。

## 4. 常用调用表达

以下片段说明实际接口的调用方式，不是可独立编译的完整程序。前提是客户端已按选定本地/远端模式连接正确内核并加载工程；复制返回缓冲区时机见第7节。

```cpp
// 读取运行状态：返回依然是字符串表达。
char manager[] = "组件管理器";
char statusAttr[] = "工作状态";
char* state = MVP_GetAttrRealVal(manager, statusAttr);
// 在执行下一次MVP调用之前复制state。

// 启动或停止工程：原接口使用char*，这里使用可写字符数组。
char runAttr[] = "启停开关";
char start[] = "true";
bool accepted = MVP_SetAttributeVal(manager, runAttr, start);
// accepted不是“整套相机和算法已经完成启动”的保证；仍需查询状态。
```

代码中的中文应按实际MVP边界使用GBK字节。不要把“代码文件使用UTF-8保存”误当成“运行时char*自动变成GBK”。原包编译头文件保留原始编码，方便与原工程使用同一套字符集设置。

读取图像：

```cpp
char inspector[] = "<实际检测器实例名>";
int outBytes = 0;
char* image = MVP_ComponentCommand(
    inspector, ISP_GETCURRENTIMAGE, nullptr, 0, &outBytes);
// 按ATTR_IMAGE_DATA及实际outBytes检查并复制，不使用strlen(image)。
```

`ISP_GETCURRENTIMAGE=304`；算法输出图像用 `IPO_GETOUTPUTIMAGE=305`。显示用图形/文字/图像结果另有 `MVP_GetProcImageResult`，该结构包含进程内指针，不能原样跨进程传递。

## 5. 组件子命令、元数据与动态发现

完整22项、输入输出证据见 `backend/MVP_Backend_Interfaces.json` 和 `docs/02_Original_API_Reference.md`。常用命令如下：

| ID | 常量 | 输入/输出概述 |
|---|---|---|
| 100 | MVP_EXPROPSET | 属性元设置：显示、只读、工程/牌号保存等 |
| 101 | MVP_SETMEMATTR | 写内存属性；模板以ATTR_MEM_DATA包装ATTR_IMAGE_DATA及像素/mask |
| 102 | MVP_GETMEMATTR | 读内存属性；对图像属性返回图像结构 |
| 200 | COMMANAGER_GETALLCOM | 可选组件库列表；不是全部运行实例的同义词 |
| 202 | COMMANAGER_GETALLTAG | 牌号列表 |
| 203 | COMMANAGER_DELETETAG | 删除牌号 |
| 204 | COMMANAGER_GETFILELIST | 文件列表 |
| 205 | COMMANAGER_GETIMGFILEDATA | 读取图像文件为图像结构 |
| 206/207 | COMMANAGER_READFILE / WRITEFILE | 读/写文件 |
| 208 | COMMANAGER_DELETEFILE | 删除文件 |
| 209 | COMMANAGER_GETPATHINFO | 连续的应用、工程、牌号路径字符串 |
| 210 | COMMANAGER_BATCHSETATTR | 批量属性表达式；语法和错误语义尚缺完整合同 |
| 300/301 | IOD_GETXMLDATA / SETXMLDATA | 读取/设置IO或通讯规则XML |
| 302/303 | PCP_GETCOMLIST / GETATTRLIST | PCP组件/属性查询 |
| 304/305 | ISP_GETCURRENTIMAGE / IPO_GETOUTPUTIMAGE | 检测器当前图像/算法输出图像 |
| 400/401 | PRE_PROC_GET_CONTOUR / GET_CONTOUR_REGION | 轮廓相关；400仅见声明，401调用长度存在疑点，待验证 |

算法参数通常不需要逐一增加C++函数。运行时获取组件树、参数元数据，再使用通用读写接口，就能访问现有参数。当前未找到统一的“枚举插件所有私有子命令”API，因此不能承诺补齐源码中未出现的全部私有命令。

`backend/MVP_CommandIds.py` 只导出从C++枚举整理的整数常量，不包含后端实现。它纠正了原 `MVP_Base.py` 中删除牌号编号和tuple写法的问题，但不替代原脚本模块。

## 6. WebApi已有后端接口

SDK函数就是后端接口，不要求先包成HTTP。WebApi是可选访问入口；它是否够用要与SDK分别验证。

| 生产JS相对路径 | 方法 | 请求示例 | 已观察响应 |
|---|---|---|---|
| get-components-list | POST | `{"uiLevel":0}` | compNames |
| get-component-info | POST | `{"compName":"实例名","uiLevel":0}` | compDescribe、attrNames、attrVals、attrTypes、attrRanges |
| get-attributes | POST | `{"attrNames":["组件.属性"]}` | attrVals |
| set-attributes | POST | `{"attrNames":["组件.属性"],"attrVals":["值"]}` | 成功/失败schema未完整确认 |

DLL路由字符串包含 `mvp/` 前缀，并另见 `mvp/get-component-image`。绝对挂载路径、端口、认证、图像请求方法和schema未完整确认，所以不把它们伪装成可直接运行的curl示例。

Swagger页和DLL都引用 `/api-docs/oas-3.0.0.json`。静态归档没有该JSON；它可能由运行中的服务生成。获取实际描述后，才能补齐HTTP合同。没有发现完整HTTP层工程创建、组件增删、槽位连接和任意payload订阅的调用证据。

## 7. 调用者需要遵守的约定

1. **共享缓冲区**：返回的字符串/消息在下次MVP调用时可能覆盖。先按长度深拷贝，再调用下一个MVP函数；不要释放内核共享返回指针。
2. **二进制长度**：组件命令用真实字节长度；二进制结果不使用strlen。
3. **结构布局**：使用原头文件。不要对全部结构强行pack(1)，也不要把指针字段当网络地址。
4. **异步完成**：写属性返回true不等于完成启动/检测/保存。需要按具体动作读取状态、事件和结果确认。
5. **图像语义**：确认像素格式、尺寸、行对齐、RGB/BGR、mask、模板中心及深度格式。可读图像不代表任意文件路径就是合法模板输入。
6. **跨命令状态**：连续CLI命令应明确连接同一个实际内核/工程。单独创建另一份本地内核，不会自动控制原来GUI中的工程。
7. **C++符号**：主SDK为MSVC C++修饰导出。导入库或匹配ABI的绑定负责链接；不能假设GetProcAddress("MVP_Initial")能找到裸名称。
8. **调用证据等级**：头文件声明、二进制导出、生产调用和真实运行成功是不同层次。最终验收需要真实内核执行。

## 8. SDK交付范围

本包提供原始SDK头文件、匹配归档版本的Release导入库和两个后端参考二进制，便于识别准确接口版本。它没有重复打包所有相机/算法插件及其依赖，不是完整安装程序。你本机已有可运行软件，可优先使用那套一致的DLL与插件完成验证。

`backend/MVP_BaseLib_Exports.json`保留全部835个命名导出；其中包括构造、析构、私有成员、数据符号和内部类方法，不能将835理解为835个对外支持的业务动作。`MVP_ImgProcLib.dll`的部分符号也可在参考PE清单查看，但本包缺失其对应算法库源项目/完整调用头文件时，不据反修饰名称自行发明调用声明。


---

# 本机验证：插件调用、取图与数据流

前提：用户本机现有MVP可正常运行。此处不重复安装/依赖排查，只验证调用能力。当前只用MVP，不把QApp业务纳入首轮。

## 1. 验证目标与范围

目标不是通过有限测试发现所有隐藏接口，而是确认你需要的每个功能都能由现有接口驱动，并取得可信的完成结果。首轮选择一个熟悉的算法插件和一个图像发送槽位。

每个项目记录：工程副本、DLL/插件版本、输入、调用目标、参数、输入字节数、返回值/长度、输出、耗时、完成判据、是否与GUI一致。`verification/Acceptance_Checklist.csv`已经列出待验证项，可填写状态与证据位置。

## 2. 插件调用的验证

| 步骤 | 动作 | 验收 |
|---|---|---|
| 1 | 读取当前工程、组件树、参数元数据 | 与本机GUI展示的工程/组件对应 |
| 2 | 对一个参数通过API写入，再读回 | API读值、GUI显示、实际生效值一致 |
| 3 | 同图同参分别执行GUI和API流程 | OK/NG、分数、位置等结果一致；预先指定浮点容差 |
| 4 | 用304读取检测器图像、305读取算法输出 | 尺寸、内容和输出用途正确 |
| 5 | 用102读取模板、101写回、再次102读取 | 中心、像素、mask和参数保持；检测行为符合预期 |
| 6 | 通过API保存、关闭、重新加载 | 参数、模板、算法顺序与槽位连接保持 |
| 7 | 从空工程重建同一检测链 | 与工作工程的输入输出行为一致 |

文件输入已有生产调用：设置目标检测器的 `载入图像文件` 属性，值为内核能访问的路径。载入动作是否立即重算以及怎样识别完成，需要按实际版本确认。

某个GUI动作无法通过已知属性/命令完成时，再定位该动作的源码，记录MVP_SetAttributeVal或MVP_ComponentCommand的真实参数并重放。不要遍历未知命令号猜功能；空返回也可能是合法的无数据回应。

## 3. 相机抓图验证

源码的相机基类具有 `SnapShot()`、触发模式、软件触发接收槽位、图像输出槽位、帧数和FIFO等字段。它们证明内部采集模型存在。

但 `SnapShot()` 是纯虚成员，不是已确认的独立外部C函数。外部CLI先查询实际相机组件的参数和槽位，使用该驱动公开的采集动作或触发输入，再从下游检测器读取实际图像。测试要能区分“旧图又被读了一次”和“本次确实采到了新图”。

一次验收至少记录：触发次数、可识别图像/采集编号、完成事件/状态、成功取图数和超时数。多次触发时不要只按GUI刷新次数计算。

## 4. 数据流三个层面

| 层面 | 已有基础 | 当前结论 |
|---|---|---|
| 连接拓扑 | 组件/槽位枚举，接收槽位列表，属性引用 | 已有可调用入口 |
| 中间结果观察 | 输出属性、图像、PROC_IMAGE_RESULT、完成通知 | 已有入口；按需读取会覆盖/遗漏历史中间值 |
| 每条流经槽位的数据包 | 内部数据块、收发槽位、接收回调 | 未确认统一外部订阅API；可验证新增接收者路径 |

检测器内部算法通常通过对象列表、执行顺序和属性引用组织，不应强行当成每个算法都有独立数据槽位。

## 5. 先验证已有事件回调能带出什么

注册 `MVP_RegiseterEventCallback`，产生可识别的输入和输出，记录原始消息类型、主/次事件ID、组件名、数据长度和副本内容。已知有图像刷新、属性变化和检测完成等事件。

只有当回调稳定提供所测槽位的每个payload，并且具备来源、长度和足够关联信息，才证明该测试范围内存在相应外部订阅能力。即使观察到完整数据，也需要继续区分事件类型、组件类型和实际工作频率；不能直接推广到所有槽位。

如果只收到完成通知，不应据此判断软件没有内部数据流，而应记录为“完成事件可用，通用逐包外部订阅尚未证实”。

## 6. 验证发送槽位的多接收者机制

`CMVP_SendSlot`声明了接收者列表和SendToAllRecvSlot；TCC脚本API又有ADD_RECV_SLOT、OnRecvData、GET_MVPDATA_INFO，包内有demo_com.c实例。

验证方法：在工程副本中保留原接收者，给同一发送槽新增一个测试接收者，记录接收到的编号、长度、内容摘要和时间。测试接收者不修改共享payload；异步保留内容前先复制，并按宿主约定处理引用释放。

**这属于小型验证组件/转发包装，不是已经存在的统一外部订阅接口。** 本交付没有实现该组件，也没有把它标成已验证成功。

| 测试 | 预期记录 |
|---|---|
| 低速发送100条唯一编号数据 | 发送/接收计数、丢失、重复、乱序、内容是否改变 |
| 提高到实际工作频率 | 吞吐、延迟、积压、FIFO行为、是否允许丢帧 |
| 发送可逐帧识别的测试图像 | 实际payload与输入逐帧匹配 |
| 接入测试接收者前后比较 | 原业务的结果、吞吐和耗时是否发生不可接受变化 |

给测试接收者分配的本地到达序号，只能表示“收到的第几条”；它不自动证明发送端没有漏包。验证丢包必须有发送端唯一标记或其他可信关联依据。任意内存块可以计算内容摘要，触发空包和相同内容重复包则不能仅靠摘要完成一一关联。

## 7. 结果如何影响CLI范围

| 结果 | 可以作出的判断 |
|---|---|
| 核心工程链路通过 | 可以按已验证契约封装MVP主要CLI命令 |
| 私有动作可重放且GUI/API一致 | 该动作可纳入接口合同 |
| 原生事件含完整可关联payload | 所测范围内可使用已有上报路径 |
| 新接收者能取得完整payload | 可以复用现有槽位机制扩展监控；仍需实现对外输出 |
| 中间图像/属性可读但每包不可读 | 可以做结果观察和参数验证；逐包监控作为单独缺口保留 |

先完成核心“加载→改参→输入图像→等待完成→取结果/图像→保存重载”的闭环，再扩展插件和数据类型。不应因为全槽位监控尚未确认，就停下主要CLI的验证。


---

# CLI-Anything 的适用范围与使用约束

## 1. 判断

适合用CLI-Anything推进MVP的CLI开发。它提供供coding agent执行的源码分析、GUI动作与后端调用映射、命令设计、结构化输出及测试流程。MVP已有工程编辑器调用源码、SDK头文件、二进制实现、演示工程和本次接口清单，适合把这些资料作为生成输入。

这里“适配后端”指封装已有SDK调用：把命令参数转换成函数参数，把返回结果转换成可读取输出。不要求重新实现内核、算法或相机驱动，也不要求先搭一套新的Web服务。

## 2. MVP需要的具体约束

| 方面 | 对本工程的约束 |
|---|---|
| 真实后端 | 所有执行和验收调用实际MVP及插件；QAppSimulator/MVPScriptTest中的mock不算成功依据 |
| 工程数据 | 工程修改优先走SDK属性、列表和保存动作；不要照搬通用流程直接重写MVP XML |
| 原生调用 | 处理MSVC C++导出、GBK、指针和变长二进制、共享返回缓冲区 |
| 状态 | 明确连续命令连接哪个运行内核及工程，不用本地JSON假装相机/检测器运行状态 |
| 接口发现 | 参数/槽位优先运行时枚举；不凭GUI标签或符号名猜完整私有命令 |
| 输出 | 数值结果可以结构化；图像应保存真实副本并输出文件信息，不能把指针值当图像数据 |
| 范围 | 首轮只做MVP核心闭环；QApp和全槽位逐包监控后续按需求补齐 |
| 验收 | 同图同参GUI/API对照，模板往返，保存重载，实际图像与结果验证 |

CLI-Anything官方方法包含直接操作项目文件等通用建议；对MVP应依据已发现的属性回调和校验机制调整。它不能自动生成真实存在但资料缺失的插件调用合同，未知项必须明确标记。

## 3. 当前阶段的执行顺序

先做接口探针，验证当前工程连接、参数读写、图像输入、完成判断、结果和图像读取、保存重载。通过后，把这些已经验证的调用做成CLI命令，再扩大到从空工程搭建及更多插件。

CLI-Anything是可采用的开发流程，不是当前必须另开的一条研究方向。不要先引入多agent系统、全GUI自动分析、全槽位监控或新的通信架构来阻塞这个最小验证。

## 4. 官方来源

核对日期：2026-11-27。这里记录本次会话已查阅的来源，不保证今后上游文件不变化。

- 项目主页：https://github.com/HKUDS/CLI-Anything
- 官方方法说明：https://github.com/HKUDS/CLI-Anything/blob/main/cli-anything-plugin/HARNESS.md

官方说明强调复用真实软件、真实后端端到端测试，以及可用源码和迭代完善对覆盖质量的影响。本交付没有安装或运行CLI-Anything，也没有把生成流程的存在当作MVP CLI已经完成。

---
