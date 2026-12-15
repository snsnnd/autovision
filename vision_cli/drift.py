"""Distribution-drift profiling for collected inspection samples.

The module is intentionally dependency-free beyond the standard library and
never reads hosts, buffers or project files itself.  Callers pass plain sample
records (typically produced by :class:`vision_cli.buffer_store.RingBufferStore`)
and receive only factual statistics/verdicts:

* :func:`build_baseline` profiles OK/NG counts, numeric metric distributions
  and available image metadata;
* :func:`compare_window` compares a recent window against that baseline and
  returns ``stable`` / ``watch`` / ``drift`` / ``insufficient_data`` with
  explicit reasons.

The only "suggestion" exposed is the factual boolean ``retune_suggested``
(``drift`` only).  This module never proposes parameters or next experiments.
"""

from __future__ import annotations

import bisect
import math
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Sequence

from .errors import UsageError

EPSILON = 1e-12
DEFAULT_HISTOGRAM_BINS = 10

_KNOWN_STATUSES = ("ok", "ng", "unknown")


# ---------------------------------------------------------------------------
# Small numeric helpers
# ---------------------------------------------------------------------------
def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _round(value: float | None) -> float | None:
    if value is None or not math.isfinite(float(value)):
        return None
    return round(float(value), 6)


def _percentile(values: Sequence[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * (float(pct) / 100.0)
    low = int(rank)
    high = min(low + 1, len(ordered) - 1)
    frac = rank - low
    return ordered[low] + (ordered[high] - ordered[low]) * frac


def _mean(values: Sequence[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _std(values: Sequence[float]) -> float | None:
    if len(values) < 2:
        return 0.0 if values else None
    avg = sum(values) / len(values)
    variance = sum((value - avg) ** 2 for value in values) / (len(values) - 1)
    return math.sqrt(max(0.0, variance))


def _histogram(values: Sequence[float], bins: int = DEFAULT_HISTOGRAM_BINS) -> dict[str, Any]:
    """Return compact quantile-bin edges/counts used for PSI and summaries."""
    if not values:
        return {"edges": [], "counts": [], "bins": 0}
    ordered = sorted(float(v) for v in values)
    low, high = ordered[0], ordered[-1]
    if low == high:
        return {"edges": [low], "counts": [len(ordered)], "bins": 1}
    bin_count = max(2, min(int(bins), len(ordered)))
    interior: list[float] = []
    for index in range(1, bin_count):
        rank = (len(ordered) - 1) * (index / bin_count)
        lower = int(rank)
        upper = min(lower + 1, len(ordered) - 1)
        frac = rank - lower
        value = ordered[lower] + (ordered[upper] - ordered[lower]) * frac
        if value > (interior[-1] if interior else low) and value < high:
            interior.append(value)
    edges = [low, *interior, high]
    counts = [0] * (len(edges) - 1)
    for value in ordered:
        index = bisect.bisect_right(edges, value) - 1
        if index < 0:
            index = 0
        elif index >= len(counts):
            index = len(counts) - 1
        counts[index] += 1
    return {"edges": edges, "counts": counts, "bins": len(counts)}


def _psi(
    histogram: Mapping[str, Any],
    recent_values: Sequence[float],
    *,
    epsilon: float = 1e-6,
) -> float | None:
    """Population Stability Index using baseline quantile bins."""
    edges = [float(v) for v in (histogram.get("edges") or [])]
    counts = [int(v) for v in (histogram.get("counts") or [])]
    if len(edges) < 2 or not counts or len(counts) != len(edges) - 1:
        return None
    if not recent_values:
        return None
    baseline_total = sum(counts)
    if baseline_total <= 0:
        return None
    recent_counts = [0] * (len(edges) - 1)
    for value in recent_values:
        index = bisect.bisect_right(edges, value) - 1
        if index < 0:
            index = 0
        elif index >= len(recent_counts):
            index = len(recent_counts) - 1
        recent_counts[index] += 1
    recent_total = sum(recent_counts)
    if recent_total <= 0:
        return None
    psi = 0.0
    for base_count, recent_count in zip(counts, recent_counts):
        base_frac = max(base_count / baseline_total, epsilon)
        recent_frac = max(recent_count / recent_total, epsilon)
        psi += (recent_frac - base_frac) * math.log(recent_frac / base_frac)
    return psi


# ---------------------------------------------------------------------------
# Record extraction (buffer-shaped, but reader-agnostic)
# ---------------------------------------------------------------------------
def _record_status(record: Mapping[str, Any]) -> str:
    raw = record.get("status")
    if raw is None and "ok" in record:
        raw = record.get("ok")
    if isinstance(raw, str) and raw.strip().lower() in _KNOWN_STATUSES:
        return raw.strip().lower()
    try:
        from .buffer_store import normalize_status

        return normalize_status(raw)
    except Exception:  # pragma: no cover - defensive fallback
        return "unknown"


def _record_epoch(record: Mapping[str, Any]) -> float | None:
    for key in ("captured_at", "captured_iso", "timestamp", "created_at"):
        value = record.get(key)
        if value is None:
            continue
        number = _finite(value)
        if number is not None:
            return number
        text = str(value).strip()
        if not text:
            continue
        try:
            return float(text)
        except ValueError:
            pass
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    return None


def _numeric_metrics(record: Mapping[str, Any]) -> dict[str, float]:
    raw = record.get("metrics")
    if not isinstance(raw, Mapping):
        raw = record.get("attrs")
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, float] = {}
    for key, value in raw.items():
        number = _finite(value)
        if number is not None:
            out[str(key)] = number
    return out


def _image_metadata(record: Mapping[str, Any]) -> dict[str, Any]:
    image = record.get("image") if isinstance(record.get("image"), Mapping) else {}
    extra = record.get("extra") if isinstance(record.get("extra"), Mapping) else {}
    size = record.get("image_size") or image.get("size") or extra.get("image_size")
    width = record.get("width") or image.get("width")
    height = record.get("height") or image.get("height")
    if isinstance(size, (list, tuple)) and len(size) >= 2:
        width = width if width is not None else size[0]
        height = height if height is not None else size[1]
    byte_count = (
        record.get("image_bytes")
        if record.get("image_bytes") is not None
        else image.get("bytes")
    )
    digest = record.get("image_sha256") or image.get("sha256")
    has_image = bool(
        record.get("image_path") or byte_count not in (None, 0) or digest
    )
    return {
        "has_image": has_image,
        "bytes": _finite(byte_count),
        "width": _finite(width),
        "height": _finite(height),
        "sha256": str(digest) if digest else None,
    }


def _profile_image(records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    rows = [_image_metadata(record) for record in records]
    with_image = [row for row in rows if row["has_image"]]
    byte_values = [row["bytes"] for row in with_image if row["bytes"] is not None]
    widths = [row["width"] for row in with_image if row["width"] is not None]
    heights = [row["height"] for row in with_image if row["height"] is not None]
    digests = {row["sha256"] for row in with_image if row["sha256"]}
    total = len(rows)
    return {
        "with_image": len(with_image),
        "image_ratio": (len(with_image) / total) if total else None,
        "mean_bytes": _round(_mean(byte_values) if byte_values else None),
        "mean_width": _round(_mean(widths) if widths else None),
        "mean_height": _round(_mean(heights) if heights else None),
        "distinct_sha256": len(digests),
    }


# ---------------------------------------------------------------------------
# Profiling
# ---------------------------------------------------------------------------
def _coerce_records(records: Iterable[Mapping[str, Any]] | None) -> list[Mapping[str, Any]]:
    if records is None:
        return []
    if isinstance(records, Mapping):
        raise UsageError("records 必须是样本记录数组，而不是单个对象")
    return [row for row in records if isinstance(row, Mapping)]


def profile_records(
    records: Iterable[Mapping[str, Any]] | None,
    *,
    histogram_bins: int = DEFAULT_HISTOGRAM_BINS,
) -> dict[str, Any]:
    """Build a factual profile from plain buffer-shaped sample records."""
    rows = _coerce_records(records)
    status_counts = {key: 0 for key in _KNOWN_STATUSES}
    metric_values: dict[str, list[float]] = {}
    epochs: list[float] = []
    for row in rows:
        status_counts[_record_status(row)] = status_counts.get(_record_status(row), 0) + 1
        for name, value in _numeric_metrics(row).items():
            metric_values.setdefault(name, []).append(value)
        epoch = _record_epoch(row)
        if epoch is not None:
            epochs.append(epoch)

    ok_count = status_counts.get("ok", 0)
    ng_count = status_counts.get("ng", 0)
    unknown_count = status_counts.get("unknown", 0)
    known = ok_count + ng_count
    metrics: dict[str, Any] = {}
    for name in sorted(metric_values):
        values = metric_values[name]
        metrics[name] = {
            "count": len(values),
            "mean": _round(_mean(values)),
            "std": _round(_std(values)),
            "min": _round(min(values)),
            "max": _round(max(values)),
            "p95": _round(_percentile(values, 95.0)),
            "histogram": _histogram(values, histogram_bins),
        }
    return {
        "sample_count": len(rows),
        "known_count": known,
        "ok_count": ok_count,
        "ng_count": ng_count,
        "unknown_count": unknown_count,
        "ng_rate": (ng_count / known) if known else None,
        "status_counts": status_counts,
        "metric_count": len(metrics),
        "metrics": metrics,
        "image": _profile_image(rows),
        "captured_at_range": {
            "start": min(epochs) if epochs else None,
            "end": max(epochs) if epochs else None,
        },
    }


def build_baseline(
    records: Iterable[Mapping[str, Any]] | None,
    *,
    name: str | None = None,
    histogram_bins: int = DEFAULT_HISTOGRAM_BINS,
    now: Any = None,
) -> dict[str, Any]:
    """Build a baseline profile suitable for :func:`compare_window`."""
    profile = profile_records(records, histogram_bins=histogram_bins)
    profile["name"] = str(name) if name else None
    if now is None:
        created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    elif isinstance(now, datetime):
        value = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
        created_at = value.astimezone(timezone.utc).isoformat(timespec="seconds")
    else:
        created_at = str(now)
    profile["created_at"] = created_at
    return profile


# ---------------------------------------------------------------------------
# Severity helpers
# ---------------------------------------------------------------------------
def _severity(value: float | None, watch: float, drift: float) -> str:
    if value is None:
        return "unknown"
    magnitude = abs(float(value))
    if magnitude >= drift:
        return "drift"
    if magnitude >= watch:
        return "watch"
    return "stable"


def _worst(*severities: str) -> str:
    rank = {"unknown": -1, "stable": 0, "watch": 1, "drift": 2}
    return max(severities, key=lambda item: rank.get(item, -1))


def _metrics_down(baseline: Mapping[str, Any] | None, name: str) -> dict[str, Any] | None:
    metrics = (baseline or {}).get("metrics")
    if not isinstance(metrics, Mapping):
        return None
    row = metrics.get(name)
    return dict(row) if isinstance(row, Mapping) else None


# ---------------------------------------------------------------------------
# Window comparison
# ---------------------------------------------------------------------------
def compare_window(
    baseline: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    recent_records: Iterable[Mapping[str, Any]] | None = None,
    *,
    recent_profile: Mapping[str, Any] | None = None,
    metric_names: Iterable[str] | None = None,
    min_baseline_samples: int = 30,
    min_recent_samples: int = 30,
    ng_rate_watch_delta: float = 0.03,
    ng_rate_drift_delta: float = 0.08,
    mean_effect_watch: float = 0.5,
    mean_effect_drift: float = 1.0,
    p95_relative_watch: float = 0.10,
    p95_relative_drift: float = 0.25,
    psi_watch: float = 0.10,
    psi_drift: float = 0.25,
    histogram_bins: int = DEFAULT_HISTOGRAM_BINS,
) -> dict[str, Any]:
    """Compare a recent window with a baseline profile.

    ``baseline`` may be a :func:`build_baseline` result or raw records.  Pass
    ``recent_profile`` to skip re-profiling; PSI is only computed when raw
    ``recent_records`` are supplied (histogram bins need raw values).
    Verdicts are ``stable`` / ``watch`` / ``drift`` / ``insufficient_data``.
    No next-experiment recommendation is produced.
    """
    for label, value in (
        ("min_baseline_samples", min_baseline_samples),
        ("min_recent_samples", min_recent_samples),
        ("ng_rate_watch_delta", ng_rate_watch_delta),
        ("ng_rate_drift_delta", ng_rate_drift_delta),
        ("mean_effect_watch", mean_effect_watch),
        ("mean_effect_drift", mean_effect_drift),
        ("p95_relative_watch", p95_relative_watch),
        ("p95_relative_drift", p95_relative_drift),
        ("psi_watch", psi_watch),
        ("psi_drift", psi_drift),
    ):
        if not isinstance(value, (int, float)) or isinstance(value, bool) or value < 0:
            raise UsageError(f"{label} 必须是非负数值")

    if isinstance(baseline, Mapping):
        base_profile = dict(baseline)
    else:
        base_profile = build_baseline(
            baseline, histogram_bins=histogram_bins
        )

    rows = _coerce_records(recent_records)
    if recent_profile is not None:
        recent = dict(recent_profile)
    else:
        recent = profile_records(rows, histogram_bins=histogram_bins)
    recent_metric_maps = [_numeric_metrics(row) for row in rows]
    recent_values = {
        name: [mapping[name] for mapping in recent_metric_maps if name in mapping]
        for name in (recent.get("metrics") or {})
    }

    requested = {str(name) for name in metric_names} if metric_names else None
    base_metrics = base_profile.get("metrics") if isinstance(base_profile.get("metrics"), Mapping) else {}
    recent_metrics = recent.get("metrics") if isinstance(recent.get("metrics"), Mapping) else {}
    names = sorted(set(base_metrics) | set(recent_metrics))
    if requested is not None:
        names = [name for name in names if name in requested]

    reasons: list[str] = []
    metric_rows: dict[str, Any] = {}
    severities: list[str] = []

    base_ng = _finite(base_profile.get("ng_rate"))
    recent_ng = _finite(recent.get("ng_rate"))
    ng_delta = (recent_ng - base_ng) if (base_ng is not None and recent_ng is not None) else None
    ng_severity = _severity(ng_delta, ng_rate_watch_delta, ng_rate_drift_delta)
    if ng_delta is not None and ng_severity in ("watch", "drift"):
        severities.append(ng_severity)
        reasons.append(
            f"ng_rate_delta={_round(ng_delta)} (recent={_round(recent_ng)} "
            f"baseline={_round(base_ng)}) >= {ng_severity} threshold"
        )

    for name in names:
        base_row = _metrics_down(base_profile, name)
        recent_row = dict(recent_metrics[name]) if isinstance(recent_metrics.get(name), Mapping) else None
        if base_row is None or recent_row is None:
            metric_rows[name] = {
                "baseline": base_row,
                "recent": recent_row,
                "status": "baseline_missing" if base_row is None else "recent_missing",
            }
            continue

        base_mean = _finite(base_row.get("mean"))
        recent_mean = _finite(recent_row.get("mean"))
        base_std = _finite(base_row.get("std"))
        base_p95 = _finite(base_row.get("p95"))
        recent_p95 = _finite(recent_row.get("p95"))
        mean_delta = (
            recent_mean - base_mean
            if base_mean is not None and recent_mean is not None
            else None
        )
        std_delta = (
            _finite(recent_row.get("std")) - base_std
            if base_std is not None and _finite(recent_row.get("std")) is not None
            else None
        )
        p95_delta = (
            recent_p95 - base_p95
            if base_p95 is not None and recent_p95 is not None
            else None
        )

        denominator: float | None = None
        if base_std is not None and abs(base_std) > EPSILON:
            denominator = abs(base_std)
        elif base_mean is not None and abs(base_mean) > EPSILON:
            denominator = abs(base_mean)
        mean_effect = (
            abs(mean_delta) / denominator
            if mean_delta is not None and denominator is not None
            else None
        )
        p95_relative = (
            abs(p95_delta) / abs(base_p95)
            if p95_delta is not None and base_p95 is not None and abs(base_p95) > EPSILON
            else None
        )
        histogram = base_row.get("histogram") if isinstance(base_row.get("histogram"), Mapping) else {}
        psi_value = (
            _psi(histogram, recent_values.get(name) or [])
            if rows and recent_values.get(name)
            else None
        )

        mean_severity = _severity(mean_effect, mean_effect_watch, mean_effect_drift)
        p95_severity = _severity(p95_relative, p95_relative_watch, p95_relative_drift)
        psi_severity = (
            _severity(psi_value, psi_watch, psi_drift) if psi_value is not None else "unknown"
        )
        metric_severity = _worst(mean_severity, p95_severity, psi_severity)
        if metric_severity in ("watch", "drift"):
            severities.append(metric_severity)
            if mean_severity in ("watch", "drift"):
                reasons.append(
                    f"metric={name} mean_effect={_round(mean_effect)} "
                    f"(delta={_round(mean_delta)}) >= {mean_severity} threshold"
                )
            if p95_severity in ("watch", "drift"):
                reasons.append(
                    f"metric={name} p95_relative_delta={_round(p95_relative)} "
                    f"(delta={_round(p95_delta)}) >= {p95_severity} threshold"
                )
            if psi_severity in ("watch", "drift"):
                reasons.append(
                    f"metric={name} psi={_round(psi_value)} >= {psi_severity} threshold"
                )
        elif mean_effect is None and mean_delta not in (None, 0):
            reasons.append(
                f"metric={name} baseline variance/mean is zero; effect size unavailable "
                f"(delta={_round(mean_delta)})"
            )

        metric_rows[name] = {
            "baseline": {
                "count": base_row.get("count"),
                "mean": _round(base_mean),
                "std": _round(base_std),
                "p95": _round(base_p95),
            },
            "recent": {
                "count": recent_row.get("count"),
                "mean": _round(recent_mean),
                "std": _round(_finite(recent_row.get("std"))),
                "p95": _round(recent_p95),
            },
            "mean_delta": _round(mean_delta),
            "std_delta": _round(std_delta),
            "p95_delta": _round(p95_delta),
            "mean_effect": _round(mean_effect),
            "p95_relative_delta": _round(p95_relative),
            "psi": _round(psi_value),
            "severity": metric_severity,
        }

    base_count = int(base_profile.get("sample_count") or 0)
    recent_count = int(recent.get("sample_count") or 0)
    baseline_sufficient = base_count >= int(min_baseline_samples)
    recent_sufficient = recent_count >= int(min_recent_samples)
    sufficient = baseline_sufficient and recent_sufficient
    if not baseline_sufficient:
        reasons.append(
            f"baseline_samples={base_count} < min_baseline_samples={int(min_baseline_samples)}"
        )
    if not recent_sufficient:
        reasons.append(
            f"recent_samples={recent_count} < min_recent_samples={int(min_recent_samples)}"
        )

    if not sufficient:
        verdict = "insufficient_data"
    elif any(severity == "drift" for severity in severities):
        verdict = "drift"
    elif any(severity == "watch" for severity in severities):
        verdict = "watch"
    else:
        verdict = "stable"
        reasons.append("no monitored signal reached watch thresholds")

    return {
        "verdict": verdict,
        "reasons": reasons,
        "retune_suggested": verdict == "drift",
        "sufficiency": {
            "sufficient": sufficient,
            "baseline_samples": base_count,
            "recent_samples": recent_count,
            "min_baseline_samples": int(min_baseline_samples),
            "min_recent_samples": int(min_recent_samples),
            "baseline_sufficient": baseline_sufficient,
            "recent_sufficient": recent_sufficient,
        },
        "baseline": {
            "name": base_profile.get("name"),
            "sample_count": base_count,
            "created_at": base_profile.get("created_at"),
            "ng_rate": _round(base_ng),
            "status_counts": base_profile.get("status_counts"),
            "image": base_profile.get("image"),
        },
        "recent": {
            "sample_count": recent_count,
            "ng_rate": _round(recent_ng),
            "status_counts": recent.get("status_counts"),
            "image": recent.get("image"),
            "captured_at_range": recent.get("captured_at_range"),
        },
        "deltas": {
            "ng_rate": _round(ng_delta),
            "ng_rate_severity": ng_severity,
        },
        "metrics": metric_rows,
        "thresholds": {
            "ng_rate_watch_delta": float(ng_rate_watch_delta),
            "ng_rate_drift_delta": float(ng_rate_drift_delta),
            "mean_effect_watch": float(mean_effect_watch),
            "mean_effect_drift": float(mean_effect_drift),
            "p95_relative_watch": float(p95_relative_watch),
            "p95_relative_drift": float(p95_relative_drift),
            "psi_watch": float(psi_watch),
            "psi_drift": float(psi_drift),
        },
    }
