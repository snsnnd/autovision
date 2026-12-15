"""Pure-Python statistical helpers for tuning experiments.

This module deliberately depends only on the standard library (``math``,
``statistics`` and ``random``).  It provides:

* robust summary statistics (mean/std/min/max/p95/worst case plus
  median/MAD outlier filtering);
* deterministic bootstrap confidence intervals for a mean and for the
  difference between two means;
* a Welch t-test and a deterministic two-sided permutation test against a
  baseline;
* an effect size (Cohen's d and relative delta) and a conservative verdict.

Scores produced by ``vision_cli.domains.algo`` are *lower is better*, which is
why ``lower_is_better`` defaults to ``True``.  The same helpers also accept
scalar trial scores or per-image/repeated observation lists.

The module produces no ``next experiment`` suggestions.  It only describes the
evidence that was supplied.
"""

from __future__ import annotations

import math
import random
import statistics
from typing import Any, Iterable

__all__ = [
    "DEFAULT_ALPHA",
    "DEFAULT_BOOTSTRAP_SAMPLES",
    "DEFAULT_PERMUTATIONS",
    "VERDICTS",
    "percentile",
    "median_mad",
    "filter_outliers",
    "summarize",
    "bootstrap_mean_ci",
    "bootstrap_difference_ci",
    "welch_t_test",
    "permutation_test",
    "cohens_d",
    "compare_observations",
]

DEFAULT_ALPHA = 0.05
DEFAULT_BOOTSTRAP_SAMPLES = 2000
DEFAULT_PERMUTATIONS = 2000
DEFAULT_OUTLIER_K = 3.0
DEFAULT_MIN_SAMPLES = 2
DEFAULT_RECOMMENDED_SAMPLES = 5

VERDICTS = (
    "better_significant",
    "better_not_significant",
    "worse",
    "insufficient_data",
    "equal",
)


# ---------------------------------------------------------------------------
# Basic helpers
# ---------------------------------------------------------------------------
def _clean(values: Iterable[Any] | None) -> list[float]:
    """Return finite floats only; tolerate ints, strings and garbage."""
    out: list[float] = []
    for value in values or []:
        if isinstance(value, bool):
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(number):
            out.append(number)
    return out


def _mean(values: list[float]) -> float | None:
    return float(statistics.fmean(values)) if values else None


def percentile(values: Iterable[Any], q: float) -> float | None:
    """Linear-interpolated percentile in ``[0, 100]``."""
    ordered = sorted(_clean(values))
    if not ordered:
        return None
    if len(ordered) == 1:
        return ordered[0]
    q = min(100.0, max(0.0, float(q)))
    position = (len(ordered) - 1) * q / 100.0
    low = int(math.floor(position))
    high = int(math.ceil(position))
    if low == high:
        return ordered[low]
    fraction = position - low
    return ordered[low] * (1.0 - fraction) + ordered[high] * fraction


def median_mad(values: Iterable[Any]) -> tuple[float | None, float | None]:
    """Return ``(median, median absolute deviation)`` for the finite values."""
    ordered = _clean(values)
    if not ordered:
        return None, None
    median = float(statistics.median(ordered))
    mad = float(statistics.median([abs(value - median) for value in ordered]))
    return median, mad


def filter_outliers(
    values: Iterable[Any],
    *,
    k: float = DEFAULT_OUTLIER_K,
    min_count: int = 4,
) -> tuple[list[float], list[float]]:
    """Filter values farther than ``k`` robust scale units from the median.

    The robust scale is ``1.4826 * MAD``.  When MAD is zero (e.g. four equal
    values plus one wild value) the mean absolute deviation from the median is
    used as a fallback scale.  Very small samples (``< min_count``) are never
    filtered because MAD is unstable there.
    """
    clean = _clean(values)
    if len(clean) < max(2, int(min_count)):
        return clean, []
    median, mad = median_mad(clean)
    if median is None:
        return clean, []
    deviations = [abs(value - median) for value in clean]
    scale = 1.4826 * float(mad or 0.0)
    if scale <= 0.0:
        scale = float(statistics.fmean(deviations))
    if scale <= 0.0:
        return clean, []
    threshold = float(k) * scale
    kept = [value for value in clean if abs(value - median) <= threshold]
    removed = [value for value in clean if abs(value - median) > threshold]
    if not kept:  # never discard the whole sample
        return clean, []
    return kept, removed


