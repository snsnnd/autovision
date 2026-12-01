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

## 3. One-Transaction Sync, Effect Tiers & Lifecycle
- Prefer `project sync <project> --plan <plan.json> --apply --json` (or `ProjectBuilder` in `harness`) so layout, orthogonal wires, tools, and strict validation run atomically.
- Always check `data.applied === true` and `data.effect_tier` (`previewed` vs `applied_to_disk`).
- Safe lifecycle management (`--apply` checks holder processes and automatically creates backups):
  - `python -m vision_cli project backup <proj> --apply --json`
  - `python -m vision_cli project restore <proj> --from-backup <dir> --apply --json`
  - `python -m vision_cli project rename <old> <new> --apply --json`
  - `python -m vision_cli project delete <proj> --apply --json`
- Compare against a target reference project via:
  `python -m vision_cli project diff <proj_a> <proj_b> --json`
