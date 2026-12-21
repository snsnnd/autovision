# CLI 在线运行时：`attr` 与 `snap`

`attr sample` 汇总与调参评分识别带单个末尾分号的标量（如 `40.9;`），保留逐帧原文，不将 `1;2;` 解释成标量。整组件检查点跳过元数据标明的输出和只读属性。Native `snap --png` 直接使用已编码 PNG，帧一致性检查仍生效。

执行 Native 桥接前会检查 `mvp_bridge.exe` 对 `MVP_BaseLib.dll` 的导入是否都存在于 Windows 实际会加载的 DLL 导出表中（Windows 加载顺序优先于 `PATH`）。确认不兼容时直接返回 `BRIDGE_START_FAILED` 且 `reason=bridge_incompatible`，不启动进程，避免系统加载器入口点错误；Edge 自动模式不尝试不兼容的 Native，WebApi 正常时保持 WebApi 且不报错。

`vcli-mvp-bridge-2.0.1` 的 `probe` 和 `session-open` 声明协议版本 2 及能力。`catalog <组件>` 只读属性元数据，`links <组件>` 只返回标有链接的属性及目标，`attrs <组件>` 仍返回实时值。`links` 超时诊断区分属性目录 `attribute_catalog` 与链接目标 `link_target`。CLI 严格写入预检在本版 bridge 声明支持时走 `catalog`，旧版仍走 `attrs`；写入后独立读回。单次 `set` 和常驻 `set` 在发出首项写入前检查整批键值能否编码为 GBK；不可编码时报 `GBK_ENCODING_ERROR`。

## 1. `attr list/info/get/sample`

若 bridge 明确声明 `attrs=false`，读取完整属性时返回 `BRIDGE_CAPABILITY_UNAVAILABLE`；元数据目录不替代实时值。

```powershell
python -m vision_cli attr list --json
python -m vision_cli attr info "图像检测器-3" [--compact] --json
python -m vision_cli attr get "图像检测器-3.是否合格" "组件.未知属性" [--partial] [--compact] --json
python -m vision_cli attr sample [--shm NAME|auto --project P] ["检测器.属性1"] --frames 10 --warmup-frames 2 --save-report report.json --save-csv report.csv --json
# 无 atomic-shm 环时可传同步计数器：--sync-counter "检测结果综合-4.检测总数" --interval 0.1
```

- `attr info --compact`：省略空 `range` 与冗长 `describe`，保留非空枚举 `range` 与当前值/类型；
- `attr info --outputs-only`：仅返回 output 标记属性；native 提供该元数据，HTTP 不提供时直接报错，不猜测；
- `--partial` / `--best-effort`：**只**对明确的 HTTP 404 / 属性缺失执行二分探测；500、超时、连接重置、非法 JSON 一律直接失败，不会被伪装成“属性缺失”。返回 `missing`/`errors`、`probe_count` 与 `transport`，并保留其余有效属性值与 `partial=true`；无名数组必须与请求长度完全一致，有名数组必须无重复、无未请求字段、无错序；
- `attr sample` 优先支持 Win32 SPSC SHM 零竞态数据面：`--shm <name>`（或 `--shm auto --project P` / 传入 `--project P` 自动探活 `atomic-shm` 环）走 `collect_shm_samples()` 免 18066/WebApi 轮询，可省略属性键全量采集，并输出 `synchronization.mode="shm_ring"`、`atomic=true`、`sync_status="exact"` 与 `timestamp_us`/`inspection_id`；未挂载 SHM 时回退 18066/WebApi 轮询（位置参数须为 `组件.属性`）；
- `--sync-counter` 直接指定完整的 `组件.属性` 计数器；`--sync-comp`/`--sync-attr` 保留兼容，三者任一显式指定时优先使用显式配置；全部省略时自动寻找**图像源/相机组件自己的计数器**（优先 `发送帧数`、`采集帧数` 等），不会把 `检测结果综合-*` 聚合计数器当作默认值；找不到图像源计数器时才按轮询样本记录，不能保证一帧一条；
- `--warmup-frames` 先观察但不纳入统计，`--frames` 表示最终保留的测量帧数；
- 数值摘要包含 `count/min/max/mean/sd/p95`，非数值属性输出分类频次；同步计数器跳跃会记录 `counter_gap` 和汇总同步质量；
- `--compact` 只精简标准输出的逐帧数组，保存的 JSON 仍保留完整证据；`--save-csv` 输出保留帧的宽表；`--report-dir` 同时生成带相同时间戳的 JSON/CSV 报告。
流程：

```text
发现 WebApi base URL
→ 调用对应 HTTP/mvp 路由
→ 解析 JSON
→ 校验属性名称和值数量
```

如果需要固定地址，可以使用：

```text
--url http://127.0.0.1:<port>/mvp/
```

