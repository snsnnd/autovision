# Topic: Background Host Control & Runtime Verification

## 1. Non-Intrusive Background Execution
- Start MVPlatform minimized without stealing focus (or hidden after open):
  `python -m vision_cli host start --project <name> --window minimized --run --ensure-webapi --json`
  `python -m vision_cli host start --project <name> --window hidden --run --json`
- Verify host process path, loaded project (`组件管理器.当前工程名称`), WebApi, and component tree:
  `python -m vision_cli host verify --project <name> --json`
- Decode GBK logs without GUI inspection:
  `python -m vision_cli host logs --tail 50 --errors --json`
- Stop cleanly without touching project XML:
  `python -m vision_cli host stop --discard --json`

## 2. Runtime Attributes & Snapshots
- Never write attributes without `--strict` in automated loops:
  `python -m vision_cli attr set <Comp.Attr>=<Val> --strict --json`
- Capture fresh synchronized metrics + image:
  `python -m vision_cli snap <Comp> --attrs "<A>,<B>" --wait 1.5 --sync-comp <SyncComp> --out <path.jpg> --json`
- Note: Virtual cameras require `是否循环发送` / `启停开关` and `组件管理器.工作状态 == 正在运行` to advance frames.
