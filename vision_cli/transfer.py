"""Sandbox/isolated versus live-host tuning transfer analysis.

Read-only comparison of two immutable ``tune_run_store`` records.  Candidate
rows are matched by their parameter mapping (falling back to ``candidate_id``
when a run records no parameters), then scored for:

* Pearson score correlation and rank agreement (Spearman / pairwise concordance);
* MAE, RMSE, signed mean error and relative error;
* a factual transfer verdict: ``consistent`` / ``overestimates_live`` /
  ``underestimates_live`` / ``insufficient_data``.

``overestimates_live`` means the sandbox scores look *better* than the live
scores (optimistic); ``underestimates_live`` means they look worse.  Lower
scores are better by default, matching ``algo`` tuning semantics; pass
``score_direction="higher_better"`` for the opposite convention.  No parameter
or next-experiment recommendation is ever produced.
"""

from __future__ import annotations

import json
import math
from types import SimpleNamespace
from typing import Any, Mapping, Sequence

from . import tune_analytics
from .errors import UsageError

EPSILON = 1e-12
VERDICTS = (
    "consistent",
    "overestimates_live",
    "underestimates_live",
    "insufficient_data",
)


def _state_dir(value: Any) -> Any:
    if hasattr(value, "state_dir"):
        return value
    return SimpleNamespace(state_dir=value)


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _round(value: float | None) -> float | None:
    if value is None or not math.isfinite(float(value)):
        return None
    return round(float(value), 6)


def _params(row: Mapping[str, Any]) -> dict[str, Any]:
    raw = row.get("params")
    if isinstance(raw, Mapping):
        return {str(key): raw[key] for key in sorted(raw)}
    pairs = row.get("pairs")
    parsed: dict[str, Any] = {}
    if isinstance(pairs, (list, tuple)):
        for item in pairs:
            text = str(item)
            if "=" in text:
                key, value = text.split("=", 1)
                parsed[key] = value
    return {key: parsed[key] for key in sorted(parsed)}


def _params_key(
    params: Mapping[str, Any], row: Mapping[str, Any], index: int
) -> tuple[str, bool]:
    if params:
        try:
            canonical = json.dumps(
                {str(key): params[key] for key in sorted(params)},
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            )
        except (TypeError, ValueError):
            canonical = repr({str(key): params[key] for key in sorted(params)})
        return canonical, False
    candidate_id = row.get("candidate_id")
    if candidate_id not in (None, ""):
        return f"candidate_id:{candidate_id}", True
    return f"row:{index}", True


def _collect(loaded: Mapping[str, Any]) -> dict[str, Any]:
    report = loaded.get("report") or {}
    results = report.get("results")
    rows = [row for row in results if isinstance(row, Mapping)] if isinstance(results, list) else []
    scored: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    fallback_keys = 0
    non_ok = 0
    for index, row in enumerate(rows):
        params = _params(row)
        key, fallback = _params_key(params, row, index)
        if fallback:
            fallback_keys += 1
        score = _number(row.get("score"))
        status = str(row.get("status") or "unknown")
        if status != "ok":
            non_ok += 1
        if score is None:
            skipped.append(
                {
                    "candidate_id": row.get("candidate_id"),
                    "status": status,
                    "reason": "missing_or_non_numeric_score",
                }
            )
            continue
        scored.append(
            {
                "key": key,
                "params": params,
                "score": score,
                "status": status,
                "candidate_id": row.get("candidate_id"),
                "best": bool(row.get("best")),
                "fallback_key": fallback,
            }
        )
    scored.sort(key=lambda row: (row["key"], str(row.get("candidate_id") or "")))
    return {
        "result_rows": len(rows),
        "scored": scored,
        "skipped": skipped,
        "fallback_keys": fallback_keys,
        "non_ok_rows": non_ok,
    }


