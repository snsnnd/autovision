"""Production NG / drift feedback triggers.

Evaluates recent collect/buffer samples and records a durable trigger in
:mod:`vision_cli.experiment_store` only when factual thresholds are crossed:

* ``retune_trigger`` — enough *new* NG samples and an NG-rate at/above threshold;
* ``dataset_refresh_trigger`` — the supplied drift report verdict is ``drift``.

Safety contract:

* **Record-only by default.**  This module never starts/stops a host, writes a
  project or modifies a tune run.
* An ``enqueue`` callback is called only when the caller explicitly passes
  ``allow_enqueue=True`` (and the trigger is newly created).  The callback's
  contract is to submit the factual job descriptor to the daemon ``/v1/jobs``
  API; no argv/parameters are fabricated here.
* Idempotent: the dedupe key embeds the newest NG sample marker, so repeated
  evaluation with no new NG samples returns no new trigger and never enqueues
  a duplicate job.
"""

from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Mapping

from . import drift, experiment_store
from .errors import UsageError


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _round(value: float | None) -> float | None:
    if value is None or not math.isfinite(float(value)):
        return None
    return round(float(value), 6)


def _now_epoch(now: Any) -> float:
    if now is None:
        return datetime.now(timezone.utc).timestamp()
    if isinstance(now, datetime):
        value = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
        return value.timestamp()
    if isinstance(now, (int, float)) and not isinstance(now, bool):
        return float(now)
    parsed = _epoch(now)
    if parsed is None:
        raise UsageError("now 必须是 epoch 数值、datetime 或 ISO 时间字符串")
    return parsed


def _epoch(value: Any) -> float | None:
    number = _number(value)
    if number is not None:
        return number
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _iso(epoch: float | None) -> str | None:
    if epoch is None:
        return None
    return datetime.fromtimestamp(float(epoch), tz=timezone.utc).isoformat(
        timespec="seconds"
    )


def _coerce_records(records: Iterable[Mapping[str, Any]] | None) -> list[Mapping[str, Any]]:
    if records is None:
        raise UsageError("records 必须是样本记录数组")
    if isinstance(records, Mapping):
        raise UsageError("records 必须是样本记录数组，而不是单个对象")
    return [row for row in records if isinstance(row, Mapping)]


def _record_epoch(record: Mapping[str, Any]) -> float | None:
    for key in ("captured_at", "captured_iso", "timestamp", "created_at"):
        value = _epoch(record.get(key))
        if value is not None:
            return value
    return None


