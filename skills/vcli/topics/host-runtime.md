# Topic: Background Host Control & Runtime Verification

## 1. Non-Intrusive Background Execution & Login/Open
- Native 桥接会用 PE 导入/导出核对 `mvp_bridge.exe` 与当前 `MVP_BaseLib.dll`；缺少入口时返回 `BRIDGE_START_FAILED`/`bridge_incompatible` 且不启动进程。Edge 自动模式在 WebApi 可用时跳过不兼容 Native，不显示桥接错误。
- Check `doctor --native-probe --json`: TCP 18066 alone does not prove a working native protocol. Inspect `native_health.native_online` and `host state`'s optional `native_probe_error`. A `BRIDGE_TIMEOUT` does not prove the kernel is absent.
- In an isolated Console installation, keep the XML under `<bin-dir>/Project`. Use `host start --target console --project <name>` then `host verify --target console --project <name> --transport native --json`. The CLI supplies the `.xml` suffix. A running process alone is insufficient.
- `daemon exec` resolves each directory from the inner command, then explicit outer flags, then the daemon's bound roots. Check the resolved `project info` path. `history list --op project.info` filters events without changing the `history.list` response operation.
- Start MVPlatform minimized without stealing focus (or hidden after open):
  `python -m vision_cli host start --project <name> --window minimized --run --json`
  `python -m vision_cli host start --project <name> --window hidden --run --json`
- Preview `host start --project <name> --dry-run --json` to see `load_method`. For local GUI projects in `<bin-dir>/Project` with `AutoRun=false`, the CLI can load the full XML filename directly. Verify `host verify --project <name> --transport native --json` before relying on the tree.
- `host start` now runs strict, resource-aware `project validate` first and refuses to launch on failure; use `--skip-preflight` only for an explicit override.
- A `LinkAttr` on a 图像检测器's 用户注释 can crash attribute enumeration. `host start` with a project and `host open` submission block this binding even with preflight skipped. Preview `comp link <project> <detector>.用户注释 --clear` first.
- Confirm MVPlatform's startup `"登录"` modal or open a project in an already running host:
  `python -m vision_cli host login --json`
  `python -m vision_cli host open <name> --json`
- Elevation / UIPI: launching `MVPlatform.exe` or messaging an elevated host automatically triggers on-demand UAC relaunch while preserving `--json` output (use `--elevate` to force upfront, or `--no-elevate` / `VCLI_NO_ELEVATE=1` to fail fast without UAC prompts in headless checks).
- Query aggregated host process, port, runtime transport (`native_18066` primary vs `webapi` fallback), active project, work state, and pending persist count:
  `python -m vision_cli host state --json`
  Use `runtime_transport` for the actual channel; `webapi_online` never becomes true merely because native is online.
- Opt-in kernel probe (default `doctor` is file/port-only and never initializes the kernel):
  `python -m vision_cli doctor --native-probe --json`
  `native_kernel_ready` requires probe/tree/licence evidence; `license_ok=null` means unverified in connect mode.
  Check `native_health.runtime_dll_matches`, `runtime_version`, `bridge_version`, `components_count` and, on timeout, `error.bridge_stage` when available. An empty tree can still pass protocol discovery.
- Native host lifecycle without GUI dialogs (each verifies readback):
  `python -m vision_cli host native-state --json`
  `python -m vision_cli host native-open <project>.xml --json`
  `python -m vision_cli host native-save [<project>.xml] --json`
  `python -m vision_cli host native-start --json` / `host native-stop --json`
  `python -m vision_cli host native-path --json`
  Open/save/start/stop poll the kernel and fail if the expected project/状态 is not reached. `native-open` requires a matching name and nonempty tree; cold-start success alone does not establish hot-switch support.
  With DLL 2.5.2701.0 or 2.5.2726.0, `native-open` verifies the current project only. For an idle local GUI use `host open <name> --restart --transport native --json` to quit and restart the host via StartProject. Check `previous_pid`, `pid`, `components_count` and `write_state`. Resolve save prompts manually; if unknown, check `host status` and `host native-state` before retrying. Console requires separate stop and start. `host native-save` strictly checks XML; on mismatch inspect `repair_plan` before any further write. Native `snap --png` uses encoded PNG. `collect` recognizes running state `2` without `--allow-stopped`.