def _pearson(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    if len(xs) != len(ys) or len(xs) < 2:
        return None
    mean_x = sum(xs) / len(xs)
    mean_y = sum(ys) / len(ys)
    var_x = sum((x - mean_x) ** 2 for x in xs)
    var_y = sum((y - mean_y) ** 2 for y in ys)
    if var_x <= EPSILON or var_y <= EPSILON:
        return None
    covariance = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
    return covariance / math.sqrt(var_x * var_y)


def _average_ranks(values: Sequence[float]) -> list[float]:
    order = sorted(range(len(values)), key=lambda index: (values[index], index))
    ranks = [0.0] * len(values)
    position = 0
    while position < len(order):
        end = position
        while end + 1 < len(order) and values[order[end + 1]] == values[order[position]]:
            end += 1
        rank = (position + end) / 2.0 + 1.0
        for index in order[position : end + 1]:
            ranks[index] = rank
        position = end + 1
    return ranks


def _spearman(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    if len(xs) != len(ys) or len(xs) < 2:
        return None
    return _pearson(_average_ranks(xs), _average_ranks(ys))


def _pairwise_agreement(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    if len(xs) < 2:
        return None
    concordant = 0
    comparable = 0
    for i in range(len(xs)):
        for j in range(i + 1, len(xs)):
            delta_x = xs[i] - xs[j]
            delta_y = ys[i] - ys[j]
            if delta_x == 0 or delta_y == 0:
                continue
            comparable += 1
            if (delta_x > 0) == (delta_y > 0):
                concordant += 1
    return (concordant / comparable) if comparable else None


def _objective(loaded: Mapping[str, Any]) -> Any:
    manifest = loaded.get("manifest") or {}
    args = manifest.get("args") if isinstance(manifest.get("args"), Mapping) else {}
    if "objective" in args:
        return args.get("objective")
    return manifest.get("objective")


def _canonical(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return repr(value)


def analyze_transfer(
    cfg_or_state_dir: Any,
    sandbox_run_id: str,
    live_run_id: str,
    *,
    min_pairs: int = 3,
    tolerance: float = 0.10,
    abs_tolerance: float = 1e-6,
    min_correlation: float = 0.5,
    min_rank_agreement: float = 0.5,
    score_direction: str = "lower_better",
) -> dict[str, Any]:
    """Compare an isolated/sandbox run against a live-host run (read-only)."""
    try:
        min_pairs_value = int(min_pairs)
    except (TypeError, ValueError) as exc:
        raise UsageError("min_pairs 必须是整数") from exc
    if min_pairs_value < 1:
        raise UsageError("min_pairs 必须大于等于 1")
    for label, value in (
        ("tolerance", tolerance),
        ("abs_tolerance", abs_tolerance),
        ("min_correlation", min_correlation),
        ("min_rank_agreement", min_rank_agreement),
    ):
        if not isinstance(value, (int, float)) or isinstance(value, bool) or value < 0:
            raise UsageError(f"{label} 必须是非负数值")
    direction = str(score_direction or "lower_better").strip().lower()
    if direction not in ("lower_better", "higher_better"):
        raise UsageError("score_direction 可选 lower_better / higher_better")

    cfg = _state_dir(cfg_or_state_dir)
    sandbox_loaded = tune_analytics.load_run(cfg, sandbox_run_id, require_report=True)
    live_loaded = tune_analytics.load_run(cfg, live_run_id, require_report=True)
    sandbox = _collect(sandbox_loaded)
    live = _collect(live_loaded)

    live_by_key: dict[str, dict[str, Any]] = {}
    duplicate_live_keys = 0
    for row in live["scored"]:
        if row["key"] in live_by_key:
            duplicate_live_keys += 1
            continue
        live_by_key[row["key"]] = row
    duplicate_sandbox_keys = 0
    seen_sandbox_keys: set[str] = set()
    overlap: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for row in sandbox["scored"]:
        if row["key"] in seen_sandbox_keys:
            duplicate_sandbox_keys += 1
            continue
        seen_sandbox_keys.add(row["key"])
        match = live_by_key.get(row["key"])
        if match is not None:
            overlap.append((row, match))

    overlap.sort(key=lambda pair: pair[0]["key"])
    sandbox_scores = [pair[0]["score"] for pair in overlap]
    live_scores = [pair[1]["score"] for pair in overlap]
    deltas = [sandbox - live for sandbox, live in zip(sandbox_scores, live_scores)]
    abs_errors = [abs(delta) for delta in deltas]
    denominator = [
        max(abs(sandbox), abs(live), abs_tolerance)
        for sandbox, live in zip(sandbox_scores, live_scores)
    ]
    relative_errors = [
        abs(delta) / scale for delta, scale in zip(deltas, denominator)
    ]
    pairs = len(overlap)
    pair_rows = []
    for (sandbox_row, live_row), delta, abs_error, relative_error in zip(
        overlap, deltas, abs_errors, relative_errors
    ):
        pair_rows.append(
            {
                "params": sandbox_row["params"] or live_row["params"],
                "sandbox_candidate_id": sandbox_row.get("candidate_id"),
                "live_candidate_id": live_row.get("candidate_id"),
                "sandbox_score": _round(sandbox_row["score"]),
                "live_score": _round(live_row["score"]),
                "delta": _round(delta),
                "abs_error": _round(abs_error),
                "relative_error": _round(relative_error),
            }
        )

    correlation = _pearson(sandbox_scores, live_scores)
    rank_agreement = _spearman(sandbox_scores, live_scores)
    pairwise_agreement = _pairwise_agreement(sandbox_scores, live_scores)
    mean_error = sum(deltas) / pairs if pairs else None
    mae = sum(abs_errors) / pairs if pairs else None
    rmse = math.sqrt(sum(error * error for error in abs_errors) / pairs) if pairs else None
    mean_relative_error = (
        sum(
            (delta / scale) if direction == "lower_better" else (-delta / scale)
            for delta, scale in zip(deltas, denominator)
        )
        / pairs
        if pairs
        else None
    )
    mean_abs_live = sum(abs(score) for score in live_scores) / pairs if pairs else None
    relative_bias = (
        mean_error / mean_abs_live
        if mean_error is not None and mean_abs_live is not None and mean_abs_live > EPSILON
        else None
    )

    sandbox_manifest = sandbox_loaded.get("manifest") or {}
    live_manifest = live_loaded.get("manifest") or {}
    sandbox_args = sandbox_manifest.get("args") if isinstance(sandbox_manifest.get("args"), Mapping) else {}
    live_args = live_manifest.get("args") if isinstance(live_manifest.get("args"), Mapping) else {}

    warnings: list[str] = []
    if pairs < min_pairs_value:
        warnings.append(
            f"overlap_pairs={pairs} < min_pairs={min_pairs_value}"
        )
    if pair_rows and correlation is None:
        warnings.append("score_correlation unavailable (constant scores)")
    if correlation is not None and correlation < min_correlation:
        warnings.append(
            f"low_score_correlation={_round(correlation)} < {float(min_correlation)}"
        )
    if rank_agreement is not None and rank_agreement < min_rank_agreement:
        warnings.append(
            f"low_rank_agreement={_round(rank_agreement)} < {float(min_rank_agreement)}"
        )
    sandbox_scored_count = len({row["key"] for row in sandbox["scored"]})
    live_scored_count = len(live_by_key)
    if sandbox_scored_count:
        ratio = pairs / sandbox_scored_count
        if sandbox_scored_count > 0 and ratio < 0.5:
            warnings.append(
                f"low_candidate_overlap sandbox={_round(ratio)} "
                f"({pairs}/{sandbox_scored_count})"
            )
    if live_scored_count:
        ratio = pairs / live_scored_count
        if ratio < 0.5:
            warnings.append(
                f"low_candidate_overlap live={_round(ratio)} "
                f"({pairs}/{live_scored_count})"
            )
    if str(sandbox_manifest.get("kind") or "") != "isolated-tune":
        warnings.append(
            f"sandbox run kind is {sandbox_manifest.get('kind')!r}, expected 'isolated-tune'"
        )
    if str(live_manifest.get("kind") or "") != "live-tune":
        warnings.append(
            f"live run kind is {live_manifest.get('kind')!r}, expected 'live-tune'"
        )
    sandbox_component = sandbox_args.get("component")
    live_component = live_args.get("component")
    if sandbox_component != live_component:
        warnings.append(
            f"component mismatch sandbox={sandbox_component!r} live={live_component!r}"
        )
    if _canonical(_objective(sandbox_loaded)) != _canonical(_objective(live_loaded)):
        warnings.append("objective differs between sandbox and live runs")
    if sandbox["fallback_keys"] or live["fallback_keys"]:
        warnings.append(
            f"parameterless candidates matched by candidate_id "
            f"sandbox={sandbox['fallback_keys']} live={live['fallback_keys']}"
        )
    if duplicate_sandbox_keys or duplicate_live_keys:
        warnings.append(
            f"duplicate candidate keys ignored sandbox={duplicate_sandbox_keys} "
            f"live={duplicate_live_keys}"
        )
    if sandbox["non_ok_rows"] or live["non_ok_rows"]:
        warnings.append(
            f"non-ok result rows included sandbox={sandbox['non_ok_rows']} "
            f"live={live['non_ok_rows']}"
        )

    if pairs < min_pairs_value:
        verdict = "insufficient_data"
    else:
        if relative_bias is not None:
            if abs(relative_bias) <= float(tolerance):
                verdict = "consistent"
            else:
                optimistic = (
                    relative_bias < 0
                    if direction == "lower_better"
                    else relative_bias > 0
                )
                verdict = "overestimates_live" if optimistic else "underestimates_live"
        elif abs(mean_error or 0.0) <= float(abs_tolerance):
            verdict = "consistent"
        else:
            optimistic = (
                (mean_error or 0.0) < 0
                if direction == "lower_better"
                else (mean_error or 0.0) > 0
            )
            verdict = "overestimates_live" if optimistic else "underestimates_live"

    return {
        "verdict": verdict,
        "sufficient": pairs >= min_pairs_value,
        "score_direction": direction,
        "sandbox": {
            "run_id": sandbox_loaded.get("run_id"),
            "kind": sandbox_manifest.get("kind"),
            "algo": sandbox_manifest.get("algo"),
            "status": sandbox_manifest.get("status"),
            "created_at": sandbox_manifest.get("created_at"),
            "result_rows": sandbox["result_rows"],
            "scored_candidates": sandbox_scored_count,
            "component": sandbox_component,
        },
        "live": {
            "run_id": live_loaded.get("run_id"),
            "kind": live_manifest.get("kind"),
            "algo": live_manifest.get("algo"),
            "status": live_manifest.get("status"),
            "created_at": live_manifest.get("created_at"),
            "result_rows": live["result_rows"],
            "scored_candidates": live_scored_count,
            "component": live_component,
        },
        "overlap": {
            "pairs": pairs,
            "sandbox_scored": sandbox_scored_count,
            "live_scored": live_scored_count,
            "sandbox_ratio": _round(pairs / sandbox_scored_count) if sandbox_scored_count else None,
            "live_ratio": _round(pairs / live_scored_count) if live_scored_count else None,
        },
        "metrics": {
            "pairs": pairs,
            "correlation": _round(correlation),
            "rank_agreement": _round(rank_agreement),
            "pairwise_agreement": _round(pairwise_agreement),
            "mae": _round(mae),
            "rmse": _round(rmse),
            "mean_error": _round(mean_error),
            "mean_relative_error": _round(mean_relative_error),
            "relative_mae": _round(
                sum(relative_errors) / pairs if pairs else None
            ),
            "max_abs_error": _round(max(abs_errors) if abs_errors else None),
            "relative_bias": _round(relative_bias),
            "mean_abs_live_score": _round(mean_abs_live),
        },
        "thresholds": {
            "min_pairs": min_pairs_value,
            "tolerance": float(tolerance),
            "abs_tolerance": float(abs_tolerance),
            "min_correlation": float(min_correlation),
            "min_rank_agreement": float(min_rank_agreement),
        },
        "pairs": pair_rows,
        "warnings": warnings,
        "skipped": {
            "sandbox": sandbox["skipped"],
            "live": live["skipped"],
        },
    }
