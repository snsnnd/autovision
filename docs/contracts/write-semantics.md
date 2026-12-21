# 写入语义契约：五态与回执判定

本文件定义"一次调用到底改没改目标"的统一词表。它不新增命令、不改变现有 JSON 字段，是**调用方（Agent / Harness / 客户端）与命令实现共同的判定口径**。

适用范围：离线 XML / C 脚本 / `.mem` / flow 宏 / 工程包，在线 `attr set|rollback`、`comm xml-set`、`cam trigger-restore`，调参写回（`algo auto-tune` / `algo live-tune`），daemon 持久 Job 队列，Hub 发布/部署。只读命令同样适用（它们必须是 `Unchanged`）。

## 1. 五态定义

| 状态 | 定义 | 需要的证据 | 允许的 returncode |
|---|---|---|---|
| `Unchanged` | 可证明目标**未被本次调用修改**：未进入写入路径、写入被前置拒绝、或目标值已等于目标值而跳过写入 | 未发生写调用，或写前拒绝，或"值相同"的显式判定 | 0（预览/幂等）、1（检查不通过但未写） |
| `Verified` | 写入已发生，并通过**独立复检**确认（磁盘读回、运行态独立读回、远端回执或哈希） | 写调用 ≥1 次 + 复检结果一致 | 0 |
| `Rejected` | 写入被硬门禁在**进入写入之前**拒绝（holder / baseline / Schema / 预编译 / 权限 / 参数） | 写调用 = 0 次 + 明确的拒绝原因 | 1/2/3/4 |
| `Mismatch` | 写入已发生，但复检不一致（读回值、哈希、远端状态不同），可能部分生效 | 写调用 ≥1 次 + 复检结果不一致 | 3/4/5，通常 `partial=true` |
| `Unknown` | 已发出写入或无法排除写入，但缺少可判定证据（异常、超时、连接中断、进程重启、回执丢失、队列启动阶段失败） | 无法证明未写，也无法证明已写 | 4/5/130 |

## 2. 铁律

1. **不能保证写入状态时，不得返回 `changed=false` / `Unchanged`。** 这类情况一律是 `Unknown`。
2. `ok=true` 只表示命令执行完成，**不等于** `Verified`；必须同时看 `returncode` 与五态。
3. `Rejected` 与 `Unknown` 的区分是"是否有证据表明写入尚未开始"，不是"是否报错"。
4. `Unchanged` 不能用来掩盖"尝试过写入但失败"。写入失败且无法证明目标未变 → `Unknown`；写入失败但已确认回滚恢复 → `Mismatch`（曾改过）而非 `Unchanged`。
5. 一次调用涉及多个作用域（磁盘 / 宿主内存 / 设备 / 远端 / 本地状态区）时**必须分别判定**，不能拿最乐观的一个代表全部。
6. 自动重试只允许用于 `Unknown` 且回执声明 `retryable=true`；`Verified` / `Rejected` / `Mismatch` 不得自动重放写入。

## 3. 与现有 `effect_tier` / `applied` 的映射

下表是**现状盘点**，不是目标设计。最后一列诚实标注哪些已实现、哪些是缺口。