- Remote images (connect mode) come from `ISP_GETCURRENTIMAGE(304)` / `IPO_GETOUTPUTIMAGE(305)` as a 48-byte `IMAGE_REPORT_DATA` header + pixels; never dereference the local `pImageBuff` pointer in a remote process.
- Verify host process path, loaded project (`组件管理器.当前工程名称`), runtime transport (`MVP_BaseLib` TCP `18066` via `mvp_bridge.exe` when available, else WebApi), and component tree:
  `python -m vision_cli host verify --project <name> --json`
- Single-command closed-loop evaluation (safe inside Job Objects; **automatically prefers zero-tear `shm_ring` when the project has an `atomic-shm` script or `--shm` is passed**, skipping 18066/WebApi polling; isolates run-scoped error logs via `since_bytes` and filters TCC/teardown noise; exits non-zero when 0 frames sampled or all snaps fail):
  `python -m vision_cli host eval <name> --attr <Comp.Attr> --frames 10 [--shm auto] --snap shm:<out.png> --compact --json`
- Decode GBK logs without GUI inspection (`--errors` excludes TCC/teardown noise by default; `--compact` preserves the latest timestamp & repeat count; pass `--include-noise` for raw alerts):
  `python -m vision_cli host logs --tail 50 --errors --compact [--since-last-start] --json`
- Stop cleanly (auto-applies static XML updates from any queued `--persist` plan and cleanly skips dynamic script `ADD_*_PROP` attrs unless `--no-persist` or `--save` is passed):
  `python -m vision_cli host stop --discard --json`

## 2. Runtime Attributes, Commands & Snapshots
- Inspect component attributes concisely (use `--compact` to omit descriptions & empty ranges while keeping live enum hints; `--outputs-only` returns output properties; `--changed-only` returns only non-default/changed + output properties):
  `python -m vision_cli attr info <Comp> [--compact] [--outputs-only | --changed-only] --json`
- Read attributes resiliently when some keys may be missing (binary-split fallback only on explicit 404; 500/timeout/connection errors fail instead of masquerading as missing keys):
  `python -m vision_cli attr get <Comp.A> <Comp.B> --partial --json`
- Sample arbitrary runtime attributes passively (**prefer `--shm <name>` or `--shm auto --project <proj>` for zero-tear `atomic=true, sync_status=exact` frames without 18066/WebApi polling**; falls back to counter/polling when no SHM is mounted). `--warmup-frames` is excluded from statistics and `--save-csv`/`--save-report` write local evidence:
  `python -m vision_cli attr sample [--shm auto --project <proj>] [<Comp.A>] --frames 10 --warmup-frames 2 --save-report report.json --save-csv report.csv --compact --json`
- Without an explicit `--sync-counter`, `--sync-comp`, or `--sync-attr`, the sampler first selects a counter from an image-source/camera component (prefer `发送帧数`/`采集帧数`); it never silently defaults to a `检测结果综合-*` aggregate counter. If no source counter is available, rows are polling observations and cannot guarantee one row per processed frame; numeric summaries include p95 and counter-gap diagnostics when synchronized.
- Never write attributes without `--strict` in automated loops:
  `python -m vision_cli attr set <Comp.Attr>=<Val> --strict --json`
- `--strict` now defaults to **checkpoint + rollback on write failure**: the CLI snapshots the target component(s) under `.state/checkpoints/` before writing. Disable with `--no-checkpoint`; non-strict writes can opt in with `--checkpoint` (or just `--rollback-on-failure`, which now creates the checkpoint it needs). Receipts add `checkpoint_id`, `checkpoint_components`, and a `checkpoint` object without changing existing fields.
- Optional postflight verification after a successful set:
  `python -m vision_cli attr set <Comp.Attr>=<Val> --strict --verify "<Comp.Attr>=<Expected>" --verify-frames 2 --rollback-on-postflight-failure --json`
  The receipt gains `postflight: {ok, checks[], frames}`. A mismatch fails the command with `partial=true`; `--rollback-on-postflight-failure` also restores the checkpoint and reports `rollback`. Postflight runs before `--persist`, so a failed check never queues XML changes.
