"""L5 experiment data, registry, decision, drift, transfer and feedback adapters.

This module is the CLI-facing composition layer only. Dataset/statistics/storage
logic stays in ``experiment_data``, ``experiment_store``, ``experiment_stats``,
``experiment_decision``, ``drift``, ``transfer`` and ``production_feedback``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable, Mapping

from .. import (
    drift as drift_mod,
    experiment_data,
    experiment_store,
    production_feedback,
    transfer as transfer_mod,
    tune_analytics,
)
from ..config import RuntimeConfig
from ..envelope import CommandResult
from ..errors import UsageError, ValidationError


def _json_text(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2)


def _read_json(path: str | Path, label: str) -> Any:
    try:
        return json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    except OSError as exc:
        raise UsageError(f"无法读取 {label}: {path}") from exc
    except ValueError as exc:
        raise ValidationError(f"{label} 不是有效 JSON: {path}") from exc


def _records(path: str | Path | Any) -> list[Mapping[str, Any]] | Any:
    if path is None:
        return None
    value = _read_json(path, "records")
    if isinstance(value, Mapping):
        value = value.get("records", value.get("samples", value.get("images")))
    if not isinstance(value, list) or not all(isinstance(row, Mapping) for row in value):
        raise ValidationError("records 必须是 JSON 数组，或包含 records/samples/images 数组的对象")
    return value


def _guard_out(cfg: RuntimeConfig, path: str | Path) -> Path:
    target = Path(path).expanduser()
    if not target.is_absolute():
        target = Path.cwd() / target
    resolved = target.resolve()
    try:
        bin_dir = cfg.bin_dir.resolve()
        if resolved == bin_dir or bin_dir in resolved.parents:
            raise UsageError(f"拒绝写入 bin_dir 内: {resolved}")
    except OSError:  # pragma: no cover - defensive
        pass
    return resolved


def _ratios(raw: str | None) -> dict[str, float] | None:
    if raw is None:
        return None
    ratios: dict[str, float] = {}
    for part in str(raw).split(","):
        part = part.strip()
        if not part:
            continue
        if "=" not in part:
            raise UsageError("--split 必须使用 name=ratio 形式，例如 train=0.7,validation=0.15,test=0.15")
        name, value = part.split("=", 1)
        name = name.strip()
        try:
            number = float(value)
        except ValueError as exc:
            raise UsageError(f"--split 比例不是有效数字: {part!r}") from exc
        if not name or number <= 0:
            raise UsageError(f"--split 比例必须为正数: {part!r}")
        ratios[name] = number
    if not ratios:
        raise UsageError("--split 不能为空")
    return ratios


def _paths_from_args(images: Iterable[str] | None, paths_file: str | None) -> list[str]:
    paths = [str(item) for item in (images or [])]
    if paths_file:
        try:
            lines = Path(paths_file).expanduser().read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            raise UsageError(f"无法读取 --paths-file: {paths_file}") from exc
        paths.extend(line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#"))
    if not paths:
        raise UsageError("必须提供 --image 或 --paths-file")
    return paths


# ---------------------------------------------------------------------------
# Dataset
# ---------------------------------------------------------------------------

def dataset_build(
    cfg: RuntimeConfig,
    *,
    images: Iterable[str] | None,
    paths_file: str | None = None,
    sidecar: str | None = None,
    root: str | None = None,
    split: str | None = None,
    seed: int = 0,
    stratify: Iterable[str] | None = None,
    out: str | None = None,
    dataset_id: str | None = None,
    cache_dir: str | None = None,
    strict: bool = False,
) -> CommandResult:
    paths = _paths_from_args(images, paths_file)
    manifest = experiment_data.build_manifest(
        paths,
        root=root,
        sidecar=sidecar,
        dataset_id=dataset_id,
        cache_dir=cache_dir,
        strict=strict,
    )
    ratios = _ratios(split)
    if ratios is not None:
        manifest = experiment_data.split_manifest(
            manifest,
            ratios=ratios,
            seed=seed,
            stratify_by=tuple(stratify or ("label",)),
        )
    data: dict[str, Any] = {
        "fingerprint": manifest.get("fingerprint"),
        "dataset_id": manifest.get("dataset_id"),
        "counts": manifest.get("counts"),
        "split_strategy": manifest.get("split_strategy"),
        "warnings": manifest.get("warnings") or [],
    }
    if out:
        target = _guard_out(cfg, out)
        write_info = experiment_data.write_manifest(
            manifest, target, source_paths=paths
        )
        data.update({"manifest": str(target), "write": write_info})
        if isinstance(write_info, Mapping):
            data["dataset_id"] = write_info.get("dataset_id") or data.get("dataset_id")
            data["fingerprint"] = write_info.get("fingerprint") or data.get("fingerprint")
    else:
        data["manifest"] = manifest
    return CommandResult(data=data, text=_json_text(data))


def dataset_validate(
    cfg: RuntimeConfig,
    manifest_path: str,
    *,
    root: str | None = None,
    check_files: bool = True,
    check_hashes: bool = True,
) -> CommandResult:
    manifest = experiment_data.load_manifest(manifest_path)
    report = experiment_data.validate_manifest(
        manifest,
        root=root,
        check_files=check_files,
        check_hashes=check_hashes,
    )
    rc = 0 if report.get("ok") else 4
    return CommandResult(
        data=report,
        text=_json_text(report),
        returncode=rc,
        phase="ok" if rc == 0 else "validation",
        error=None if rc == 0 else "dataset manifest 校验失败",
    )


def dataset_split(
    cfg: RuntimeConfig,
    manifest_path: str,
    *,
    ratios: str,
    seed: int = 0,
    stratify: Iterable[str] | None = None,
    out: str | None = None,
) -> CommandResult:
    manifest = experiment_data.load_manifest(manifest_path)
    split = experiment_data.split_manifest(
        manifest,
        ratios=_ratios(ratios),
        seed=seed,
        stratify_by=tuple(stratify or ("label",)),
    )
    data: dict[str, Any] = {
        "fingerprint": split.get("fingerprint"),
        "counts": split.get("counts"),
        "split_strategy": split.get("split_strategy"),
        "warnings": split.get("warnings") or [],
    }
    if out:
        target = _guard_out(cfg, out)
        data["write"] = experiment_data.write_manifest(split, target)
        data["manifest"] = str(target)
    else:
        data["manifest"] = split
    return CommandResult(data=data, text=_json_text(data))


def dataset_coverage(
    cfg: RuntimeConfig,
    manifest_path: str,
    *,
    metadata_keys: Iterable[str] | None = None,
    min_split_size: int = 1,
) -> CommandResult:
    manifest = experiment_data.load_manifest(manifest_path)
    report = experiment_data.coverage_report(
        manifest,
        metadata_keys=tuple(metadata_keys) if metadata_keys else None,
        min_split_size=min_split_size,
    )
    return CommandResult(data=report, text=_json_text(report))


def dataset_leakage(cfg: RuntimeConfig, manifest_path: str) -> CommandResult:
    manifest = experiment_data.load_manifest(manifest_path)
    report = experiment_data.detect_leakage(manifest)
    return CommandResult(data=report, text=_json_text(report))


# ---------------------------------------------------------------------------
# Study / trial registry
# ---------------------------------------------------------------------------

def study_create(
    cfg: RuntimeConfig,
    *,
    name: str,
    task: str | None = None,
    project: str | None = None,
    algorithm: str | None = None,
    dataset_fingerprint: str | None = None,
    environment_fingerprint: str | None = None,
    code_fingerprint: str | None = None,
    budget: Mapping[str, Any] | None = None,
    status: str = "active",
    tags: Iterable[str] | None = None,
    notes: str | None = None,
    study_id: str | None = None,
) -> CommandResult:
    record = experiment_store.create_study(
        cfg.state_dir,
        name=name,
        task=task,
        project=project,
        algorithm=algorithm,
        dataset_fingerprint=dataset_fingerprint,
        environment_fingerprint=environment_fingerprint,
        code_fingerprint=code_fingerprint,
        budget=budget,
        status=status,
        tags=list(tags or []),
        notes=notes,
        study_id=study_id,
    )
    return CommandResult(data=record, text=_json_text(record))


def study_list(
    cfg: RuntimeConfig,
    *,
    status: str | None = None,
    project: str | None = None,
    algorithm: str | None = None,
    tag: str | None = None,
    limit: int = 0,
) -> CommandResult:
    data = experiment_store.list_studies(
        cfg.state_dir,
        status=status,
        project=project,
        algorithm=algorithm,
        tag=tag,
        limit=limit,
    )
    return CommandResult(data=data, text=_json_text(data))


def study_show(cfg: RuntimeConfig, study_id: str) -> CommandResult:
    data = experiment_store.read_study(cfg.state_dir, study_id)
    return CommandResult(data=data, text=_json_text(data))


def study_update(
    cfg: RuntimeConfig,
    study_id: str,
    *,
    name: str | None = None,
    status: str | None = None,
    notes: str | None = None,
    tags: Iterable[str] | None = None,
) -> CommandResult:
    fields: dict[str, Any] = {}
    if name is not None:
        fields["name"] = name
    if status is not None:
        fields["status"] = status
    if notes is not None:
        fields["notes"] = notes
    if tags is not None:
        fields["tags"] = list(tags)
    if not fields:
        raise UsageError("study update 至少需要一个修改字段")
    data = experiment_store.update_study(cfg.state_dir, study_id, **fields)
    return CommandResult(data=data, text=_json_text(data))


def trial_add(
    cfg: RuntimeConfig,
    study_id: str,
    *,
    run_id: str | None = None,
    params: Mapping[str, Any] | None = None,
    objective: Mapping[str, Any] | None = None,
    status: str = "planned",
    result: Any = None,
    parent_id: str | None = None,
    derived_from: str | None = None,
    artifacts: Iterable[Any] | None = None,
    trial_id: str | None = None,
) -> CommandResult:
    data = experiment_store.add_trial(
        cfg.state_dir,
        study_id,
        run_id=run_id,
        params=params,
        objective=objective,
        status=status,
        result=result,
        parent_id=parent_id,
        derived_from=derived_from,
        artifacts=list(artifacts or []),
        trial_id=trial_id,
    )
    return CommandResult(data=data, text=_json_text(data))


def trial_link(
    cfg: RuntimeConfig,
    study_id: str,
    run_id: str,
    *,
    trial_id: str | None = None,
    params: Mapping[str, Any] | None = None,
    objective: Mapping[str, Any] | None = None,
    status: str = "succeeded",
    parent_id: str | None = None,
    derived_from: str | None = None,
) -> CommandResult:
    data = experiment_store.link_tune_run(
        cfg.state_dir,
        study_id,
        run_id,
        trial_id=trial_id,
        params=params,
        objective=objective,
        status=status,
        parent_id=parent_id,
        derived_from=derived_from,
    )
    return CommandResult(data=data, text=_json_text(data))


def trial_list(
    cfg: RuntimeConfig,
    study_id: str,
    *,
    status: str | None = None,
    limit: int = 0,
) -> CommandResult:
    data = experiment_store.list_trials(
        cfg.state_dir, study_id, status=status, limit=limit
    )
    return CommandResult(data=data, text=_json_text(data))


def lineage(cfg: RuntimeConfig, study_id: str) -> CommandResult:
    data = experiment_store.lineage_summary(cfg.state_dir, study_id)
    return CommandResult(data=data, text=_json_text(data))


# ---------------------------------------------------------------------------
# Decision / drift / transfer / production feedback
# ---------------------------------------------------------------------------

def decision(
    cfg: RuntimeConfig,
    candidate_run: str,
    *,
    baseline_run: str | None = None,
) -> CommandResult:
    report = tune_analytics.build_report(
        cfg, candidate_run, baseline_run_id=baseline_run
    )
    data = {
        "run_id": report.get("run_id"),
        "baseline_run_id": report.get("baseline_run_id"),
        "summary": report.get("summary"),
        "best": report.get("best"),
        "conclusion": report.get("conclusion"),
    }
    return CommandResult(data=data, text=_json_text(data))


def drift_check(
    cfg: RuntimeConfig,
    *,
    baseline: str,
    recent: str,
    metric_names: Iterable[str] | None = None,
    min_baseline_samples: int = 30,
    min_recent_samples: int = 30,
) -> CommandResult:
    baseline_value = _read_json(baseline, "baseline")
    recent_records = _records(recent)
    data = drift_mod.compare_window(
        baseline_value,
        recent_records,
        metric_names=tuple(metric_names) if metric_names else None,
        min_baseline_samples=min_baseline_samples,
        min_recent_samples=min_recent_samples,
    )
    return CommandResult(data=data, text=_json_text(data))


def transfer_compare(
    cfg: RuntimeConfig,
    sandbox_run: str,
    live_run: str,
    *,
    score_direction: str = "lower_better",
) -> CommandResult:
    data = transfer_mod.analyze_transfer(
        cfg.state_dir,
        sandbox_run,
        live_run,
        score_direction=score_direction,
    )
    return CommandResult(data=data, text=_json_text(data))


def trigger_evaluate(
    cfg: RuntimeConfig,
    *,
    project: str,
    records: str | None = None,
    from_buffer: str | None = None,
    baseline: str | None = None,
    drift_report: str | None = None,
    drift_verdict: str | None = None,
    study_id: str | None = None,
    ng_rate_threshold: float = 0.05,
    min_samples: int = 20,
    min_new_ng: int = 1,
) -> CommandResult:
    if from_buffer:
        from ..buffer_store import RingBufferStore

        store = RingBufferStore(cfg, from_buffer)
        if not store.index_path.is_file():
            raise UsageError(f"缓冲区不存在: {from_buffer}")
        rows = store.list_records(limit=0)["records"]
    elif records:
        rows = _records(records)
    else:
        raise UsageError("必须提供 --records 或 --from-buffer")
    data = production_feedback.evaluate(
        cfg.state_dir,
        project=project,
        records=rows,
        baseline=_read_json(baseline, "baseline") if baseline else None,
        drift_report=_read_json(drift_report, "drift_report") if drift_report else None,
        drift_verdict=drift_verdict,
        study_id=study_id,
        ng_rate_threshold=ng_rate_threshold,
        min_samples=min_samples,
        min_new_ng=min_new_ng,
        allow_enqueue=False,
    )
    return CommandResult(data=data, text=_json_text(data))


def trigger_list(
    cfg: RuntimeConfig,
    *,
    kind: str | None = None,
    project: str | None = None,
    study_id: str | None = None,
    limit: int = 20,
) -> CommandResult:
    data = experiment_store.list_triggers(
        cfg.state_dir,
        kind=kind,
        project=project,
        study_id=study_id,
        limit=limit,
    )
    return CommandResult(data=data, text=_json_text(data))
