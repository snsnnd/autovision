"""Golden sample baseline storage and target-oriented regression evaluator."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from .buffer_store import RingBufferStore, normalize_status, sanitize_project_key
from .config import RuntimeConfig
from .envelope import read_stdin_text
from .errors import UsageError, ValidationError

BASELINE_SCHEMA_VERSION = 1

_OK_TOKENS = {"ok", "pass", "passed", "true", "1", "合格", "正常", "good"}
_NG_TOKENS = {"ng", "fail", "failed", "false", "0", "不合格", "异常", "bad", "defect"}


def baseline_file_path(cfg: RuntimeConfig, project: str) -> Path:
    safe = sanitize_project_key(project)
    return (cfg.state_dir / "golden_baselines" / f"{safe}.json").resolve()


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".json.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _read_json_arg(raw_or_path: str, label: str) -> Any:
    arg = str(raw_or_path).strip()
    if arg == "-":
        text = read_stdin_text(label)
    elif Path(arg).is_file():
        text = Path(arg).read_text(encoding="utf-8-sig")
    else:
        text = arg
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise UsageError(f"{label} JSON 解析失败: {exc}") from exc


def _to_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def normalize_target_rule(metric: str, raw: Any) -> dict[str, Any]:
    """Normalize a target expectation rule ({target, tol} | {min, max} | {eq} | scalar)."""
    if isinstance(raw, dict):
        rule: dict[str, Any] = {}
        if raw.get("target") is not None:
            t_num = _to_float(raw["target"])
            if t_num is None:
                rule["eq"] = str(raw["target"])
            else:
                rule["target"] = t_num
                if raw.get("tol") is not None:
                    tol_val = _to_float(raw["tol"])
                    if tol_val is None or tol_val < 0:
                        raise UsageError(f"目标 `{metric}` 的 tol 必须为非负数字")
                    rule["tol"] = tol_val
                else:
                    rule["tol"] = 0.0
        if raw.get("min") is not None:
            mn = _to_float(raw["min"])
            if mn is None:
                raise UsageError(f"目标 `{metric}` 的 min 必须为数字")
            rule["min"] = mn
        if raw.get("max") is not None:
            mx = _to_float(raw["max"])
            if mx is None:
                raise UsageError(f"目标 `{metric}` 的 max 必须为数字")
            rule["max"] = mx
        if raw.get("eq") is not None:
            rule["eq"] = raw["eq"]
        if "min" in rule and "max" in rule and rule["min"] > rule["max"]:
            raise UsageError(f"目标 `{metric}` 的 min ({rule['min']}) 不能大于 max ({rule['max']})")
        if not rule:
            raise UsageError(f"目标 `{metric}` 不能为空规则，需提供 target/tol/min/max/eq 之一")
        return rule

    num = _to_float(raw)
    if num is not None:
        return {"target": num, "tol": 0.0}
    return {"eq": raw}


def normalize_targets_map(raw: Any) -> dict[str, dict[str, Any]]:
    """Normalize {metric: rule} dict."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise UsageError("targets 必须为 JSON 对象（{指标名: 规则}）")
    return {str(k).strip(): normalize_target_rule(str(k).strip(), v) for k, v in raw.items() if str(k).strip()}


def infer_status_from_metrics(metrics: dict[str, Any], *, script_ok: bool = True) -> str:
    """Infer ok/ng status from common output metric keys or script return status."""
    for key in ("status", "判定结果", "result", "ok"):
        if key in metrics and metrics[key] is not None:
            tok = str(metrics[key]).strip().lower()
            if tok in _OK_TOKENS:
                return "ok"
            if tok in _NG_TOKENS:
                return "ng"
    return "ok" if script_ok else "ng"


