# Workspace — Local split/inventory materialization

Use `python -m vision_cli workspace ... --json`. No Hub network, host activation/lifecycle, XML rewriting, or automatic absolute-resource relocation occurs.

```powershell
python -m vision_cli workspace plan demo --source .state/split --json
python -m vision_cli workspace create demo --source .state/split --json
python -m vision_cli workspace create demo --source .state/split --apply --json
python -m vision_cli workspace plan demo --source .state/split --category project --category dependencies --json
python -m vision_cli workspace create imported --inventory .state/inventory.json --apply --json
python -m vision_cli workspace verify demo --json
python -m vision_cli workspace status demo --json
```

## Inputs

- `name` is one safe path segment. `--root` selects the parent; default target is `<state-dir>/workspaces/<name>`.
- plan/create require `--source` or `--inventory` (both may be supplied).
- `--source` is a split root: `project/<runtime-relative-path>`, `dependencies/<runtime-relative-path>`, `machine_config/<runtime-relative-path>`, optionally `evidence/` and `unknown/`. Category prefixes are removed during materialization. Do not pass a flat runtime directory as a split root.
- `--inventory` accepts env_snapshot v1 JSON and its original layout. Combined `--source` explicitly overrides inventory.root.
- Repeated `--category` selects categories. Defaults are project/dependencies/machine_config; evidence/unknown are opt-in.

## Safety

- Preview invokes only manifest building and read-only plan. Only **create --apply** calls the core writer.
- Existing identical files are retained (idempotent retries); different content or conflicting manifests are never overwritten. No force option exists.
- Holder processes block apply. Destination/source overlap, traversal, links/junctions, and targets inside installed bin directories are rejected.
- Core stores `.workspace/manifest.json`, `plan.json`, `state.json`, checks source baselines, and verifies copied hashes; CLI runs an additional read-only verification.
- Failures can retain copied files and failed state for retry. `partial=true` means inspect `data.target_dir`, `data.state`, `data.copied` and errors before acting. Never blindly remove an existing workspace on failure.

## JSON meaning

Check envelope `ok/returncode/operation/phase/error`. Operations are workspace.plan/create/verify/status; argparse errors retain cli.parse.

- Core result fields (`manifest_id`, files list, errors, totals, copied/already_present/state/verification) are preserved.
- No write: `applied=false`, `persisted_to_disk=false`, `effect_tier=previewed`.
- Successful create apply, including idempotent state updates: applied/persisted_to_disk true, effect_tier applied_to_disk.
- verify is always `apply=False`, `verification_scope=manifest_listed_files`: it checks listed files only. Extra files, empty directories, ACLs, and runtime/host correctness are outside scope.
- status reads metadata only. `state=missing|unmanaged|partial|unverified`, `integrity_checked=false`; `recorded_status=ready` is historical, not a fresh verification. Missing status succeeds.
- `hub_connected=false`, `host_activated=false` always. Backend is workspace (preferred core), workspace_store (compatible API), or workspace_metadata (status).
- Parameters/invalid input use code 2, blocked plans/conflicts 3, integrity/partial-copy failures 4, filesystem/core unavailable failures 5.

The core module `vision_cli.workspace` must be merged/installed; absence fails with structured runtime JSON, never silently performs a different copy mode. `vision_cli.workspace_store` is accepted only with the same v1 public API. Harness/MCP policy permissions are not automatically expanded. A manifest proves consistency, not authenticity or a runnable environment.

Developer API, generated registry index, and extension boundaries: `docs/cli/workspace.md`.
