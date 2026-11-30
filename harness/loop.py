"""Full-lifecycle spec-driven Harness Loop (Plan -> Build/Verify -> Advisory/Optimize -> Human Review -> Deploy & Share)."""

from __future__ import annotations

import json
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

from vision_cli.config import RuntimeConfig
from vision_cli.domains import skill as skill_dom

from .acceptance import (
    AcceptanceSpec,
    SampleEvalSummary,
    SampleEvaluator,
    build_advisory_report,
)
from .agents import AgentAdapter, AgentRegistry, AgentResponse
from .blueprint import BuildOutcome, ProjectBlueprint, ProjectBuilder
from .compare import compare_projects
from .deployer import ProjectDeployer, package_evidence_bundle
from .evidence import EvidencePackageWriter
from .executor import CliExecutor
from .gate import ExecutionPolicy
from .observability import analyze_project_observability
from .optimizer import OptimizationResult, ParameterOptimizer
from .pipeline import (
    DEFAULT_BLUEPRINT_PROMPT,
    DEFAULT_OPTIMIZER_PROMPT,
    DEFAULT_REPAIR_PROMPT,
    format_prompt_template,
    load_harness_prompts,
    load_pipeline_config,
)
from .share import build_project_brief_markdown, export_project_share_bundle
from .verifiers import HostVerifier

BLUEPRINT_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "project": {"type": "string"},
        "default_from_project": {"type": ["string", "null"]},
        "ensure_webapi": {"type": "boolean"},
        "webapi_port": {"type": "integer"},
        "overwrite": {"type": "boolean"},
        "nodes": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "alias": {"type": "string"},
                    "type": {"type": "string"},
                    "from_project": {"type": ["string", "null"]},
                    "from_instance": {"type": ["string", "null"]},
                    "canvas": {"type": ["boolean", "null"]},
                    "props": {"type": "object"},
                    "links": {"type": "object"},
                    "tools": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "type": {"type": "string"},
                                "alias": {"type": ["string", "null"]},
                                "from_project": {"type": ["string", "null"]},
                                "from_instance": {"type": ["string", "null"]},
                                "props": {"type": "object"},
                            },
                            "required": ["type"],
                        },
                    },
                },
                "required": ["alias", "type"],
            },
        },
        "edges": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "source": {"type": "string"},
                    "target": {"type": "string"},
                    "slot_type": {"type": "string"},
                    "create": {"type": "boolean"},
                },
                "required": ["source", "target"],
            },
        },
        "rationale": {"type": "string"},
    },
    "required": ["project", "nodes", "edges"],
}


@dataclass(frozen=True)
class IterationRecord:
    iteration: int
    agent_response: AgentResponse | None
    blueprint: dict[str, Any] | None
    build_outcome: BuildOutcome | None
    compare_outcome: Mapping[str, Any] | None
    eval_outcome: Mapping[str, Any] | None = None
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "iteration": self.iteration,
            "agent_response": self.agent_response.as_dict() if self.agent_response else None,
            "blueprint": self.blueprint,
            "build_outcome": self.build_outcome.as_dict() if self.build_outcome else None,
            "compare_outcome": dict(self.compare_outcome) if self.compare_outcome is not None else None,
            "eval_outcome": dict(self.eval_outcome) if self.eval_outcome is not None else None,
            "error": self.error,
        }


@dataclass
class LoopResult:
    ok: bool
    project: str
    agent_name: str
    iterations: list[IterationRecord] = field(default_factory=list)
    final_blueprint: dict[str, Any] | None = None
    final_build: BuildOutcome | None = None
    final_compare: Mapping[str, Any] | None = None
    final_eval: Mapping[str, Any] | None = None
    final_optimize: Mapping[str, Any] | None = None
    final_deploy: Mapping[str, Any] | None = None
    review_status: str = "approved"  # "approved" | "pending_human_review" | "blocked"
    advisory_report: Mapping[str, Any] | None = None
    monitoring: Mapping[str, Any] | None = None
    evidence_dir: Path | None = None
    share_dir: Path | None = None
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "project": self.project,
            "agent_name": self.agent_name,
            "review_status": self.review_status,
            "reason": self.reason,
            "iteration_count": len(self.iterations),
            "iterations": [item.as_dict() for item in self.iterations],
            "final_blueprint": self.final_blueprint,
            "final_build": self.final_build.as_dict() if self.final_build else None,
            "final_compare": dict(self.final_compare) if self.final_compare is not None else None,
            "final_eval": dict(self.final_eval) if self.final_eval is not None else None,
            "final_optimize": dict(self.final_optimize) if self.final_optimize is not None else None,
            "final_deploy": dict(self.final_deploy) if self.final_deploy is not None else None,
            "advisory_report": dict(self.advisory_report) if self.advisory_report is not None else None,
            "monitoring": dict(self.monitoring) if self.monitoring is not None else None,
            "evidence_dir": str(self.evidence_dir) if self.evidence_dir else None,
            "share_dir": str(self.share_dir) if self.share_dir else None,
        }


