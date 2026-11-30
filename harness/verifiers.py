"""Phase-agnostic independent verifiers (E0-E3) and declarative BusinessOracle."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from .executor import CliExecutor, ExecutionResult


@dataclass(frozen=True)
class VerifyOutcome:
    status: str  # "pass" | "fail" | "blocked"
    summary: str
    data: Mapping[str, Any] = field(default_factory=dict)
    unknowns: tuple[str, ...] = ()
    evidence: tuple[str, ...] = ()

    @property
    def passed(self) -> bool:
        return self.status == "pass"

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "passed": self.passed,
            "summary": self.summary,
            "data": dict(self.data),
            "unknowns": list(self.unknowns),
            "evidence": list(self.evidence),
        }


class ProjectVerifier:
    """Verify static structure (--strict) and explicit resources of an MVP project."""

    def __init__(self, executor: CliExecutor) -> None:
        self.executor = executor

    def verify(self, project: str) -> VerifyOutcome:
        val = self.executor.run(["project", "validate", project, "--strict"])
        res = self.executor.run(["project", "resources", project])
        data = {"validate": val.as_dict(), "resources": res.as_dict()}
        evidence = ("vcli.project.validate.strict", "vcli.project.resources")

        if not val.ok:
            return VerifyOutcome("fail", val.error or "project validate --strict failed", data=data, evidence=evidence)
        if not res.ok:
            return VerifyOutcome("fail", res.error or "project resources failed", data=data, evidence=evidence)
        return VerifyOutcome("pass", "project strict structure and resources passed", data=data, evidence=evidence)


class HostVerifier:
    """Verify live host process, project identity, WebApi, and non-empty component tree."""

    def __init__(self, executor: CliExecutor) -> None:
        self.executor = executor

    def verify(self, project: str, *, target: str = "mvp", allow_empty: bool = False) -> VerifyOutcome:
        args = ["host", "verify", "--target", target, "--project", project]
        if allow_empty:
            args.append("--allow-empty")
        res = self.executor.run(args)
        if res.ok:
            return VerifyOutcome("pass", "host identity and WebApi verified", data=res.data, evidence=("vcli.host.verify",))
        if res.returncode == 1:
            return VerifyOutcome(
                "blocked",
                res.error or "host identity is not verified",
                data=res.data,
                unknowns=("host.identity_verified",),
                evidence=("vcli.host.verify",),
            )
        return VerifyOutcome("fail", res.error or "host verify error", data=res.data, evidence=("vcli.host.verify",))


class SnapshotVerifier:
    """Capture fresh runtime snapshot and verify optional expectations."""

    def __init__(self, executor: CliExecutor) -> None:
        self.executor = executor

    def capture(
        self,
        component: str,
        *,
        attrs: tuple[str, ...] = (),
        image: str | None = None,
        out: str | Path | None = None,
        wait: float = 1.0,
        sync_component: str | None = None,
        expected_attrs: Mapping[str, Any] | None = None,
    ) -> VerifyOutcome:
        args = ["snap", component]
        if attrs:
            args.extend(["--attrs", ",".join(attrs)])
        if image:
            args.extend(["--image", image])
        if out is not None:
            args.extend(["--out", str(out)])
        if wait > 0:
            args.extend(["--wait", str(wait)])
        if sync_component:
            args.extend(["--sync-comp", sync_component])

        res: ExecutionResult = self.executor.run(args)
        if not res.ok:
            return VerifyOutcome(
                "fail",
                res.error or "snapshot command failed",
                data=res.as_dict(),
                evidence=("vcli.snap",),
            )

        snap_attrs = res.data.get("attrs") or {}
        if expected_attrs:
            mismatches = [
                f"{k}: expected={v!r}, actual={snap_attrs.get(k)!r}"
                for k, v in expected_attrs.items()
                if k not in snap_attrs or not _same_value(v, snap_attrs.get(k))
            ]
            if mismatches:
                return VerifyOutcome(
                    "fail",
                    "snapshot attribute mismatch: " + "; ".join(mismatches),
                    data=res.data,
                    evidence=("vcli.snap",),
                )
        return VerifyOutcome("pass", "snapshot captured and verified", data=res.data, evidence=("vcli.snap",))


class PixelAuditVerifier:
    """Independent file SHA-256 and decoded RGB pixel audit via Pillow."""

    @staticmethod
    def audit(image_meta: Mapping[str, Any], expectation: Mapping[str, Any] | None = None) -> VerifyOutcome:
        path_str = image_meta.get("path")
        if not isinstance(path_str, str) or not path_str:
            return VerifyOutcome("blocked", "missing snapshot image path", unknowns=("image.path",))
        path = Path(path_str)
        if not path.is_file():
            return VerifyOutcome("blocked", f"image file does not exist: {path}", unknowns=("image.file",))

        raw_sha = hashlib.sha256(path.read_bytes()).hexdigest()
        if raw_sha != image_meta.get("sha256"):
            return VerifyOutcome("fail", f"image sha256 mismatch on disk: {path}")

        from PIL import Image, ImageStat

        with Image.open(path) as img:
            img.load()
            w, h = img.size
            mode = img.mode
            gray = img.convert("L")
            gmin, gmax = gray.getextrema()
            gmean = float(ImageStat.Stat(gray).mean[0])
            rgb = img.convert("RGB")
            decoded_sha = hashlib.sha256(f"RGB:{w}:{h}:".encode("ascii") + rgb.tobytes()).hexdigest()

        audit = {
            "path": str(path),
            "sha256": raw_sha,
            "decoded_sha256": decoded_sha,
            "width": w,
            "height": h,
            "mode": mode,
            "gray_min": int(gmin),
            "gray_max": int(gmax),
            "gray_mean": gmean,
        }
        if expectation:
            for k in ("width", "height", "mode", "gray_min", "gray_max"):
                if k in expectation and audit.get(k) != expectation[k]:
                    return VerifyOutcome("fail", f"pixel expectation mismatch on {k}: {audit.get(k)} != {expectation[k]}", data=audit)
            if "gray_mean" in expectation:
                tol = float(expectation.get("gray_mean_tolerance", 0.0))
                if abs(gmean - float(expectation["gray_mean"])) > tol:
                    return VerifyOutcome("fail", f"gray_mean {gmean} outside {expectation['gray_mean']}±{tol}", data=audit)
        return VerifyOutcome("pass", "independent pixel audit passed", data=audit, evidence=("harness.pixel_audit",))


class BusinessOracle:
    """Declarative E3 attribute/range evaluator."""

    @staticmethod
    def evaluate(attrs: Mapping[str, Any], spec: Mapping[str, Any]) -> VerifyOutcome:
        if not spec:
            return VerifyOutcome("pass", "no business oracle constraints declared", data={"checks": []})
        checks: list[dict[str, Any]] = []
        mismatches: list[str] = []

        for key, expected in (spec.get("equals") or {}).items():
            if key not in attrs:
                return VerifyOutcome("blocked", f"missing business attribute {key}", unknowns=(key,))
            ok = _same_value(expected, attrs[key])
            checks.append({"type": "equals", "attr": key, "expected": expected, "actual": attrs[key], "passed": ok})
            if not ok:
                mismatches.append(key)

        for key, bounds in (spec.get("ranges") or {}).items():
            if key not in attrs:
                return VerifyOutcome("blocked", f"missing business attribute {key}", unknowns=(key,))
            num = _to_float(attrs[key])
            if num is None:
                return VerifyOutcome("blocked", f"non-numeric business attribute {key}: {attrs[key]!r}", unknowns=(key,))
            lo = bounds.get("min")
            hi = bounds.get("max")
            ok = (lo is None or num >= float(lo)) and (hi is None or num <= float(hi))
            checks.append({"type": "range", "attr": key, "min": lo, "max": hi, "actual": num, "passed": ok})
            if not ok:
                mismatches.append(key)

        if mismatches:
            return VerifyOutcome(
                "fail",
                "business oracle mismatch: " + ", ".join(mismatches),
                data={"checks": checks, "mismatches": mismatches},
                evidence=("harness.business_oracle",),
            )
        return VerifyOutcome("pass", "business oracle passed", data={"checks": checks}, evidence=("harness.business_oracle",))


def _to_float(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        return float(str(val).strip().rstrip(";"))
    except ValueError:
        return None


def _same_value(expected: Any, actual: Any) -> bool:
    if expected == actual:
        return True
    if expected is None or actual is None:
        return False
    norm = {"true": "1", "false": "0"}
    left = norm.get(str(expected).strip().lower(), str(expected).strip())
    right = norm.get(str(actual).strip().lower(), str(actual).strip())
    if left == right:
        return True
    fl, fr = _to_float(left), _to_float(right)
    return fl is not None and fr is not None and abs(fl - fr) < 1e-9
