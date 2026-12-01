---
name: vcli
description: Progressive-disclosure CLI skill for MVPlatform vision engineering (algorithms, project building, background host control, runtime tuning, and snapshotting).
---

# vcli Agent Skill (Level 1 Index)

Always invoke `python -m vision_cli <domain> <action> --json`. Offline writes preview by default; `--apply` writes to disk.

## Command Domains
- `doctor` — Check `bin_win64`, `Com_dll/`, and running holder processes.
- `algo list|info|add` — Discover built-in MVP vision algorithms from `Com_dll/*.dll` + `.ui` schemas (`--lib`, `--category`), inspect inputs/links/outputs, and attach to detectors.
- `diagnose <project>` — 4-stage health check (`capture` -> `process` -> `aggregate` -> `output`), monitoring probes, and GBK error log triage.
- `catalog list|show` — Inspect all component types, DLL ownership, and donor templates.
- `project list|new|info|validate|resources|sync|diff|backup|restore|rename|delete` — Manage and compare MVP project XMLs (`--apply` creates automatic backups and returns `effect_tier`).
- `comp list|info|add|del|move|get|set|link` — Edit top-level components and `<LinkAttr>`.
- `tool list|info|add|del|move|set` — Edit detector tool chains.
- `route list|check|set|clear|slot-add` — Edit slot routes, multi-slot inputs, and orthogonal canvas lines.
- `host status|state|verify|start|stop|logs|cfg` — Control `MVPlatform.exe` / `MVP_Console.exe` (supports `--window minimized|hidden`, `host state` summary, and auto-persist on `host stop`).
- `attr list|info|get|set|cmd` — Live WebApi schema, verified attribute writes (`--persist` queues XML writeback), and `execute-cmd-json` (`attr cmd`).
- `snap <comp>` — Synchronized metric and image capture with tiered `frame_identity` (`native_verified` / `capture_window_stable` / `counter_jump` / `cached_read`) and automatic empty-image GBK log diagnostics.
- `skill list|show|context` — Load Level-2 topic guides or live environment snapshot.

## Progressive Disclosure (Load Only What You Need)
Run `python -m vision_cli skill show <topic> --json` (or `vcli_skill` in MCP):
- `algorithms` — Choosing & chaining built-in MVP algorithms + `<LinkAttr>`.
- `project-build` — Creating blueprints, expanding multi-input slots, wiring, and diffing.
- `host-runtime` — Background host startup, WebApi read/write, and `snap` frame sync.
- `acceptance-optimize` — E0–E3 verification, parameter tuning, and safe deployment.

Run `python -m vision_cli skill context [--project <name>] --json` to dynamically inspect ready algorithms and current host/project state on this machine.