def summarize(
    values: Iterable[Any],
    *,
    lower_is_better: bool = True,
    filter_outliers_enabled: bool = True,
    outlier_k: float = DEFAULT_OUTLIER_K,
) -> dict[str, Any]:
    """Robust summary of one observation list.

    ``count`` is the number of values used after filtering; ``raw_count`` is
    the number supplied.  ``worst_case`` is the maximum for lower-is-better
    metrics and the minimum otherwise.
    """
    raw = _clean(values)
    if filter_outliers_enabled:
        used, removed = filter_outliers(raw, k=outlier_k)
    else:
        used, removed = raw, []
    n = len(used)
    mean = _mean(used)
    std = float(statistics.stdev(used)) if n > 1 else 0.0
    worst = None
    if used:
        worst = max(used) if lower_is_better else min(used)
    cv = None
    if mean is not None and mean != 0.0:
        cv = std / abs(mean)
    return {
        "count": n,
        "raw_count": len(raw),
        "mean": mean,
        "median": float(statistics.median(used)) if used else None,
        "std": std,
        "min": min(used) if used else None,
        "max": max(used) if used else None,
        "p95": percentile(used, 95.0),
        "worst_case": worst,
        "mad": median_mad(used)[1],
        "cv": cv,
        "outliers_removed": removed,
        "outlier_count": len(removed),
        "values": used,
        "lower_is_better": bool(lower_is_better),
    }


# ---------------------------------------------------------------------------
# Bootstrap
# ---------------------------------------------------------------------------
def _resample(rng: random.Random, values: list[float]) -> list[float]:
    return [values[rng.randrange(len(values))] for _ in range(len(values))]


def bootstrap_mean_ci(
    values: Iterable[Any],
    *,
    confidence: float = 0.95,
    n_boot: int = DEFAULT_BOOTSTRAP_SAMPLES,
    seed: int = 0,
    lower_is_better: bool = True,
) -> dict[str, Any]:
    """Percentile bootstrap CI for the mean; deterministic for a given seed."""
    clean = _clean(values)
    confidence = min(0.999, max(0.5, float(confidence)))
    if not clean:
        return {
            "mean": None,
            "ci_low": None,
            "ci_high": None,
            "confidence": confidence,
            "n_boot": 0,
            "n": 0,
            "lower_is_better": bool(lower_is_better),
        }
    rng = random.Random(int(seed))
    means: list[float] = []
    for _ in range(max(1, int(n_boot))):
        means.append(float(statistics.fmean(_resample(rng, clean))))
    tail = (1.0 - confidence) / 2.0 * 100.0
    return {
        "mean": float(statistics.fmean(clean)),
        "ci_low": percentile(means, tail),
        "ci_high": percentile(means, 100.0 - tail),
        "confidence": confidence,
        "n_boot": len(means),
        "n": len(clean),
        "lower_is_better": bool(lower_is_better),
    }


def bootstrap_difference_ci(
    baseline: Iterable[Any],
    candidate: Iterable[Any],
    *,
    confidence: float = 0.95,
    n_boot: int = DEFAULT_BOOTSTRAP_SAMPLES,
    seed: int = 0,
    lower_is_better: bool = True,
) -> dict[str, Any]:
    """Bootstrap CI for ``mean(candidate) - mean(baseline)``.

    ``prob_better`` is the fraction of bootstrap replicates where the
    candidate is better in the requested direction.  This is the ``confidence``
    reported by :func:`compare_observations`.
    """
    base = _clean(baseline)
    cand = _clean(candidate)
    confidence = min(0.999, max(0.5, float(confidence)))
    if not base or not cand:
        return {
            "difference": None,
            "ci_low": None,
            "ci_high": None,
            "prob_better": None,
            "confidence": confidence,
            "n_boot": 0,
            "n": {"baseline": len(base), "candidate": len(cand)},
            "lower_is_better": bool(lower_is_better),
        }
    rng = random.Random(int(seed))
    diffs: list[float] = []
    better = 0
    for _ in range(max(1, int(n_boot))):
        diff = float(
            statistics.fmean(_resample(rng, cand))
            - statistics.fmean(_resample(rng, base))
        )
        diffs.append(diff)
        if (diff < 0.0) if lower_is_better else (diff > 0.0):
            better += 1
    tail = (1.0 - confidence) / 2.0 * 100.0
    return {
        "difference": float(statistics.fmean(cand) - statistics.fmean(base)),
        "ci_low": percentile(diffs, tail),
        "ci_high": percentile(diffs, 100.0 - tail),
        "prob_better": better / len(diffs),
        "confidence": confidence,
        "n_boot": len(diffs),
        "n": {"baseline": len(base), "candidate": len(cand)},
        "lower_is_better": bool(lower_is_better),
    }