def evaluate_metric_target(metric: str, actual: Any, rule: dict[str, Any], baseline_val: Any = None) -> dict[str, Any]:
    """Check one observed metric against target expectation AND baseline drift."""
    passed = True
    reasons: list[str] = []
    actual_num = _to_float(actual)
    delta_target: float | None = None
    abs_err_target: float | None = None
    drift_vs_baseline: str | None = None
    delta_baseline: float | None = None

    if actual is None:
        passed = False
        reasons.append("缺失实测值")
    else:
        if "target" in rule:
            target = float(rule["target"])
            tol = float(rule.get("tol", 0.0))
            if actual_num is None:
                passed = False
                reasons.append(f"期望数值 {target}±{tol}，实测非数值 {actual!r}")
            else:
                delta_target = round(actual_num - target, 6)
                abs_err_target = round(abs(delta_target), 6)
                if abs(actual_num - target) > tol + 1e-12:
                    passed = False
                    reasons.append(f"超出目标 {target}±{tol} (实测={actual_num}, 偏差={delta_target:+.4g})")
        if "min" in rule:
            mn = float(rule["min"])
            if actual_num is None or actual_num < mn - 1e-12:
                passed = False
                reasons.append(f"低于下限 {mn} (实测={actual!r})")
        if "max" in rule:
            mx = float(rule["max"])
            if actual_num is None or actual_num > mx + 1e-12:
                passed = False
                reasons.append(f"高于上限 {mx} (实测={actual!r})")
        if "eq" in rule:
            exp_val = rule["eq"]
            if isinstance(exp_val, bool):
                act_norm = str(actual).strip().lower() in ("true", "1", "yes")
                if act_norm != exp_val:
                    passed = False
                    reasons.append(f"期望 {exp_val!r}，实测 {actual!r}")
            elif str(actual).strip() != str(exp_val).strip():
                passed = False
                reasons.append(f"期望 {exp_val!r}，实测 {actual!r}")

    base_num = _to_float(baseline_val)
    if actual_num is not None and base_num is not None:
        delta_baseline = round(actual_num - base_num, 6)
        if "target" in rule:
            target = float(rule["target"])
            cur_err = abs(actual_num - target)
            prev_err = abs(base_num - target)
            if cur_err + 1e-12 < prev_err:
                drift_vs_baseline = "closer_to_target"
            elif cur_err > prev_err + 1e-12:
                drift_vs_baseline = "away_from_target"
            else:
                drift_vs_baseline = "unchanged"
        else:
            drift_vs_baseline = "changed" if abs(delta_baseline) > 1e-12 else "unchanged"

    return {
        "metric": metric,
        "passed": passed,
        "actual": actual,
        "baseline": baseline_val,
        "rule": rule,
        "delta_from_target": delta_target,
        "abs_error_from_target": abs_err_target,
        "delta_from_baseline": delta_baseline,
        "drift_vs_baseline": drift_vs_baseline,
        "reason": "; ".join(reasons) if reasons else None,
    }


