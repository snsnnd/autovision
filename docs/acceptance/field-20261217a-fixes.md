# 第一轮修复复测：Native 18066、Console 和目录隔离

本轮沿用[首轮](field-20261217a.md)隔离副本。真实相机、串口、Hub 部署暂缓。以下记录不并入首轮 1115 次调用的统计。

## StartProject

**后续专项结论：图形宿主与 Console 均可通过完整 XML 文件名冷启动。** 在当前 2701 隔离副本中，图形宿主改走该路径后显式 native 验收和采样通过。未定位原对话框路径的内部阻塞点，不把之前全部超时归因于后缀。

1. 保持原 bridge、`MVPServerIP=local`、`AutoRun=false`，直接拉起 MVPlatform，不走 CLI 文件对话框。`FieldGray.xml` 加载 BasePackage、PowerCV、TCCScript、WebApi；HTTP 验收 7 个组件，原生探针读取到库和树。换成 `FieldGray` 后 18066 协议仍通，但库、工厂、组件均空，8090 未监听。日志 `.state/field/20261217a/startcheckA.txt`。
2. 编译新版 bridge 后，通过 CLI 启动并显式 `--transport native` 验收，结果见下表。DLL 路径与指定副本一致，文件版本 `2.5.2701.0`。颜色统计工具 `catalog` 与 `attrs` 各 21 项，`links` 返回 0 项；未覆盖非空链接。另验证不可编码的参数在连接前返回 `GBK_ENCODING_ERROR`。日志 `bridgeB.txt`，明细 `evidence/*-BR-*.json`。

| 宿主 | 工程 | `host verify` | 虚拟相机采样 |
|---|---|---|---|
| MVPlatform | NativeOnly.xml（无 WebApi 组件） | 通过，2 个组件 | 无相机 |
| MVPlatform | FieldGray.xml | 通过，7 个组件 | 4/4 帧 |
| MVP_Console | FieldGray.xml | 通过，7 个组件 | 4/4 帧 |

3. 用 `dist/mvp_bridge/mvp_bridge.exe`（SHA-256 前缀 `29811f7a3da85047`）从普通终端 `host start --project FieldGray --run --transport native --elevate`，返回 `load_method=StartProject`。非提权客户端原生验收 7 个组件、采样 4/4，`doctor` 返回 `native_online=true`、`runtime_dll_matches=true`。宿主正常关闭，`forced=false`。本地证据 `evidence/C098-Final-1351f0cc3.json`、`C089-Final-ae0f9da26.json`、`C111-Final-54c53b756.json`、`C001-Final-429df8b58.json`、`C099-Final-1438f2d89.json`。

## 早期对照（优化前）

`bin_win64` 这套内核可用。图形宿主接入超时与 Console 空树是两个现象。在同一套 DLL 下，Console 使用完整 XML 文件名能原生加载、验收并连续采样；图形宿主虽监听端口，但本次测试的协议调用未按时返回。不能仅凭版本、TCP 连通、工程名称或工作状态判定成功。

### 对照条件

- 主目录只读作基准。核对副本与源文件的字节：`MVP_BaseLib.dll` 2.5.2701.0（SHA-256 前缀 `74DB2B938B839D0C`）、`MVPlatform.exe` 2.5.2701.2701、`MVP_Console.exe` 2.4.2681.2681、BasePackage 和 PowerCV 相同。WebApi.dll 仅在副本补齐。另建无 WebApi 组件的 NativeOnly 工程做对照。
- 对比仓库和同级 `ns` 目录各自的 `dist/mvp_bridge/mvp_bridge.exe`，同一 `cwd`、DLL 搜索路径，分别运行 `probe --connect 127.0.0.1`。这是对现有二进制的实测；源码对比不代表已验证构建可重现性。

| 条件 | harness bridge | ns bridge | 业务判定 |
|---|---|---|---|
| Console，`StartProject=FieldGray` | 346 ms | 382 ms | 探针能返回，库和组件为空，工程未成功加载 |
| Console，`StartProject=FieldGray.xml` | 340 ms | 356 ms | 两者均返回库及树；CLI 核实 7 个实例、3 个画布组件，发送帧数可读 |
| 图形宿主，FieldGray | probe、tree 各 12 秒超时 | probe、tree 各 12 秒超时 | TCP 已连接；HTTP 能读工程和库列表。单纯将 1.2 秒调到 12 秒没有解决 |
| 图形宿主，NativeOnly | get、probe、attrs 各 3 秒超时 | 未测 | 不足以归因于 WebApi 组件。未确认图形宿主内部阻塞点 |