# ---------------------------------------------------------------------------
# Significance tests
# ---------------------------------------------------------------------------
def _regularized_incomplete_beta(a: float, b: float, x: float) -> float:
    """Regularized incomplete beta ``I_x(a, b)`` (Numerical Recipes style)."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    log_front = (
        math.lgamma(a + b)
        - math.lgamma(a)
        - math.lgamma(b)
        + a * math.log(x)
        + b * math.log1p(-x)
    )
    front = math.exp(log_front)
    if x < (a + 1.0) / (a + b + 2.0):
        return front * _beta_continued_fraction(a, b, x) / a
    return 1.0 - front * _beta_continued_fraction(b, a, 1.0 - x) / b


def _beta_continued_fraction(a: float, b: float, x: float) -> float:
    max_iterations = 300
    epsilon = 3e-14
    tiny = 1e-300
    qab = a + b
    qap = a + 1.0
    qam = a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < tiny:
        d = tiny
    d = 1.0 / d
    h = d
    for m in range(1, max_iterations + 1):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < tiny:
            d = tiny
        c = 1.0 + aa / c
        if abs(c) < tiny:
            c = tiny
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < tiny:
            d = tiny
        c = 1.0 + aa / c
        if abs(c) < tiny:
            c = tiny
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < epsilon:
            break
    return h


def _student_t_two_sided_p(t: float, df: float) -> float:
    """Two-sided p-value for Student's t with ``df`` degrees of freedom."""
    if df is None or df <= 0.0 or not math.isfinite(df):
        return 1.0
    if not math.isfinite(t):
        return 0.0
    x = df / (df + t * t)
    return max(0.0, min(1.0, _regularized_incomplete_beta(df / 2.0, 0.5, x)))


def welch_t_test(
    baseline: Iterable[Any],
    candidate: Iterable[Any],
) -> dict[str, Any]:
    """Welch's unequal-variance t-test (two-sided)."""
    base = _clean(baseline)
    cand = _clean(candidate)
    n1, n2 = len(base), len(cand)
    if n1 == 0 or n2 == 0:
        return {
            "t": None,
            "df": None,
            "p_value": None,
            "mean_baseline": _mean(base),
            "mean_candidate": _mean(cand),
            "n": {"baseline": n1, "candidate": n2},
            "defined": False,
        }
    m1 = float(statistics.fmean(base))
    m2 = float(statistics.fmean(cand))
    v1 = float(statistics.variance(base)) if n1 > 1 else 0.0
    v2 = float(statistics.variance(cand)) if n2 > 1 else 0.0
    se_squared = v1 / n1 + v2 / n2
    if se_squared <= 0.0:
        # Degenerate: both groups have zero variance.  ``t`` is left as None so
        # JSON payloads never contain +/-Infinity.
        return {
            "t": None,
            "df": None,
            "p_value": 1.0 if m2 == m1 else 0.0,
            "mean_baseline": m1,
            "mean_candidate": m2,
            "n": {"baseline": n1, "candidate": n2},
            "defined": n1 > 1 and n2 > 1,
        }
    t = (m2 - m1) / math.sqrt(se_squared)
    numerator = se_squared * se_squared
    denominator = 0.0
    if n1 > 1:
        denominator += (v1 / n1) ** 2 / (n1 - 1)
    if n2 > 1:
        denominator += (v2 / n2) ** 2 / (n2 - 1)
    df = numerator / denominator if denominator > 0.0 else None
    p_value = _student_t_two_sided_p(abs(t), df) if df is not None else 1.0
    return {
        "t": t,
        "df": df,
        "p_value": max(0.0, min(1.0, p_value)),
        "mean_baseline": m1,
        "mean_candidate": m2,
        "n": {"baseline": n1, "candidate": n2},
        "defined": n1 > 1 and n2 > 1,
    }