- Every JSON envelope may carry top-level `write_state`: `unchanged | verified | rejected | mismatch | unknown`. Prefer it over inferring from `ok`; `attr set` additionally reports `scope_states` (`runtime` / `disk`) because one write can change the host without touching XML.
- Preview receipts also carry top-level `next` with the exact argv that applies the change (`reason: "apply_preview"`). Parse failures carry `data.issue` plus `data.missing` / `data.domain` / `data.action`, so you can retry with the right arguments instead of parsing prose.
- Note: `attr set` writes only to host runtime memory (`persisted_to_xml: false`). Native writes always perform an independent readback; the setter's own `updated` map is not accepted as evidence. Pass `--persist` to queue verified values into `.state/persist_plans/<project>.json` so `host stop` writes them safely to disk XML. Plans use locked atomic writes, version/hash tracking and conflict-aware merges; failed or skipped keys stay pending instead of being deleted.
- Automatic failure evidence: mutating commands and failures in `runtime`/`validation`/`conflict` phases write a bundle under `.state/evidence/<trace_id>/` with `command.json`, `result.json`, and optional `error.txt`. The error envelope exposes `data.evidence_dir` / top-level `evidence_dir`. Successful commands write nothing; plain `UsageError`/parse failures only write when `VCLI_EVIDENCE=1`. Evidence failures are swallowed and never mask the command error.
- Native generic commands are not silently emulated: without `MVP_ComponentCommand` support, `attr cmd` against `native://` returns `NATIVE_COMMAND_UNSUPPORTED`.
- Execute JSON platform command with automatic double-JSON decoding:
  `python -m vision_cli attr cmd '{"cmd":"test","params":{}}' --json`
- Capture fresh synchronized metrics + image (accepts `--comp <Comp>` alias & `--compact`; `--shape-only` fetches native vector geometry summary without exporting pixels; `--shm <name>` reads a zero-tear Win32 SPSC shared-memory atomic bundle emitted by an `atomic-shm` C script):
  `python -m vision_cli snap [--comp <Comp> | --shm <name>] --attrs "<A>,<B>" --wait 1.5 --sync-comp <SyncComp> [--shape-only] --out <path.jpg> --compact --json`
- Check `frame_identity.tier`: `native_atomic` (exclusively via `--shm` Win32 SPSC seq-lock, yielding `atomic=true`, `sync_status=exact`, monotonic `inspection_id`), `native_verified` (if component exposes a native frame ID), `capture_window_stable` (delta=1, stable across image capture), `counter_jump`, or `cached_read` (`--wait 0`). **Polling tiers (`native_verified` / `capture_window_stable` / etc.) are not atomic**: `frame_identity.atomic` stays `false`, and `image.atomic=false/sync_status=component_result`. Counter `1`/`1.0`/`01` are normalized; reset/wrap reuses old values instead of dropping frames permanently. If image capture returns empty, inspect `image_diagnostics.log_reasons` for GBK `GetAttrImg` errors.
- Native snaps include `image.shapes` (standard/actual/region summary); use `--full-shape` only when point sets are required. Unknown shape types report `raw_type` + `unsupported_shape_type` rather than guessed geometry.
- Note: Virtual cameras require `是否循环发送` / `启停开关` and `组件管理器.工作状态 == 正在运行` to advance frames.

## 3. Resident Daemon, Connect-Only Collection & Ring Buffers
- Start persistent resident daemon (supports in-process RPC via `--via-daemon` and holds background collector threads across short-lived CLI calls):
  `python -m vision_cli daemon start --json`
  `python -m vision_cli --via-daemon buffer list <project> --json`
  `python -m vision_cli daemon stop --json`
- Multi-camera collection must name every source explicitly; missing/duplicate `camera_id` is rejected instead of guessed:
  `python -m vision_cli collect start --project <p> --sources-file sources.json --json`

  Edge 客户端按 MVP 目录切换实例，监测组忽略旧 `transport` 设置，自动优先使用本实例 WebApi、再尝试本实例 Native；检测器读图独立回退，写操作不跨通道重试。查看 `stats[组ID].transport` 确认实际通道，定时组 `interval_ms`、`p95_ms` 是最近最多 500 个间隔的平均和 P95 周期（毫秒），不是图像帧率。Native ≤10 ms 默认按短批次检查工程和运行状态（最多 24 条，目标窗口 32 ms），校验失败整批丢弃，无法排除批内短暂切换后恢复。1 ms 单指标可用 `sample.burst`，旧桥自动使用 `get`。需逐次核对时将工作状态列为指标；同帧需求优先使用共享内存。
  `sources.json`: `[{"camera_id":"cam-top","snap_comp":"检测器-1"},{"camera_id":"cam-bottom","shm_name":"cam_bottom"}]`
  Daemon jobs persist under `.state/collector_jobs/` and running jobs are restored after restart; daemon start is single-instance via `.state/daemon/daemon.lock`. A warm kernel session can be held by the daemon via `/v1/native/open|request|close|status`.
