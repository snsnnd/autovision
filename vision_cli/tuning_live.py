"""Live-host component tuning backend for ``algo live-tune``.

This first backend reuses the already-tested online primitives
(``attr checkpoint`` / ``attr set --strict`` / ``attr sample`` / ``attr rollback``)
and evaluates candidates against the *running* host, so it works for components
whose behaviour depends on the full project pipeline (links, upstream tools,
camera frames).  An isolated-project host launcher can later reuse the same
candidate generation, scoring, constraint and result-row helpers.

Safety contract:

* without ``confirm_live`` the command is plan-only: no host writes, no
  checkpoint and no run record;
* in live mode the current host project is verified before any write, a
  checkpoint is always created before the first candidate, and the baseline is
  restored by default unless ``apply_best`` explicitly keeps the winner.
"""

from __future__ import annotations

import inspect
import math
import time
from pathlib import Path
from typing import Any, Callable

from . import (
    experiment_decision,
    progress_channel,
    search_space,
    search_strategies,
    tune_run_store,
)
from .config import RuntimeConfig
from .domains import algo as algo_dom
from .domains import runtime as rt_dom
from .envelope import CommandResult
from .errors import CliError, RuntimeFailure, UsageError, ValidationError


class TuneCancelled(CliError):
    """Structured cooperative cancellation for daemon tuning requests."""

    returncode = 130
    phase = "cancelled"
    default_code = "TUNE_CANCELLED"


def _resolve_control(control: Any | None) -> Any | None:
    """Use the explicit control object, else the thread-local daemon context."""
    return control if control is not None else progress_channel.get_control_context()


def _control_boundary(
    control: Any | None,
    progress: Callable[[str], None] | None,
    where: str,
    **details: Any,
) -> None:
    """Pause at a safe boundary; raise structured cancellation when requested."""
    if control is None:
        return
    if control.pause_point(progress=progress, where=where):
        raise TuneCancelled(
            f"调参已取消（{where}）",
            details={"cancelled_at": where, **details},
        )


def _attr_sample_control_kwargs(
    stop_event: Any | None,
    pause_event: Any | None,
) -> dict[str, Any]:
    """Forward cooperative stop/pause events only to primitives that accept them.

    Probing the signature keeps this forward compatible with older runtime
    builds and with test doubles that accept ``**kwargs``.
    """
    try:
        signature = inspect.signature(rt_dom.attr_sample)
    except (TypeError, ValueError):
        supported = {"stop_event", "pause_event"}
    else:
        params = signature.parameters
        if any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
        ):
            supported = {"stop_event", "pause_event"}
        else:
            supported = {
                name for name in ("stop_event", "pause_event") if name in params
            }
    kwargs: dict[str, Any] = {}
    if stop_event is not None and "stop_event" in supported:
        kwargs["stop_event"] = stop_event
    if pause_event is not None and "pause_event" in supported:
        kwargs["pause_event"] = pause_event
    return kwargs

PROJECT_ATTR = "组件管理器.当前工程名称"
_LEGACY_STRATEGIES = ("grid", "coordinate", "random")
_ADAPTIVE_STRATEGIES = frozenset({"tpe", "evolution", "gp"})
_STRATEGY_ALIASES = {"bayesian": "tpe"}
_STRATEGIES = (*_LEGACY_STRATEGIES, "tpe", "evolution", "gp")


def _canonical_strategy(strategy: str) -> str:
    """Normalise a strategy name; ``bayesian`` is an alias for ``tpe``."""
    key = str(strategy or "").strip().lower()
    key = _STRATEGY_ALIASES.get(key, key)
    if key not in _STRATEGIES:
        raise UsageError(
            "--strategy 可选 grid / coordinate / random / tpe / evolution / gp"
            "（bayesian 为 tpe 别名）"
        )
    return key


def _validate_early_stop(patience: int, min_delta: float) -> tuple[int, float]:
    """Validate early-stop controls up front so plan-only also rejects them."""
    if isinstance(patience, bool) or not isinstance(patience, int) or patience < 0:
        raise UsageError("early_stop_patience 必须是非负整数")
    try:
        delta = float(min_delta)
    except (TypeError, ValueError) as exc:
        raise UsageError("min_delta 必须是数字") from exc
    if not math.isfinite(delta) or delta < 0:
        raise UsageError("min_delta 必须是非负有限数字")
    return patience, delta

# Bridge/transport failures that mean the host vanished rather than one bad
# candidate (e.g. an invalid enum value).  Attribute failures keep the batch
# running; a lost host stops it cleanly and still attempts the checkpoint restore.
_HOST_LOST_CODES = frozenset({
    "BRIDGE_NOT_FOUND",
    "BRIDGE_START_FAILED",
    "BRIDGE_TIMEOUT",
    "BRIDGE_CRASHED",
    "BRIDGE_INVALID_JSON",
})


def _project_identity(value: Any) -> str:
    """Normalize ``...\\Project.xml`` / ``Project`` to a casefolded stem."""
    text = str(value or "").strip()
    if not text:
        return ""
    base = text.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    return Path(base).stem.casefold()


def _emit_progress(
    progress: Callable[[str], None] | None,
    line: str,
) -> None:
    """Best-effort progress line; a display callback never changes the outcome."""
    if progress is None:
        return
    try:
        progress(line)
    except Exception:  # noqa: BLE001 - progress is diagnostic only
        pass


def _short_metric(component: str, metric: str) -> str:
    prefix = f"{component}."
    return metric[len(prefix):] if metric.startswith(prefix) else metric