class VisionHarnessLoop:
    """Full-lifecycle vision project Harness with soft-advisory acceptance, monitoring, and share packaging."""

    def __init__(
        self,
        harness_root: str | Path,
        *,
        agent: AgentAdapter | str = "pi",
        agent_options: Mapping[str, Any] | None = None,
        registry: AgentRegistry | None = None,
        bin_dir: str | Path | None = None,
        project_dir: str | Path | None = None,
        state_dir: str | Path | None = None,
    ) -> None:
        self.harness_root = Path(harness_root).resolve()
        self.cfg = RuntimeConfig.load(bin_dir=bin_dir, project_dir=project_dir, state_dir=state_dir)
        self.registry = registry or AgentRegistry()
        self.agent_options = dict(agent_options or {})
        self.agent: AgentAdapter = (
            self.registry.create(agent, **self.agent_options) if isinstance(agent, str) else agent
        )

    def run(
        self,
        goal: str,
        project: str,
        *,
        reference_project: str | None = None,
        acceptance: AcceptanceSpec | Mapping[str, Any] | None = None,
        max_iterations: int | None = None,
        allow_apply: bool = False,
        allow_live: bool = False,
        auto_approve: bool = False,
        overwrite: bool = False,
        evidence_dir: str | Path | None = None,
        share_dir: str | Path | None = None,
        timeout_s: float = 180.0,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        pipeline_config: list[Mapping[str, Any]] | None = None,
        prompts: Mapping[str, str] | None = None,
    ) -> LoopResult:
        eff_pipeline = (
            [dict(s) for s in pipeline_config]
            if pipeline_config is not None
            else load_pipeline_config(self.cfg.state_dir)
        )
        stages_by_id = {
            str(s.get("id")): dict(s)
            for s in eff_pipeline
            if isinstance(s, Mapping) and s.get("id")
        }
        stage_order = [
            str(s.get("id"))
            for s in eff_pipeline
            if isinstance(s, Mapping) and s.get("id")
        ]
        def _sub_enabled(stage_cfg: Mapping[str, Any], sub_id: str, default: bool = True) -> bool:
            for item in stage_cfg.get("substeps") or []:
                if isinstance(item, Mapping) and item.get("id") == sub_id:
                    return bool(item.get("enabled", default))
            return default

        plan_cfg = stages_by_id.get("plan_build", {})
        plan_params = dict(plan_cfg.get("params") or {})
        eff_max_iterations = (
            int(max_iterations)
            if max_iterations is not None
            else int(plan_params.get("max_iterations") or 3)
        )
        if not _sub_enabled(plan_cfg, "auto_repair_loop", True):
            eff_max_iterations = 1
        if eff_max_iterations < 1:
            raise ValueError("max_iterations must be >= 1")
        ensure_webapi_default = bool(plan_params.get("ensure_webapi", True))
        inject_skill_ctx = _sub_enabled(plan_cfg, "inject_skill_context", True)

        compare_cfg = stages_by_id.get("compare", {"enabled": True, "params": {}})
        compare_enabled = bool(compare_cfg.get("enabled", True))
        compare_params = dict(compare_cfg.get("params") or {})

        verify_cfg = stages_by_id.get("verify_live", {"enabled": True, "params": {}})
        verify_enabled = bool(verify_cfg.get("enabled", True))
        verify_params = dict(verify_cfg.get("params") or {})
        verify_window_mode = str(verify_params.get("window_mode") or "minimized")
        verify_host_webapi = _sub_enabled(verify_cfg, "verify_host_webapi", True)

        opt_cfg = stages_by_id.get("optimize", {"enabled": True, "params": {}})
        opt_enabled = bool(opt_cfg.get("enabled", True))
        opt_params = dict(opt_cfg.get("params") or {})
        opt_max_trials = opt_params.get("max_trials")
        opt_grid_enabled = _sub_enabled(opt_cfg, "grid_search", True)
        opt_agent_enabled = _sub_enabled(opt_cfg, "pi_guided_tune", True)

        hr_cfg = stages_by_id.get("human_review", {"enabled": True, "params": {}})
        hr_enabled = bool(hr_cfg.get("enabled", True))
        hr_params = dict(hr_cfg.get("params") or {})
        eff_auto_approve = bool(auto_approve or (not hr_enabled) or hr_params.get("auto_approve", False))

        ds_cfg = stages_by_id.get("deploy_share", {"enabled": True, "params": {}})
        ds_enabled = bool(ds_cfg.get("enabled", True))
        ds_params = dict(ds_cfg.get("params") or {})
        ds_export_share = bool(ds_params.get("export_share", True))
        ds_monitoring_enabled = _sub_enabled(ds_cfg, "generate_monitoring", True)

        eff_prompts = load_harness_prompts(self.cfg.state_dir)
        if prompts:
            eff_prompts.update({str(k): str(v) for k, v in prompts.items() if v is not None})
        bp_template = eff_prompts.get("blueprint_system") or DEFAULT_BLUEPRINT_PROMPT
        repair_template = eff_prompts.get("repair_feedback") or DEFAULT_REPAIR_PROMPT
        opt_template = eff_prompts.get("optimizer_tune") or DEFAULT_OPTIMIZER_PROMPT

        acc_spec = (
            AcceptanceSpec.from_mapping(acceptance)
            if isinstance(acceptance, Mapping)
            else acceptance
        )
        eff_ref = reference_project or (acc_spec.reference_project if acc_spec else None)
        require_struct_match = bool(
            (acc_spec.require_structural_match if acc_spec else False)
            or compare_params.get("require_structural_match", False)
        )

        policy = (
            ExecutionPolicy.full(allowed_projects=(project,), allow_apply=allow_apply)
            if allow_live
            else ExecutionPolicy.offline_build(allowed_projects=(project,), allow_apply=allow_apply)
        )
        builder = ProjectBuilder(
            self.harness_root,
            policy=policy,
            bin_dir=self.cfg.bin_dir,
            project_dir=self.cfg.project_dir,
            state_dir=self.cfg.state_dir,
        )
        mcp_argv = self._mcp_server_argv(eff_ref)
        skill_ctx = (
            self._collect_skill_context(eff_ref)
            if inject_skill_ctx
            else {"topics": [], "index_markdown": "", "ready_algorithms": [], "library_algorithms": [], "ready_flow_components": [], "project": None}
        )

        history: list[IterationRecord] = []
        last_feedback: str | None = None

        for idx in range(1, eff_max_iterations + 1):
            self._emit(on_event, stage="plan", iteration=idx, project=project, agent=self.agent.name)
            prompt = self._build_prompt(
                goal=goal,
                project=project,
                reference_project=eff_ref,
                overwrite=overwrite,
                skill_ctx=skill_ctx,
                acceptance=acc_spec,
                iteration=idx,
                feedback=last_feedback,
                prompt_template=bp_template,
            )
            agent_res = self.agent.run_json(
                prompt,
                BLUEPRINT_JSON_SCHEMA,
                cwd=self.harness_root,
                mcp_server_argv=mcp_argv,
                timeout_s=timeout_s,
            )
            if not agent_res.ok or not isinstance(agent_res.structured_output, Mapping):
                err = agent_res.error or "agent did not produce a valid blueprint JSON"
                history.append(IterationRecord(idx, agent_res, None, None, None, error=err))
                last_feedback = format_prompt_template(
                    repair_template,
                    stage="plan",
                    error=err,
                    details="agent did not emit valid blueprint JSON",
                )
                continue

            bp_raw = dict(agent_res.structured_output)
            bp_raw["project"] = project
            bp_raw["overwrite"] = overwrite or (idx > 1 and allow_apply)
            bp_raw.setdefault("ensure_webapi", ensure_webapi_default)
            self._emit(on_event, stage="build", iteration=idx, project=project, nodes=len(bp_raw.get("nodes", [])))
            try:
                bp = ProjectBlueprint.from_mapping(bp_raw)
                build_out = builder.build(bp, apply=allow_apply)
            except Exception as exc:
                err = f"blueprint compile/build failed: {exc}"
                history.append(IterationRecord(idx, agent_res, bp_raw, None, None, error=err))
                last_feedback = format_prompt_template(
                    repair_template,
                    stage="compile",
                    error=err,
                    details="check blueprint node/tool/edge schema",
                )
                continue

            if not build_out.ok:
                err = build_out.error or "build verification failed"
                history.append(IterationRecord(idx, agent_res, bp_raw, build_out, None, error=err))
                static_str = json.dumps(build_out.static_verify.as_dict(), ensure_ascii=False) if build_out.static_verify else "none"
                last_feedback = format_prompt_template(
                    repair_template,
                    stage="build",
                    error=err,
                    details=f"Static verify: {static_str}",
                )
                continue

            cmp_out: dict[str, Any] | None = None
            obs_plan: Mapping[str, Any] | None = None
            mon_summary: dict[str, Any] | None = None
            eval_dict: dict[str, Any] | None = None
            opt_res: OptimizationResult | None = None
            deploy_out: dict[str, Any] | None = None
            advisory_report: dict[str, Any] | None = None
            review_status = (
                "approved"
                if (eff_auto_approve or not (allow_apply and allow_live and verify_enabled and acc_spec and acc_spec.samples))
                else "pending_human_review"
            )

            gate_failed = False
            ordered_gates = [s for s in stage_order if s in ("compare", "verify_live")]
            for default_gate in ("compare", "verify_live"):
                if default_gate not in ordered_gates:
                    ordered_gates.append(default_gate)

            for gate in ordered_gates:
                if gate == "compare" and compare_enabled and eff_ref and allow_apply:
                    self._emit(on_event, stage="compare", iteration=idx, project=project, reference=eff_ref)
                    cmp_exec = CliExecutor(
                        self.harness_root,
                        policy=ExecutionPolicy.read_only(allowed_projects=(project, eff_ref)),
                        bin_dir=self.cfg.bin_dir,
                        project_dir=self.cfg.project_dir,
                        state_dir=self.cfg.state_dir,
                    )
                    cmp_out = compare_projects(cmp_exec, project, eff_ref)
                    if require_struct_match and not cmp_out.get("equivalent", False):
                        err = f"structural mismatch against reference project {eff_ref}"
                        history.append(IterationRecord(idx, agent_res, bp_raw, build_out, cmp_out, error=err))
                        last_feedback = format_prompt_template(
                            repair_template,
                            stage="compare",
                            error=err,
                            details=json.dumps(cmp_out, ensure_ascii=False),
                        )
                        gate_failed = True
                        break
                elif gate == "verify_live" and verify_enabled and allow_apply and allow_live and acc_spec and acc_spec.samples:
                    if obs_plan is None:
                        obs_plan = analyze_project_observability(self.cfg, project)
                        mon_summary = {
                            "heartbeat_attr": obs_plan["monitor_profile"].get("heartbeat_attr"),
                            "stage_probes": obs_plan["monitor_profile"].get("stage_probes"),
                            "qapp_bindings": obs_plan["qapp_bindings"],
                        }
                    self._emit(on_event, stage="verify_live", iteration=idx, project=project, samples=len(acc_spec.samples))
                    (
                        live_ok,
                        eval_summary,
                        opt_res,
                        deploy_out,
                        advisory_report,
                        review_status,
                        live_err,
                    ) = self._run_live_stages(
                        builder=builder,
                        goal=goal,
                        project=project,
                        acc_spec=acc_spec,
                        alias_map=build_out.instance_map,
                        reference_project=eff_ref,
                        iteration=idx,
                        auto_approve=eff_auto_approve,
                        on_event=on_event,
                        evidence_dir=evidence_dir,
                        share_dir=share_dir if (ds_enabled and ds_export_share) else None,
                        loop_history=history,
                        agent_res=agent_res,
                        bp_raw=bp_raw,
                        build_out=build_out,
                        cmp_out=cmp_out,
                        obs_plan=obs_plan,
                        window_mode=verify_window_mode,
                        verify_host_webapi=verify_host_webapi,
                        optimize_enabled=opt_enabled,
                        optimize_max_trials=int(opt_max_trials) if opt_max_trials is not None else None,
                        optimize_prompt_template=opt_template,
                        optimize_grid_enabled=opt_grid_enabled,
                        optimize_agent_enabled=opt_agent_enabled,
                        deploy_enabled=ds_enabled,
                    )
                    eval_dict = eval_summary.as_dict() if eval_summary else None
                    if not live_ok:
                        err = live_err or "live acceptance/optimization failed"
                        history.append(
                            IterationRecord(idx, agent_res, bp_raw, build_out, cmp_out, eval_outcome=eval_dict, error=err)
                        )
                        last_feedback = format_prompt_template(
                            repair_template,
                            stage="verify_live",
                            error=err,
                            details=f"Eval summary: {json.dumps(eval_dict, ensure_ascii=False) if eval_dict else 'none'}",
                        )
                        gate_failed = True
                        break

            if gate_failed:
                continue

            if allow_apply and ds_monitoring_enabled and obs_plan is None:
                obs_plan = analyze_project_observability(self.cfg, project)
                mon_summary = {
                    "heartbeat_attr": obs_plan["monitor_profile"].get("heartbeat_attr"),
                    "stage_probes": obs_plan["monitor_profile"].get("stage_probes"),
                    "qapp_bindings": obs_plan["qapp_bindings"],
                }

            history.append(IterationRecord(idx, agent_res, bp_raw, build_out, cmp_out, eval_outcome=eval_dict))
            result = LoopResult(
                ok=True,
                project=project,
                agent_name=self.agent.name,
                iterations=history,
                final_blueprint=bp_raw,
                final_build=build_out,
                final_compare=cmp_out,
                final_eval=(opt_res.best_eval.as_dict() if opt_res else eval_dict),
                final_optimize=(opt_res.as_dict() if opt_res else None),
                final_deploy=deploy_out,
                review_status=review_status,
                advisory_report=advisory_report,
                monitoring=mon_summary,
                reason="pending_human_review" if review_status == "pending_human_review" else "converged",
            )
            if deploy_out and deploy_out.get("evidence_dir"):
                result.evidence_dir = Path(deploy_out["evidence_dir"])
            else:
                result.evidence_dir = self._write_offline_artifacts(
                    evidence_dir=evidence_dir,
                    result=result,
                    obs_plan=obs_plan,
                    goal=goal,
                    blueprint=bp_raw,
                )

            resolved_share = self._maybe_export_share(
                allow_apply=allow_apply and ds_enabled and ds_export_share,
                share_dir=share_dir,
                deploy_out=deploy_out,
                project=project,
                goal=goal,
                blueprint=bp_raw,
                advisory_report=advisory_report,
                review_status=review_status,
            )
            result.share_dir = resolved_share
            self._emit(on_event, stage="done", ok=True, project=project, iterations=idx, review_status=review_status)
            return result

        final_rec = history[-1] if history else None
        result = LoopResult(
            ok=False,
            project=project,
            agent_name=self.agent.name,
            iterations=history,
            final_blueprint=final_rec.blueprint if final_rec else None,
            final_build=final_rec.build_outcome if final_rec else None,
            final_compare=final_rec.compare_outcome if final_rec else None,
            final_eval=final_rec.eval_outcome if final_rec else None,
            review_status="blocked",
            reason=final_rec.error if final_rec and final_rec.error else "max_iterations reached",
        )
        result.evidence_dir = self._write_evidence(evidence_dir, result)
        self._emit(on_event, stage="done", ok=False, project=project, reason=result.reason, review_status="blocked")
        return result

    def _run_live_stages(
        self,
        *,
        builder: ProjectBuilder,
        goal: str,
        project: str,
        acc_spec: AcceptanceSpec,
        alias_map: Mapping[str, str],
        reference_project: str | None,
        iteration: int,
        auto_approve: bool,
        on_event: Callable[[dict[str, Any]], None] | None,
        evidence_dir: str | Path | None,
        share_dir: str | Path | None,
        loop_history: list[IterationRecord],
        agent_res: AgentResponse,
        bp_raw: dict[str, Any],
        build_out: BuildOutcome,
        cmp_out: Mapping[str, Any] | None,
        obs_plan: Mapping[str, Any] | None,
        window_mode: str = "minimized",
        verify_host_webapi: bool = True,
        optimize_enabled: bool = True,
        optimize_max_trials: int | None = None,
        optimize_prompt_template: str | None = None,
        optimize_grid_enabled: bool = True,
        optimize_agent_enabled: bool = True,
        deploy_enabled: bool = True,
    ) -> tuple[
        bool,
        SampleEvalSummary | None,
        OptimizationResult | None,
        dict[str, Any] | None,
        dict[str, Any] | None,
        str,
        str | None,
    ]:
        exec_cli = builder.executor
        start_res = exec_cli.run(
            ["host", "start", "--project", project, "--window", window_mode, "--run"],
            timeout_s=90.0,
            background_possible=True,
        )
        if not start_res.ok:
            return False, None, None, None, None, "blocked", start_res.error or "host start failed"

        artifacts: list[Path] = []
        with tempfile.TemporaryDirectory(prefix="vcli_eval_") as tmp_dir:
            snap_dir = Path(tmp_dir)
            try:
                if verify_host_webapi:
                    hv = HostVerifier(exec_cli).verify(project)
                    if not hv.passed:
                        exec_cli.run(["host", "stop", "--discard"], timeout_s=20.0)
                        return False, None, None, None, None, "blocked", hv.summary

                evaluator = SampleEvaluator(exec_cli, snap_dir=snap_dir)
                baseline_eval = evaluator.evaluate(
                    project,
                    acc_spec,
                    alias_map=alias_map,
                    tag=f"iter{iteration}",
                )
                eval_summary = baseline_eval

                opt_res: OptimizationResult | None = None
                best_params: dict[str, str] = {}
                if optimize_enabled and acc_spec.tunable_params and (not eval_summary.passed or acc_spec.max_optimize_rounds > 0):
                    self._emit(
                        on_event,
                        stage="optimize",
                        iteration=iteration,
                        project=project,
                        baseline_pass_rate=eval_summary.pass_rate,
                    )
                    optimizer = ParameterOptimizer(
                        exec_cli,
                        evaluator,
                        agent=self.agent,
                        harness_root=self.harness_root,
                        on_event=on_event,
                        prompt_template=optimize_prompt_template,
                        max_trials_override=optimize_max_trials,
                        enable_grid_search=optimize_grid_enabled,
                        enable_agent_tune=optimize_agent_enabled,
                    )
                    opt_res = optimizer.optimize(project, acc_spec, alias_map=alias_map)
                    best_params = dict(opt_res.best_params)
                    eval_summary = opt_res.best_eval

                advisory = build_advisory_report(
                    acc_spec,
                    eval_summary,
                    recommended_params=best_params,
                    baseline=baseline_eval,
                )

                # Hard gate ONLY when user explicitly sets strict=True
                if acc_spec.strict and not eval_summary.passed:
                    exec_cli.run(["host", "stop", "--discard"], timeout_s=20.0)
                    return (
                        False,
                        eval_summary,
                        opt_res,
                        None,
                        advisory,
                        "blocked",
                        f"sample pass_rate {eval_summary.pass_rate:.2f} < min_pass_rate {acc_spec.min_pass_rate:.2f}",
                    )

                artifacts = [p for p in sorted(snap_dir.glob("*")) if p.is_file()]

                if not auto_approve:
                    # Soft-constraint default: pause at human gate with snapshots, advisory report & monitoring ready
                    exec_cli.run(["host", "stop", "--discard"], timeout_s=20.0)
                    self._emit(
                        on_event,
                        stage="human_review",
                        iteration=iteration,
                        project=project,
                        advisory_passed=eval_summary.passed,
                        recommended_params=best_params,
                    )
                    staged_ev = None
                    if evidence_dir is not None:
                        brief_md, _ = build_project_brief_markdown(
                            self.cfg,
                            project,
                            goal=goal,
                            blueprint=bp_raw,
                            advisory_report=advisory,
                            review_status="pending_human_review",
                            obs_plan=obs_plan,
                        )
                        staged_loop = LoopResult(
                            ok=True,
                            project=project,
                            agent_name=self.agent.name,
                            iterations=[
                                *loop_history,
                                IterationRecord(iteration, agent_res, bp_raw, build_out, cmp_out, eval_outcome=eval_summary.as_dict()),
                            ],
                            final_blueprint=bp_raw,
                            final_build=build_out,
                            final_compare=cmp_out,
                            final_eval=eval_summary.as_dict(),
                            final_optimize=(opt_res.as_dict() if opt_res else None),
                            review_status="pending_human_review",
                            advisory_report=advisory,
                            reason="pending_human_review",
                        )
                        staged_ev, _, _ = package_evidence_bundle(
                            evidence_dir,
                            {
                                **staged_loop.as_dict(),
                                "advisory_report": advisory,
                                "recommended_params": best_params,
                            },
                            obs_plan=obs_plan,
                            brief_md=brief_md,
                            artifacts=artifacts,
                        )
                    return (
                        True,
                        eval_summary,
                        opt_res,
                        {"ok": True, "review_status": "pending_human_review", "evidence_dir": str(staged_ev)} if staged_ev else None,
                        advisory,
                        "pending_human_review",
                        None,
                    )

                if not deploy_enabled:
                    exec_cli.run(["host", "stop", "--discard"], timeout_s=20.0)
                    return True, eval_summary, opt_res, None, advisory, "approved", None

                self._emit(on_event, stage="deploy", iteration=iteration, project=project, best_params=best_params)
                snapshot_loop = LoopResult(
                    ok=True,
                    project=project,
                    agent_name=self.agent.name,
                    iterations=[
                        *loop_history,
                        IterationRecord(iteration, agent_res, bp_raw, build_out, cmp_out, eval_outcome=eval_summary.as_dict()),
                    ],
                    final_blueprint=bp_raw,
                    final_build=build_out,
                    final_compare=cmp_out,
                    final_eval=eval_summary.as_dict(),
                    final_optimize=(opt_res.as_dict() if opt_res else None),
                    review_status="approved",
                    advisory_report=advisory,
                    reason="converged",
                )
                deploy_out = ProjectDeployer(exec_cli).deploy(
                    project,
                    best_params=best_params or None,
                    reference_project=reference_project,
                    evidence_dir=evidence_dir,
                    share_dir=share_dir,
                    goal=goal,
                    blueprint=bp_raw,
                    advisory_report=advisory,
                    review_status="approved",
                    report_extra={"loop": snapshot_loop.as_dict()},
                    artifacts=artifacts,
                )
                if not deploy_out.get("ok"):
                    return (
                        False,
                        eval_summary,
                        opt_res,
                        deploy_out,
                        advisory,
                        "blocked",
                        deploy_out.get("error") or "Stage 4 deploy verification failed",
                    )
                return True, eval_summary, opt_res, deploy_out, advisory, "approved", None
            except Exception as exc:
                exec_cli.run(["host", "stop", "--discard"], timeout_s=20.0)
                return False, None, None, None, None, "blocked", str(exc)

    def _mcp_server_argv(self, reference_project: str | None) -> list[str]:
        argv = [
            sys.executable,
            "-m",
            "harness.mcp_server",
            "--harness-root",
            str(self.harness_root),
            "--bin-dir",
            str(self.cfg.bin_dir),
            "--project-dir",
            str(self.cfg.project_dir),
            "--state-dir",
            str(self.cfg.state_dir),
        ]
        if reference_project:
            argv.extend(["--allowed-project", reference_project])
        return argv

    def _collect_skill_context(self, reference_project: str | None) -> dict[str, Any]:
        idx = skill_dom.skill_list(self.cfg).data
        ctx = skill_dom.skill_context(self.cfg, project=reference_project).data
        return {
            "topics": idx.get("topics", []),
            "index_markdown": idx.get("index_markdown", ""),
            "ready_algorithms": ctx.get("ready_algorithms", []),
            "library_algorithms": ctx.get("library_algorithms", []),
            "ready_flow_components": ctx.get("ready_flow_components", []),
            "project": ctx.get("project"),
        }

    @staticmethod
    def _build_prompt(
        *,
        goal: str,
        project: str,
        reference_project: str | None,
        overwrite: bool,
        skill_ctx: Mapping[str, Any],
        acceptance: AcceptanceSpec | None,
        iteration: int,
        feedback: str | None,
        prompt_template: str = DEFAULT_BLUEPRINT_PROMPT,
    ) -> str:
        topics_str = ", ".join(skill_ctx.get("topics", [])) or "none"
        header = format_prompt_template(
            prompt_template or DEFAULT_BLUEPRINT_PROMPT,
            iteration=iteration,
            project=project,
            overwrite=overwrite,
            goal=goal,
            topics=topics_str,
        )
        lines = [
            header,
            "",
            "Ready Algorithms (with XML template):",
            json.dumps(skill_ctx.get("ready_algorithms", []), ensure_ascii=False),
            "Component Library Algorithms Summary (Com_dll + .ui schemas):",
            json.dumps(skill_ctx.get("library_algorithms", []), ensure_ascii=False),
            "Ready Flow Components:",
            json.dumps(skill_ctx.get("ready_flow_components", []), ensure_ascii=False),
        ]
        if skill_ctx.get("index_markdown"):
            lines.append("\nLevel-1 Skill Overview:\n" + str(skill_ctx["index_markdown"])[:1600])
        if reference_project:
            lines.append(f"- Reference project for inspection/comparison: {reference_project}")
            if skill_ctx.get("project"):
                lines.append("Reference project summary: " + json.dumps(skill_ctx["project"], ensure_ascii=False))
        if acceptance and (acceptance.component or acceptance.attrs or acceptance.samples):
            lines.append(
                "\nSoft-Advisory Target Summary (for diagnostic guidance; human reviews final output): "
                + json.dumps(
                    {
                        "component": acceptance.component,
                        "attrs": list(acceptance.attrs),
                        "sample_count": len(acceptance.samples),
                        "tunable_params": [p.attribute for p in acceptance.tunable_params],
                    },
                    ensure_ascii=False,
                )
            )
        if feedback:
            lines.append(f"\nFeedback from previous iteration (fix these issues):\n{feedback}")
        return "\n".join(lines)

    def _write_offline_artifacts(
        self,
        *,
        evidence_dir: str | Path | None,
        result: LoopResult,
        obs_plan: Mapping[str, Any] | None,
        goal: str,
        blueprint: Mapping[str, Any] | None,
    ) -> Path | None:
        if evidence_dir is None:
            return None
        brief_md = None
        if obs_plan is not None:
            brief_md, _ = build_project_brief_markdown(
                self.cfg,
                result.project,
                goal=goal,
                blueprint=blueprint,
                advisory_report=result.advisory_report,
                review_status=result.review_status,
                obs_plan=obs_plan,
            )
        pkg_path, _, _ = package_evidence_bundle(
            evidence_dir,
            result.as_dict(),
            obs_plan=obs_plan,
            brief_md=brief_md,
        )
        return pkg_path

    def _maybe_export_share(
        self,
        *,
        allow_apply: bool,
        share_dir: str | Path | None,
        deploy_out: Mapping[str, Any] | None,
        project: str,
        goal: str,
        blueprint: Mapping[str, Any] | None,
        advisory_report: Mapping[str, Any] | None,
        review_status: str,
    ) -> Path | None:
        if share_dir is None or not allow_apply:
            return None
        if deploy_out and deploy_out.get("share_bundle"):
            return Path(deploy_out["share_bundle"]["share_dir"])
        out = export_project_share_bundle(
            self.cfg,
            project,
            share_dir,
            goal=goal,
            blueprint=blueprint,
            advisory_report=advisory_report,
            review_status=review_status,
        )
        return Path(out["share_dir"])

    @staticmethod
    def _emit(on_event: Callable[[dict[str, Any]], None] | None, **payload: Any) -> None:
        if on_event is not None:
            on_event(dict(payload))

    @staticmethod
    def _write_evidence(evidence_dir: str | Path | None, result: LoopResult) -> Path | None:
        if evidence_dir is None:
            return None
        return EvidencePackageWriter().write(evidence_dir, result.as_dict())