- Persistent long-task Jobs (not collector jobs) are durable under `.state/jobs/<job_id>/`: `POST /v1/jobs {argv,priority,resources,max_retries,idempotent}` queues a CLI argv, `GET /v1/jobs[?status=&limit=]` / `GET /v1/jobs/<id>` inspect it, `GET /v1/jobs/<id>/events?after_seq=N` is a durable SSE backlog + live tail ending at `done`, and `POST /v1/jobs/<id>/control {action:pause|resume|cancel}` cooperates at safe checkpoints. One worker runs, priority is higher-first/FIFO, resource strings (e.g. `host:<name>`, `gpu:<id>`) lease atomically, and transient error codes retry only when `max_retries` allows. After a daemon restart, queued jobs resume; jobs that had started become `interrupted` unless explicitly idempotent and requeued. Token is required (`?token=` allowed for SSE only).
- Start a **Connect-Only** collector (never calls host start/stop; **auto-discovers project `atomic-shm` Win32 SPSC rings when `--comp`/`--watch-dir`/`--sources-json` are omitted**, skipping 18066/WebApi polling; also supports explicit `--shm`, `--watch-dir`, and `--comp` hybrid polling):
  `python -m vision_cli collect start --project <name> [--shm <shm_name|auto>] [--watch-dir <dir>] [--comp <Comp>] --max-items 200 --json`
  `python -m vision_cli collect status --json`
  `python -m vision_cli collect stop --json`
- Inspect, protect (`pin`), stitch grid collages (`collage`), prune, or stage isolated replay bundles from the ring buffer (eviction always drops oldest unpinned `ok` frames before `ng`, and never deletes `pinned=true` records):
  `python -m vision_cli buffer list <name> --status ng --limit 20 --json`
  `python -m vision_cli buffer collage <name> --status ng --limit 9 --json`
  `python -m vision_cli buffer pin <name> <capture_id> --note "inspect pin edge" --json`
  `python -m vision_cli buffer replay <name> --pinned-only --apply --json` (stages copies into `.state/replays/` without touching production XML; add `--execute` only when production host is stopped).
- Lock golden samples with expected targets (`target/tol`, `min/max`, `eq`) and run target + historical regression checks:
  `python -m vision_cli buffer baseline-set <name> --from-pinned --targets-json <targets.json> --apply --json`
  `python -m vision_cli buffer baseline-run <name> [--mode script|native|host|metrics --script <c_file> --algo <op>] --json`
  `python -m vision_cli buffer baseline-show <name> --json`

## 4. Runtime route selection

The runtime route has three independent dimensions:

```text
--transport auto|native|http
--execution auto|direct|daemon
--runtime-target auto|host|sandbox
```

`--runtime-target` is used instead of `--target` to avoid the existing `host status|state --target mvp|console` flag. `native` selects MVP 18066/bridge, `http` selects the compatibility WebApi, `daemon` reuses a resident session, and `sandbox` means an isolated headless kernel rather than the live host. Legacy flags remain compatible: `--local` means `execution=direct`, while `--via-daemon` means `execution=daemon`.

Never infer the actual route from the requested route. Automation should inspect `requested`, `actual`, `fallback`, and `fallback_reason`. Explicit native/daemon/sandbox requests must fail clearly when unsupported; an HTTP fallback must never be reported as native success.

### Testing stop rule

`host state`, `doctor`, `project acceptance`, `workspace verify`, and runtime readbacks already perform their own checks. Do not follow every successful read-only query with redundant file-existence or parser smoke tests. Add a focused test only for a changed contract/safety boundary, and use a real isolated host test only for lifecycle, Native 18066, WebAPI, device, or deployment changes. Run the full suite only for cross-cutting changes or an explicit request.