def evaluate_golden_case(
    case: dict[str, Any],
    observed_status: str,
    observed_metrics: dict[str, Any],
) -> dict[str, Any]:
    """Compare observed execution against golden expect (status + target metrics) AND baseline_observed."""
    expect = case.get("expect") or {}
    exp_status = expect.get("status")
    status_ok = True
    if exp_status and str(exp_status).strip().lower() != "unknown":
        status_ok = normalize_status(observed_status) == normalize_status(str(exp_status))

    baseline_obs = case.get("baseline_observed") or {}
    prev_metrics = baseline_obs.get("metrics") or {}
    prev_status = baseline_obs.get("status")

    targets = expect.get("targets") or {}
    target_results: list[dict[str, Any]] = []
    for metric_name, rule in targets.items():
        target_results.append(
            evaluate_metric_target(
                metric_name,
                observed_metrics.get(metric_name),
                rule,
                prev_metrics.get(metric_name),
            )
        )

    targets_ok = all(t["passed"] for t in target_results)
    case_passed = bool(status_ok and targets_ok)

    # Historical regression verdict compared to stored baseline_observed
    reg_state = "unchanged"
    prev_passed: bool | None = None
    if baseline_obs:
        prev_status_ok = True
        if exp_status and str(exp_status).strip().lower() != "unknown" and prev_status:
            prev_status_ok = normalize_status(str(prev_status)) == normalize_status(str(exp_status))
        prev_targets_ok = all(
            evaluate_metric_target(k, prev_metrics.get(k), r).get("passed", True)
            for k, r in targets.items()
        )
        prev_passed = bool(prev_status_ok and prev_targets_ok)
        if prev_passed and not case_passed:
            reg_state = "regressed"
        elif (not prev_passed) and case_passed:
            reg_state = "improved"
        elif any(t.get("drift_vs_baseline") == "away_from_target" for t in target_results) and not case_passed:
            reg_state = "regressed"
        elif prev_status and exp_status is None and normalize_status(str(prev_status)) != normalize_status(observed_status):
            if normalize_status(str(prev_status)) == "ok" and normalize_status(observed_status) == "ng":
                reg_state = "regressed"
    else:
        reg_state = "new"

    errors_from_target = [
        t["abs_error_from_target"] for t in target_results if t.get("abs_error_from_target") is not None
    ]

    return {
        "case_id": case["case_id"],
        "capture_id": case.get("capture_id"),
        "image_path": case.get("image_path"),
        "passed": case_passed,
        "status_ok": status_ok,
        "expected_status": exp_status,
        "observed_status": normalize_status(observed_status),
        "baseline_status": prev_status,
        "regression_state": reg_state,
        "targets_ok": targets_ok,
        "target_checks": target_results,
        "mean_abs_target_error": (
            round(sum(errors_from_target) / len(errors_from_target), 6) if errors_from_target else None
        ),
        "observed_metrics": dict(observed_metrics),
    }


