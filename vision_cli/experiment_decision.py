"""Conservative apply-decision layer for tuning experiments.

The decision is derived only from the evidence that was supplied: baseline and
candidate observation lists, optional constraint results and optional risk
flags.  It is intentionally conservative:

* missing/insufficient baseline or candidate data -> do not auto-apply;
* a candidate that is worse than the baseline -> do not apply;
* a better but not statistically significant candidate -> do not apply while
  ``require_significance`` is true;
* a violated constraint -> do not apply.

``force_apply=True`` is an explicit operator override: it applies even when the
statistical/constraint gate would block.  The returned ``risk`` and ``reasons``
still describe every concern so the override stays visible.

This module never recommends a next experiment or tells an agent what to try
next.
"""

from __future__ import annotations

from typing import Any, Iterable

from . import experiment_stats

__all__ = ["decide", "constraint_violations"]

DECISIONS = ("apply", "apply_forced", "do_not_apply")
RISK_LEVELS = ("low", "medium", "high")


def _normalise_risk_flags(flags: Any) -> list[str]:
    if not flags:
        return []
    if isinstance(flags, str):
        text = flags.strip()
        return [text] if text else []
    if isinstance(flags, dict):
        out: list[str] = []
        for key, value in flags.items():
            if value:
                out.append(str(key))
        return out
    out = []
    for item in flags:
        text = str(item or "").strip()
        if text:
            out.append(text)
    return out


def constraint_violations(constraints: Any) -> list[dict[str, Any]]:
    """Normalise constraint results into a list of violations.

    Accepted shapes::

        None
        {"metric": "x", "ok": False, "reason": "x:min"}
        [{"metric": "x", "ok": True}, {"metric": "y", "violated": True}]
        ["x:min", ...]                      # plain strings are violations

    Entries with neither ``ok`` nor ``violated`` are treated as informational
    and not as violations.
    """
    if constraints is None:
        return []
    if isinstance(constraints, dict):
        items: Iterable[Any] = [constraints]
    elif isinstance(constraints, (list, tuple)):
        items = constraints
    else:
        items = [constraints]

    violations: list[dict[str, Any]] = []
    for item in items:
        if item is None:
            continue
        if isinstance(item, str):
            text = item.strip()
            if text:
                violations.append({"metric": None, "reason": text})
            continue
        if not isinstance(item, dict):
            continue
        if "violated" in item:
            violated = bool(item.get("violated"))
        elif "ok" in item:
            violated = not bool(item.get("ok"))
        else:
            violated = False
        if not violated:
            continue
        violations.append(
            {
                "metric": item.get("metric"),
                "reason": item.get("reason")
                or item.get("detail")
                or item.get("failure_reason")
                or "constraint_violation",
            }
        )
    return violations


def _risk_level(
    *,
    violations: list[dict[str, Any]],
    insufficient: bool,
    few_samples: bool,
    high_variance: bool,
    forced: bool,
) -> str:
    if violations or insufficient:
        return "high"
    if few_samples or high_variance or forced:
        return "medium"
    return "low"


