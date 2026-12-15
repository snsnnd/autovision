# 04 · 终端与机器回执

范围：L0 新契约的呈现层。输入是[最终结果](01-boundaries.md)，输出是 stdout、stderr、进程退出码。渲染 C0，CLI 冒烟测试 C2；不在格式化阶段连接宿主或重新核验。切换前旧版本以[现行输出契约](../../cli/contracts.md)为准。

## 1. 默认行为

用户执行的是查询、检查还是动作，决定成功时有没有输出。不能用“是否修改了东西”推断：一次检查不修改任何东西，也不需要成功文案。

| 用户意图 | 成功 stdout | 成功 stderr | 失败 stdout | 失败 stderr |
|---|---|---|---|---|
| 查询 `host status` | `running` 或 `stopped` 一行 | 空 | 空 | 一条错误 |
| 查询 `attr get` | 值，或按参数顺序的多行 `键=值` | 空 | 空 | 一条错误 |
| 断言 `host verify` | 空 | 空 | 空 | 一条错误 |
| 动作 `attr set` | 空，包括原值已相同 | 空 | 空 | 一条错误 |
| 以上任一加 `--json` | 一行成功对象 | 空 | 一行失败对象 | 空 |

“空”指 **0 字节**，没有空行、进度条、标题、`OK`、ANSI 色码或日志。文本和 JSON 都不因 TTY、管道、终端语言或后台执行改变含义。普通 `--help` 不探测环境，展示用途、输入、输出、影响范围、一个例子即可。

- 编码 UTF-8，无 BOM。非空输出以 LF 结束。单个空字符串值返回一个 LF，与无输出和失败区分。文本值中的反斜杠、CR、LF、Tab 依次编码为 `\\`、`\r`、`\n`、`\t`，其余不可打印控制字符使用 `\uXXXX`。多个键的行按第一个 `=` 分隔。需要原始值用 JSON。
- `--json` 是用户明确请求回执，因此包括检查成功、写成功和参数错误在内，始终只输出一个对象。错误不在 stderr 重复打印。参数解析失败也经过该出口；尚不能确定操作时 `operation="cli"`。
- 常规切换、预检过程、耗时、缓存和适配器信息均不属于用户结果。若实际影响或保证改变，不允许用“成功 + 隐藏警告”表示；应按失败处理。将来的预览属于查询，应展示将发生的变更，不能把预览静默得像已经执行。
- 以上约定针对进程可控退出且输出流可写的情况。进程被强制结束或管道断开，调用方不能从没有输出推定成功；不得因回执发送失败重跑业务。

## 2. 退出码由事实决定

保持 `vision_cli/errors.py` 的数字分类。`ok == (returncode == 0)`；终端退出码、JSON 的 `returncode` 与后台收到的结构化结果必须一致。

| 退出码 | `phase` | 首版稳定 `code` 和含义 |
|---:|---|---|
| 0 | `ok` | 成功，不需 `code` |
| 1 | `check` | `NOT_RUNNING`、`NO_PROJECT`、`PROJECT_MISMATCH`、`EMPTY_PROJECT`：`verify` 确定条件不满足 |
| 2 | `parse` | `INVALID_ARGUMENT`：输入格式、选项冲突、无法解析显式工程引用 |
| 3 | `conflict` | `AMBIGUOUS_TARGET`、`TARGET_MISMATCH`、`TARGET_CHANGED`、`VALUE_CHANGED`、`RESOURCE_BUSY`：目标或写前条件冲突 |
| 4 | `validation` | `ATTRIBUTE_NOT_FOUND`、`ATTRIBUTE_NOT_WRITABLE`、`INVALID_VALUE`、`WRITE_REJECTED`、`READBACK_MISMATCH` |
| 5 | `runtime` | `HOST_UNAVAILABLE`、`IDENTITY_UNAVAILABLE`、`ACCESS_DENIED`、`CAPABILITY_UNAVAILABLE`、`INVALID_RESPONSE`、`TIMEOUT`、`WRITE_UNCONFIRMED`、`INTERNAL_ERROR` |
| 130 | `cancelled` | `CANCELLED`：在无未决副作用时取消 |

判定顺序：**已进入未确认写入 → 有效读回不符 → 其余已知分类 → 未知内部错误**。第一项包含提交后未决取消；已知写入被拒绝且确认无影响时按原错误。`INTERNAL_ERROR` 不得覆盖可能已提交的事实。