def load_baseline(cfg: RuntimeConfig, project: str) -> dict[str, Any]:
    path = baseline_file_path(cfg, project)
    if not path.is_file():
        raise UsageError(f"工程 `{project}` 尚未建立黄金样本回归基线: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValidationError(f"黄金基线文件损坏 ({path}): {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("cases"), list):
        raise ValidationError(f"黄金基线格式非法: {path}")
    return data


def delete_baseline(cfg: RuntimeConfig, project: str, *, apply: bool = False) -> dict[str, Any]:
    path = baseline_file_path(cfg, project)
    existed = path.is_file()
    if apply and existed:
        path.unlink()
    return {
        "project": project,
        "path": str(path),
        "existed": existed,
        "deleted": bool(apply and existed),
        "applied": bool(apply),
    }


def build_baseline_spec(
    cfg: RuntimeConfig,
    project: str,
    *,
    from_buffer_pinned: bool = False,
    from_buffer_status: str | None = None,
    capture_ids: list[str] | None = None,
    limit: int = 50,
    spec_json: str | None = None,
    targets_json: str | None = None,
    script: str | None = None,
    image_attr: str | None = None,
) -> dict[str, Any]:
    """Assemble a golden baseline specification from pinned buffer samples and/or explicit --spec JSON."""
    global_targets: dict[str, dict[str, Any]] = {}
    per_case_targets: dict[str, dict[str, dict[str, Any]]] = {}
    if targets_json:
        loaded_t = _read_json_arg(targets_json, "期望目标 targets")
        if not isinstance(loaded_t, dict):
            raise UsageError("--targets-json 必须为 JSON 对象")

        def _is_leaf_rule_val(val: Any) -> bool:
            if not isinstance(val, dict):
                return True
            rule_keys = {"target", "tol", "min", "max", "eq"}
            return bool(set(val.keys()) & rule_keys) and all(not isinstance(sv, dict) for sv in val.values())

        is_grouped = any(
            k == "__default__"
            or k in (capture_ids or [])
            or (isinstance(v, dict) and v and not _is_leaf_rule_val(v))
            for k, v in loaded_t.items()
        )
        if is_grouped:
            for k, v in loaded_t.items():
                if k == "__default__":
                    global_targets = normalize_targets_map(v)
                else:
                    per_case_targets[k] = normalize_targets_map(v)
        else:
            global_targets = normalize_targets_map(loaded_t)

    cases: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    if spec_json:
        loaded_spec = _read_json_arg(spec_json, "黄金基线 spec")
        raw_cases = loaded_spec.get("cases") if isinstance(loaded_spec, dict) else loaded_spec
        if isinstance(loaded_spec, dict) and loaded_spec.get("targets"):
            global_targets = {**normalize_targets_map(loaded_spec["targets"]), **global_targets}
        if isinstance(loaded_spec, dict) and loaded_spec.get("evaluator") and not script:
            ev = loaded_spec["evaluator"]
            script = script or ev.get("script")
            image_attr = image_attr or ev.get("image_attr")
        if not isinstance(raw_cases, list):
            raise UsageError("--spec 必须是用例数组或包含 cases 数组的对象")
        for idx, row in enumerate(raw_cases, start=1):
            if not isinstance(row, dict):
                raise UsageError(f"spec 第 {idx} 项必须为对象")
            cid = str(row.get("case_id") or row.get("capture_id") or f"case_{idx:03d}").strip()
            if cid in seen_ids:
                raise UsageError(f"spec 中存在重复 case_id: {cid}")
            seen_ids.add(cid)
            img = str(row.get("image_path") or "").strip()
            if not img:
                raise UsageError(f"用例 `{cid}` 缺少 image_path")
            raw_exp = row.get("expect") or {}
            exp_status = raw_exp.get("status") if raw_exp.get("status") is not None else row.get("expect_status")
            exp_targets = {
                **global_targets,
                **normalize_targets_map(raw_exp.get("targets") if isinstance(raw_exp, dict) else None),
                **normalize_targets_map(row.get("targets")),
                **per_case_targets.get(cid, {}),
            }
            base_obs = row.get("baseline_observed")
            cases.append({
                "case_id": cid,
                "capture_id": row.get("capture_id"),
                "image_path": img,
                "note": row.get("note") or "",
                "expect": {
                    "status": normalize_status(str(exp_status)) if exp_status else None,
                    "targets": exp_targets,
                },
                "baseline_observed": base_obs,
            })

    if from_buffer_pinned or capture_ids or from_buffer_status:
        store = RingBufferStore(cfg, project)
        records: list[dict[str, Any]]
        if capture_ids:
            records = [store.get_record(cid) for cid in capture_ids]
        else:
            listed = store.list_records(
                status=from_buffer_status,
                pinned=True if from_buffer_pinned else None,
                limit=limit,
                newest_first=False,
            )
            records = list(listed["records"])
        for rec in records:
            cid = str(rec["capture_id"])
            if cid in seen_ids:
                continue
            img = str(rec.get("image_path") or "").strip()
            if not img or not Path(img).is_file():
                continue
            seen_ids.add(cid)
            st = normalize_status(str(rec.get("status") or "unknown"))
            obs_metrics = dict(rec.get("metrics") or {})
            exp_targets = {**global_targets, **per_case_targets.get(cid, {})}
            cases.append({
                "case_id": cid,
                "capture_id": cid,
                "image_path": img,
                "note": rec.get("note") or "",
                "expect": {
                    "status": None if st == "unknown" else st,
                    "targets": exp_targets,
                },
                "baseline_observed": {
                    "status": st,
                    "metrics": obs_metrics,
                    "captured_at": rec.get("captured_at"),
                },
            })

    if not cases:
        raise ValidationError(
            "未选中任何黄金样本（请确认 buffer 中已有 pinned/匹配图像，或通过 --spec 提供有效测试用例）"
        )

    now = time.time()
    evaluator: dict[str, Any] = {"mode": "script" if script else "metrics"}
    if script:
        evaluator["script"] = script
    if image_attr:
        evaluator["image_attr"] = image_attr

    return {
        "schema_version": BASELINE_SCHEMA_VERSION,
        "project": project,
        "created_at": now,
        "updated_at": now,
        "evaluator": evaluator,
        "cases": cases,
        "last_run": None,
    }


def save_baseline(cfg: RuntimeConfig, project: str, payload: dict[str, Any]) -> Path:
    path = baseline_file_path(cfg, project)
    payload = dict(payload)
    payload["updated_at"] = time.time()
    _atomic_write_json(path, payload)
    return path