def decide(
    baseline: Iterable[Any] | None,
    candidate: Iterable[Any] | None,
    *,
    lower_is_better: bool = True,
    constraints: Any = None,
    risk_flags: Any = None,
    require_significance: bool = True,
    force_apply: bool = False,
    alpha: float = experiment_stats.DEFAULT_ALPHA,
    min_samples: int = experiment_stats.DEFAULT_MIN_SAMPLES,
    recommended_samples: int = experiment_stats.DEFAULT_RECOMMENDED_SAMPLES,
    confidence: float = 0.95,
    n_boot: int = experiment_stats.DEFAULT_BOOTSTRAP_SAMPLES,
    n_permutations: int = experiment_stats.DEFAULT_PERMUTATIONS,
    seed: int = 0,
    filter_outliers_enabled: bool = True,
    stats: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return a composable apply/no-apply decision with confidence and risk."""
    stats = stats or experiment_stats.compare_observations(
        baseline,
        candidate,
        lower_is_better=lower_is_better,
        alpha=alpha,
        min_samples=min_samples,
        recommended_samples=recommended_samples,
        confidence=confidence,
        n_boot=n_boot,
        n_permutations=n_permutations,
        seed=seed,
        filter_outliers_enabled=filter_outliers_enabled,
    )

    verdict = str(stats.get("verdict") or "insufficient_data")
    n = dict(stats.get("n") or {})
    base_n = int(n.get("baseline") or 0)
    cand_n = int(n.get("candidate") or 0)
    violations = constraint_violations(constraints)
    warnings = [str(item) for item in (stats.get("warnings") or [])]
    extra_flags = _normalise_risk_flags(risk_flags)

    few_samples = base_n < recommended_samples or cand_n < recommended_samples
    high_variance = any("variance" in warning for warning in warnings)
    insufficient = verdict == "insufficient_data"
    outliers_removed = any("outliers" in warning for warning in warnings)

    flags: list[str] = []
    for flag in extra_flags:
        if flag not in flags:
            flags.append(flag)
    if insufficient:
        flags.append("insufficient_data")
    if few_samples:
        flags.append("few_samples")
    if high_variance:
        flags.append("high_variance")
    if outliers_removed:
        flags.append("outliers_removed")
    if violations:
        flags.append("constraint_violation")
    if force_apply:
        flags.append("forced_apply")
    # Keep deterministic order while removing duplicates.
    flags = list(dict.fromkeys(flags))

    risk = {
        "level": _risk_level(
            violations=violations,
            insufficient=insufficient,
            few_samples=few_samples,
            high_variance=high_variance,
            forced=bool(force_apply),
        ),
        "flags": flags,
        "few_samples": few_samples,
        "high_variance": high_variance,
        "constraint_violation": bool(violations),
        "insufficient_data": insufficient,
        "outliers_removed": outliers_removed,
        "forced": bool(force_apply),
    }

    reasons: list[str] = [
        f"baseline_n={base_n}",
        f"candidate_n={cand_n}",
        f"verdict={verdict}",
    ]
    means = stats.get("means") or {}
    if means.get("delta") is not None:
        reasons.append(f"mean_delta={float(means['delta']):.6g}")
    if stats.get("p_value") is not None:
        reasons.append(f"p_value={float(stats['p_value']):.6g}")
    if stats.get("effect_size") is not None:
        reasons.append(f"effect_size={float(stats['effect_size']):.6g}")
    if base_n == 0:
        reasons.append("baseline_missing")
    for violation in violations:
        metric = violation.get("metric")
        reason = violation.get("reason") or "constraint_violation"
        reasons.append(
            f"constraint_violation:{metric}:{reason}"
            if metric
            else f"constraint_violation:{reason}"
        )
    for flag in extra_flags:
        if flag not in warnings:
            reasons.append(f"risk_flag:{flag}")

    # Decision rules -------------------------------------------------------
    if cand_n == 0:
        should_apply = False
        decision = "do_not_apply"
        reasons.append("no_candidate_observations")
    elif force_apply:
        should_apply = True
        decision = "apply_forced"
        reasons.append("force_apply=True")
    elif violations:
        should_apply = False
        decision = "do_not_apply"
    elif verdict == "insufficient_data":
        should_apply = False
        decision = "do_not_apply"
    elif verdict == "worse":
        should_apply = False
        decision = "do_not_apply"
    elif verdict == "equal":
        should_apply = False
        decision = "do_not_apply"
    elif verdict == "better_significant":
        should_apply = True
        decision = "apply"
    elif verdict == "better_not_significant":
        should_apply = not bool(require_significance)
        decision = "apply" if should_apply else "do_not_apply"
    else:  # unknown verdict: fail closed
        should_apply = False
        decision = "do_not_apply"

    return {
        "should_apply": bool(should_apply),
        "decision": decision,
        "verdict": verdict,
        "confidence": stats.get("confidence"),
        "effect_size": stats.get("effect_size"),
        "p_value": stats.get("p_value"),
        "risk": risk,
        "reasons": reasons,
        "n": {"baseline": base_n, "candidate": cand_n},
        "constraints": {
            "checked": len(violations),
            "violations": violations,
        },
        "require_significance": bool(require_significance),
        "force_apply": bool(force_apply),
        "stats": stats,
    }