def permutation_test(
    baseline: Iterable[Any],
    candidate: Iterable[Any],
    *,
    n_permutations: int = DEFAULT_PERMUTATIONS,
    seed: int = 0,
) -> dict[str, Any]:
    """Deterministic two-sided permutation test on the difference of means."""
    base = _clean(baseline)
    cand = _clean(candidate)
    if not base or not cand:
        return {
            "p_value": None,
            "observed_difference": None,
            "n_permutations": 0,
            "n": {"baseline": len(base), "candidate": len(cand)},
        }
    combined = base + cand
    observed = abs(float(statistics.fmean(cand)) - float(statistics.fmean(base)))
    rng = random.Random(int(seed))
    count = 0
    permutations = max(1, int(n_permutations))
    for _ in range(permutations):
        shuffled = list(combined)
        rng.shuffle(shuffled)
        diff = abs(
            float(statistics.fmean(shuffled[len(base):]))
            - float(statistics.fmean(shuffled[: len(base)]))
        )
        if diff >= observed - 1e-12:
            count += 1
    return {
        "p_value": (count + 1) / (permutations + 1),
        "observed_difference": float(
            statistics.fmean(cand) - statistics.fmean(base)
        ),
        "n_permutations": permutations,
        "n": {"baseline": len(base), "candidate": len(cand)},
    }


def cohens_d(baseline: Iterable[Any], candidate: Iterable[Any]) -> float | None:
    """Pooled Cohen's d for ``candidate - baseline`` (``None`` if undefined)."""
    base = _clean(baseline)
    cand = _clean(candidate)
    n1, n2 = len(base), len(cand)
    if n1 < 1 or n2 < 1:
        return None
    v1 = float(statistics.variance(base)) if n1 > 1 else 0.0
    v2 = float(statistics.variance(cand)) if n2 > 1 else 0.0
    dof = n1 + n2 - 2
    if dof <= 0:
        return None
    pooled_variance = ((n1 - 1) * v1 + (n2 - 1) * v2) / dof
    if pooled_variance <= 0.0:
        return None
    return float(
        (float(statistics.fmean(cand)) - float(statistics.fmean(base)))
        / math.sqrt(pooled_variance)
    )