def _marker(record: Mapping[str, Any]) -> str:
    for key in (
        "capture_id",
        "inspection_id",
        "image_sha256",
        "source_path",
        "source_sequence",
    ):
        value = record.get(key)
        if value not in (None, ""):
            return f"{key}:{value}"
    try:
        raw = json.dumps(record, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        raw = repr(record)
    return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _newest_marker(records: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Return the newest NG marker (fallback: newest record / stable hash)."""
    rows = list(records)
    if not rows:
        return {"marker": "none", "ng": False, "record": None}
    ng_rows = [row for row in rows if drift._record_status(row) == "ng"]
    pool = ng_rows or rows
    timed = [(epoch, index, row) for index, row in enumerate(pool) if (epoch := _record_epoch(row)) is not None]
    if timed:
        _epoch_value, _index, row = max(timed, key=lambda item: (item[0], item[1]))
    else:
        row = pool[-1]
    return {
        "marker": _marker(row),
        "ng": bool(ng_rows),
        "record": dict(row),
    }


def _window_stats(records: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    rows = list(records)
    counts = {"ok": 0, "ng": 0, "unknown": 0}
    for row in rows:
        status = drift._record_status(row)
        counts[status] = counts.get(status, 0) + 1
    known = counts["ok"] + counts["ng"]
    return {
        "sample_count": len(rows),
        "ok_count": counts["ok"],
        "ng_count": counts["ng"],
        "unknown_count": counts["unknown"],
        "known_count": known,
        "ng_rate": (counts["ng"] / known) if known else None,
        "status_counts": counts,
    }


def _since(records: Iterable[Mapping[str, Any]], since_epoch: float | None) -> tuple[list[Mapping[str, Any]], int]:
    rows = list(records)
    if since_epoch is None:
        return rows, 0
    selected: list[Mapping[str, Any]] = []
    missing_timestamps = 0
    for row in rows:
        epoch = _record_epoch(row)
        if epoch is None:
            missing_timestamps += 1
            continue
        if epoch > since_epoch:
            selected.append(row)
    return selected, missing_timestamps


def _trigger_since_epoch(trigger: Mapping[str, Any] | None) -> float | None:
    if not trigger:
        return None
    payload = trigger.get("payload")
    if isinstance(payload, Mapping):
        for key in ("window_end_epoch", "evaluated_at_epoch"):
            value = _number(payload.get(key))
            if value is not None:
                return value
    return _epoch(trigger.get("created_at"))


def _compact_drift(report: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(report, Mapping):
        return None
    return {
        "verdict": report.get("verdict"),
        "retune_suggested": bool(report.get("retune_suggested")),
        "reasons": list(report.get("reasons") or [])[:10],
        "deltas": report.get("deltas"),
        "sufficiency": report.get("sufficiency"),
    }


def _job_spec(
    *,
    project: str,
    study_id: str | None,
    trigger_id: str,
    dedupe_key: str,
    window: Mapping[str, Any],
) -> dict[str, Any]:
    """Factual retune job descriptor; callers map it to ``POST /v1/jobs``."""
    return {
        "type": "retune",
        "project": project,
        "study_id": study_id,
        "trigger_id": trigger_id,
        "dedupe_key": dedupe_key,
        "reason": "ng_rate_threshold",
        "ng_rate": _round(_number(window.get("ng_rate"))),
        "ng_count": window.get("ng_count"),
        "sample_count": window.get("sample_count"),
    }


def _maybe_enqueue(
    trigger: dict[str, Any],
    *,
    project: str,
    study_id: str | None,
    dedupe_key: str,
    window: Mapping[str, Any],
    allow_enqueue: bool,
    enqueue: Callable[[dict[str, Any]], Any] | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    requested = bool(allow_enqueue and enqueue is not None and not trigger.get("duplicate"))
    if not requested:
        if trigger.get("duplicate"):
            reason = "duplicate_trigger"
        elif not allow_enqueue:
            reason = "allow_enqueue_disabled"
        elif enqueue is None:
            reason = "no_enqueue_callback"
        else:  # pragma: no cover - defensive
            reason = "not_requested"
        return trigger, {"requested": False, "status": "skipped", "reason": reason}
    job = _job_spec(
        project=project,
        study_id=study_id,
        trigger_id=str(trigger.get("id")),
        dedupe_key=dedupe_key,
        window=window,
    )
    try:
        result = enqueue(dict(job))
    except Exception as exc:  # noqa: BLE001 - a callback must not lose the trigger
        updated = experiment_store.update_trigger(
            trigger["_state_dir"],
            str(trigger.get("id")),
            status="enqueue_failed",
            enqueue_result={"error": f"{type(exc).__name__}: {exc}"},
        )
        return updated, {
            "requested": True,
            "status": "failed",
            "error": f"{type(exc).__name__}: {exc}",
            "job": job,
        }
    payload = dict(result) if isinstance(result, Mapping) else {"result": result}
    updated = experiment_store.update_trigger(
        trigger["_state_dir"],
        str(trigger.get("id")),
        status="enqueued",
        enqueue_result=payload,
    )
    return updated, {"requested": True, "status": "enqueued", "job": job, "result": payload}


def evaluate(
    state_dir: str | Any,
    *,
    project: str,
    records: Iterable[Mapping[str, Any]] | None,
    baseline: Mapping[str, Any] | None = None,
    drift_report: Mapping[str, Any] | None = None,
    drift_verdict: str | None = None,
    drift_options: Mapping[str, Any] | None = None,
    study_id: str | None = None,
    ng_rate_threshold: float = 0.05,
    min_samples: int = 20,
    min_new_ng: int = 1,
    allow_enqueue: bool = False,
    enqueue: Callable[[dict[str, Any]], Any] | None = None,
    now: Any = None,
) -> dict[str, Any]:
    """Evaluate production feedback and record factual triggers.

    ``records`` are recent buffer/collect records (buffer-shaped).  Drift input
    is used in order of precedence: ``drift_report`` -> ``drift_verdict`` ->
    ``baseline`` (profiled against the new window).  Without any of them no
    ``dataset_refresh_trigger`` can be produced.

    A ``retune_trigger`` requires at least ``min_new_ng`` *new* NG records,
    ``min_samples`` new samples and ``ng_rate >= ng_rate_threshold``.  A
    ``dataset_refresh_trigger`` requires drift verdict ``drift``.
    """
    project_text = str(project or "").strip()
    if not project_text:
        raise UsageError("project 不能为空")
    if not isinstance(ng_rate_threshold, (int, float)) or isinstance(ng_rate_threshold, bool):
        raise UsageError("ng_rate_threshold 必须是数值")
    if ng_rate_threshold < 0 or ng_rate_threshold > 1:
        raise UsageError("ng_rate_threshold 必须在 [0, 1] 内")
    try:
        min_samples_value = int(min_samples)
        min_new_ng_value = int(min_new_ng)
    except (TypeError, ValueError) as exc:
        raise UsageError("min_samples / min_new_ng 必须是整数") from exc
    if min_samples_value < 0:
        raise UsageError("min_samples 不能为负数")
    if min_new_ng_value < 0:
        raise UsageError("min_new_ng 不能为负数")
    if allow_enqueue and enqueue is None:
        raise UsageError("allow_enqueue=True 时必须提供 enqueue 回调")

    rows = _coerce_records(records)
    state_path = str(state_dir) if not hasattr(state_dir, "state_dir") else str(state_dir.state_dir)
    now_epoch = _now_epoch(now)
    sid = experiment_store.validate_id(study_id, "study_id") if study_id else None

    previous_retune = experiment_store.latest_trigger(
        state_path, kind="retune_trigger", project=project_text, study_id=sid
    )
    previous_dataset = experiment_store.latest_trigger(
        state_path, kind="dataset_refresh_trigger", project=project_text, study_id=sid
    )
    retune_since = _trigger_since_epoch(previous_retune)
    dataset_since = _trigger_since_epoch(previous_dataset)

    new_records, missing_new_timestamps = _since(rows, retune_since)
    new_stats = _window_stats(new_records)
    overall_stats = _window_stats(rows)

    # Drift is evaluated over data collected since the last *dataset* trigger
    # when one exists, otherwise since the last retune trigger (or all data).
    drift_since = dataset_since if dataset_since is not None else retune_since
    drift_records, _missing_drift_timestamps = _since(rows, drift_since)

    if drift_report is not None:
        drift_data: Mapping[str, Any] | None = drift_report
    elif drift_verdict is not None:
        drift_data = {
            "verdict": str(drift_verdict).strip().lower(),
            "reasons": [],
            "retune_suggested": str(drift_verdict).strip().lower() == "drift",
        }
    elif baseline is not None:
        options = dict(drift_options or {})
        options.setdefault("min_recent_samples", min_samples_value)
        drift_data = drift.compare_window(baseline, drift_records, **options)
    else:
        drift_data = None
    drift_verdict_value = (
        str(drift_data.get("verdict")) if isinstance(drift_data, Mapping) else None
    )

    newest = _newest_marker(new_records)
    data_marker = str(newest.get("marker") or "none")
    drift_newest = _newest_marker(drift_records)
    # Dataset-refresh idempotency keys on the verdict and the newest NG marker
    # only: new OK-only samples must not spawn repeated refresh triggers.
    dataset_ng_marker = (
        str(drift_newest.get("marker") or "none")
        if drift_newest.get("ng")
        else "no-ng"
    )
    effective_min_ng = max(1, min_new_ng_value)
    ng_rate = _number(new_stats.get("ng_rate"))
    sample_sufficient = new_stats["sample_count"] >= min_samples_value
    retune_condition = bool(
        new_stats["ng_count"] >= effective_min_ng
        and sample_sufficient
        and ng_rate is not None
        and ng_rate >= float(ng_rate_threshold)
    )
    dataset_condition = drift_verdict_value == "drift"

    window = {
        "start_epoch": _epoch(retune_since),
        "start": _iso(_epoch(retune_since)),
        "end_epoch": now_epoch,
        "end": _iso(now_epoch),
        "records_total": len(rows),
        "records_new": len(new_records),
        "ng_count": new_stats["ng_count"],
        "ng_rate": _round(ng_rate),
        "ok_count": new_stats["ok_count"],
        "unknown_count": new_stats["unknown_count"],
        "sample_sufficient": sample_sufficient,
        "min_samples": min_samples_value,
        "min_new_ng": effective_min_ng,
        "ng_rate_threshold": float(ng_rate_threshold),
        "missing_new_timestamps": missing_new_timestamps,
    }

    triggers: list[dict[str, Any]] = []
    enqueue_results: list[dict[str, Any]] = []
    compact_drift = _compact_drift(drift_data)
    base_summary = {
        "project": project_text,
        "study_id": sid,
        "window": window,
        "overall": {
            "sample_count": overall_stats["sample_count"],
            "ng_count": overall_stats["ng_count"],
            "ng_rate": _round(_number(overall_stats.get("ng_rate"))),
        },
        "drift": compact_drift,
        "previous_trigger_id": previous_retune.get("id") if previous_retune else None,
    }

    if retune_condition:
        dedupe_key = f"{project_text}|retune_trigger|ng:{data_marker}"
        trigger = experiment_store.record_trigger(
            state_path,
            kind="retune_trigger",
            project=project_text,
            study_id=sid,
            dedupe_key=dedupe_key,
            summary={
                **base_summary,
                "trigger_reason": "ng_rate_threshold",
                "ng_rate": window["ng_rate"],
                "ng_count": window["ng_count"],
                "sample_count": window["records_new"],
            },
            payload={
                **base_summary,
                "window_end_epoch": now_epoch,
                "window_end": window["end"],
                "dedupe_marker": data_marker,
                "record_only": not (allow_enqueue and enqueue is not None),
            },
        )
        trigger["_state_dir"] = state_path
        updated, enqueue_info = _maybe_enqueue(
            trigger,
            project=project_text,
            study_id=sid,
            dedupe_key=dedupe_key,
            window=window,
            allow_enqueue=allow_enqueue,
            enqueue=enqueue,
        )
        updated.pop("_state_dir", None)
        triggers.append(updated)
        enqueue_results.append({"kind": "retune_trigger", **enqueue_info})

    if dataset_condition:
        dedupe_key = (
            f"{project_text}|dataset_refresh_trigger|"
            f"verdict:{drift_verdict_value}|ng:{dataset_ng_marker}"
        )
        trigger = experiment_store.record_trigger(
            state_path,
            kind="dataset_refresh_trigger",
            project=project_text,
            study_id=sid,
            dedupe_key=dedupe_key,
            summary={
                **base_summary,
                "trigger_reason": "drift_verdict",
                "drift_verdict": drift_verdict_value,
            },
            payload={
                **base_summary,
                "window_end_epoch": now_epoch,
                "window_end": window["end"],
                "dedupe_marker": data_marker,
                "drift_verdict": drift_verdict_value,
                "record_only": not (allow_enqueue and enqueue is not None),
            },
        )
        trigger.pop("_state_dir", None)
        triggers.append(trigger)

    if triggers:
        reason = "trigger_recorded"
        if all(trigger.get("duplicate") for trigger in triggers):
            reason = "duplicate_trigger"
    elif new_stats["ng_count"] == 0 and previous_retune is not None:
        reason = "no_new_ng_samples"
    elif not sample_sufficient:
        reason = "insufficient_new_samples"
    elif ng_rate is None or ng_rate < float(ng_rate_threshold):
        reason = "ng_rate_below_threshold"
    elif drift_verdict_value != "drift":
        reason = "no_drift"
    else:
        reason = "no_trigger_condition"

    enqueue_enabled = bool(allow_enqueue and enqueue is not None)
    return {
        "evaluated": True,
        "project": project_text,
        "study_id": sid,
        "reason": reason,
        "triggered": bool(triggers),
        "record_only": not enqueue_enabled,
        "enqueue_enabled": enqueue_enabled,
        "since": {
            "retune_trigger_id": previous_retune.get("id") if previous_retune else None,
            "retune_since_epoch": _epoch(retune_since),
            "retune_since": _iso(_epoch(retune_since)),
            "dataset_trigger_id": previous_dataset.get("id") if previous_dataset else None,
            "dataset_since_epoch": _epoch(dataset_since),
            "dataset_since": _iso(_epoch(dataset_since)),
        },
        "window": window,
        "overall": base_summary["overall"],
        "new": {**new_stats, "ng_rate": _round(_number(new_stats.get("ng_rate")))},
        "conditions": {
            "retune": retune_condition,
            "dataset_refresh": dataset_condition,
            "sample_sufficient": sample_sufficient,
            "drift_verdict": drift_verdict_value,
        },
        "drift": compact_drift,
        "triggers": triggers,
        "enqueue": enqueue_results,
        "rule": {
            "ng_rate_threshold": float(ng_rate_threshold),
            "min_samples": min_samples_value,
            "min_new_ng": effective_min_ng,
        },
    }


# Descriptive alias for callers that prefer the full name.
evaluate_production_feedback = evaluate
