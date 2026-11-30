"""Stage 4: Persist approved parameters to XML, emit monitoring & share artifacts, and package delivery."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from vision_cli.config import RuntimeConfig

from .compare import compare_projects
from .evidence import EvidencePackageWriter
from .executor import CliExecutor
from .observability import analyze_project_observability, write_monitoring_files
from .share import build_project_brief_markdown, export_project_share_bundle
from .verifiers import ProjectVerifier


def package_evidence_bundle(
    evidence_dir: str | Path,
    report: Mapping[str, Any],
    *,
    obs_plan: Mapping[str, Any] | None = None,
    brief_md: str | None = None,
    qapp_ui_dir: str | Path | None = None,
    artifacts: list[Path] | None = None,
    extra: Mapping[str, Any] | None = None,
) -> tuple[Path, dict[str, str], Path | None]:
    """Write a signed EvidencePackage first, then attach monitoring files & PROJECT_BRIEF.md inside it."""
    pkg_path = EvidencePackageWriter().write(
        evidence_dir,
        report,
        artifacts=artifacts or (),
        extra=extra,
    )
    mon_written: dict[str, str] = {}
    if obs_plan is not None:
        mon_written = write_monitoring_files(obs_plan, pkg_path / "monitoring", qapp_ui_dir=qapp_ui_dir)
    brief_path: Path | None = None
    if brief_md is not None:
        brief_path = pkg_path / "PROJECT_BRIEF.md"
        brief_path.write_text(brief_md, encoding="utf-8")
    return pkg_path, mon_written, brief_path


class ProjectDeployer:
    """Persist approved parameters back into XML, attach monitoring & brief, and emit delivery bundle."""

    def __init__(self, executor: CliExecutor) -> None:
        self.executor = executor
        self.cfg = RuntimeConfig.load(
            bin_dir=executor.bin_dir,
            project_dir=executor.project_dir,
            state_dir=executor.state_dir,
        )

    def deploy(
        self,
        project: str,
        *,
        best_params: Mapping[str, str] | None = None,
        reference_project: str | None = None,
        evidence_dir: str | Path | None = None,
        share_dir: str | Path | None = None,
        qapp_ui_dir: str | Path | None = None,
        goal: str = "",
        blueprint: Mapping[str, Any] | None = None,
        advisory_report: Mapping[str, Any] | None = None,
        review_status: str = "approved",
        report_extra: Mapping[str, Any] | None = None,
        artifacts: list[Path] | None = None,
    ) -> dict[str, Any]:
        # Ensure live host is stopped before offline XML persistence
        self.executor.run(["host", "stop", "--discard"], timeout_s=20.0)

        persisted_writes: list[dict[str, Any]] = []
        if best_params:
            pairs = [f"{k}={v}" for k, v in best_params.items()]
            set_res = self.executor.run(["comp", "set", project, *pairs, "--apply"])
            if not set_res.ok:
                return {
                    "ok": False,
                    "phase": "persist",
                    "error": set_res.error or "failed to persist approved params to project XML",
                    "persist_result": set_res.as_dict(),
                }
            persisted_writes.append(set_res.data)

        final_verify = ProjectVerifier(self.executor).verify(project)
        cmp_report = None
        if reference_project:
            cmp_report = compare_projects(self.executor, project, reference_project)

        obs_plan = analyze_project_observability(self.cfg, project)
        brief_md, _ = build_project_brief_markdown(
            self.cfg,
            project,
            goal=goal,
            blueprint=blueprint,
            advisory_report=advisory_report,
            review_status=review_status,
            obs_plan=obs_plan,
        )

        report: dict[str, Any] = {
            "ok": final_verify.passed,
            "project": project,
            "review_status": review_status,
            "persisted_params": dict(best_params or {}),
            "persist_writes": persisted_writes,
            "final_verify": final_verify.as_dict(),
            "compare": cmp_report,
            "monitoring": {
                "heartbeat_attr": obs_plan["monitor_profile"].get("heartbeat_attr"),
                "stage_probes": obs_plan["monitor_profile"].get("stage_probes"),
                "qapp_bindings": obs_plan["qapp_bindings"],
            },
        }

        all_artifacts = list(artifacts or [])
        if evidence_dir is not None:
            pkg_path, mon_written, brief_path = package_evidence_bundle(
                evidence_dir,
                report,
                obs_plan=obs_plan,
                brief_md=brief_md,
                qapp_ui_dir=qapp_ui_dir,
                artifacts=all_artifacts,
                extra=report_extra,
            )
            report["monitoring_files"] = mon_written
            if brief_path is not None:
                report["brief_path"] = str(brief_path)
            report["evidence_dir"] = str(pkg_path)

        if share_dir is not None:
            share_out = export_project_share_bundle(
                self.cfg,
                project,
                share_dir,
                goal=goal,
                blueprint=blueprint,
                advisory_report=advisory_report,
                review_status=review_status,
            )
            report["share_bundle"] = share_out

        return report
