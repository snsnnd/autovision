# 错误码契约

所有 CLI 回执里的 `code` 都必须来自 `vision_cli/error_codes.py` 的封闭表。表是唯一真源，测试用 AST 扫描源码，新增字面量而未登记会直接失败。

## 1. 字段

| 字段 | 取值 | 含义 |
|---|---|---|
| `category` | `usage` / `conflict` / `validation` / `runtime` / `check` | 与信封 `phase` 对齐，决定退出码档位 |
| `owner` | `caller` / `project` / `host` / `network` / `remote` / `environment` | 谁该处理：补参数、修工程、启宿主、重试网络、查远端、查环境 |
| `retryable` | bool | 同一命令立即重跑可能成功（瞬时故障） |
| `recoverable` | bool | 存在具体修复动作，但不一定能立即重跑 |
| `legacy` / `ALIASES` | 旧拼写 | 旧码继续解析到标准码，避免破坏既有消费方 |

`retryable` 与 `recoverable` 必须分开判断：`HUB_UNREACHABLE` 两者都真；`HOST_NOT_FOUND` 可恢复（启动宿主）但通常不可立即重试；`VALIDATION_ERROR`（schema 不符）两者都假。

## 2. 不变量（由 `tests/test_error_codes.py` 保证）

1. 源码中所有 `code=` / `"code":` / `default_code=` 字面量都在表内或别名表内。
2. `_error("...")` 这类小写旧码必须登记为别名。
3. 别名唯一，且不得与标准码同名。
4. 表中每个条目都有合法 `category`、`owner` 和非空描述。
5. `job_manager.DEFAULT_TRANSIENT_ERROR_CODES` 是表内 `retryable` 集合的子集。
6. `hub_runner._TERMINAL_LEASE_CODES` 全部在表内。

## 3. 新增错误码

1. 在 `vision_cli/error_codes.py` 的 `ERROR_CODES` 增加一条，填齐五个字段。
2. 运行 `python -m unittest discover -s tests -p test_error_codes.py`。
3. 若替换了旧码，把旧拼写加入 `ALIASES`，不要直接删除。

## 4. 分阶段

| 阶段 | 内容 | 状态 |
|---|---|---|
| A3-1 | 建表 + 守卫测试，不改变任何现有行为 | 已落地 |
| A3-2 | `native_session` 7 个小写码归一为标准码；`job_manager` / `hub_runner` / `tuning_live` 三处比对点用 `canonical()` 归一 | 已落地 |
| A3-3 | 信封输出 `owner` / `retryable`；未登记码降级为 `INTERNAL_ERROR` 并附 `unknown_code` | 已落地 |

A3-3 的落点：`vision_cli/envelope.py -> attach_error_meta()` 统一附加，直连 CLI、`cli.parse`、daemon RPC 与客户端 bridge 四条路径都调用；`code` 一律输出标准码，表外值降级为 `INTERNAL_ERROR` 并把原值放进 `unknown_code`，不静默丢弃。`retryable` 默认取表值，命令显式判定（如 Hub HTTP 429/5xx）优先。

A3-2 没有把 `job_manager.DEFAULT_TRANSIENT_ERROR_CODES` 直接替换为 `retryable_codes()`。表内 33 条 `retryable` 是"同一命令重跑可能成功"的宽口径，而 job 重试会**重跑整个任务**，对写操作可能重复副作用，因此 job 白名单保持显式收窄（13 条），仅把两侧字符串归一后再比较。若后续要扩大 job 重试面，应逐条评估后加入白名单，而不是全量派生。