### 两套 bridge 有什么区别

| 比较项 | `harness/tools/native_bridge` | `ns/tools/native_bridge` |
|---|---|---|
| 源码组织 | `mvp_bridge.cpp`，约 2727 行 | 入口约 584 行，另有 `bridge_json.hpp`、`bridge_protocol.hpp`、`tests/` |
| 工作模式 | TCP 连接、本地无头 `--local`、常驻 `serve` 会话 | 仅显式本机回环连接，入口拒绝非回环目标 |
| 属性与结构 | `attrs`、`tree`、槽位、读写、图像、事件、脚本、工程保存、算法评估 | `probe/tree/catalog/links/get/set`，旧 `attrs` 明确拒绝；`catalog` 读取元数据，`links` 单独查链接，提供工厂绑定 |
| 探针证据 | `tree_ok`、树和能力集、许可检查状态 | 另含协议版本、bridge 版本、位数、实际运行时 DLL 路径和版本；本次返回协议 2、`ns-mvp-bridge-2.1.0` |
| 写入约束 | 支持批量、链接等操作；在线校验由 CLI 独立 get | 单次一个 `KEY=VALUE`，严格检查 GBK 转换，SDK 返回 false 时 `WRITE_UNCONFIRMED` |

**不能直接互换 EXE。** 当前 CLI 依赖 `attrs`、`serve`、无头评估和采图等接口。两者都用 `MVP_Initial(false, …)` 和 `MVP_GetComponentTree()`；相同环境下换桥未消除图形宿主超时。若后续统一接口，优先补齐 DLL 身份和能力协商，保留现有会话与无头能力。

## 修复验证

Windows 全量回归：`python -m unittest discover -s tests -v`，1214 项全部通过，耗时 202.872 秒。日志：`.state/field/20261217a/unit-fix.log`。图形宿主的真实协议超时仍以现场对照结果为准。

| 项目 | 实测 |
|---|---|
| C157 | 测试进程环境指向不存在的根，daemon 绑定隔离副本。普通 `daemon exec` 和带 `--` 的形式都读到副本；内层显式指定其他隔离目录能切换。后台任务结束后确认 daemon 退出 |
| C175 | 新状态目录仅执行一次 `project info`，默认列表和 `--op project.info` 均返回 1；回归用例额外核查信封 `operation` 和不匹配过滤 |
| C122/C123 | 索引 21 正确显示“以太网 2”，索引 23、7、12 的中文名可读。`nic-set` 仅做预览，命中索引 21 |
| C098/C089/C111 | 从错误的无后缀配置开始，`host start --target console --project FieldGray --run --transport native` 自动写为 `FieldGray.xml`；`host verify` 通过，`attr sample` 4/4 帧，`doctor --native-probe` 返回 `native_online=true` |
| C090 | 端口不可达与 bridge 协议超时分开报告；`auto` 仅当同一宿主有验证过的 HTTP 回退时短暂避免重复超时。显式 native 保持严格模式。图形宿主原生协议超时仍待定位 |

本地复核入口：`.state/field/20261217a/evidence/` 中的 `C098-N-441f27d40.json`（启动）、`C089-N-678cdf648.json`（原生验收）、`C111-N-edbc4462c.json`（采样）、`C001-N-1448a0764.json`（协议探针）、`C175-N-52b0a621f.json`（筛选）、`C157-N-0f9cb6273.json`（RPC）、`C123-preview-23562fff6.json`（网卡预览）。这些文件不提交。

额外观察：运行中的 Console 在 `native-stop` 后尝试 `native-open NativeOnly.xml` 返回 `MVP_SET_ATTRIBUTE_FAILED`，随后端口不可达；写入结果 `Unknown`。本轮验证的是**冷启动加载**，不将其等同于运行时热切换成功。