## 2. `attr set` 与 `attr cmd`

```powershell
python -m vision_cli attr set \
  "颜色统计工具-5.均值范围=30;" \
  --strict \
  --persist \
  --json
# --strict 默认：写入前创建检查点，写入失败自动回滚
python -m vision_cli attr set "颜色统计工具-5.均值范围=30;" --strict --no-checkpoint --json
python -m vision_cli attr set "颜色统计工具-5.均值范围=30;" --checkpoint --json
python -m vision_cli attr set "颜色统计工具-5.均值范围=30;" \
  --verify "颜色统计工具-5.均值范围=30;" --verify-frames 2 \
  --rollback-on-postflight-failure --json

python -m vision_cli attr cmd '{"cmd":"test","params":{}}' --json
# PowerShell 5.1 推荐经 stdin 管道传入，避免引号吞噬：
'{"cmd":"test","params":{}}' | python -m vision_cli attr cmd - --min-json
```

安全写入参数：

| 参数 | 语义 |
| --- | --- |
| `--strict` | 严格预检；默认创建检查点并在写入失败时自动回滚 |
| `--checkpoint` | 非 strict 模式下也显式创建写入前检查点 |
| `--no-checkpoint` | 即使 `--strict` 也跳过检查点与自动回滚 |
| `--rollback-on-failure` | 写入失败时从本次检查点回滚（`--strict` 默认开启；单独传入时会自动创建所需检查点） |
| `--verify "组件.属性=期望值"` | 写入成功后回读校验，可重复 |
| `--verify-frames N` | postflight 回读帧数（默认 1） |
| `--rollback-on-postflight-failure` | postflight 不通过时自动回滚并报告 |

严格模式流程：

```text
（可选）按 组件.属性 中的组件名创建 attr checkpoint
→ 读取 component info
→ 校验属性存在、类型与数值/枚举/坐标范围
→ 写入（native: MVP_SetAttributeVal；HTTP: POST set-attributes 并要求纯文本 "OK"）
→ 独立 GET attributes 读回（native 也不再使用 setter 返回值充当读回）
→ values_equal 比较
→（可选）postflight：按 --verify-frames 回读 --verify 指定属性并比较
→ 附带 persisted_to_xml / persistence_mode / effect_tier
```

检查点回执（additive，不改变既有字段）：

```json
{
  "checkpoint_id": "Proj_20261209_101500_ckpt",
  "checkpoint_components": ["颜色统计工具-5"],
  "checkpoint": {
    "checkpoint_id": "Proj_20261209_101500_ckpt",
    "path": "<state_dir>/checkpoints/Proj_20261209_101500_ckpt.json",
    "components": ["颜色统计工具-5"],
    "count": 7
  }
}
```

postflight 回执：

```json
{
  "postflight": {
    "ok": true,
    "frames": 1,
    "checks": [
      {"attribute": "颜色统计工具-5.均值范围", "expected": "30;", "actual": "30;", "ok": true, "frame": 1}
    ]
  }
}
```

如果读回不一致、postflight 不通过或读回失败，命令必须失败并设置 `partial=true`，不能假报成功，也不得自动把同一写入重放到另一 transport。写入失败且启用回滚时，错误 `data` 中增加 `checkpoint` 与 `rollback`（回滚自身失败也不会掩盖原始异常）；postflight 失败时 `data.postflight.ok=false`，按需附加 `rollback`。

`--persist` 的计划文件由 `vision_cli/persist_store.py` 管理：原子替换、文件锁、schema/version、previous hash、并发合并与同键冲突保留 pending；损坏的计划不会被静默覆盖，失败项也不会被删除。目标工程名在**任何宿主写入与检查点之前**解析（缺省用 `attr get 组件管理器.当前工程名称`，解析失败直接失败，不留未入队的在线改动）；postflight 在入队前执行，校验失败不会写入持久化计划；写入已生效但入队失败时，异常 `details` 仍带 `writes`/`effect_tier`/`persist_project` 且 `partial=true`，不丢回执。

### 自动失败证据

命令失败时，若满足以下任一条件，CLI 会自动写入证据包：

- 命令声明为 mutating（如 `attr set`）；
- 失败 phase 为 `runtime` / `validation` / `conflict`。

证据目录为 `<state_dir>/evidence/<trace_id>/`，包含 `command.json`（argv/cwd/operation）、`result.json`（实际 JSON 信封）与可选的 `error.txt`；写入使用原子替换，同一 `trace_id` 重复出现时自动加 `-N` 后缀，绝不静默覆盖。错误信封的 `data.evidence_dir` 与顶层 `evidence_dir` 会指向该目录。成功命令不写证据、不改变输出；纯 `UsageError`/参数解析失败默认不写证据，只有 `VCLI_EVIDENCE=1` 时写入。证据写入失败会被吞掉，绝不会把命令失败升级为崩溃。