# ---------------------------------------------------------------------------
# High-level comparison
# ---------------------------------------------------------------------------
def compare_observations(
    baseline: Iterable[Any],
    candidate: Iterable[Any],
    *,
    lower_is_better: bool = True,
    alpha: float = DEFAULT_ALPHA,
    min_samples: int = DEFAULT_MIN_SAMPLES,
    recommended_samples: int = DEFAULT_RECOMMENDED_SAMPLES,
    confidence: float = 0.95,
    n_boot: int = DEFAULT_BOOTSTRAP_SAMPLES,
    n_permutations: int = DEFAULT_PERMUTATIONS,
    seed: int = 0,
    filter_outliers_enabled: bool = True,
    outlier_k: float = DEFAULT_OUTLIER_K,
    equivalence_margin: float | None = None,
) -> dict[str, Any]:
    """Compare candidate observations against baseline observations.

    Verdict rules (conservative):

    ``insufficient_data``
        Either side has fewer than ``min_samples`` usable observations.
    ``worse``
        Candidate mean is worse than the baseline mean.
    ``equal``
        Means are identical, or the candidate is only marginally better and
        the difference is not significant.
    ``better_significant``
        Candidate mean is better and the primary p-value is ``<= alpha``.
    ``better_not_significant``
        Candidate mean is better but the primary p-value is ``> alpha``.

    The primary p-value is Welch's t-test when it is defined; the deterministic
    permutation test is reported alongside as a cross-check.
    """
    base_values, base_removed = (
        filter_outliers(baseline, k=outlier_k)
        if filter_outliers_enabled
        else (_clean(baseline), [])
    )
    cand_values, cand_removed = (
        filter_outliers(candidate, k=outlier_k)
        if filter_outliers_enabled
        else (_clean(candidate), [])
    )
    base_summary = summarize(
        baseline,
        lower_is_better=lower_is_better,
        filter_outliers_enabled=filter_outliers_enabled,
        outlier_k=outlier_k,
    )
    cand_summary = summarize(
        candidate,
        lower_is_better=lower_is_better,
        filter_outliers_enabled=filter_outliers_enabled,
        outlier_k=outlier_k,
    )
    base_n, cand_n = len(base_values), len(cand_values)
    alpha = min(0.5, max(1e-9, float(alpha)))

    if base_n < 1 or cand_n < 1:
        return {
            "verdict": "insufficient_data",
            "confidence": 0.5,
            "p_value": None,
            "effect_size": None,
            "relative_delta": None,
            "improvement": None,
            "difference": None,
            "n": {"baseline": base_n, "candidate": cand_n},
            "baseline": base_summary,
            "candidate": cand_summary,
            "alpha": alpha,
            "lower_is_better": bool(lower_is_better),
            "warnings": ["missing_observations"],
            "welch": welch_t_test(base_values, cand_values),
            "permutation": permutation_test(
                base_values, cand_values, n_permutations=n_permutations, seed=seed
            ),
        }

    base_mean = float(statistics.fmean(base_values))
    cand_mean = float(statistics.fmean(cand_values))
    delta = cand_mean - base_mean
    improvement = -delta if lower_is_better else delta
    relative_delta = None
    if base_mean != 0.0:
        relative_delta = delta / abs(base_mean)

    effect_size = cohens_d(base_values, cand_values)
    welch = welch_t_test(base_values, cand_values)
    permutation = permutation_test(
        base_values, cand_values, n_permutations=n_permutations, seed=seed
    )
    diff_ci = bootstrap_difference_ci(
        base_values,
        cand_values,
        confidence=confidence,
        n_boot=n_boot,
        seed=seed,
        lower_is_better=lower_is_better,
    )

    warnings: list[str] = []
    if base_n < recommended_samples or cand_n < recommended_samples:
        warnings.append("small_sample")
    if base_removed or cand_removed:
        warnings.append("outliers_removed")
    if base_summary.get("cv") is not None and base_summary["cv"] > 0.5:
        warnings.append("high_baseline_variance")
    if cand_summary.get("cv") is not None and cand_summary["cv"] > 0.5:
        warnings.append("high_candidate_variance")
    if (
        welch.get("p_value") is not None
        and permutation.get("p_value") is not None
        and welch["p_value"] <= alpha
        and permutation["p_value"] > alpha
    ):
        warnings.append("tests_disagree")

    p_value = welch.get("p_value")
    if p_value is None:
        p_value = permutation.get("p_value")
    prob_better = diff_ci.get("prob_better")

    margin = equivalence_margin
    if margin is None:
        margin = abs(base_mean) * 0.01
        if margin == 0.0:
            margin = 0.0

    if base_n < min_samples or cand_n < min_samples:
        verdict = "insufficient_data"
    elif improvement < 0.0:
        verdict = "worse"
    elif improvement == 0.0:
        verdict = "equal"
    elif p_value is not None and p_value <= alpha:
        verdict = "better_significant"
    elif improvement <= margin:
        verdict = "equal"
    else:
        verdict = "better_not_significant"

    # Bootstrap "probability candidate is better" is the decision confidence.
    confidence_value = 0.5
    if prob_better is not None:
        confidence_value = float(prob_better)
    elif verdict == "better_significant":
        confidence_value = 1.0 - float(p_value)
    elif verdict == "insufficient_data":
        confidence_value = 0.5

    return {
        "verdict": verdict,
        "confidence": confidence_value,
        "p_value": p_value,
        "effect_size": effect_size,
        "relative_delta": relative_delta,
        "improvement": improvement,
        "difference": diff_ci,
        "n": {"baseline": base_n, "candidate": cand_n},
        "means": {"baseline": base_mean, "candidate": cand_mean, "delta": delta},
        "baseline": base_summary,
        "candidate": cand_summary,
        "alpha": alpha,
        "lower_is_better": bool(lower_is_better),
        "warnings": warnings,
        "welch": welch,
        "permutation": permutation,
    }
