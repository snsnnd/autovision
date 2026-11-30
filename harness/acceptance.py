"""Independent AcceptanceSpec and multi-sample live evaluator (never authored by the planner)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from .executor import CliExecutor
from .guard import WriteGuard
from .verifiers import BusinessOracle, PixelAuditVerifier, SnapshotVerifier


@dataclass(frozen=True)
class SampleCase:
    case_id: str
    camera_component: str | None = None
    image_dir: str | None = None
    expected_attrs: Mapping[str, Any] = field(default_factory=dict)
    business_oracle: Mapping[str, Any] = field(default_factory=dict)
    pixel_expectations: Mapping[str, Any] = field(default_factory=dict)
    ground_truth: str | None = None  # "positive" | "negative" | None

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> "SampleCase":
        return cls(
            case_id=str(raw["case_id"]),
            camera_component=raw.get("camera_component"),
            image_dir=raw.get("image_dir"),
            expected_attrs=dict(raw.get("expected_attrs") or {}),
            business_oracle=dict(raw.get("business_oracle") or {}),
            pixel_expectations=dict(raw.get("pixel_expectations") or {}),
            ground_truth=raw.get("ground_truth"),
        )


@dataclass(frozen=True)
class TunableParamSpec:
    attribute: str  # "alias_or_instance.属性名"
    candidates: tuple[str, ...] = ()
    description: str = ""

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> "TunableParamSpec":
        return cls(
            attribute=str(raw["attribute"]),
            candidates=tuple(str(c) for c in (raw.get("candidates") or ())),
            description=str(raw.get("description", "")),
        )


@dataclass(frozen=True)
class AcceptanceSpec:
    """User/test-owned acceptance & diagnostic contract (soft constraint by default)."""

    component: str = ""
    attrs: tuple[str, ...] = ()
    image: str | None = None
    sync_component: str | None = None
    wait_s: float = 1.5
    samples: tuple[SampleCase, ...] = ()
    min_pass_rate: float = 1.0
    strict: bool = False
    reference_project: str | None = None
    require_structural_match: bool = False
    tunable_params: tuple[TunableParamSpec, ...] = ()
    max_optimize_rounds: int = 4

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> "AcceptanceSpec":
        return cls(
            component=str(raw.get("component", "")),
            attrs=tuple(str(a) for a in (raw.get("attrs") or ())),
            image=raw.get("image"),
            sync_component=raw.get("sync_component"),
            wait_s=float(raw.get("wait_s", 1.5)),
            samples=tuple(SampleCase.from_mapping(s) for s in (raw.get("samples") or ())),
            min_pass_rate=float(raw.get("min_pass_rate", 1.0)),
            strict=bool(raw.get("strict", False)),
            reference_project=raw.get("reference_project"),
            require_structural_match=bool(raw.get("require_structural_match", False)),
            tunable_params=tuple(TunableParamSpec.from_mapping(p) for p in (raw.get("tunable_params") or ())),
            max_optimize_rounds=int(raw.get("max_optimize_rounds", 4)),
        )


def build_advisory_report(
    spec: AcceptanceSpec,
    eval_summary: "SampleEvalSummary",
    *,
    recommended_params: Mapping[str, str] | None = None,
    baseline: "SampleEvalSummary | None" = None,
) -> dict[str, Any]:
    """Summarize soft-constraint evaluation results and failed cases for human review."""
    failed_cases = [
        {
            "case_id": c.get("case_id"),
            "error": c.get("error") or (c.get("snapshot") or {}).get("summary"),
            "snapshot_image": ((c.get("snapshot") or {}).get("data") or {}).get("image", {}).get("path"),
            "attrs": ((c.get("snapshot") or {}).get("data") or {}).get("attrs"),
        }
        for c in eval_summary.cases
        if not c.get("passed")
    ]
    warnings: list[str] = []
    if not eval_summary.passed:
        warnings.append(
            f"样本软约束通过率 {eval_summary.pass_rate:.2f} 低于参考阈值 {spec.min_pass_rate:.2f}；"
            "请人工查看快照图与实测属性后再决定是否批准部署或继续微调。"
        )
    if spec.samples and len(spec.samples) < 4:
        warnings.append("样本数量较少（< 4），自动评估仅供参考，建议人工在真实产线样本上复核。")

    return {
        "mode": "hard_gate" if spec.strict else "soft_advisory",
        "advisory_passed": eval_summary.passed,
        "pass_rate": eval_summary.pass_rate,
        "min_pass_rate_hint": spec.min_pass_rate,
        "baseline_pass_rate": baseline.pass_rate if baseline else eval_summary.pass_rate,
        "confusion": dict(eval_summary.confusion),
        "recommended_params": dict(recommended_params or {}),
        "failed_cases": failed_cases,
        "warnings": warnings,
    }


@dataclass(frozen=True)
class SampleEvalSummary:
    passed: bool
    pass_rate: float
    passed_count: int
    total_count: int
    confusion: dict[str, int]
    cases: tuple[dict[str, Any], ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "pass_rate": self.pass_rate,
            "passed_count": self.passed_count,
            "total_count": self.total_count,
            "confusion": dict(self.confusion),
            "cases": list(self.cases),
        }


class SampleEvaluator:
    """Evaluate an AcceptanceSpec's sample cases against a live running MVP host."""

    def __init__(self, executor: CliExecutor, *, snap_dir: Path) -> None:
        self.executor = executor
        self.snap_dir = snap_dir
        self.snapper = SnapshotVerifier(executor)

    def evaluate(
        self,
        project: str,
        spec: AcceptanceSpec,
        *,
        alias_map: Mapping[str, str] | None = None,
        tag: str = "eval",
    ) -> SampleEvalSummary:
        aliases = alias_map or {}
        comp = aliases.get(spec.component, spec.component)
        sync_comp = aliases.get(spec.sync_component, spec.sync_component) if spec.sync_component else None
        guard = WriteGuard(self.executor)

        results: list[dict[str, Any]] = []
        passed_count = 0
        confusion = {"tp": 0, "tn": 0, "fp": 0, "fn": 0}

        for idx, case in enumerate(spec.samples):
            anchor = None
            if case.camera_component and case.image_dir:
                cam_name = aliases.get(case.camera_component, case.camera_component)
                mut = guard.mutate_runtime(project, f"{cam_name}.图像文件夹路径", case.image_dir)
                if not mut.ok:
                    results.append({"case_id": case.case_id, "passed": False, "error": mut.error})
                    continue
                anchor = mut.anchor

            try:
                out_img = self.snap_dir / f"{project}_{tag}_{idx}_{case.case_id}.jpg"
                sv = self.snapper.capture(
                    comp,
                    attrs=spec.attrs,
                    image=spec.image,
                    out=out_img,
                    wait=spec.wait_s,
                    sync_component=sync_comp,
                    expected_attrs=case.expected_attrs or None,
                )
                case_ok = sv.passed
                px_dict = None
                bo_dict = None
                if sv.passed and isinstance(sv.data.get("image"), Mapping):
                    px = PixelAuditVerifier.audit(sv.data["image"], case.pixel_expectations or None)
                    px_dict = px.as_dict()
                    case_ok = case_ok and px.passed
                if sv.passed and case.business_oracle:
                    bo = BusinessOracle.evaluate(sv.data.get("attrs") or {}, case.business_oracle)
                    bo_dict = bo.as_dict()
                    case_ok = case_ok and bo.passed

                if case_ok:
                    passed_count += 1
                if case.ground_truth in ("positive", "negative"):
                    if case.ground_truth == "positive":
                        confusion["tp" if case_ok else "fn"] += 1
                    else:
                        confusion["tn" if case_ok else "fp"] += 1

                results.append({
                    "case_id": case.case_id,
                    "passed": case_ok,
                    "snapshot": sv.as_dict(),
                    "pixel_audit": px_dict,
                    "business_oracle": bo_dict,
                })
            finally:
                if anchor is not None:
                    guard.restore(anchor)

        total = len(spec.samples)
        rate = (passed_count / total) if total else 0.0
        return SampleEvalSummary(
            passed=total > 0 and rate >= spec.min_pass_rate,
            pass_rate=rate,
            passed_count=passed_count,
            total_count=total,
            confusion=confusion,
            cases=tuple(results),
        )
