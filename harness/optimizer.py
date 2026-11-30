"""Stage 3: Guarded online parameter optimizer (grid + optional Agent-guided tuning)."""

from __future__ import annotations

import itertools
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

from .acceptance import AcceptanceSpec, SampleEvalSummary, SampleEvaluator
from .agents import AgentAdapter
from .executor import CliExecutor
from .guard import RecoveryAnchor, WriteGuard
from .pipeline import DEFAULT_OPTIMIZER_PROMPT, format_prompt_template

TUNE_CANDIDATE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "params": {"type": "object"},
        "rationale": {"type": "string"},
    },
    "required": ["params"],
}


@dataclass(frozen=True)
class TrialRecord:
    trial_index: int
    source: str
    params: dict[str, str]
    eval_summary: SampleEvalSummary | None
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "trial_index": self.trial_index,
            "source": self.source,
            "params": dict(self.params),
            "eval_summary": self.eval_summary.as_dict() if self.eval_summary else None,
            "error": self.error,
        }


@dataclass(frozen=True)
class OptimizationResult:
    ok: bool
    improved: bool
    baseline: SampleEvalSummary
    best_params: dict[str, str]
    best_eval: SampleEvalSummary
    trials: tuple[TrialRecord, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "improved": self.improved,
            "baseline": self.baseline.as_dict(),
            "best_params": dict(self.best_params),
            "best_eval": self.best_eval.as_dict(),
            "trials": [t.as_dict() for t in self.trials],
        }


