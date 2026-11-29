---
name: cli-anything-mvp
description: Safe read-only Agent adapter for the existing VisionCLI MVP/PCP/QApp harness.
---

# cli-anything-mvp

This adapter wraps the existing `mvpcli`. It provides read-only inspection and
preview-only plans; it does not replace the VisionCLI domain core.

## Commands

```text
cli-anything-mvp status
cli-anything-mvp state
cli-anything-mvp catalog list [--detail]
cli-anything-mvp catalog show <component> [--runtime --instance <instance>]
cli-anything-mvp project list
cli-anything-mvp project validate <project> [--strict]
cli-anything-mvp project resources <project>
cli-anything-mvp plan validate <plan.json>
cli-anything-mvp plan preview <plan.json>
```

Output is a JSON envelope by default. Use `--human` for readable underlying output. The `result` field contains the JSON returned by VisionCLI.

## Agent rules

- Inspect with `catalog`, `project validate`, and `project resources` before proposing edits.
- Do not assume a component's DLL dependency is exact when `dependency_scope` says `template-project`.
- Do not add `--apply` to this adapter; phase 1 and phase 2 reject it.
- Use `plan validate` before `plan preview`; preview never writes工程文件.
- For writes, use the existing VisionCLI only after an explicit plan and confirmation.
- A successful process start is not a visual acceptance; use the existing `mvp accept` workflow for runtime evidence.
