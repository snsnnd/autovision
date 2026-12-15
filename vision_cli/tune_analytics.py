"""Read-only cross-run analytics for ``algo tune-runs`` records.

This module reads immutable ``<state_dir>/tune_runs/<run_id>/manifest.json`` and
optional ``report.json`` files and derives comparisons, chronological trends and
Markdown/JSON reports.  It never creates, modifies or deletes run records.

The only write path is :func:`write_report_file`, which is invoked solely when
the caller explicitly passes ``--out PATH`` and atomically replaces that user
chosen file via a temporary sibling plus ``os.replace``.
"""

from __future__ import annotations

import json
import math
import os
import tempfile
from pathlib import Path
from typing import Any

from . import experiment_decision, tune_run_store
from .errors import UsageError, ValidationError

TUNE_RUN_KINDS = (
    tune_run_store.KIND_AUTO_TUNE,
    tune_run_store.KIND_BENCH,
    tune_run_store.KIND_LIVE_TUNE,
    tune_run_store.KIND_ISOLATED_TUNE,
)
DEFAULT_TREND_LIMIT = 20

_MISSING = object()


# ---------------------------------------------------------------------------
# Run record loading (read-only, traversal-safe)
# ---------------------------------------------------------------------------
def runs_dir(cfg: Any) -> Path:
    """Return the immutable tune run directory for ``cfg``."""
    return Path(cfg.state_dir) / tune_run_store.RUNS_DIRNAME


def validate_run_id(run_id: str) -> str:
    """Reject separators, traversal and any non-single-component run id."""
    text = str(run_id or "").strip()
    if not text:
        raise UsageError("run_id 不能为空")
    if text in (".", "..") or "\x00" in text or "/" in text or "\\" in text:
        raise UsageError(f"非法 run_id: {run_id!r}")
    candidate = Path(text)
    if candidate.is_absolute() or candidate.name != text:
        raise UsageError(f"非法 run_id: {run_id!r}")
    return text


