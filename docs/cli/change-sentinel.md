# 外部工程变更哨兵：`watch`

`watch` 是一个**只读外部工程、只写 CLI 状态目录**的轻量变更哨兵。它不修改
MVPlatform 源码或工程文件，适合由 daemon / Runner 在可运行的前台进程中托管。
它回答的问题是：“在我不知情的情况下，MVPlatform、记事本或其他人改了工程 XML /
伴生 `.c` 脚本吗？改了哪些参数？”

实现：

- `vision_cli/change_sentinel.py`：扫描、baseline、快照、diff、事件
- `vision_cli/domains/watch.py`：命令处理
- `vision_cli/commands/watch.py`：`watch` 域解析器
- `vision_cli/history_store.py`：事件 `extra` 扩展

## 1. 命令总览

```text
watch status <project> [--recent N] [--ext .xml,.c,.h] --json
watch scan   <project> [--ext .xml,.c,.h] [--grace-seconds 5] --json
watch run    <project> [--interval 2] [--once] [--max-scans N]
                       [--ext .xml,.c,.h] [--grace-seconds 5] --json
```

- `watch status`：**只读**查看 baseline 文件、state、最近 `external.change`
  事件摘要，不创建任何目录。
- `watch scan`：执行一次扫描。发现外部变化时写 before/after 快照、`diff.patch`、
  `meta.json`，并向 history 追加 `external.change` 事件。`effect_tier=
  applied_to_disk`、`mutating=true`，但命令本身没有 `--apply` 预览开关。
- `watch run`：前台循环，扫描间隔 `--interval` 秒；`--once` 只跑一次；
  `--max-scans N` 最多跑 N 次；Ctrl-C 优雅退出并返回 `stopped_by="interrupt"`。
  该命令不注册常驻 daemon 服务，由外部 daemon/Runner 进程直接托管即可。

> 长驻 `watch run` 建议显式使用 `--local` 或设置 `VCLI_NO_AUTO_DAEMON=1`，
> 避免 CLI 的自动 daemon 路由把前台循环放进常驻 HTTP daemon 而阻塞 RPC。

## 2. 监视目标

- 主目标：解析后的工程 XML（`<project_dir>/<name>.xml`，也接受显式 XML 路径）。
- 伴生目录：`<project_dir>/<name>/`（工程同名目录）。
- 扩展名：默认 `.xml` + `.c`；通过 `--ext .xml,.c,.h` 可追加 `.h` 等。
  主 XML 始终监视；伴生目录按扩展名递归扫描。
- **不跟随 symlink**：符号链接文件/目录会跳过并在结果 `warnings` 中说明；
  显式把 symlink 作为工程 XML 传入会直接拒绝。

## 3. 状态目录

```text
<state_dir>/watch/<project>/
  baseline/
    <project>.xml            # 最近一次“已接受”的文件副本
    <project>/u1.c
  state.json                 # 相对路径、size、mtime_ns、sha256、last_scan、last_event_id
  events/
    <UTC时间戳>_<id>/
      before/<relative path> # 变化前副本（新增文件没有 before）
      after/<relative path>  # 变化后副本（删除文件没有 after）
      meta.json
      diff.patch
```

相对路径统一使用 `/`。baseline 路径在写入前会经过拒绝绝对路径、盘符和 `..`
穿越的安全校验。`state.json` 还保存未过期的 `expected` 标记。

## 4. 事件 schema

history 中的 `external.change` 事件示例：

```json
{
  "event_id": "evt_...",
  "ts": "2026-12-08T10:15:30+08:00",
  "ts_epoch": 1799999999.123,
  "op": "external.change",
  "dispatch": "watch",
  "mutating": true,
  "external": true,
  "project": "Demo",
  "effect_tier": "applied_to_disk",
  "source": "external_mvplatform",
  "snapshot_dir": ".../.state/watch/Demo/events/20261208T021530Z_ab12cd34",
  "changed_files": ["Demo.xml"],
  "parameter_diff": [
    {"component": "图像检测器-1", "attribute": "二值阈值", "before": "128", "after": "200"}
  ],
  "diff_summary": {"files_changed": 1, "text_files": 1, "binary_files": 0,
                   "added_lines": 1, "removed_lines": 1},
  "extra": {
    "external": true,
    "source": "external_mvplatform",
    "project_file": "D:/projects/Demo.xml",
    "companion_dir": "D:/projects/Demo",
    "snapshot_dir": ".../.state/watch/Demo/events/20261208T021530Z_ab12cd34",
    "before_dir": ".../before",
    "after_dir": ".../after",
    "diff_patch": ".../diff.patch",
    "files": [
      {
        "path": "Demo.xml",
        "status": "modified",
        "size_before": 512,
        "size_after": 514,
        "sha256_before": "...",
        "sha256_after": "...",
        "before_snapshot": "before/Demo.xml",
        "after_snapshot": "after/Demo.xml"
      }
    ],
    "parameter_diff": [
      {"component": "图像检测器-1", "attribute": "二值阈值", "before": "128", "after": "200"}
    ],
    "diff_summary": {"files_changed": 1, "text_files": 1, "binary_files": 0,
                     "added_lines": 1, "removed_lines": 1},
    "suppressed": [],
    "warnings": []
  }
}
```

