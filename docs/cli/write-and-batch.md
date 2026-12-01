# CLI 写入、`--apply` 与批操作设计

## 1. `--apply` 的真实含义

`--apply` 不是校验开关，而是离线修改的落盘开关。

不带 `--apply`：

```text
读取工程
→ 内存修改
→ VerifyFileLen 重算
→ 严格校验
→ 返回预览
→ 不写磁盘
```

带 `--apply`：

```text
读取工程
→ 内存修改
→ 严格校验
→ 检查宿主持有进程
→ 检查 baseline
→ 备份
→ 原子写入
→ 读回磁盘
→ 写后严格校验
```

实现：`vision_cli/xml_store.py -> ProjectDocument.commit()`。

调用方不得只看 `ok=true` 判断写入成功，必须检查 `applied`、`persisted_to_disk` 与 `effect_tier`：

```json
{
  "data": {
    "applied": true,
    "effect_tier": "applied_to_disk",
    "persisted_to_disk": true,
    "holders": [],
    "backup_dir": "..."
  }
}
```

- 预览模式（未传 `--apply`）：返回 `effect_tier="previewed"` 与实时 `holders` 列表。
- 在线 `--persist` 延迟落盘：`attr set --persist` 先验证并写入宿主内存（`effect_tier="applied_to_host_runtime_queued_persist"`），随后在 `host stop` 自动应用并经过同一 `ProjectDocument.commit()` 链条写盘。

## 2. 写入安全链

### 2.1 进程占用检查

`assert_no_holders()` 会检查 MVPlatform、Console 等持有工程的进程。发现占用时返回 `ConflictError`，避免平台覆盖或回写 XML。

### 2.2 baseline 冲突

`ProjectDocument.open()` 保存打开时的原始文本。提交前再次读取，如果磁盘内容已经变化，则拒绝提交，防止覆盖人工或其他进程修改。

### 2.3 备份

写入既有工程前创建唯一备份目录，保存：

```text
工程 XML
manifest.json
原始 fingerprint
```

fingerprint 包含：

```text
sha256
md5
size
mtime_ns
```

### 2.4 原子写入和写后校验

写入使用临时文件/原子替换路径；写入后重新读取并执行严格校验。写入成功只表示磁盘 XML 已确认，不表示宿主内存已加载。

## 3. `project sync` 的事务边界

`project sync` 是单个 XML 文件级事务：

```text
components
slots
tools
props
links
routes
```

全部在同一个 `ProjectDocument` 中完成，最后只 commit 一次。

它不保证：

```text
多个工程同时提交
宿主运行时配置回滚
WebApi 属性回滚
外部图片/脚本回滚
共享包和证据目录的全局回滚
```

## 4. 多条命令不是事务

以下调用不是一个事务：

```powershell
comp add ... --apply
comp set ... --apply
tool add ... --apply
route set ... --apply
```

中间命令失败时，前面的命令可能已经写入。需要组合操作时优先使用 `project sync` 或 Harness `ProjectBuilder`。

## 5. 在线写入与离线写入不同

### 离线 XML

```text
comp/tool/route/project sync --apply
```

校验重点：XML 结构、资源、备份、baseline、写后校验。

### 在线 WebApi

```text
attr set ... --strict
```

校验重点：

```text
属性 Schema
类型/枚举/数值范围
set-attributes 返回 OK
get-attributes 读回
请求值与读回值比较
```

在线写入不使用 `--apply`，因为它直接改变宿主运行时状态。

## 6. 建议的调用者状态机

```text
planned
  ↓
validated
  ↓ --apply
backup_created
  ↓
applied_to_disk
  ↓
verified_on_disk
  ↓ 可选 host reload/verify
loaded_by_host
  ↓ 可选 WebApi readback
verified_runtime
```

当前 CLI 原生保证主要到 `verified_on_disk`；Harness 负责把后面的宿主/运行时验证拼起来。

## 7. 扩展规则

新增写入动作时必须回答：

1. 是否预览默认？
2. `--apply` 的作用范围是什么？
3. 是否创建备份？
4. 是否需要 holder 检查？
5. 是否需要 baseline？
6. 是否需要写后读回？
7. 是否会影响宿主内存？
8. 失败时是否允许 partial？

如果无法明确回答，不应直接添加写入命令。