`attr cmd` 自动兼容 WebApi `execute-cmd-json` 返回的二次 JSON 编码字符串（将外层字符串内嵌 JSON 自动解包到 `data.result`，同时保留 `data.raw`）。native transport 尚未实现通用 `MVP_ComponentCommand` 时返回明确的 `NATIVE_COMMAND_UNSUPPORTED`，不会把 `native://` URL 交给 HTTP `urllib`。

实现：

- `vision_cli/host_client.py` (`set_attributes_verified()`, `execute_cmd_json()`)
- `vision_cli/domains/runtime.py` (`attr_set()`, `attr_cmd()`, `attr_checkpoint()`, `attr_checkpoint_list()`, `attr_checkpoint_del()`, `attr_rollback()`, `apply_pending_persist()`)
- `vision_cli/evidence.py` (`write_evidence()`, `write_failure_evidence()`) 与 `vision_cli/envelope.py`（失败时自动挂载 `evidence_dir`）

## 3. `snap`

```powershell
python -m vision_cli snap [<component> | --comp <component>] \
  [--shm <shm_name|auto> --project <proj>] \
  --attrs "是否合格,检测数量" \
  --wait 1.5 \
  --sync-comp <counter_component> \
  --crop x1,y1,x2,y2 \
  --scale 0.5 \
  --out result.jpg \
  [--shape-only | --full-shape] \
  [--compact] \
  --min-json
```

- 同时支持位置参数 `comp` 与 `--comp <component>` 别名；读取组件 schema 时容忍脚本组件等存在重复 `attrNames`；`--compact` 会精简 `frame_identity` 中的采集前后时间戳字典。
- `attr info <component> [--outputs-only] [--changed-only [--project P]] [--compact]` 支持只返回输出属性，或仅返回相对 XML/模板基线发生变更的非默认参数，极大幅降低返回体积；`snap --shape-only` 只取回原生 `StdShape`/`ActualShape`/`RegionShape` 矢量摘要而不导出像素图（HTTP WebApi 回退通道明确拒绝并提示 `NATIVE_SHAPE_UNSUPPORTED`）。

## 3.1 运行时路由声明

运行时路由由三个正交维度组成，不应把 `local` 或 `daemon` 当作视觉传输协议：

```text
transport: auto | native | http
execution: auto | direct | daemon
target:    auto | host | sandbox
```

CLI 参数：

```text
--transport auto|native|http
--execution auto|direct|daemon
--runtime-target auto|host|sandbox
```

`--runtime-target` 用于避免与 `host` 命令既有的 `--target mvp|console` 冲突；在代码和路由回执中该维度仍称为 `target`。

- `native`：MVP 原生 18066 / bridge 通道；
- `http`：历史 WebApi 兼容通道；
- `auto`：按命令能力优先选择 native，必要时明确记录 HTTP fallback；
- `direct`：当前 CLI 进程直接执行；
- `daemon`：经常驻 daemon/session 执行；
- `host`：真实运行中的宿主；
- `sandbox`：隔离无头 MVP 内核，不代表现场宿主状态。

旧参数兼容映射：

```text
--local       → execution=direct
--via-daemon  → execution=daemon
```

路由模型实现：`vision_cli/runtime_route.py -> RuntimeRoute / normalize_route()`。

带路由证据的结果必须区分请求策略和实际策略：

```json
{
  "requested": {"transport":"auto","execution":"auto","target":"auto"},
  "actual": {"transport":"native_18066","execution":"daemon","target":"host"},
  "fallback": false
}
```

显式请求 native、daemon 或 sandbox 时，不允许 HTTP 适配器静默接管；失败必须保留结构化 `routing` 错误信息。

### 3.1.1 原生 18066 限制

- `tcp_open=true` 只证明端口在监听，不证明 `MVP_BaseLib.dll` 已加载或与桥接器 ABI 匹配。
- `mvp_bridge probe` 可能因内置 `mvp_bridge.exe` 与目标 `MVP_BaseLib.dll` 版本不一致而返回 `0xC0000139 STATUS_ENTRYPOINT_NOT_FOUND`。
- 策略 `auto` 在原生 probe 失败时回退 HTTP WebApi；显式 `native` 则封闭失败并保留结构化错误，不会静默改道。
- 若无法取得目标 DLL 版本对应的源码/头文件，应使用 WebApi 回退，或针对匹配的 DLL 重新编译 bridge；不要把 native 视为已普遍验证。

职责（均在单次调用内自动完成）：

