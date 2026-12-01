# Topic: Background Host Control & Runtime Verification

## 1. Non-Intrusive Background Execution
- Start MVPlatform minimized without stealing focus (or hidden after open):
  `python -m vision_cli host start --project <name> --window minimized --run --ensure-webapi --json`
  `python -m vision_cli host start --project <name> --window hidden --run --json`
- Query aggregated host process, port, WebApi, active project, work state, and pending persist count:
  `python -m vision_cli host state --json`
- Verify host process path, loaded project (`组件管理器.当前工程名称`), WebApi, and component tree:
  `python -m vision_cli host verify --project <name> --json`
- Decode GBK logs without GUI inspection:
  `python -m vision_cli host logs --tail 50 --errors --json`
- Stop cleanly (auto-applies any queued `--persist` plan to XML unless `--no-persist` or `--save` is passed):
  `python -m vision_cli host stop --discard --json`

## 2. Runtime Attributes, Commands & Snapshots
- Never write attributes without `--strict` in automated loops:
  `python -m vision_cli attr set <Comp.Attr>=<Val> --strict --json`
- Note: `attr set` writes only to host runtime memory (`persisted_to_xml: false`). Pass `--persist` to queue the verified values into `.state/persist_plans/<project>.json` so `host stop` writes them safely to disk XML.
- Execute JSON platform command with automatic double-JSON decoding:
  `python -m vision_cli attr cmd '{"cmd":"test","params":{}}' --json`
- Capture fresh synchronized metrics + image:
  `python -m vision_cli snap <Comp> --attrs "<A>,<B>" --wait 1.5 --sync-comp <SyncComp> --out <path.jpg> --json`
- Check `frame_identity.tier`: `native_verified` (if component exposes a native frame ID), `capture_window_stable` (delta=1, stable across image capture), `counter_jump`, or `cached_read` (`--wait 0`). If image capture returns empty, inspect `image_diagnostics.log_reasons` for GBK `GetAttrImg` errors.
- Note: Virtual cameras require `是否循环发送` / `启停开关` and `组件管理器.工作状态 == 正在运行` to advance frames.