| 现有取值 / 字段 | 作用域 | 对应五态 | 代码位置 | 现状 |
|---|---|---|---|---|
| `effect_tier="previewed"`、`applied=false`、`persisted_to_disk=false` | 磁盘 | `Unchanged` | `vision_cli/xml_store.py -> ProjectDocument.commit()`；`domains/project.py`、`comp.py`、`tool.py`、`route.py` | 已实现：预览路径不落盘 |
| `effect_tier="applied_to_disk"`、`applied=true`、`persisted_to_disk=true` | 磁盘 | `Verified` | `vision_cli/xml_store.py -> ProjectDocument.commit()`（写后读回 + 严格复检） | 已实现：本仓库最完整的一条 |
| `effect_tier="applied_to_host_runtime"`、`persisted_to_xml=false` | 宿主内存 | `Verified`（仅运行时） | `vision_cli/domains/runtime.py -> attr_set()`；`host_client.set_attributes_verified()` | 部分：运行时已读回确认，但**磁盘作用域未变**，当前单个 tier 值无法同时表达两个作用域 |
| `effect_tier="applied_to_host_runtime_queued_persist"`、`persist_queued=true` | 运行时 + 磁盘 | 运行时 `Verified` / 磁盘 `Unchanged`（待落盘） | `vision_cli/domains/runtime.py -> attr_set()`、`vision_cli/persist_store.py` | 部分：`host stop` 后是否真的落盘不在本次回执内 → 该作用域实际是 `Unknown` |
| `effect_tier="applied_to_hub"` / `"applied_to_hub_noop"` | 远端 | `Verified` / `Unchanged` | `vision_cli/domains/hub.py`、`hub_bundle.py` | 部分：依赖远端回执，未做独立远端读回 |
| 外挂插件动作 `plugin.run` | 动态（系统/设备/本地状态由插件声明） | 只读动作 `Unchanged`；mutating 动作默认 `Unknown`，仅插件返回有效 `write_state` 时采用（应有独立读回证据） | `vision_cli/plugins.py -> run_action()`、`_normalize_action_result()` | 已实现：mutating 缺 `--apply` 前置拒绝；插件未声明写态不冒充 `Verified` |
| 插件市场 `plugin.publish` / `install` / `update` / `uninstall` | Hub / 本地插件目录 | 预览 `Unchanged`；发布成功按 Hub 回执 `Verified`；安装/更新/卸载按本地校验后的目录结果 `Verified`/`Unchanged` | `vision_cli/domains/plugin.py`、`vision_cli/plugin_market.py` | 已实现：安装先验 SHA-256 与 manifest，冲突前置拒绝，`.installed.json` 记录来源 |
| `effect_tier="persisted"` | 本地状态区 | `Verified`（本地状态） | `vision_cli/domains/buffer.py`、`baseline_store.py` 相关调用 | 部分：部分路径未做哈希/读回复检 |
| `effect_tier="noop"` | 目标 | `Unchanged` | `vision_cli/domains/buffer.py -> buffer_prune()` 等 | 已实现 |
| `effect_tier="read"` / `"read_only"` / `"none"` | 无 | `Unchanged`（从未尝试写入） | `vision_cli/domains/buffer.py`、`domains/flow.py`、`change_sentinel.py` | 已实现 |
| `effect_tier="backed_up"` | 备份目录 | `Unchanged`（仅备份，未改目标） | `vision_cli/domains/project.py -> project_backup()` | 已实现 |
| `effect_tier="applied_to_system"` / `"applied_to_device"` / `"applied_to_device_and_xml"` | 系统 / 设备 | `Verified`（系统/设备回执） | `vision_cli/domains/cam.py`、`domains/daemon.py`、`domains/host.py` | 部分：只有成功路径，缺少 `Mismatch` 表达 |
| `effect_tier="runtime_verified"` | 运行时 | `Verified` | `vision_cli/domains/cam.py -> cam_trigger_restore()`、`domains/script.py -> script_write(live)` | 已实现；原 `applied_to_host_runtime_verified` 已归并到此值 |
| `effect_tier="applied_to_host_runtime"`（live 脚本路径） | 运行时 | `Verified`（文件+重载）/ 帧级 `Unknown` | `vision_cli/domains/script.py -> script_write(live)`，用 `runtime_effect_verified` 布尔区分 | 已归并：原 `applied_to_host_runtime_reload_requested` 不再作为独立 tier |
| `effect_tier="rejected_compile_failed"` | 磁盘 | `Rejected` | `vision_cli/domains/script.py -> script_write()`（MVPScriptTest 预编译） | 已实现 |
| `effect_tier="previewed"`（预览，原 `"preview"` 拼写已归一） | 磁盘 | `Unchanged` | `vision_cli/domains/script.py -> script_ui_bind()` | 已修复：`tests/test_write_receipts.py` 扫描 AST 防复发 |
| 失败异常 `details` **不含** `effect_tier` | 未知 | 应判 `Unknown` | `vision_cli/errors.py`、`vision_cli/envelope.py` | **缺口**：`ValidationError` / `RuntimeFailure` 的失败回执没有强制携带写入状态，调用方无法区分"未写"和"不确定" |

结论：**`Unchanged` 与 `Verified` 两条主干已有代码级证据；`Rejected` 只覆盖脚本预编译；`Mismatch` 与 `Unknown` 目前只能靠调用方从错误文案推断，尚未成为契约字段。**

## 4. 回执形态（第一版已实施）

不改动现有 `effect_tier` 取值（向后兼容），新增两个可选字段：

- 顶层 `write_state`：五态结论，与 `code` / `retryable` / `partial` 同层；
- `data.scope_states`：一次调用涉及多个作用域时分别给出结论（当前仅 `attr set` 产出）。