- 读取指标，并自动探测可选原生帧 ID 属性（`帧序号`/`帧编号`/`帧ID`/`图像帧号`/`FrameId`/`frame_id`，无则降级、不强求）；
- 当 `--wait > 0` 时轮询计数器变化并校核采集窗口稳定；
- 读取图像属性并校验数组、Base64、尺寸和格式；
- 若平台 `get-component-image` 返回 HTTP 200 但为空图，自动从当天 GBK 日志捞取 `GetAttrImg` 真实报错行放到 `image_diagnostics.log_reasons`；
- 输出图像 hash 和分层 `frame_identity`。

## 4. 帧同步语义与分级

有 `--wait > 0` 且存在计数器时：

```text
读取 before counter
→ 等待 primary counter 增长（检测 reset / timeout）
→ 读取属性和可选原生帧 ID
→ 读取图像（失败自动读日志诊断）
→ 读取 after_image counter 与可选原生帧 ID
→ 自动计算分级 frame_identity
```

返回：

```json
{
  "frame_identity": {
    "id": "vcli-derived-...",
    "kind": "native | derived | cached | none",
    "tier": "native_verified | capture_window_stable | counter_jump | counter_changed_during_capture | cached_read | unverified",
    "confidence": "high | low | cached | none",
    "native": false,
    "native_attr": null,
    "native_id": null,
    "atomic": false,
    "verified": true,
    "primary_delta": 1,
    "stable_during_capture": true,
    "before": {},
    "after_wait": {},
    "after_image": {}
  }
}
```

分级说明：

- `native_atomic`（`snap --shm <name>`）：由检测流程末端挂载的 `--mode atomic-shm` C 脚本在同一 `OnImageProc` 内通过 Win32 SPSC Shared Memory Ring + `seq-lock` 同步打包 `AOIBuff` 像素与关联属性，唯一返回 `frame_identity.atomic=true`、`sync_status="exact"`、`kind="native"` 与单调 `inspection_id`；
- `native_verified`：存在原生帧 ID 且在属性+取图窗口内稳定一致，且 `--wait > 0` 确认推进；
- `capture_window_stable`：未暴露原生帧 ID，但计数器单步递增（`primary_delta == 1`）且取图前后未变化；
- `counter_jump`：计数器增长超过 1 帧（`confidence="low"`）；
- `cached_read`：`--wait 0` 读取，明确标为缓存快照而非新帧。

**除 `--shm` 外以上轮询分级都不等于原子帧**：HTTP/native 轮询快照的 `frame_identity.atomic` 恒为 `false`。只有当同一帧图像与属性由单次 `OnImageProc` 在 `--mode atomic-shm` Win32 SPSC SHM 环内通过 `seq-lock` 校验落环时，才标 `atomic=true` 与 `sync_status=exact`。

计数器跟踪只比较相邻观测：`1`/`1.0`/`01` 视为同一数值；`reset`/`wrap` 回退会记录 `counter_reset` 并允许再次使用旧计数值，不再用永久 `seen_counts` 丢帧；无模数证据时不猜测 reset 还是 wrap。

`attr sample` 在 `--shm` 模式下输出 `atomic=true` 与 `sync_status="exact"`；在计数/轮询回退模式下 `synchronization` 输出 `atomic=false` 与 `sync_status=counter_transition|polling`。

实现：`vision_cli/domains/runtime.py -> snap()` / `collect_shm_samples()` / `collect_frame_samples()` / `_CounterTracker`。

## 5. 图像校验

`get_image()` 校验：

```text
数组字段存在
数组长度一致
请求属性被返回
宽高为正数
Base64 合法且非空
```

对于 `BGR24`/`MONO8`，CLI 可以转换为 PNG；对于 JPEG，保留原始字节。

native `snap` 额外返回 `image.source=native_component_result`、`image.atomic=false`、`image.sync_status=component_result` 与 `image.shapes`（standard/actual/region 摘要）。shape 摘要只包含有已验证 ABI 的类型（rect/circle/ellipse/polygon/lines）；未知 `raw_type` 只输出 `type=unknown`、`raw_type` 与 `unsupported_shape_type`，不猜测 union。`snap --full-shape` 才输出完整点集；默认仅摘要与点数，避免 Token 膨胀。

## 6. 运行时命令的耦合

```text
attr/snap
  → host_client.py
  → native://127.0.0.1:18066 (mvp_bridge.exe / MVP_BaseLib.dll，优先直连，免 WebApi.dll)
     └─ 回退: HTTP WebApi /mvp/* (显式 http:// --url 或 VCLI_NO_NATIVE=1)
  → MVPlatform 内存状态
```

耦合等级 C4。Stub 测试只能验证协议和错误处理，不能证明真实 MVPlatform 的帧一致性。

## 7. 扩展要求

新增运行时读取时必须明确：

1. 是否需要 fresh frame；
2. 使用哪个同步组件和计数器；
3. 属性和图像是否需要同帧；
4. 无计数器时是失败还是允许缓存；
5. 是否保留 partial 证据；
6. 是否需要真实 WebApi 集成测试。