class ParameterOptimizer:
    """Optimize tunable algorithm parameters on a live host under WriteGuard."""

    def __init__(
        self,
        executor: CliExecutor,
        evaluator: SampleEvaluator,
        *,
        agent: AgentAdapter | None = None,
        harness_root: Path | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        prompt_template: str | None = None,
        max_trials_override: int | None = None,
        enable_grid_search: bool = True,
        enable_agent_tune: bool = True,
    ) -> None:
        self.executor = executor
        self.evaluator = evaluator
        self.guard = WriteGuard(executor)
        self.agent = agent
        self.harness_root = harness_root
        self.on_event = on_event
        self.prompt_template = prompt_template or DEFAULT_OPTIMIZER_PROMPT
        self.max_trials_override = max_trials_override
        self.enable_grid_search = bool(enable_grid_search)
        self.enable_agent_tune = bool(enable_agent_tune)

    def optimize(
        self,
        project: str,
        spec: AcceptanceSpec,
        *,
        alias_map: Mapping[str, str] | None = None,
    ) -> OptimizationResult:
        aliases = alias_map or {}
        baseline = self.evaluator.evaluate(project, spec, alias_map=aliases, tag="baseline")
        self._emit({"type": "baseline_evaluated", "pass_rate": baseline.pass_rate, "passed": baseline.passed})

        best_eval = baseline
        best_params: dict[str, str] = {}
        trials: list[TrialRecord] = []

        if baseline.passed or not spec.tunable_params:
            return OptimizationResult(
                ok=baseline.passed,
                improved=False,
                baseline=baseline,
                best_params=best_params,
                best_eval=best_eval,
                trials=(),
            )

        # 1. Deterministic candidate combinations from tunable_params
        eff_max_rounds = (
            max(1, int(self.max_trials_override))
            if self.max_trials_override is not None
            else spec.max_optimize_rounds
        )
        resolved_params = [
            (_resolve_attr(p.attribute, aliases), p.candidates)
            for p in spec.tunable_params
            if p.candidates
        ]
        candidate_dicts: list[tuple[str, dict[str, str]]] = []
        if self.enable_grid_search and resolved_params:
            keys = [k for k, _ in resolved_params]
            for combo in itertools.product(*(vals for _, vals in resolved_params)):
                candidate_dicts.append(("grid", dict(zip(keys, combo))))
                if len(candidate_dicts) >= eff_max_rounds:
                    break

        trial_idx = 0
        for src, params in candidate_dicts:
            trial_idx += 1
            rec = self._run_trial(trial_idx, src, project, spec, params, aliases)
            trials.append(rec)
            if rec.eval_summary and _is_better(rec.eval_summary, best_eval):
                best_eval = rec.eval_summary
                best_params = dict(params)
                if best_eval.passed:
                    break

        # 2. Agent-guided fallback rounds if grid didn't pass and agent is available
        while self.enable_agent_tune and not best_eval.passed and self.agent is not None and trial_idx < eff_max_rounds:
            trial_idx += 1
            proposed = self._ask_agent_params(spec, best_eval, trials, aliases)
            if not proposed:
                break
            rec = self._run_trial(trial_idx, f"agent:{self.agent.name}", project, spec, proposed, aliases)
            trials.append(rec)
            if rec.eval_summary and _is_better(rec.eval_summary, best_eval):
                best_eval = rec.eval_summary
                best_params = dict(proposed)

        improved = _is_better(best_eval, baseline)
        return OptimizationResult(
            ok=best_eval.passed,
            improved=improved,
            baseline=baseline,
            best_params=best_params,
            best_eval=best_eval,
            trials=tuple(trials),
        )

    def _run_trial(
        self,
        index: int,
        source: str,
        project: str,
        spec: AcceptanceSpec,
        params: Mapping[str, str],
        aliases: Mapping[str, str],
    ) -> TrialRecord:
        anchors: list[RecoveryAnchor] = []
        try:
            for attr, val in params.items():
                mut = self.guard.mutate_runtime(project, attr, val)
                if mut.anchor is not None:
                    anchors.append(mut.anchor)
                if not mut.ok:
                    return TrialRecord(index, source, dict(params), None, error=mut.error)

            summary = self.evaluator.evaluate(project, spec, alias_map=aliases, tag=f"trial{index}")
            self._emit({
                "type": "optimize_trial",
                "trial": index,
                "source": source,
                "params": dict(params),
                "pass_rate": summary.pass_rate,
            })
            return TrialRecord(index, source, dict(params), summary)
        finally:
            for anchor in reversed(anchors):
                self.guard.restore(anchor)

    def _ask_agent_params(
        self,
        spec: AcceptanceSpec,
        best_eval: SampleEvalSummary,
        trials: list[TrialRecord],
        aliases: Mapping[str, str],
    ) -> dict[str, str] | None:
        if self.agent is None or self.harness_root is None:
            return None
        tunable_desc = [
            {"attribute": _resolve_attr(p.attribute, aliases), "description": p.description, "candidates": list(p.candidates)}
            for p in spec.tunable_params
        ]
        prompt = format_prompt_template(
            self.prompt_template,
            tunable=json.dumps(tunable_desc, ensure_ascii=False),
            best_eval=f"pass_rate={best_eval.pass_rate:.2f}, details={json.dumps(best_eval.as_dict(), ensure_ascii=False)[:3000]}",
            trials=json.dumps([t.as_dict() for t in trials[-4:]], ensure_ascii=False)[:2000],
        )
        res = self.agent.run_json(prompt, TUNE_CANDIDATE_SCHEMA, cwd=self.harness_root, timeout_s=90.0)
        if not res.ok or not isinstance(res.structured_output, Mapping):
            return None
        raw_params = res.structured_output.get("params")
        if not isinstance(raw_params, Mapping) or not raw_params:
            return None
        allowed = {_resolve_attr(p.attribute, aliases) for p in spec.tunable_params}
        filtered = {str(k): str(v) for k, v in raw_params.items() if str(k) in allowed}
        return filtered or None

    def _emit(self, event: dict[str, Any]) -> None:
        if self.on_event is not None:
            self.on_event(event)


def _resolve_attr(qualified: str, aliases: Mapping[str, str]) -> str:
    if "." not in qualified:
        return qualified
    comp, attr = qualified.split(".", 1)
    return f"{aliases.get(comp, comp)}.{attr}"


def _is_better(cand: SampleEvalSummary, incumbent: SampleEvalSummary) -> bool:
    if cand.pass_rate != incumbent.pass_rate:
        return cand.pass_rate > incumbent.pass_rate
    return cand.passed_count > incumbent.passed_count
