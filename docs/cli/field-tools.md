# CLI 现场部署自检工具：`cam` 与 `comm`

Windows PowerShell 网卡枚举显式使用 UTF-8 输出。`cam nic-list` 的 `interface` 保留中文及空格，可原样带引号传给 `cam nic-set` 做预览；对照 `previous` 中的 `index` 确认目标。

## 1. 职责与入口

提供两条与工程现场部署直接相关、独立可用的轻量工具链：

- **`cam`**（`vision_cli/domains/cam.py` + `vision_cli/mvs_client.py`）：Windows 网卡静态 IPv4 配置、海康 MVS `MvCameraControl.dll` GigE 相机广播发现、跨网段临时协商抓图认机位、永久静态 IPv4 + `DeviceUserID` 重命名，以及按需写回工程 XML `<选择相机设备>`。
- **`comm`**（`vision_cli/domains/comm.py`）：零外部依赖的 Win32 串口枚举/占用检测/收发测试，以及 TCP Client / Server 握手收发自检。

## 2. `cam`：网卡静态 IPv4 与 MVS GigE 相机工具

```powershell
# 1. 查看工控机 IPv4 网卡与网段
python -m vision_cli cam nic-list --json

# 2. 预览/设置网卡静态 IPv4（修改系统网卡时自动按需 UAC 提权）
python -m vision_cli cam nic-set "以太网" 192.168.1.10 --mask 255.255.255.0 --apply --json

# 3. 广播扫描全部 MVS GigE 相机（跨网段也可扫出 MAC/当前IP/SN/自定义名）
python -m vision_cli cam scan --json

# 4. 对在线相机抓 1 张预览图认机位（跨网段时自动临时下发同网段 IP 抓图，不改相机永久静态设置）
python -m vision_cli cam preview --json

# 5. 一键配静态 IPv4 + 重命名（默认如已按原工程名称命名可不改 XML；可选 --bind-project 写回 XML）
python -m vision_cli cam configure --serial 00DA5924042 --ip 192.168.1.21 --name CamTop --apply --json
python -m vision_cli cam configure --mac AA:BB:CC:DD:EE:FF --ip 192.168.1.21 --name CamTop --bind-project demo --comp "通用相机组件-3" --apply --json
# 参数兼容性：--apply 默认自动裁剪不支持行；可保留 / 严格阻断 / 强制重探
python -m vision_cli cam configure --serial 00DA5924042 --ip 192.168.1.21 --name CamTop --keep-unsupported-para --apply --json
python -m vision_cli cam configure --serial 00DA5924042 --name CamTop --para-strict --apply --json
python -m vision_cli cam configure --serial 00DA5924042 --name CamTop --no-cache --apply --json

# 6. 原生内核相机运行态状态 & 触发/曝光配置安全快照备份/恢复
python -m vision_cli cam native-status --json
python -m vision_cli cam trigger-save "海康相机设备-1" --name pre_tune --json
python -m vision_cli cam trigger-restore trig_pre_tune_20261207_100000 --apply --json

# 7. 逐项探测参数描述文件 NodeName 是否被当前相机支持（默认只读）
python -m vision_cli cam para-check --serial 00DA5924042 --para-file DahuaPara.xml --json
# 预览将删除的不支持行；确认后原子重写并自动备份
python -m vision_cli cam para-check --serial 00DA5924042 --para-file DahuaPara.xml --prune --json
python -m vision_cli cam para-check --serial 00DA5924042 --para-file DahuaPara.xml --prune --apply --json
```

### `cam para-check`：参数描述文件兼容性探测

`--serial` / `--mac` / `--index` 三选一指定相机；`--para-file` 指向 `HikPara.xml`、`DahuaPara.xml` 等参数映射文件。工具通过 MVS SDK 以独占方式打开 GigE 相机，逐个读取各属性元素 `NodeName` 对应的相机节点：

- `supported`：节点可读（附读回值）；
- `unsupported`：相机型号不支持该节点/读取返回错误码；
- `error`：NodeName 缺失、类型未知或 SDK 调用异常；
- `skipped`：`command` 类型节点无读取值，不参与裁剪。

默认完全不修改文件（`effect_tier=previewed`）。`--prune` 仅在预览中列出将删除的行；必须同时传 `--apply` 才会删除 `unsupported` 行，写入前通过 `xml_store.backup_file` 备份、`xml_store.atomic_write_bytes` 原子替换，并复检 UTF-8/BOM 与剩余属性。`--comp` 仅作为输出中的关联组件标签。

探测结果缓存在 `<state_dir>/field_checks/`，key 由 `(相机序列号或 MAC + 参数文件 sha256 + MVS DLL 路径/大小/mtime)` 组成；成功结果 TTL 600s，失败结果仅缓存 60s 且标记 `status=error`，不会把失败当作成功。输出包含 `cached` / `checked_at` / `cache_key`；`--no-cache` 强制重新打开相机并刷新缓存。参数文件被编辑或换相机后 key 自然变化。

兼容旧版 MVS Runtime：探测只依赖节点 getter 与 `CreateHandle/OpenDevice`，不依赖 `MV_CC_Initialize`/`MV_CC_Finalize`/`MV_CC_SaveImageToFileEx`。

### `cam configure`：参数兼容性自动探测与自动裁剪

`cam configure` 在选中目标相机后，用**同一个 MVS SDK 会话**自动探测生效的参数描述文件（显式 `--para-file`；否则 `通用相机组件` 使用运行目录中已存在的 `HikPara.xml`），无需再单独执行 `cam para-check`。预览与 `--apply` 结果都包含：

