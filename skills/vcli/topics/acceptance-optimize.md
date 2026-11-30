# Topic: Soft-Advisory Evaluation, Monitoring & Human-Approved Deployment

## 1. Evidence Levels & Soft-Constraint Philosophy
- **Hard Baseline (Must Pass)**: XML structure & `VerifyFileLen`, route/line consistency, library dependencies, and live host process/identity verification.
- **Soft Advisory (`strict=False` default)**: `AcceptanceSpec`, `SampleEvaluator`, and `ParameterOptimizer` act as diagnostic advisors (`E0–E3` metrics, confusion matrix `TP/TN/FP/FN`, snapshots, candidate trials). Because automated oracles cannot cover every field nuance, the human operator makes the final call at the `pending_human_review` gate unless `--auto-approve` or `strict=True` is explicitly set.

## 2. Observability, Human Gate & Share Packaging
1. **Observability-by-Design**: Every built project emits `monitor_profile.json` (4-stage probes: `capture -> process -> aggregate -> output`, heartbeat, log patterns) and QApp `输出显示_推荐.txt` bindings; use `vcli diagnose <project> --live` to pinpoint faults by stage.
2. **Guarded Parameter Trials**: `ParameterOptimizer` wraps every online candidate trial in `WriteGuard` (`RecoveryAnchor`) and restores cleanly after sampling.
3. **Human Approve & Deploy**: Operator inspects snapshots + `advisory_report` + `PROJECT_BRIEF.md`, then runs `python -m harness approve <project> --from-evidence <dir>` (or overrides `--param k=v`) to persist into XML (`--apply` + backup + `project validate --strict`).
4. **Portable Project Sharing**: `python -m harness share <project> --out <dir>` packages XML, auxiliary scripts, `monitor_profile.json`, `share_manifest.json`, and an engineering `PROJECT_BRIEF.md` summary.