def _qualified_metric(component: str, metric: str) -> str:
    """Map a user metric to its ``组件.属性`` sampling key."""
    return metric if "." in metric else f"{component}.{metric}"


def _derive_metrics(normalized: dict[str, Any], explicit: list[str] | None) -> list[str]:
    """Resolve sampled metric names; explicit ``--metric`` always wins."""
    if explicit:
        metrics: list[str] = []
        for item in explicit:
            name = str(item or "").strip()
            if name and name not in metrics:
                metrics.append(name)
        if not metrics:
            raise UsageError("--metric 不能为空白")
        return metrics

    if normalized.get("aggregate") == "weighted_sum":
        metrics = []
        for term in normalized.get("terms") or []:
            name = str(term.get("metric") or "").strip()
            if name and name not in metrics:
                metrics.append(name)
        if metrics:
            return metrics
        raise UsageError("objective 未提供可采样的 metric")

    raise UsageError(
        "expression/script objective 必须显式提供 --metric（组件输出属性名，可重复）"
    )


def _normalize_constraints(constraints: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for index, raw in enumerate(constraints or [], start=1):
        if not isinstance(raw, dict):
            raise UsageError(f"--constraint[{index}] 必须是 JSON 对象")
        item = dict(raw)
        metric = str(item.get("metric") or "").strip()
        if not metric:
            raise UsageError(f"--constraint[{index}].metric 不能为空")
        item["metric"] = metric
        out.append(item)
    return out


def _is_host_lost(exc: BaseException) -> bool:
    if isinstance(exc, (ConnectionError, OSError)):
        return True
    if isinstance(exc, RuntimeFailure):
        code = str((getattr(exc, "details", {}) or {}).get("code") or "")
        if code in _HOST_LOST_CODES:
            return True
        message = str(exc)
        if any(token in message for token in ("无法连接", "连接失败", "连接被拒绝", "超时")):
            return True
    return False


def _verify_live_project(cfg: RuntimeConfig, project: str) -> dict[str, Any]:
    """Read the host's current project before any write; mismatch is fatal."""
    result = rt_dom.attr_get(cfg, [PROJECT_ATTR])
    values = result.data.get("values") or {}
    actual_value = values.get(PROJECT_ATTR)
    expected = _project_identity(project)
    actual = _project_identity(actual_value)
    if not expected or actual != expected:
        raise ValidationError(
            f"运行中宿主的当前工程与目标工程不一致: host={actual_value!r} "
            f"target={project!r}",
            details={
                "host_project": actual_value,
                "target_project": project,
                "expected_stem": expected,
                "actual_stem": actual,
                "attribute": PROJECT_ATTR,
            },
        )
    return {"host_project": actual_value, "target_project": project, "matched": True}


def _evaluate_live_candidate(
    cfg: RuntimeConfig,
    *,
    component: str,
    candidate_id: str,
    params: dict[str, str],
    sample_names: list[str],
    normalized_objective: dict[str, Any],
    constraints: list[dict[str, Any]],
    frames: int,
    warmup_frames: int,
    interval: float,
    settle_ms: int,
    stop_event: Any | None = None,
    pause_event: Any | None = None,
) -> tuple[dict[str, Any], bool, bool]:
    """Apply, sample and score one candidate. Never raises.

    Returns ``(row, host_lost, write_ok)``.  ``write_ok`` records whether the
    parameter write itself succeeded, so the caller knows which candidate is
    currently live for ``--apply-best`` and restore decisions.
    """
    started = time.monotonic()
    row: dict[str, Any] = {
        "candidate_id": candidate_id,
        "params": dict(params),
        "status": "runtime_failed",
        "outputs": {},
        "score": None,
        "failure_reason": None,
        "frames_collected": 0,
        "requested_frames": frames,
        "per_frame": [],
        "aggregate_stats": {},
        "settle_ms": settle_ms,
    }
    pairs = [f"{component}.{key}={value}" for key, value in params.items()]
    row["pairs"] = pairs
    write_ok = False
    try:
        rt_dom.attr_set(cfg, pairs, strict=True, checkpoint=False)
        write_ok = True
        if settle_ms > 0:
            settle_s = settle_ms / 1000.0
            if stop_event is not None and hasattr(stop_event, "wait"):
                # Cancellation is observed at the next boundary even during settle.
                stop_event.wait(settle_s)
            else:
                time.sleep(settle_s)

        sample_keys = [_qualified_metric(component, name) for name in sample_names]
        sampled = rt_dom.attr_sample(
            cfg,
            sample_keys,
            frames=frames,
            warmup_frames=warmup_frames,
            interval=interval,
            partial=True,
            **_attr_sample_control_kwargs(stop_event, pause_event),
        )
        sample_data = dict(sampled.data or {})
        frame_rows = list(sample_data.get("frames") or [])
        row["frames_collected"] = int(sample_data.get("frames_collected") or len(frame_rows))
        row["sample_summary"] = sample_data.get("summary")
        if sample_data.get("cancelled"):
            # Additive marker on the candidate row only when the sample stopped
            # early; callers observe cancellation at the next boundary.
            row["cancelled"] = True
            row["partial"] = True

        per_frame: list[dict[str, Any]] = []
        for frame in frame_rows:
            values = frame.get("values") or {}
            outputs = {
                name: values.get(_qualified_metric(component, name))
                for name in sample_names
            }
            per_frame.append({"outputs": outputs})
        row["per_frame"] = per_frame

        if not per_frame:
            row["status"] = "no_frame"
            row["failure_reason"] = "采样未获得任何帧"
            row["duration_ms"] = round((time.monotonic() - started) * 1000, 2)
            return row, False, write_ok

        outputs, aggregate_stats = algo_dom._aggregate_outputs(
            per_frame, normalized_objective
        )
        row["outputs"] = outputs
        row["aggregate_stats"] = aggregate_stats

        constraints_ok, constraint_reason = algo_dom._constraint_ok(outputs, constraints)
        score, term_scores, missing = algo_dom._score_objective(
            outputs, normalized_objective, aggregate_stats, params=params
        )
        if term_scores is not None:
            row["term_scores"] = term_scores
            if normalized_objective.get("aggregate") == "script":
                row["script_terms"] = term_scores[0].get("terms")
        if not constraints_ok:
            row["status"] = "rejected_constraint"
            row["failure_reason"] = constraint_reason
        elif score is None:
            row["status"] = "invalid_output"
            row["failure_reason"] = f"objective metric missing or non-numeric: {missing}"
        else:
            row["status"] = "ok"
            row["score"] = score
    except Exception as exc:  # noqa: BLE001 - one candidate must not abort the batch
        row["status"] = "runtime_failed"
        row["failure_reason"] = f"{type(exc).__name__}: {exc}"
        if isinstance(exc, CliError):
            from .error_codes import canonical

            raw_code = getattr(exc, "code", None) or (exc.details or {}).get("code")
            row["error_code"] = canonical(raw_code) or raw_code
        row["duration_ms"] = round((time.monotonic() - started) * 1000, 2)
        return row, _is_host_lost(exc), write_ok
    row["duration_ms"] = round((time.monotonic() - started) * 1000, 2)
    return row, False, write_ok


def _row_observations(
    row: dict[str, Any] | None,
    normalized_objective: dict[str, Any],
) -> list[float]:
    """Per-frame scores for significance testing, falling back to the scalar.

    Weighted-sum objectives are re-aggregated one frame at a time so a candidate
    evaluated with N frames contributes N observations.  Expression/script
    objectives keep their single aggregate score because replaying a script per
    frame would change the meaning and cost of the objective.
    """
    if not row or row.get("status") != "ok" or row.get("score") is None:
        return []
    aggregate = normalized_objective.get("aggregate")
    per_frame = list(row.get("per_frame") or [])
    if aggregate not in ("expression", "script") and per_frame:
        observations: list[float] = []
        for frame in per_frame:
            try:
                outputs, aggregate_stats = algo_dom._aggregate_outputs(
                    [frame], normalized_objective
                )
                score, _terms, _missing = algo_dom._score_objective(
                    outputs,
                    normalized_objective,
                    aggregate_stats,
                    params=row.get("params"),
                )
            except Exception:  # noqa: BLE001 - diagnostics must not abort tuning
                score = None
            if score is None:
                continue
            try:
                value = float(score)
            except (TypeError, ValueError):
                continue
            if math.isfinite(value):
                observations.append(value)
        if observations:
            return observations
    try:
        value = float(row["score"])
    except (TypeError, ValueError):
        return []
    return [value] if math.isfinite(value) else []


def _unavailable_baseline_row(baseline_params: dict[str, str], frames: int) -> dict[str, Any]:
    """Placeholder baseline row when the project exposes no baseline params."""
    return {
        "candidate_id": "baseline",
        "params": dict(baseline_params),
        "status": "baseline_unavailable",
        "outputs": {},
        "score": None,
        "failure_reason": "工程上下文未提供 baseline_params",
        "frames_collected": 0,
        "requested_frames": frames,
        "per_frame": [],
        "aggregate_stats": {},
    }


def _decision_block_reason(decision: dict[str, Any] | None) -> str:
    """Short factual summary of why the apply gate blocked the winner."""
    if not decision:
        return "decision unavailable"
    reasons = [str(item) for item in (decision.get("reasons") or [])]
    verdict = decision.get("verdict")
    detail = ", ".join(reasons) if reasons else "no reasons"
    return f"decision={decision.get('decision')} verdict={verdict} ({detail})"


def algo_live_tune(
    cfg: RuntimeConfig,
    *,
    project: str,
    component: str,
    space: dict[str, list[str]] | None = None,
    space_schema: dict[str, Any] | None = None,
    objective: dict[str, Any],
    metrics: list[str] | None = None,
    constraints: list[dict[str, Any]] | None = None,
    strategy: str = "grid",
    max_evals: int = 8,
    seed: int = 0,
    early_stop_patience: int = 0,
    min_delta: float = 0.0,
    frames: int = 3,
    warmup_frames: int = 1,
    interval: float = 0.2,
    settle_ms: int = 100,
    confirm_live: bool = False,
    apply_best: bool = False,
    require_significance: bool = True,
    force_apply: bool = False,
    no_run_record: bool = False,
    cli_argv: list[str] | None = None,
    progress: Callable[[str], None] | None = None,
    control: Any | None = None,
) -> CommandResult:
    """Tune a component on the running host (plan-only unless ``confirm_live``).

    Explicit ``--confirm-live`` is the only write confirmation; there is no
    ``--apply`` escape.  In live mode the host project identity is verified and a
    checkpoint is always created before the first candidate.  The baseline is
    restored by default; ``apply_best`` leaves the best candidate applied.

    ``control`` (or, when omitted, the thread-local daemon control context) is
    checked at every candidate boundary. Pause blocks there; cancel raises
    :class:`TuneCancelled` (phase ``cancelled``, returncode 130) and the
    ``finally`` below still restores the checkpoint.

    The baseline parameters from the project context are sampled once with the
    same frames/metrics.  When ``apply_best`` is set, the winner is only kept
    applied if the statistical/decision gate allows it (``require_significance``
    defaults to true).  Otherwise the checkpoint is restored and the result
    reports ``applied_best=false``, ``apply_blocked=true`` and the decision.
    ``force_apply`` is the explicit override for the gate.

    ``space_schema`` (typed/conditional schema, see
    :mod:`vision_cli.search_space`) takes precedence over the legacy ``space``
    mapping when both are supplied.  Without it the legacy mapping keeps its
    exact candidate ordering for ``grid`` / ``coordinate`` / ``random``.

    ``tpe`` / ``evolution`` (``bayesian`` aliases ``tpe``) generate candidates
    sequentially from the evaluated history with a deterministic seed and are
    capped at ``max_evals`` evaluations.  ``early_stop_patience`` (0 disables)
    stops the search between candidates when the best score has not improved by
    more than ``min_delta`` for that many usable evaluations; it is a normal
    loop exit, not cancellation, so the checkpoint restore and decision gate
    still run.
    """
    control = _resolve_control(control)
    started = time.monotonic()
    project_text = str(project or "").strip()
    component_text = str(component or "").strip()
    if not project_text:
        raise UsageError("--project 不能为空")
    if not component_text:
        raise UsageError("--component 不能为空")
    if max_evals <= 0:
        raise UsageError("--max-evals 必须大于 0")
    if frames < 1:
        raise UsageError("--frames 必须大于等于 1")
    if warmup_frames < 0:
        raise UsageError("--warmup-frames 不能小于 0")
    if interval <= 0:
        raise UsageError("--interval 必须大于 0")
    if settle_ms < 0:
        raise UsageError("--settle-ms 不能小于 0")
    strategy_key = _canonical_strategy(strategy)
    early_stop_patience, min_delta = _validate_early_stop(
        early_stop_patience, min_delta
    )

    # A typed/conditional schema wins over the legacy mapping.  Legacy callers
    # keep the exact original candidate generator/order for grid/coordinate/
    # random; schemas (and adaptive strategies) go through create_suggester.
    if space_schema is not None:
        space_source = "schema"
        search_schema = search_space.normalize_space(space_schema)
        search_space.validate_space(search_schema)
    elif space:
        space_source = "legacy"
        search_schema = search_space.normalize_space(space)
        search_space.validate_space(search_schema)
    else:
        raise UsageError("需要 --space 或 --space-schema")
    space_fingerprint = search_space.space_fingerprint(search_schema)
    adaptive = strategy_key in _ADAPTIVE_STRATEGIES

    context = algo_dom._resolve_component_tune_context(
        cfg, project_text, component_text, allow_non_algorithm=True
    )
    algo_type = str(context.get("algo") or "")
    normalized_objective = algo_dom._normalize_objective(objective)
    metric_names = _derive_metrics(normalized_objective, metrics)
    constraint_list = _normalize_constraints(constraints)
    constraint_metrics = [item["metric"] for item in constraint_list]
    sample_names: list[str] = []
    for name in [*metric_names, *constraint_metrics]:
        if name not in sample_names:
            sample_names.append(name)

    space_copy = dict(space or {})
    suggester: Any | None = None
    candidates: list[dict[str, str]] = []
    if adaptive:
        suggester = search_strategies.create_suggester(
            search_schema, strategy_key, seed=seed
        )
        # Do not pre-generate the adaptive stream: candidates are suggested
        # sequentially from evaluated history at each live boundary.
        planned_evaluations = max_evals
    elif space_source == "legacy":
        candidates = algo_dom._generate_candidates(
            space_copy, strategy_key, max_evals, seed
        )
        planned_evaluations = len(candidates)
    else:
        suggester = search_strategies.create_suggester(
            search_schema, strategy_key, seed=seed
        )
        candidates = suggester.suggest([], max_evals)
        planned_evaluations = len(candidates)

    if adaptive:
        startup = getattr(suggester, "n_startup", None)
        if startup is None:
            startup = getattr(suggester, "population_size", None)
        startup_count = int(startup) if startup else max_evals
        initial_candidates = min(max_evals, startup_count)
        estimated_candidates = max_evals
    else:
        initial_candidates = len(candidates)
        estimated_candidates = len(candidates)
    pareto_enabled = (
        normalized_objective.get("aggregate") == "weighted_sum"
        and bool(normalized_objective.get("pareto"))
    )
    plan = {
        "backend": "live_host",
        "project": context.get("project"),
        "component": component_text,
        "algo": algo_type,
        "space": space_copy,
        "space_source": space_source,
        "space_schema": search_schema,
        "space_fingerprint": space_fingerprint,
        "strategy": strategy_key,
        "adaptive": adaptive,
        "max_evals": max_evals,
        "seed": seed,
        "candidates": candidates,
        "candidates_count": len(candidates),
        "planned_evaluations": planned_evaluations,
        "estimated_candidates": estimated_candidates,
        "initial_candidates": initial_candidates,
        "early_stop_patience": early_stop_patience,
        "min_delta": min_delta,
        "objective": objective,
        "objective_normalized": normalized_objective,
        "metrics": metric_names,
        "sampled_metrics": sample_names,
        "constraints": constraint_list,
        "frames": frames,
        "warmup_frames": warmup_frames,
        "interval": interval,
        "settle_ms": settle_ms,
        "pareto": pareto_enabled,
        "requires_confirmation": True,
        "apply_best": bool(apply_best),
        "require_significance": bool(require_significance),
        "force_apply": bool(force_apply),
        "checkpoint_components": [component_text],
        "project_match_required": True,
    }

    if not confirm_live:
        # Plan-only: resolve XML context/candidates/objective, never touch the host.
        data = {
            "project": context.get("project"),
            "component": component_text,
            "algo": algo_type,
            "context": context,
            "objective": objective,
            "objective_normalized": normalized_objective,
            "metrics": metric_names,
            "sampled_metrics": sample_names,
            "constraints": constraint_list,
            "space": space_copy,
            "space_source": space_source,
            "space_schema": search_schema,
            "space_fingerprint": space_fingerprint,
            "strategy": strategy_key,
            "adaptive": adaptive,
            "max_evals": max_evals,
            "seed": seed,
            "candidates": candidates,
            "candidates_count": len(candidates),
            "planned_evaluations": planned_evaluations,
            "estimated_candidates": estimated_candidates,
            "initial_candidates": initial_candidates,
            "early_stop_patience": early_stop_patience,
            "min_delta": min_delta,
            "early_stopped": False,
            "early_stop_reason": None,
            "early_stop": None,
            "not_run_count": 0,
            "plan": plan,
            "requires_confirmation": True,
            "results": [],
            "best": None,
            "baseline": None,
            "decision": None,
            "recommendation": None,
            "checkpoint_id": None,
            "restored": None,
            "applied_best": False,
            "apply_blocked": False,
            "apply_blocked_reason": None,
            "require_significance": bool(require_significance),
            "force_apply": bool(force_apply),
            "execution_mode": "plan_only",
            "pareto_enabled": pareto_enabled,
            "pareto_front": [],
            "run_id": None,
            "run_dir": None,
        }
        if adaptive:
            candidate_summary = (
                f"estimated={estimated_candidates} "
                f"initial={initial_candidates}"
            )
        else:
            candidate_summary = f"candidates={len(candidates)}"
        lines = [
            f"live-tune plan [{algo_type}] component={component_text} "
            f"project={context.get('project')} strategy={strategy_key} "
            f"{candidate_summary} (plan_only, requires --confirm-live)"
        ]
        lines.append(
            f"  space source={space_source} fingerprint={space_fingerprint}"
        )
        lines.append(
            f"  early_stop patience={early_stop_patience} min_delta={min_delta}"
        )
        lines.extend(f"  {candidate}" for candidate in candidates)
        return CommandResult(data=data, text="\n".join(lines))

    # ---- live mode: every check below precedes the first candidate write ----
    _emit_progress(
        progress,
        f"live-tune: project check project={project_text} component={component_text}",
    )
    project_check = _verify_live_project(cfg, project_text)
    _emit_progress(
        progress,
        f"live-tune: project check ok host_project={project_check.get('host_project')}",
    )

    info = rt_dom.attr_info(cfg, component_text)
    attributes = list(info.data.get("attributes") or [])
    available = {
        str(row.get("name"))
        for row in attributes
        if isinstance(row, dict) and row.get("name")
    }
    output_attrs = [
        str(row.get("name"))
        for row in attributes
        if isinstance(row, dict) and row.get("name") and row.get("output")
    ]
    missing_metrics = [
        name
        for name in sample_names
        if available and _short_metric(component_text, name) not in available
    ]

    # Include conditional parameters even if the first suggestion omits them.
    targets = [f"{component_text}.{key}" for key in search_schema["params"]]
    checkpoint = rt_dom.attr_checkpoint(cfg, targets)
    captured = checkpoint.data.get("attrs") or {}
    if set(targets) != set(captured):
        raise ValidationError("在线检查点未完整覆盖搜索参数，已取消调参")
    checkpoint_id = str(checkpoint.data.get("checkpoint_id") or "")
    if not checkpoint_id:
        raise ValidationError("创建在线参数检查点失败：未返回 checkpoint_id")
    _emit_progress(progress, f"live-tune: checkpoint {checkpoint_id}")

    rows: list[dict[str, Any]] = []
    last_applied: dict[str, str] | None = None
    best: dict[str, Any] | None = None
    baseline_row: dict[str, Any] | None = None
    decision: dict[str, Any] | None = None
    valid: list[dict[str, Any]] = []
    pareto_front: list[str] = []
    applied_best = False
    apply_blocked = False
    apply_blocked_reason: str | None = None
    apply_result: dict[str, Any] | None = None
    restored: dict[str, Any] | None = None
    leave_applied = False
    baseline_params = dict(context.get("baseline_params") or {})
    evaluated_count = 0
    early_stopped = False
    early_stop_reason: str | None = None
    early_stop_info: dict[str, Any] | None = None
    search_exhausted = False
    total_positions = planned_evaluations

    def _skipped_row(position: int, params: dict[str, str], reason: str) -> dict[str, Any]:
        return {
            "candidate_id": f"c{position:03d}",
            "params": dict(params),
            "status": "skipped",
            "outputs": {},
            "score": None,
            "failure_reason": reason,
            "frames_collected": 0,
            "requested_frames": frames,
            "per_frame": [],
            "aggregate_stats": {},
        }

    try:
        for position in range(1, total_positions + 1):
            # Pause/cancel only take effect here, between candidates, never
            # mid-write or mid-sample.
            _control_boundary(
                control,
                progress,
                f"candidate {position}/{total_positions}",
                checkpoint_id=checkpoint_id,
                evaluated=len(rows),
                results=list(rows),
            )
            if adaptive:
                assert suggester is not None
                history = [
                    {
                        "params": dict(row.get("params") or {}),
                        "score": row.get("score"),
                        "status": row.get("status"),
                    }
                    for row in rows
                ]
                suggestions = suggester.suggest(history, 1)
                if not suggestions:
                    # A finite/categorical space can run out before max_evals.
                    search_exhausted = True
                    _emit_progress(
                        progress,
                        f"live-tune: search space exhausted after "
                        f"{evaluated_count} candidates",
                    )
                    break
                params = suggestions[0]
            else:
                params = candidates[position - 1]
            row, host_lost, write_ok = _evaluate_live_candidate(
                cfg,
                component=component_text,
                candidate_id=f"c{position:03d}",
                params=params,
                sample_names=sample_names,
                normalized_objective=normalized_objective,
                constraints=constraint_list,
                frames=frames,
                warmup_frames=warmup_frames,
                interval=interval,
                settle_ms=settle_ms,
                stop_event=control.cancel_event if control is not None else None,
                pause_event=control.resume_event if control is not None else None,
            )
            rows.append(row)
            evaluated_count += 1
            _emit_progress(
                progress,
                f"live-tune: candidate {position}/{total_positions} "
                f"{row['candidate_id']} status={row['status']} score={row['score']} "
                f"params={row['params']}",
            )
            if write_ok:
                last_applied = dict(params)
            if host_lost:
                _emit_progress(
                    progress,
                    f"live-tune: host lost after {row['candidate_id']}; "
                    "remaining candidates marked skipped",
                )
                if not adaptive:
                    for skip in range(position + 1, total_positions + 1):
                        rows.append(_skipped_row(
                            skip,
                            candidates[skip - 1],
                            "host unavailable after a previous candidate failed",
                        ))
                break
            if early_stop_patience > 0:
                stop_info = search_strategies.should_early_stop(
                    rows,
                    patience=early_stop_patience,
                    min_delta=min_delta,
                    lower_is_better=True,
                )
                if stop_info.get("stop"):
                    # A normal loop exit at a safe boundary: the checkpoint
                    # restore and apply/decision gate below still run.
                    early_stopped = True
                    early_stop_reason = str(stop_info.get("reason") or "")
                    early_stop_info = stop_info
                    _emit_progress(
                        progress,
                        f"live-tune: early stop after {evaluated_count} "
                        f"candidates reason={early_stop_reason} "
                        f"no_improvement={stop_info.get('no_improvement')}",
                    )
                    if not adaptive:
                        for skip in range(position + 1, total_positions + 1):
                            rows.append(_skipped_row(
                                skip,
                                candidates[skip - 1],
                                f"early stopped ({early_stop_reason}); candidate not run",
                            ))
                    break

        if control is not None and control.is_cancelled():
            # Cancel arrived during the final sample; stop before apply/record.
            # The surrounding ``finally`` still restores the checkpoint.
            raise TuneCancelled(
                "调参已取消（候选评估完成前）",
                details={
                    "cancelled_at": "after_candidates",
                    "checkpoint_id": checkpoint_id,
                    "evaluated": len(rows),
                    "results": list(rows),
                },
            )

        # Baseline evaluation (same frames/metrics) gives candidates a real
        # comparison.  It runs after the candidate loop so a single flaky write
        # in the loop keeps the existing candidate ordering and isolation.
        if baseline_params:
            _emit_progress(progress, "live-tune: baseline sample")
            baseline_row, _baseline_host_lost, baseline_write_ok = _evaluate_live_candidate(
                cfg,
                component=component_text,
                candidate_id="baseline",
                params=baseline_params,
                sample_names=sample_names,
                normalized_objective=normalized_objective,
                constraints=constraint_list,
                frames=frames,
                warmup_frames=warmup_frames,
                interval=interval,
                settle_ms=settle_ms,
                stop_event=control.cancel_event if control is not None else None,
                pause_event=control.resume_event if control is not None else None,
            )
            if baseline_write_ok:
                last_applied = dict(baseline_params)
            _emit_progress(
                progress,
                f"live-tune: baseline status={baseline_row['status']} "
                f"score={baseline_row['score']} params={baseline_row['params']}",
            )
        else:
            baseline_row = _unavailable_baseline_row(baseline_params, frames)
            _emit_progress(progress, "live-tune: baseline unavailable (no baseline_params)")

        if control is not None and control.is_cancelled():
            raise TuneCancelled(
                "调参已取消（基线评估完成前）",
                details={
                    "cancelled_at": "after_baseline",
                    "checkpoint_id": checkpoint_id,
                    "evaluated": len(rows),
                    "results": list(rows),
                    "baseline": baseline_row,
                },
            )

        valid = [
            row for row in rows
            if row.get("status") == "ok" and row.get("score") is not None
        ]
        best = (
            min(valid, key=lambda row: (float(row["score"]), row["candidate_id"]))
            if valid
            else None
        )
        if pareto_enabled:
            pareto_front = algo_dom._assign_pareto_ranks(
                rows, len(normalized_objective.get("terms") or [])
            )
        for row in rows:
            row["best"] = best is not None and row is best

        baseline_observations = _row_observations(baseline_row, normalized_objective)
        candidate_observations = _row_observations(best, normalized_objective)
        constraint_results: list[dict[str, Any]] = []
        if best is not None and best.get("status") == "rejected_constraint":
            constraint_results.append({
                "metric": None,
                "ok": False,
                "reason": best.get("failure_reason") or "constraint_violation",
            })
        decision = experiment_decision.decide(
            baseline_observations,
            candidate_observations,
            lower_is_better=True,
            constraints=constraint_results,
            require_significance=require_significance,
            force_apply=force_apply,
        )
        _emit_progress(
            progress,
            f"live-tune: decision={decision['decision']} "
            f"verdict={decision['verdict']} "
            f"confidence={decision['confidence']} "
            f"risk={decision['risk']['level']}",
        )

        decision_allows = bool(decision.get("should_apply"))
        if apply_best and best is not None and decision_allows:
            best_pairs = [
                f"{component_text}.{key}={value}"
                for key, value in best["params"].items()
            ]
            try:
                if last_applied != best["params"]:
                    rt_dom.attr_set(
                        cfg, best_pairs, strict=True, checkpoint=False
                    )
                leave_applied = True
                applied_best = True
                apply_result = {
                    "applied": True,
                    "candidate_id": best["candidate_id"],
                    "pairs": best_pairs,
                    "reapplied": last_applied != best["params"],
                }
                _emit_progress(
                    progress,
                    f"live-tune: apply-best {best['candidate_id']} "
                    f"params={best['params']}",
                )
            except Exception as exc:  # noqa: BLE001 - fall back to baseline restore
                apply_result = {
                    "applied": False,
                    "candidate_id": best["candidate_id"],
                    "pairs": best_pairs,
                    "error": f"{type(exc).__name__}: {exc}",
                }
                _emit_progress(
                    progress,
                    f"live-tune: apply-best failed {best['candidate_id']}: "
                    f"{apply_result['error']}",
                )
        elif apply_best and best is not None:
            # Statistics/constraints say the winner is not safe to keep.
            # ``finally`` restores the checkpoint because ``leave_applied`` is
            # still false.
            apply_blocked = True
            blocked_reason = _decision_block_reason(decision)
            apply_blocked_reason = blocked_reason
            apply_result = {
                "applied": False,
                "blocked": True,
                "candidate_id": best["candidate_id"],
                "reason": blocked_reason,
                "decision": decision.get("decision"),
                "verdict": decision.get("verdict"),
            }
            _emit_progress(
                progress,
                f"live-tune: apply-best blocked {best['candidate_id']}: "
                f"{blocked_reason}",
            )
        elif apply_best and best is None:
            apply_blocked = True
            apply_blocked_reason = "没有满足约束的候选，未保持任何参数"
            apply_result = {
                "applied": False,
                "blocked": True,
                "error": apply_blocked_reason,
                "reason": apply_blocked_reason,
            }
            _emit_progress(
                progress,
                "live-tune: apply-best skipped (no valid candidate)",
            )
    finally:
        if not leave_applied:
            try:
                rollback = rt_dom.attr_rollback(cfg, checkpoint_id)
                rollback_data = dict(rollback.data or {})
                # Keep the restore receipt compact: the checkpoint/rollback write
                # list can contain hundreds of attributes and would dominate the
                # JSON context without adding decision value.
                restored = {
                    "ok": True,
                    "checkpoint_id": checkpoint_id,
                    "restored_count": rollback_data.get("restored_count"),
                }
            except Exception as exc:  # noqa: BLE001 - restore is best effort
                restored = {
                    "ok": False,
                    "checkpoint_id": checkpoint_id,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            _emit_progress(
                progress,
                f"live-tune: restore baseline "
                f"{'ok' if restored.get('ok') else 'FAILED'} checkpoint={checkpoint_id}",
            )

    not_run_count = max(0, planned_evaluations - evaluated_count)
    metrics_payload = {
        "candidates": len(rows),
        "evaluated": evaluated_count,
        "valid": len(valid),
        "best_score": best.get("score") if best else None,
        "best_params": dict(best.get("params") or {}) if best else None,
        "baseline_score": baseline_row.get("score") if baseline_row else None,
        "baseline_observations": baseline_observations,
        "candidate_observations": candidate_observations,
        "decision": decision.get("decision") if decision else None,
        "verdict": decision.get("verdict") if decision else None,
        "confidence": decision.get("confidence") if decision else None,
        "risk": decision.get("risk", {}).get("level") if decision else None,
        "project": context.get("project"),
        "component": component_text,
        "frames": frames,
        "warmup_frames": warmup_frames,
        "checkpoint_id": checkpoint_id,
        "restored": bool(restored and restored.get("ok")),
        "applied_best": applied_best,
        "apply_blocked": apply_blocked,
        "require_significance": bool(require_significance),
        "force_apply": bool(force_apply),
        "strategy": strategy_key,
        "adaptive": adaptive,
        "space_source": space_source,
        "space_fingerprint": space_fingerprint,
        "early_stopped": early_stopped,
        "early_stop_reason": early_stop_reason,
        "not_run_count": not_run_count,
    }
    status = "ok" if best is not None else "no_best"
    if not applied_best and restored is not None and not restored.get("ok"):
        status = "rollback_failed"

    run_id: str | None = None
    run_dir: str | None = None
    if not no_run_record:
        run_record = tune_run_store.write_run_record(
            state_dir=cfg.state_dir,
            kind=tune_run_store.KIND_LIVE_TUNE,
            algo=algo_type,
            args={
                "project": project_text,
                "component": component_text,
                "space": space_copy,
                "space_source": space_source,
                "space_schema": search_schema,
                "space_fingerprint": space_fingerprint,
                "objective": objective,
                "metrics": metric_names,
                "constraints": constraint_list,
                "strategy": strategy_key,
                "adaptive": adaptive,
                "max_evals": max_evals,
                "seed": seed,
                "early_stop_patience": early_stop_patience,
                "min_delta": min_delta,
                "frames": frames,
                "warmup_frames": warmup_frames,
                "interval": interval,
                "settle_ms": settle_ms,
                "confirm_live": True,
                "apply_best": bool(apply_best),
                "require_significance": bool(require_significance),
                "force_apply": bool(force_apply),
                "execution_mode": "live_host",
            },
            dataset=None,
            duration_ms=(time.monotonic() - started) * 1000,
            status=status,
            metrics=metrics_payload,
            seed=seed,
            cli_argv=cli_argv,
            results=rows,
        )
        run_id = run_record.get("run_id")
        run_dir = run_record.get("run_dir")
        _emit_progress(progress, f"live-tune: run record {run_id} -> {run_dir}")

    data = {
        "project": context.get("project"),
        "component": component_text,
        "algo": algo_type,
        "context": context,
        "objective": objective,
        "objective_normalized": normalized_objective,
        "metrics": metric_names,
        "sampled_metrics": sample_names,
        "constraints": constraint_list,
        "space": space_copy,
        "space_source": space_source,
        "space_schema": search_schema,
        "space_fingerprint": space_fingerprint,
        "strategy": strategy_key,
        "adaptive": adaptive,
        "max_evals": max_evals,
        "seed": seed,
        "early_stop_patience": early_stop_patience,
        "min_delta": min_delta,
        "early_stopped": early_stopped,
        "early_stop_reason": early_stop_reason,
        "early_stop": early_stop_info,
        "not_run_count": not_run_count,
        "search_exhausted": search_exhausted,
        "frames": frames,
        "warmup_frames": warmup_frames,
        "interval": interval,
        "settle_ms": settle_ms,
        "project_check": project_check,
        "output_attrs": output_attrs,
        "missing_metrics": missing_metrics,
        "results": rows,
        "evaluated_count": evaluated_count,
        "valid_count": len(valid),
        "best": best,
        "baseline": baseline_row,
        "baseline_observations": baseline_observations,
        "candidate_observations": candidate_observations,
        "decision": decision,
        "recommendation": dict(best["params"]) if best else None,
        "checkpoint_id": checkpoint_id,
        "restored": restored,
        "applied_best": applied_best,
        "apply_blocked": apply_blocked,
        "apply_blocked_reason": apply_blocked_reason,
        "require_significance": bool(require_significance),
        "force_apply": bool(force_apply),
        "apply": apply_result,
        "execution_mode": "live_host",
        "pareto_enabled": pareto_enabled,
        "pareto_front": pareto_front,
        "run_id": run_id,
        "run_dir": run_dir,
    }
    lines = [
        f"live-tune [{algo_type}] component={component_text} "
        f"project={context.get('project')} strategy={strategy_key} "
        f"evaluated={evaluated_count} valid={len(valid)} checkpoint={checkpoint_id}"
    ]
    for row in rows:
        lines.append(
            f"  {row['candidate_id']} status={row['status']} score={row['score']} "
            f"params={row['params']} outputs={row.get('outputs')}"
        )
    if early_stopped:
        lines.append(
            f"  EARLY STOP {early_stop_reason} after {evaluated_count} candidates "
            f"(not_run={not_run_count})"
        )
    if best is not None:
        lines.append(f"  BEST {best['candidate_id']}: {best['params']}")
    if baseline_row is not None:
        lines.append(
            f"  BASELINE status={baseline_row.get('status')} "
            f"score={baseline_row.get('score')} params={baseline_row.get('params')}"
        )
    if decision is not None:
        lines.append(
            f"  DECISION {decision.get('decision')} verdict={decision.get('verdict')} "
            f"confidence={decision.get('confidence')} "
            f"risk={(decision.get('risk') or {}).get('level')}"
        )
    if pareto_enabled:
        lines.append(f"  PARETO front={','.join(pareto_front) if pareto_front else '-'}")
    if applied_best:
        lines.append("  KEEP best params applied (--apply-best)")
    elif apply_blocked:
        lines.append(f"  APPLY BLOCKED: {apply_blocked_reason}")
    elif restored is not None:
        lines.append(
            f"  RESTORE baseline {'ok' if restored.get('ok') else 'FAILED'}"
        )
    if run_id:
        lines.append(f"  RUN {run_id} -> {run_dir}")

    partial = bool(
        (best is not None and any(row.get("status") != "ok" for row in rows))
        or (restored is not None and not restored.get("ok"))
    )
    # A failed baseline restore leaves the host on candidate values; that must
    # never surface as a successful tuning run just because a best row exists.
    if best is None:
        returncode, phase, error = 1, "check", "没有满足约束的候选"
    elif status == "rollback_failed":
        returncode, phase, error = 4, "validation", "调参结束回滚基线失败，在线宿主参数可能仍停留在候选值"
    else:
        returncode, phase, error = 0, "ok", None
    if status == "rollback_failed":
        # The host was written to and the baseline restore failed: a proven
        # write that is not in a known-good state, not an unprovable one.
        data["write_state"] = "mismatch"
        data["scope_states"] = {"runtime": "mismatch"}
    return CommandResult(
        data=data,
        text="\n".join(lines),
        returncode=returncode,
        phase=phase,
        partial=partial,
        error=error,
    )