成功回执：

```json
{
  "ok": true,
  "returncode": 0,
  "operation": "attr.set",
  "phase": "ok",
  "data": {
    "applied": true,
    "effect_tier": "applied_to_host_runtime",
    "scope_states": {"runtime": "verified", "disk": "unchanged"}
  },
  "error": null,
  "write_state": "verified"
}
```

失败回执（`details` 平铺在顶层 `data`，不是 `error.details`）：

```json
{
  "ok": false,
  "returncode": 4,
  "operation": "attr.set",
  "phase": "validation",
  "code": "VALIDATION_ERROR",
  "data": {
    "effect_tier": "applied_to_host_runtime",
    "writes": [{"target": "组件.属性", "requested": "2", "readback": "1"}]
  },
  "error": "读回值不一致",
  "partial": true,
  "write_state": "mismatch"
}
```

落点：`vision_cli/envelope.py -> attach_write_state()` 统一附加；`vision_cli/daemon.py -> execute_cli()` 与 `client/bridge.py -> _envelope_ok()/_envelope_err()` 同步接线，因此直连、daemon、客户端三条路径结论一致。推导规则在 `vision_cli/write_semantics.py -> derive_write_state()`。`scope_states` 由 `scope_states_from_tier()` 从 `effect_tier` 自动派生（`applied_to_disk` → disk，`applied_to_hub` → hub，`applied_to_device_and_xml` → device+disk 等），覆盖全部命令；`attr set`、`script write`、`state gc`、`algo auto-tune`、`algo live-tune` 另有更细的显式值，显式值优先且不会被覆盖。

## 5. 待改造清单

1. **统一词表（第一轮已完成）**：`preview` → `previewed`、`applied_to_host_runtime_verified` → `runtime_verified`、`applied_to_host_runtime_reload_requested` → `applied_to_host_runtime` 已归并；[tests/test_write_receipts.py](../../tests/test_write_receipts.py) 用 AST 扫描阻止任何非词表值。剩余：`persisted` / `read` / `noop` 与五态的显式映射仍需回执字段（见第 2 项）。
2. **失败路径强制状态（第一版已完成）**：`vision_cli/envelope.py -> attach_write_state()` 按 registry 的 `mutating` 与错误类型推导——`UsageError`/`ConflictError` → `rejected`，只读命令任何失败 → `unchanged`，其余 mutating 失败 → `unknown`。剩余：命令内部若知道更精确状态，显式写 `details["write_state"]` 覆盖推导。
3. **多作用域拆分**：`queued_persist` 拆成 `runtime=verified` + `disk=unchanged`，落盘结果在 `host stop` 回执中单独给出。
4. **补回归用例（进行中）**：已覆盖回执词表、信封五态、`attr set` 回滚后 `mismatch`、`live-tune` 回滚失败 `mismatch`、`state gc` 作用域；剩余写命令仍需各补一条 `Unknown`（写后异常）与 `Rejected`（前置拒绝）用例，见 [验收台账](../acceptance/README.md)。
5. **调用方切换**：Agent / Harness / 客户端先读 `write_state`，再回落到 `applied`/`effect_tier`；禁止仅凭 `ok=true` 判定成功。

## 6. 调用方判定顺序

现在（字段未落地）与改造后（字段已落地）应得到同一结论：

```text
1. 有 error 或 returncode != 0
     → 若有 write_state 用之；否则按 error 类型推断：
       ConflictError / 参数解析失败 / 预编译失败 → rejected
       ValidationError 且 details 有读回证据         → mismatch
       其余（超时、连接中断、进程异常、队列启动失败）  → unknown
2. returncode == 0
     → persisted_to_disk=true / applied_to_disk / runtime_verified / applied_to_hub → verified
     → previewed / noop / read / backed_up                                      → unchanged
3. 任何一条无法归类 → unknown，不得当成 unchanged
```

## 7. 相关文档

- [CLI 公共契约](../cli/contracts.md)：`applied` / `effect_tier` 的现有定义。
- [写入与 `--apply`](../cli/write-and-batch.md)：离线写入安全链（holder / baseline / 备份 / 写后校验）。
- [在线运行时](../cli/runtime.md)：`attr set` 的 Schema 预检与独立读回。
- [验收台账](../acceptance/README.md)：每条写入语义对应的真实测试。
- [L0 迁移验收](../refactor/l0/05-acceptance.md)：W/R/V/O 编号是未来验收需求，不是当前通过记录。