def _read_json(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValidationError(f"运行记录 JSON 不可读: {path}: {exc}") from exc
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise ValidationError(f"运行记录 JSON 解析失败: {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValidationError(f"运行记录 JSON 不是对象: {path}")
    return payload


def load_run(cfg: Any, run_id: str, *, require_report: bool = False) -> dict[str, Any]:
    """Load one run directory; never writes anything.

    ``manifest.json`` is mandatory.  ``report.json`` is optional unless
    ``require_report`` is true.  A present-but-corrupt JSON file always raises
    :class:`ValidationError` so callers can surface a structured error (trend
    catches it and skips the run instead).
    """
    run_id_value = validate_run_id(run_id)
    base = runs_dir(cfg)
    run_dir = (base / run_id_value).resolve()
    if run_dir.parent != base.resolve():
        raise UsageError(f"非法 run_id（越界路径）: {run_id!r}")
    if not run_dir.is_dir():
        raise UsageError(f"tune run 不存在: {run_id_value}")
    manifest_path = run_dir / "manifest.json"
    if not manifest_path.is_file():
        raise UsageError(f"tune run 缺少 manifest.json: {run_id_value}")
    manifest = _read_json(manifest_path)
    report: dict[str, Any] | None = None
    report_path = run_dir / "report.json"
    if report_path.is_file():
        report = _read_json(report_path)
    elif require_report:
        raise ValidationError(f"tune run 缺少 report.json: {run_id_value}")
    return {
        "run_id": str(manifest.get("run_id") or run_id_value),
        "run_dir": run_dir,
        "manifest": manifest,
        "report": report,
    }


# ---------------------------------------------------------------------------
# Extraction helpers (tolerant of missing / partial fields)
# ---------------------------------------------------------------------------
def _mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


def _results(report: dict[str, Any] | None) -> list[Any]:
    rows = (report or {}).get("results")
    return list(rows) if isinstance(rows, list) else []


def _metrics(manifest: dict[str, Any]) -> dict[str, Any]:
    return _mapping(manifest.get("metrics"))


def _candidates(manifest: dict[str, Any], report: dict[str, Any] | None) -> Any:
    metrics = _metrics(manifest)
    value = metrics.get("candidates")
    if value is None:
        value = metrics.get("cases")
    if value is None:
        value = len(_results(report))
    return value


def _valid(manifest: dict[str, Any]) -> Any:
    metrics = _metrics(manifest)
    value = metrics.get("valid")
    if value is None:
        value = metrics.get("ok")
    return value


def _best(manifest: dict[str, Any], report: dict[str, Any] | None) -> dict[str, Any]:
    metrics = _metrics(manifest)
    best_params = metrics.get("best_params")
    best_score = metrics.get("best_score")
    best = metrics.get("best")
    if isinstance(best, dict):
        if best_params is None:
            best_params = best.get("params")
        if best_score is None:
            best_score = best.get("score")
    if best_params is None:
        for row in _results(report):
            if isinstance(row, dict) and row.get("best"):
                best_params = row.get("params")
                best_score = row.get("score")
                break
    return {"params": best_params, "score": best_score}


def _duration_ms(manifest: dict[str, Any]) -> Any:
    value = manifest.get("duration_ms")
    if value is None:
        value = manifest.get("duration")
    return value


def _summary(
    manifest: dict[str, Any], report: dict[str, Any] | None, run_id: str
) -> dict[str, Any]:
    best = _best(manifest, report)
    return {
        "run_id": str(manifest.get("run_id") or run_id),
        "kind": manifest.get("kind"),
        "created_at": manifest.get("created_at"),
        "status": manifest.get("status"),
        "algo": manifest.get("algo"),
        "duration_ms": _duration_ms(manifest),
        "candidates": _candidates(manifest, report),
        "valid": _valid(manifest),
        "best": best["params"],
        "best_params": best["params"],
        "best_score": best["score"],
    }


def _input_params(manifest: dict[str, Any]) -> dict[str, Any]:
    """Return the run's declared search space / fixed parameters."""
    args = _mapping(manifest.get("args"))
    space = args.get("space")
    if isinstance(space, dict):
        return dict(space)
    params = args.get("params")
    if isinstance(params, dict):
        return dict(params)
    if isinstance(params, list):
        parsed: dict[str, Any] = {}
        for item in params:
            if isinstance(item, str) and "=" in item:
                key, value = item.split("=", 1)
                parsed[key] = value
        return parsed
    return {}


def _objective(manifest: dict[str, Any]) -> Any:
    args = _mapping(manifest.get("args"))
    if "objective" in args:
        return args.get("objective")
    return manifest.get("objective")


def _numeric(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _delta(before: Any, after: Any) -> Any:
    left = _numeric(before)
    right = _numeric(after)
    if left is None or right is None:
        return None
    result = right - left
    return round(result, 6) if isinstance(result, float) else result


def _diff_mapping(
    before: dict[str, Any], after: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    changed: dict[str, Any] = {}
    unchanged: dict[str, Any] = {}
    for key in before:
        if key in after:
            if before[key] == after[key]:
                unchanged[key] = before[key]
            else:
                changed[key] = {"a": before[key], "b": after[key]}
    added = {key: after[key] for key in after if key not in before}
    removed = {key: before[key] for key in before if key not in after}
    return changed, added, removed, unchanged


# ---------------------------------------------------------------------------
# compare
# ---------------------------------------------------------------------------
def compare_runs(cfg: Any, run_a: str, run_b: str) -> dict[str, Any]:
    """Compare two immutable run records and return a structured diff.

    Both ``manifest.json`` and ``report.json`` are required; a missing or
    corrupt report is a structured :class:`ValidationError` rather than a
    silently partial comparison.
    """
    loaded_a = load_run(cfg, run_a, require_report=True)
    loaded_b = load_run(cfg, run_b, require_report=True)
    manifest_a, manifest_b = loaded_a["manifest"], loaded_b["manifest"]
    report_a, report_b = loaded_a["report"], loaded_b["report"]

    summary_a = _summary(manifest_a, report_a, loaded_a["run_id"])
    summary_b = _summary(manifest_b, report_b, loaded_b["run_id"])

    params_a = _input_params(manifest_a)
    params_b = _input_params(manifest_b)
    changed_params, added_params, removed_params, unchanged_params = _diff_mapping(
        params_a, params_b
    )

    best_a = _best(manifest_a, report_a)
    best_b = _best(manifest_b, report_b)
    best_params_a = _mapping(best_a["params"]) if isinstance(best_a["params"], dict) else {}
    best_params_b = _mapping(best_b["params"]) if isinstance(best_b["params"], dict) else {}
    (
        best_changed,
        best_added,
        best_removed,
        _best_unchanged,
    ) = _diff_mapping(best_params_a, best_params_b)

    metrics_a = _metrics(manifest_a)
    metrics_b = _metrics(manifest_b)
    metric_deltas: dict[str, Any] = {}
    for key in sorted(set(metrics_a) & set(metrics_b)):
        delta = _delta(metrics_a[key], metrics_b[key])
        if delta is not None:
            metric_deltas[key] = {
                "a": metrics_a[key],
                "b": metrics_b[key],
                "delta": delta,
            }

    objective_a = _objective(manifest_a)
    objective_b = _objective(manifest_b)
    candidates_delta = _delta(summary_a["candidates"], summary_b["candidates"])
    valid_delta = _delta(summary_a["valid"], summary_b["valid"])
    duration_delta = _delta(summary_a["duration_ms"], summary_b["duration_ms"])
    best_score_delta = _delta(best_a["score"], best_b["score"])

    fields = {
        "kind": _field_diff(summary_a["kind"], summary_b["kind"]),
        "algo": _field_diff(summary_a["algo"], summary_b["algo"]),
        "status": _field_diff(summary_a["status"], summary_b["status"]),
        "created_at": _field_diff(summary_a["created_at"], summary_b["created_at"]),
        "duration_ms": _field_diff(
            summary_a["duration_ms"], summary_b["duration_ms"], duration_delta
        ),
        "objective": _field_diff(objective_a, objective_b),
    }
    changed_fields = [name for name, row in fields.items() if row["changed"]]

    comparable = (
        summary_a["kind"] == summary_b["kind"]
        and summary_a["algo"] == summary_b["algo"]
    )
    return {
        "same_run": summary_a["run_id"] == summary_b["run_id"],
        "comparable": comparable,
        "run_a": summary_a,
        "run_b": summary_b,
        "fields": fields,
        "changed_fields": changed_fields,
        "params": {
            "a": params_a,
            "b": params_b,
            "changed": changed_params,
            "added": added_params,
            "removed": removed_params,
            "unchanged": unchanged_params,
        },
        "changed_params": changed_params,
        "objective": {
            "a": objective_a,
            "b": objective_b,
            "changed": objective_a != objective_b,
        },
        "best": {
            "a": {"params": best_a["params"], "score": best_a["score"]},
            "b": {"params": best_b["params"], "score": best_b["score"]},
            "params_changed": best_changed,
            "params_added": best_added,
            "params_removed": best_removed,
            "score_delta": best_score_delta,
        },
        "best_score_delta": best_score_delta,
        "candidates": {
            "a": summary_a["candidates"],
            "b": summary_b["candidates"],
            "delta": candidates_delta,
        },
        "candidate_count_delta": candidates_delta,
        "valid": {
            "a": summary_a["valid"],
            "b": summary_b["valid"],
            "delta": valid_delta,
        },
        "valid_delta": valid_delta,
        "duration_ms": {
            "a": summary_a["duration_ms"],
            "b": summary_b["duration_ms"],
            "delta": duration_delta,
        },
        "duration_ms_delta": duration_delta,
        "metrics": {"a": metrics_a, "b": metrics_b, "deltas": metric_deltas},
        "metric_deltas": metric_deltas,
    }


def _field_diff(before: Any, after: Any, delta: Any = _MISSING) -> dict[str, Any]:
    return {
        "a": before,
        "b": after,
        "changed": before != after,
        "delta": None if delta is _MISSING else delta,
    }


def _format_delta(value: Any) -> str:
    if value is None:
        return "n/a"
    return f"+{value}" if isinstance(value, (int, float)) and value > 0 else str(value)


def compare_text(data: dict[str, Any]) -> str:
    """Compact human-readable diff for ``--json``-less output."""
    run_a = data["run_a"]["run_id"]
    run_b = data["run_b"]["run_id"]
    lines = [f"{run_a} -> {run_b}"]
    if data.get("changed_fields"):
        lines.append(f"changed fields: {', '.join(data['changed_fields'])}")
    lines.append(
        "best_score: "
        f"{data['best']['a']['score']} -> {data['best']['b']['score']} "
        f"(delta {_format_delta(data['best_score_delta'])})"
    )
    lines.append(
        "candidates: "
        f"{data['candidates']['a']} -> {data['candidates']['b']} "
        f"(delta {_format_delta(data['candidate_count_delta'])})"
    )
    lines.append(
        "valid: "
        f"{data['valid']['a']} -> {data['valid']['b']} "
        f"(delta {_format_delta(data['valid_delta'])})"
    )
    lines.append(
        "duration_ms: "
        f"{data['duration_ms']['a']} -> {data['duration_ms']['b']} "
        f"(delta {_format_delta(data['duration_ms_delta'])})"
    )
    if data["changed_params"]:
        pairs = ", ".join(
            f"{key}: {row['a']} -> {row['b']}"
            for key, row in data["changed_params"].items()
        )
        lines.append(f"changed params: {pairs}")
    if data["params"]["added"]:
        lines.append(f"added params: {', '.join(sorted(data['params']['added']))}")
    if data["params"]["removed"]:
        lines.append(f"removed params: {', '.join(sorted(data['params']['removed']))}")
    if data["metric_deltas"]:
        pairs = ", ".join(
            f"{key} {_format_delta(row['delta'])}"
            for key, row in sorted(data["metric_deltas"].items())
        )
        lines.append(f"metric deltas: {pairs}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# trend
# ---------------------------------------------------------------------------
def trend_runs(
    cfg: Any,
    *,
    algo: str | None = None,
    kind: str | None = None,
    limit: int = DEFAULT_TREND_LIMIT,
) -> dict[str, Any]:
    """Return chronological run summaries with consecutive deltas (read-only).

    Runs are ordered oldest-first by ``created_at`` then ``run_id``.  ``--limit``
    keeps the most recent N of the filtered set while preserving that ascending
    order; ``0`` returns no rows.  Corrupt/missing manifests or reports are
    skipped and reported in ``skipped`` instead of failing the whole trend.
    """
    try:
        limit_value = int(limit)
    except (TypeError, ValueError) as exc:
        raise UsageError("--limit 必须是整数") from exc
    if limit_value < 0:
        raise UsageError("--limit 不能为负数")
    kind_value = str(kind or "").strip() or None
    if kind_value is not None and kind_value not in TUNE_RUN_KINDS:
        raise UsageError(f"--kind 可选 {'/'.join(TUNE_RUN_KINDS)}")
    algo_value = str(algo or "").strip() or None

    base = runs_dir(cfg)
    rows: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    if base.is_dir():
        for entry in sorted(
            (p for p in base.iterdir() if p.is_dir()),
            key=lambda p: (p.name.lower(), p.name),
        ):
            manifest_path = entry / "manifest.json"
            if not manifest_path.is_file():
                skipped.append({"run_id": entry.name, "error": "缺少 manifest.json"})
                continue
            try:
                manifest = _read_json(manifest_path)
            except ValidationError as exc:
                skipped.append({"run_id": entry.name, "error": str(exc)})
                continue
            if kind_value is not None and str(manifest.get("kind") or "") != kind_value:
                continue
            if algo_value is not None and str(manifest.get("algo") or "") != algo_value:
                continue
            report_path = entry / "report.json"
            if not report_path.is_file():
                skipped.append({"run_id": entry.name, "error": "缺少 report.json"})
                continue
            try:
                report = _read_json(report_path)
            except ValidationError as exc:
                skipped.append(
                    {"run_id": entry.name, "error": f"report.json: {exc}"}
                )
                continue
            summary = _summary(manifest, report, entry.name)
            summary.pop("best", None)
            rows.append(summary)

    rows.sort(
        key=lambda row: (str(row.get("created_at") or ""), str(row.get("run_id") or ""))
    )
    if limit_value == 0:
        rows = []
    elif len(rows) > limit_value:
        rows = rows[-limit_value:]

    previous: dict[str, Any] | None = None
    for row in rows:
        row["deltas"] = {
            "best_score": _delta(
                (previous or {}).get("best_score"), row.get("best_score")
            ),
            "duration_ms": _delta(
                (previous or {}).get("duration_ms"), row.get("duration_ms")
            ),
            "valid": _delta((previous or {}).get("valid"), row.get("valid")),
            "candidates": _delta(
                (previous or {}).get("candidates"), row.get("candidates")
            ),
        }
        previous = row

    return {
        "runs_dir": str(base),
        "algo": algo_value,
        "kind": kind_value,
        "limit": limit_value,
        "count": len(rows),
        "runs": rows,
        "skipped": skipped,
    }


def trend_text(data: dict[str, Any]) -> str:
    if not data["runs"]:
        return "(暂无匹配的 tune run 记录)"
    lines: list[str] = []
    for row in data["runs"]:
        deltas = row.get("deltas") or {}
        lines.append(
            f"{row.get('run_id')} kind={row.get('kind')} algo={row.get('algo')} "
            f"best_score={row.get('best_score')} "
            f"(delta {_format_delta(deltas.get('best_score'))}) "
            f"duration_ms={row.get('duration_ms')} "
            f"(delta {_format_delta(deltas.get('duration_ms'))}) "
            f"valid={row.get('valid')}"
        )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# report
# ---------------------------------------------------------------------------
def _cell(value: Any) -> str:
    if value is None:
        return "—"
    if isinstance(value, (dict, list)):
        text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    else:
        text = str(value)
    text = text.replace("|", r"\|").replace("\n", " ").strip()
    return text or "—"


def _json_block(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, default=str)


def _status_counts(results: list[Any]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in results:
        if not isinstance(row, dict):
            continue
        key = str(row.get("status") or "unknown")
        counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items()))


def _artifacts(loaded: dict[str, Any]) -> dict[str, Any]:
    run_dir: Path = loaded["run_dir"]
    manifest = loaded["manifest"]
    report = loaded["report"] or {}
    images = manifest.get("images")
    if not isinstance(images, list):
        images = report.get("images") if isinstance(report.get("images"), list) else []
    image_paths = [
        row.get("path")
        for row in images
        if isinstance(row, dict) and row.get("path")
    ]
    command_path = run_dir / "command.txt"
    return {
        "run_dir": str(run_dir),
        "manifest": str(run_dir / "manifest.json"),
        "report": str(run_dir / "report.json") if (run_dir / "report.json").is_file() else None,
        "command": str(command_path) if command_path.is_file() else None,
        "command_line": manifest.get("command"),
        "images": image_paths,
        "files": manifest.get("files"),
    }


def _numeric_list(value: Any) -> list[float]:
    """Coerce a scalar or list of numbers into a finite float list."""
    if value is None:
        return []
    items = value if isinstance(value, (list, tuple)) else [value]
    out: list[float] = []
    for item in items:
        number = _numeric(item)
        if number is not None:
            out.append(number)
    return out


def _extract_observations(report: dict[str, Any] | None, role: str) -> list[float]:
    """Find repeated observations recorded by a live-tune run.

    New live-tune records store ``baseline_observations`` and
    ``candidate_observations`` in ``metrics`` (mirrored at the top level).  Older
    records only have scalar scores, which are returned as a single observation.
    """
    if not report:
        return []
    if role == "baseline":
        obs_keys = ("baseline_observations",)
        score_keys = ("baseline_score",)
    else:
        obs_keys = ("candidate_observations", "best_observations")
        score_keys = ("best_score",)
    sources = [report, _mapping(report.get("metrics")), _mapping(report.get("result"))]
    for source in sources:
        for key in obs_keys:
            values = _numeric_list(source.get(key))
            if values:
                return values
    for source in sources:
        for key in score_keys:
            values = _numeric_list(source.get(key))
            if values:
                return values
    return []


def _baseline_observations_from_run(cfg: Any, run_id: str) -> list[float]:
    """Use a previous run's winner observations as the baseline."""
    loaded = load_run(cfg, run_id)
    report = loaded.get("report") or {}
    observations = _extract_observations(report, "candidate")
    if not observations:
        observations = _extract_observations(report, "baseline")
    return observations


def _deploy_recommendation(verdict: str, should_apply: bool) -> str:
    if verdict == "insufficient_data":
        return "insufficient_evidence"
    return "deploy_recommended" if should_apply else "deploy_not_recommended"


def build_conclusion(
    baseline: list[float],
    candidate: list[float],
    *,
    lower_is_better: bool = True,
    constraints: Any = None,
    require_significance: bool = True,
) -> dict[str, Any]:
    """Run the decision layer and shape a report-friendly conclusion.

    The conclusion only describes the supplied evidence.  It intentionally
    contains no next-experiment recommendation.
    """
    decision = experiment_decision.decide(
        baseline,
        candidate,
        lower_is_better=lower_is_better,
        constraints=constraints,
        require_significance=require_significance,
    )
    verdict = str(decision.get("verdict") or "insufficient_data")
    return {
        "verdict": verdict,
        "significant": verdict == "better_significant",
        "decision": decision.get("decision"),
        "should_apply": bool(decision.get("should_apply")),
        "confidence": decision.get("confidence"),
        "effect_size": decision.get("effect_size"),
        "p_value": decision.get("p_value"),
        "risk": decision.get("risk"),
        "deploy_recommendation": _deploy_recommendation(
            verdict, bool(decision.get("should_apply"))
        ),
        "reasons": decision.get("reasons") or [],
        "n": decision.get("n"),
        "lower_is_better": bool(lower_is_better),
    }


def _conclusion_markdown(conclusion: dict[str, Any] | None) -> list[str]:
    if not conclusion:
        return []
    risk = conclusion.get("risk") or {}
    flags = risk.get("flags") or []
    reasons = conclusion.get("reasons") or []
    lines = [
        "## Conclusion",
        "",
        "| Field | Value |",
        "|---|---|",
        f"| Verdict | {_cell(conclusion.get('verdict'))} |",
        f"| Significant | {_cell(bool(conclusion.get('significant')))} |",
        f"| Confidence | {_cell(conclusion.get('confidence'))} |",
        f"| Effect size | {_cell(conclusion.get('effect_size'))} |",
        f"| p-value | {_cell(conclusion.get('p_value'))} |",
        f"| Risk | {_cell(risk.get('level'))} |",
        f"| Risk flags | {_cell(', '.join(str(flag) for flag in flags) or None)} |",
        f"| Deploy recommendation | {_cell(conclusion.get('deploy_recommendation'))} |",
        "",
    ]
    if reasons:
        lines.append("Reasons:")
        lines.append("")
        for reason in reasons:
            lines.append(f"- {_cell(reason)}")
    lines.append("")
    return lines


def _build_markdown(
    loaded: dict[str, Any],
    conclusion: dict[str, Any] | None = None,
) -> str:
    manifest = loaded["manifest"]
    report = loaded["report"]
    summary = _summary(manifest, report, loaded["run_id"])
    params = _input_params(manifest)
    objective = _objective(manifest)
    metrics = _metrics(manifest)
    best = _best(manifest, report)
    results = _results(report)
    counts = _status_counts(results)
    artifacts = _artifacts(loaded)

    lines = [f"# Tune Run Report: {summary['run_id']}", ""]
    lines.extend(
        [
            "## Summary",
            "",
            "| Field | Value |",
            "|---|---|",
            f"| Run ID | `{_cell(summary['run_id'])}` |",
            f"| Kind | {_cell(summary['kind'])} |",
            f"| Algo | {_cell(summary['algo'])} |",
            f"| Status | {_cell(summary['status'])} |",
            f"| Created | {_cell(summary['created_at'])} |",
            f"| Duration | {_cell(summary['duration_ms'])} ms |",
            f"| Candidates | {_cell(summary['candidates'])} |",
            f"| Valid | {_cell(summary['valid'])} |",
            f"| Seed | {_cell(manifest.get('seed'))} |",
            f"| CLI version | {_cell(manifest.get('cli_version'))} |",
            "",
        ]
    )
    lines.extend(_conclusion_markdown(conclusion))

    lines.extend(["## Parameters", ""])
    if params:
        lines.extend(["| Param | Value |", "|---|---|"])
        for key in sorted(params):
            lines.append(f"| {_cell(key)} | {_cell(params[key])} |")
    else:
        lines.append("(未记录输入参数)")
    lines.append("")
    lines.extend(["### Best Parameters", ""])
    best_params = best["params"]
    if isinstance(best_params, dict) and best_params:
        lines.extend(["| Param | Value |", "|---|---|"])
        for key in sorted(best_params):
            lines.append(f"| {_cell(key)} | {_cell(best_params[key])} |")
    else:
        lines.append("(无最佳参数)")
    lines.extend(["", f"Best score: {_cell(best['score'])}", ""])

    lines.extend(["## Objective", "", "```json", _json_block(objective), "```", ""])

    lines.extend(["## Metrics", ""])
    if metrics:
        lines.extend(["| Metric | Value |", "|---|---|"])
        for key in sorted(metrics):
            lines.append(f"| {_cell(key)} | {_cell(metrics[key])} |")
    else:
        lines.append("(未记录指标)")
    lines.append("")

    lines.extend(["## Results", ""])
    lines.append(f"- Count: {len(results)}")
    if counts:
        lines.append(
            "- Status counts: "
            + ", ".join(f"{key}={value}" for key, value in counts.items())
        )
    if results:
        lines.extend(["", "| # | Candidate | Status | Score | Duration ms |", "|---|---|---|---|---|"])
        for index, row in enumerate(results[:10]):
            if not isinstance(row, dict):
                continue
            lines.append(
                f"| {index} | {_cell(row.get('candidate_id'))} | "
                f"{_cell(row.get('status'))} | {_cell(row.get('score'))} | "
                f"{_cell(row.get('duration_ms'))} |"
            )
        if len(results) > 10:
            lines.append("")
            lines.append(f"(仅显示前 10 条，共 {len(results)} 条)")
    lines.append("")

    lines.extend(["## Artifacts", ""])
    lines.append(f"- Run directory: `{_cell(artifacts['run_dir'])}`")
    if artifacts.get("command_line"):
        lines.append(f"- Command: `{_cell(artifacts['command_line'])}`")
    lines.append(f"- Manifest: `manifest.json`")
    lines.append(
        f"- Report: `report.json`"
        if artifacts.get("report")
        else "- Report: (missing)"
    )
    lines.append(f"- Images: {len(artifacts['images'])}")
    for path in artifacts["images"][:20]:
        lines.append(f"  - `{_cell(path)}`")
    if len(artifacts["images"]) > 20:
        lines.append(f"  - ... ({len(artifacts['images'])} total)")
    lines.append("")
    return "\n".join(lines)


def build_report(
    cfg: Any,
    run_id: str,
    *,
    baseline_run_id: str | None = None,
    baseline_observations: Any = None,
) -> dict[str, Any]:
    """Build the structured report payload (including Markdown) for one run.

    ``baseline_run_id`` / ``baseline_observations`` are optional.  When neither
    is supplied the baseline is inferred from the run's own record
    (``metrics.baseline_observations``, then ``metrics.baseline_score``); when
    that is also absent the conclusion is ``insufficient_data``.  Candidate
    observations come from the run itself.
    """
    loaded = load_run(cfg, run_id, require_report=True)
    manifest = loaded["manifest"]
    report = loaded["report"]
    results = _results(report)
    artifacts = _artifacts(loaded)

    baseline_values = _numeric_list(baseline_observations)
    if not baseline_values and baseline_run_id:
        baseline_values = _baseline_observations_from_run(cfg, baseline_run_id)
    if not baseline_values:
        baseline_values = _extract_observations(report, "baseline")
    candidate_values = _extract_observations(report, "candidate")
    conclusion = build_conclusion(baseline_values, candidate_values)

    data = {
        "run_id": loaded["run_id"],
        "run_dir": str(loaded["run_dir"]),
        "summary": _summary(manifest, report, loaded["run_id"]),
        "params": _input_params(manifest),
        "objective": _objective(manifest),
        "metrics": _metrics(manifest),
        "best": _best(manifest, report),
        "results": {
            "count": len(results),
            "status_counts": _status_counts(results),
        },
        "artifacts": artifacts,
        "conclusion": conclusion,
        "baseline_run_id": baseline_run_id,
        "markdown": _build_markdown(loaded, conclusion),
    }
    return data


def write_report_file(cfg: Any, out: str | Path, markdown: str) -> Path:
    """Atomically write ``markdown`` to the explicit ``--out`` target.

    Refuses to write inside ``<state_dir>/tune_runs`` so run records stay
    immutable; temp file plus ``os.replace`` guarantees no partial report.
    """
    path = Path(out).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    resolved = path.resolve()
    base = runs_dir(cfg).resolve()
    if resolved == base or base in resolved.parents:
        raise UsageError("--out 不能写入 <state_dir>/tune_runs 运行记录目录")
    if resolved.is_dir():
        raise UsageError(f"--out 不能是目录: {out}")
    resolved.parent.mkdir(parents=True, exist_ok=True)
    handle_fd, temp_name = tempfile.mkstemp(
        prefix=f"{resolved.name}.", suffix=".tmp", dir=str(resolved.parent)
    )
    try:
        with os.fdopen(handle_fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(markdown)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, resolved)
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise
    return resolved