```text
para_compatibility   # status / counts / attributes / unsupported / cached / checked_at / cache_key / warnings / error
para_pruned[]        # 本次实际删除的不支持属性
para_skipped[]       # 未删除的不支持属性（预览、保留、或没有匹配到独立行）
```

策略：

- `--apply` 默认对 `unsupported` 行执行原子裁剪并备份（复用 `xml_store.backup_file` + `atomic_write_bytes`，保留 UTF-8/BOM）；
- `--keep-unsupported-para`：保留文件不动，仅返回 `para_skipped` 与 warnings；
- `--para-strict`：只要存在 `unsupported`，在写入相机 IP/名称或工程 XML **之前**直接失败；
- 兼容性探测是 advisory：相机被 MVS/MVP 占用、文件无法解析或 SDK 打开失败时，记录 `para_compatibility.error` 与 warning，但 IP/名称/XML 配置继续执行；
- `--no-cache`：忽略 `field_checks` 缓存，强制重新打开相机。

关键边界：

- `cam nic-set`、`cam configure` 与 `cam trigger-restore` 默认只预览，必须传 `--apply` 才会修改系统网卡、相机设备、运行态或工程 XML；
- `cam configure --bind-project` 写入工程 XML 时，经过 `ProjectDocument` 持有进程检查、自动备份与 `VerifyFileLen` 严格校验；若 `通用相机组件` 的 `参数描述文件` 为空且运行目录存在 `HikPara.xml`，会自动填充 `HikPara.xml`。

## 3. `comm`：串口与 TCP 连通性自检

```powershell
# 1. 列出本机所有 COM 口及独占可用状态（识别端口是否被 MVS/串口助手占用）
python -m vision_cli comm serial-list --json

# 2. 测试串口打开与可选发收测试（短接 TX-RX 可测回环；接真下位机可传探测帧或 --expect）
python -m vision_cli comm serial-test COM8 --baud 9600 --send "01 03 00 00 00 01" --hex --json

# 3. TCP 客户端握手与发收探测
python -m vision_cli comm tcp-test 192.168.1.50 502 --send "PING" --expect "PONG" --json

# 4. 临时 TCP 服务端监听探测（在启动 MVPlatform 前验证外部 PLC/机械手能否连入本机）
python -m vision_cli comm tcp-listen 6000 --timeout 15 --reply "OK" --json

# 5. native 内核通讯/IO 命令（需要运行中的 18066 宿主）
python -m vision_cli comm platform-list --comp "TCP客户端通讯组件-1" --json
python -m vision_cli comm platform-attrs --comp "TCP客户端通讯组件-1" --platform "PLC1" --json
python -m vision_cli comm image-device-status --comp "图像检测器-1" --json
python -m vision_cli comm xml-data --comp "PCP平台接口组件-1" --json
python -m vision_cli comm xml-set --comp "PCP平台接口组件-1" --xml-file rule.xml --apply --json
```

native 命令映射（ABI 已在本地 DLL/源码确认）：

```text
platform-list       -> PCP_GETCOMLIST(302)      分号分隔平台名
platform-attrs      -> PCP_GETATTRLIST(303)     选中平台 -> 分号分隔属性名
image-device-status -> CHECKIMGDEVICESTATUS(201) int32 0/1
xml-data            -> IOD_GETXMLDATA(300)
xml-set             -> IOD_SETXMLDATA(301)      默认预览；--apply 后再次 300 读回比对
```

## 4. 依赖、耦合与测试

- `cam` 依赖 Windows PowerShell (`Get-NetIPAddress` / `netsh`) 与海康 MVS Runtime `MvCameraControl.dll`（可通过环境变量 `VISION_MVS_DLL` 覆盖）；
- MVS 兼容性：旧版 Runtime（如 MVS 2020）不导出 `MV_CC_Initialize`/`MV_CC_Finalize`/`MV_CC_SaveImageToFileEx`。`cam scan`/`cam configure` 在缺少前两者时正常跳过初始化；`cam preview` 需要 `MV_CC_SaveImageToFileEx`，旧 Runtime 会返回明确的“请升级 MVS Runtime”错误而不是 `AttributeError`；
- `comm` 仅依赖 Python 标准库 `socket` 与 Win32 `kernel32`/`winreg`（无需 `pyserial`）；
- 耦合等级：C0–C4（纯工具不依赖外部封装；只读命令 `cam nic-list`、`cam scan`、`comm serial-list` 无副作用，配置/发包命令显式受 `--apply` 与持有进程保护）。
- 现场已知问题（大华 A5501MG20）：`DahuaPara.xml` 将 `相机去抖` 映射到 `LineDebouncerTimeAbs`，该型号读取会抛异常并导致 `通用相机组件` “启动失败”。删除该行映射后相机可正常连续采集；换机型时应按相机实际支持的 Node 精简参数映射。`cam configure --apply` 现在会自动探测并默认裁剪不支持行；也可用 `cam para-check --prune --apply` 单独处理。另：MVS 客户端（`MVS.exe`）会独占 GigE 相机，MVP 连接前需关闭，否则日志报 `连接设备失败…设备已经被打开`。
- 测试：`tests/test_script_domain.py`（涵盖 MVS 结构体尺寸与 Mock/Stub、NIC/XML 绑定预览与写入、TCP 真实回环与串口错误/参数验证）；`tests/test_project_camera_scaffold.py`（相机脚手架、`cam configure` 自动参数探测/裁剪/缓存/TTL/`--no-cache`/busy/strict，以及 `project validate --strict-para` 多相机检查）。

## 5. 扩展点

- 后续 4 圆环标定纸（`100x100mm`）半自动标定工具可直接调用 `cam preview` 抓图与 `ProjectDocument.set_component_prop` 写入 `<映射点对列表>`。
