"""Stage-by-stage project diagnosis & monitoring probe (offline + live + logs)."""

from __future__ import annotations

from typing import Any

from harness.observability import analyze_project_observability

from .. import host_client as hc
from ..config import RuntimeConfig
from ..envelope import CommandResult
from ..errors import RuntimeFailure
from . import host as host_dom
from . import project as proj_dom


def diagnose_project(
    cfg: RuntimeConfig,
    project: str,
    *,
    live: bool = False,
    log_tail: int = 40,
    url: str | None = None,
) -> CommandResult:
    """Inspect static project health, 4-stage monitoring probes, GBK error logs, and optional live state."""
    obs = analyze_project_observability(cfg, project)
    static_res = proj_dom.project_validate(cfg, project, strict=True)
    log_res = host_dom.host_logs(cfg, tail=log_tail, errors_only=True)
    host_st = host_dom.host_status(cfg).data

    live_report: dict[str, Any] | None = None
    suspected_stage: str | None = None
    if not static_res.data.get("ok"):
        suspected_stage = "static_structure"

    if live or host_st.get("running"):
        live_report = {"host_running": bool(host_st.get("running")), "probe_values": {}, "errors": []}
        try:
            base = hc.discover_base(cfg.exe_path, url=url, timeout=1.5)
            probe_attrs = obs["monitor_profile"]["expect"]["webapi_attrs"]
            if probe_attrs:
                got = hc.get_attributes(base, probe_attrs[:16])
                live_report["probe_values"] = got["values"]
                live_report["missing_attrs"] = got["missing"]
                if suspected_stage is None and got["missing"]:
                    suspected_stage = "live_attr_missing"
        except RuntimeFailure as exc:
            live_report["errors"].append(str(exc))
            if suspected_stage is None and live:
                suspected_stage = "host_or_webapi_unreachable"

    err_lines = log_res.data.get("lines") or []
    if suspected_stage is None and err_lines:
        joined = "\n".join(err_lines[-10:])
        if any(k in joined for k in ("PCP", "串口", "COM", "TCP", "UDP", "写数据出错", "PLC")):
            suspected_stage = "output"
        elif any(k in joined for k in ("相机", "图像文件夹", "采图")):
            suspected_stage = "capture"
        else:
            suspected_stage = "process"

    verdict = suspected_stage or "healthy"
    data = {
        "project": project,
        "verdict": verdict,
        "static_ok": bool(static_res.data.get("ok")),
        "static_issues": static_res.data.get("issues", []),
        "host": host_st,
        "log_errors": err_lines[-15:],
        "live": live_report,
        "monitor_profile": obs["monitor_profile"],
        "qapp_bindings": obs["qapp_bindings"],
        "triage_rules": obs["triage_rules"],
    }
    text = (
        f"诊断结论 [{project}]: verdict={verdict}, static_ok={data['static_ok']}, "
        f"host_running={host_st.get('running')}, recent_log_errors={len(err_lines)}"
    )
    return CommandResult(data=data, text=text)