可通过以下命令查询：

```powershell
python -m vision_cli history list --project Demo --op external.change --json
python -m vision_cli history show <event_id> --json
```

`external.change` 不伪装成 vcli 命令：它使用 `dispatch="watch"`、
`source="external_mvplatform"`、`external=true`，并且 history 的 `extra` 字段
保留完整快照与参数 diff。`record_event(..., extra=...)` 是向后兼容扩展，旧调用
不传 `extra` 时事件 schema 不变。

## 5. XML 参数级 diff

对 `.xml` 变化，除统一文本 `diff.patch` 外，哨兵会尝试生成：

```json
[{"component": "组件名", "attribute": "属性名", "before": "旧值", "after": "新值"}]
```

- 使用 `xml_store.top_component_map` / `child_blocks` / `props_of`(/`own_text`)
  解析组件直属属性和子槽位属性；子槽位标签使用 `组件名:槽位名`。
- 新增/删除组件或属性时，缺失一侧为 `null`。
- 解析失败不会阻塞扫描：`diff.patch` 仍然保留，失败原因写入
  `warnings`（以及事件 `extra.warnings`）。

## 6. vcli 写入宽限期与 expected 标记

外部编辑器保存不会写 history，因此会被识别为 `external.change`。但 vcli 自身
的 `comp set` / `project sync` 等写入发生在 CLI 进程中，可能恰好被下一轮扫描看到。
哨兵默认通过：

```python
history_store.query_events(cfg, project=..., mutating_only=True, since_hours=...)
```

检查最近 `--grace-seconds`（默认 5 秒）内匹配工程的真实 vcli 变更事件。命中时
本轮**静默推进 baseline**，不产生 `external.change`；`watch.*` 自身审计事件和
`external.change` 会被排除，避免哨兵自我抑制。`--grace-seconds 0` 可禁用。

`change_sentinel.mark_expected(cfg, project, paths=[...] | hashes=[...],
ttl_seconds=60)` 提供更精确的显式标记：路径（watch 相对路径或工程内绝对路径）
或新内容的 SHA-256 命中时，本轮静默接受并消费该一次性标记。CLI 暂未暴露该接口，
供未来写入方或 Runner 直接调用。

**竞态局限**：宽限期是项目级、时间窗启发式，而不是文件级因果证明。

- 外部保存在 vcli 写入后 5 秒内发生时，可能被误抑制（漏报）。
- 宽限期内多个外部文件同时变化时，可能一起被静默接受。
- 跨进程并发扫描没有分布式锁；建议同一工程同一时间只由一个 Runner/daemon
  托管 `watch run`。
- 文件在“计算 sha → 写快照”之间被再次修改时，快照可能与 state 指纹有一次偏差；
  下一轮扫描会把它当作新的变化再报一次。

## 7. daemon / Runner 接入建议

- 在 Runner 的常驻进程内以 `watch run <project> --interval 2 --json` 作为子命令/
  子任务运行，或用 `--local` 直接在当前进程运行；用 `--once` 做健康检查。
- 由宿主进程维护停止事件或发送 Ctrl-C；`watch run` 会以
  `stopped_by=interrupt|stop_event|max_scans|once` 返回结构化摘要。
- 事件已经写入 history，Runner 不需要再解析 stdout 即可通过
  `history list --op external.change` 获取外部变更。
- 若 Runner 自己会写工程，可在写前调用 `mark_expected`（Python API）在宽限期
  之外提供更强的抑制语义。
