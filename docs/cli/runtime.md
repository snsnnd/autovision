# CLI 在线运行时：`attr` 与 `snap`

## 1. `attr list/info/get`

```powershell
python -m vision_cli attr list --json
python -m vision_cli attr info "图像检测器-3" --json
python -m vision_cli attr get "图像检测器-3.是否合格" --json
```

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

python -m vision_cli attr cmd '{"cmd":"test","params":{}}' --json
```

严格模式流程：

```text
读取 component info
→ 校验属性存在、类型与数值/枚举/坐标范围
→ POST set-attributes
→ 要求服务端返回纯文本 "OK"
→ GET attributes 读回并 values_equal 比较
→ 附带 persisted_to_xml / effect_tier；若带 --persist 则写入 .state/persist_plans/<project>.json 并在 host stop 时自动回写 XML
```

如果服务端返回 OK 但读回不一致，命令必须失败并设置 `partial=true`，不能假报成功。

`attr cmd` 自动兼容 WebApi `execute-cmd-json` 返回的二次 JSON 编码字符串（将外层字符串内嵌 JSON 自动解包到 `data.result`，同时保留 `data.raw`）。

实现：

- `vision_cli/host_client.py` (`set_attributes_verified()`, `execute_cmd_json()`)
- `vision_cli/domains/runtime.py` (`attr_set()`, `attr_cmd()`, `apply_pending_persist()`)

## 3. `snap`

```powershell
python -m vision_cli snap <component> \
  --attrs "是否合格,检测数量" \
  --wait 1.5 \
  --sync-comp <counter_component> \
  --out result.jpg \
  --json
```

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

- `native_verified`：存在原生帧 ID 且在属性+取图窗口内稳定一致，且 `--wait > 0` 确认推进；
- `capture_window_stable`：未暴露原生帧 ID，但计数器单步递增（`primary_delta == 1`）且取图前后未变化；
- `counter_jump`：计数器增长超过 1 帧（`confidence="low"`）；
- `cached_read`：`--wait 0` 读取，明确标为缓存快照而非新帧。

实现：`vision_cli/domains/runtime.py -> snap()`。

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

## 6. 运行时命令的耦合

```text
attr/snap
  → host_client.py
  → WebApi /mvp/*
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
