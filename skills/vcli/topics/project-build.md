# Topic: Project Building, Multi-Slot Expansion & Wiring

## 1. Key Structural Rules
- Every numbered instance `<Type>-<N>` (including `槽位连接线-N` and tools) MUST have a globally unique numeric suffix `N`.
- A connection requires ALL 3 layers to stay synchronized:
  1. Send slot's `<接收槽位列表>` (`TargetComp:TargetSlot;`)
  2. `槽位连接线-N` instance (`发送槽位`, `接收槽位`, `槽位类型`, orthogonal `区域位置`)
  3. `槽位连接线` factory's `创建的组件` list.
- Slot type codes: `1`=Image, `2`=Trigger, `3`=Int, `4`=String, `6`=Bool, `10`=MemBlock.

## 2. Multi-Branch Synthesizers (`检测结果综合`)
- Default templates often save only `检测结果接收槽位0` with `输入槽位个数=1`.
- Before wiring a 2nd detector, add `检测结果接收槽位1`:
  `python -m vision_cli route slot-add <project> <检测结果综合-N> --from-slot 检测结果接收槽位0 --as 检测结果接收槽位1 --apply --json`
- This automatically updates `输入槽位个数`.

## 3. One-Transaction Sync, Declarative Blueprints, Effect Tiers & Lifecycle
- Prefer `project blueprint-apply --spec <bp.json> --apply --json` (computes DAG canvas layout, orthogonal wires, slot expansion, and validates in one transaction) or `project blueprint-export <proj> --json` to reverse-engineer an existing XML into a concise blueprint JSON.
- Lower-level plan execution: `project sync <project> --plan <plan.json> --apply --json`.
- For a missing `VerifyFileLen` in a native export, preview the standalone `{"repair_verify_len":true}` plan with `project sync <project> --plan repair.json --verbose`. Stop the host before `--apply`, then validate with `--strict --with-resources`. Never bind `图像检测器.用户注释` via `LinkAttr`; strict validation rejects it.
- `route set ... --line` auto-computes orthogonal coordinates when source/target rects are laid out left-to-right and `--points` is omitted (explicit `--points` format: `"n,(x1,y1),(x2,y2),..."`).
- `tool del <project> <detector> <tool> --apply --json` cleans display tool refs and purges the orphan tool node by default (pass `--keep-component` to retain the XML node).
- Always check `data.applied === true` and `data.effect_tier` (`previewed` vs `applied_to_disk`).
- `project validate --strict --with-resources` now also reports `companion` (missing `.c`/`.mem`/`.ui` references) and `readiness.companion`; `project acceptance` remains the read-only deployability gate.
- Offline writes (`ProjectDocument.commit`, restore/rename/delete) take a cross-process lock in the user-level `~/.vision_cli/.locks/` directory (independent of `--state-dir`, so two CLIs writing the same project still exclude each other); lock contention returns `ConflictError` instead of racing another CLI.
- Safe lifecycle management (`--apply` checks holder processes and automatically creates backups):
  - `python -m vision_cli project backup <proj> --apply --json`
  - `python -m vision_cli project restore <proj> --from-backup <dir> --apply --json`
  - `python -m vision_cli project rename <old> <new> --apply --json`
  - `python -m vision_cli project delete <proj> --apply --json`
- Compare against a target reference project via:
  `python -m vision_cli project diff <proj_a> <proj_b> --json`