| 同一现场 | `status` | `verify --project Demo` | `attr get/set --project Demo` |
|---|---|---|---|
| 进程不存在 | `stopped` / 0 | `NOT_RUNNING` / 1 | `HOST_UNAVAILABLE` / 5 |
| 进程存在但未加载工程 | `running` / 0 | `NO_PROJECT` / 1 | `TARGET_MISMATCH` / 3 |
| 打开的是 Sample | `running` / 0 | `PROJECT_MISMATCH` / 1 | `TARGET_MISMATCH` / 3 |
| 进程存在但接口无响应 | `running` / 0 | `TIMEOUT` / 5 | 写前 `TIMEOUT` / 5 |
| 进程存在，但无法确认是哪一个工程 | `running` / 0 | `IDENTITY_UNAVAILABLE` / 5 | 写前 `IDENTITY_UNAVAILABLE` / 5 |

上表假定 `Demo` 是可解析的本地工程。`verify` 的 1 表示**已查明不满足**；无法查明不是 1。锁预算耗尽归 `RESOURCE_BUSY`，其他等待超时归 `TIMEOUT`。

## 3. JSON：小而固定

沿用六个公共键 `ok, returncode, operation, phase, data, error`。`error` 成功为 `null`，失败为简明字符串并增加稳定 `code`。业务值保留 `false`、`0` 和空字符串；不能用递归裁空误删有效字段。字段顺序不作为接口保证。

| 操作 | 成功 `data`，示例即首版字段集 |
|---|---|
| `host.status` | `{"running":true}` |
| `host.verify` | `{"project":"Demo","state":"idle","component_count":4}` |
| `attr.get` | `{"values":{"斑点1.阈值":"105"}}` |
| `attr.set` | `{"project":"Demo","key":"斑点1.阈值","changed":true,"value":"105","verified":true,"effect_tier":"applied_to_host_runtime"}` |

写入未改变时 `changed=false, verified=true, effect_tier="none"`。`value` 来自实际读取，不回显请求。`project` 是显示名，不作为后续调用的身份令牌。多值响应按键访问，不能依赖 JSON 对象顺序。

失败 `data` 默认 `{}`，可按错误提供 `key`、`project`、`expected_project`、`missing` 等直接定位字段。写请求在未提交时给出 `effect="none"`；有影响或可能有影响时必须给出 `effect="mismatch"|"unknown"`、顶层 `partial=true`、`retryable=false` 和非零退出码。没有证据时不能填 `changed=false`。可选 `trace_id` 仅在有可查的诊断记录时提供。

```json
{"ok":false,"returncode":5,"operation":"attr.set","phase":"runtime","code":"WRITE_UNCONFIRMED","partial":true,"retryable":false,"data":{"project":"Demo","key":"斑点1.阈值","effect":"unknown"},"error":"无法确认参数是否已修改。请先读取当前值，勿重复写入。"}
```

旧发行版中的 `--fields`、`--quiet`、`--profile agent` 等组合继续按原契约处理。新版首批四条路径只支持默认文本与显式 `--json` 两种输出，不继承旧 `VCLI_PROFILE` 的隐式静默。未支持的显式旧组合在运行前拒绝，不能悄悄忽略。内部调用者先取得完整结果，再投影终端内容。

## 4. 错误文案与诊断分开

文本错误采用 `vcli: 对象 + 事实。下一步。`，优先一行。说明用户能做的事，不能把选协议、试端口或解析堆栈当作解决方案。

| 原因 | 默认 stderr 示例 |
|---|---|
| 两个工程都可能是目标 | `vcli: 找到多个 MVP 实例。请用 --project 指定工程。` |
| 指定工程仍有两个实例 | `vcli: 有两个实例正在使用 Demo。请确认只保留一个目标实例。` |
| 缺少属性 | `vcli: 斑点1 没有属性“阈直”。请核对属性名。` |
| 缺少写入能力 | `vcli: 无法核验斑点1.阈值是否可写，未修改。请检查该参数定义。` |
| 写后读回不同 | `vcli: 斑点1.阈值的读回值与请求不符。请检查当前值。` |

维护者在现有历史与失败证据机制中按调用 ID 查看实际执行者、候选、失败阶段、耗时、发送证据和已脱敏原因。历史失败不得覆盖业务失败。只记录必要标识，避免原始参数、凭据、完整属性树和二进制载荷。无需为此新增常驻服务。输出字节级测试和迁移规则见 [05](05-acceptance.md)。
