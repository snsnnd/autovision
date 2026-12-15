"""Stage-by-stage project diagnosis & monitoring probe (native 18066 + offline + logs)."""

from __future__ import annotations

from typing import Any

from .. import host_client as hc
from .. import native_client as nc
from .. import xml_store as xs
from ..config import RuntimeConfig
from ..envelope import CommandResult
from ..errors import RuntimeFailure
from ..observability import analyze_project_observability
from . import host as host_dom
from . import project as proj_dom
from . import route as route_dom


def diagnose_project(
    cfg: RuntimeConfig,
    project: str,
    *,
    live: bool = False,
    log_tail: int = 40,
    compact: bool = False,
    errors_only: bool = False,
    url: str | None = None,
) -> CommandResult:
    """Inspect static project health, native probe/topology/device/comm status, logs, and live probes."""
    obs = analyze_project_observability(cfg, project)
    static_res = proj_dom.project_validate(cfg, project, strict=True)
    route_chk = route_dom.route_check(cfg, project).data
    log_res = host_dom.host_logs(
        cfg,
        tail=log_tail,
        errors_only=True,
        exclude_noise=True,
        since_last_session=True,
    )
    host_st = host_dom.host_status(cfg).data

    proj_path = cfg.resolve_project_file(project)
    loaded_libraries: list[str] = []
    try:
        mgr_blk = xs.top_component_map(xs.read_text(proj_path)).get("组件管理器", "")
        if mgr_blk:
            loaded_libraries = xs.get_list(mgr_blk, "已使用的库文件")
    except Exception:
        loaded_libraries = []

    native_probe = nc.native_health(cfg, timeout=0.6)
    transport = "offline"
    capabilities: dict[str, Any] = {
        "native_bridge": bool(native_probe.get("bridge_available")),
        "native_tcp_18066": bool(native_probe.get("port_18066_open")),
        "http_fallback": False,
    }
    license_ok: bool | None = native_probe.get("license_ok")
    component_tree_ok: bool | None = None

    runtime_topology: dict[str, Any] = {
        "routes_total": route_chk.get("routes_total", 0),
        "broken_routes": len(route_chk.get("issues") or []),
        "issues": route_chk.get("issues") or [],
    }
    try:
        stage_probes = (obs.get("monitor_profile") or {}).get("stage_probes") or {}
        proc_items = stage_probes.get("process") or []
        if proc_items:
            first_det = proc_items[0].get("component")
            if first_det:
                runtime_topology["trace"] = route_dom.trace_image_source(cfg, project, target=first_det)
    except Exception:
        pass

    live_report: dict[str, Any] | None = None
    device_status: list[dict[str, Any]] = []
    comm_status: list[dict[str, Any]] = []
    suspected_stage: str | None = None
    if not static_res.data.get("ok"):
        suspected_stage = "static_structure"

    if live or host_st.get("running"):
        live_report = {"host_running": bool(host_st.get("running")), "probe_values": {}, "errors": []}
        try:
            base = hc.discover_base(cfg.exe_path, url=url, timeout=1.5)
            if nc.is_native_url(base):
                transport = "native_18066"
            else:
                transport = "http_webapi"
                capabilities["http_fallback"] = True
            probe_attrs = obs["monitor_profile"]["expect"]["webapi_attrs"]
            if probe_attrs:
                got = hc.get_attributes_partial(base, probe_attrs[:16])
                live_report["probe_values"] = got["values"]
                live_report["missing_attrs"] = got["missing"]
                if got.get("errors"):
                    live_report["probe_errors"] = got["errors"]
                component_tree_ok = True
                if suspected_stage is None and got["missing"]:
                    suspected_stage = "live_attr_missing"
            if transport == "native_18066":
                from . import comm as comm_dom

                try:
                    live_comps = hc.get_components(base)
                    component_tree_ok = bool(live_comps)
                except Exception:
                    live_comps = []
                for cname in live_comps:
                    if any(k in cname for k in ("相机", "图像源", "检测器")):
                        try:
                            dst = comm_dom.comm_image_device_status(cfg, cname).data
                            device_status.append({
                                "component": cname,
                                "running": bool(dst.get("running")),
                                "source": "COMMANAGER_CHECKIMGDEVICESTATUS",
                            })
                        except Exception as exc:
                            device_status.append({"component": cname, "running": None, "error": str(exc)})
                    if any(k in cname for k in ("PCP", "通讯", "接口", "PLC")):
                        try:
                            pcp = comm_dom.comm_platform_list(cfg, cname).data
                            comm_status.append({
                                "component": cname,
                                "platforms": pcp.get("names") or [],
                                "source": "PCP_GETCOMLIST",
                            })
                        except Exception as exc:
                            comm_status.append({"component": cname, "error": str(exc)})
        except RuntimeFailure as exc:
            live_report["errors"].append(str(exc))
            if suspected_stage is None and live:
                suspected_stage = "bridge_unavailable" if not capabilities["native_bridge"] else "kernel_unavailable"

    raw_err_lines = log_res.data.get("lines") or []
    err_lines = [
        ln for ln in raw_err_lines
        if not any(m in ln for m in ("WebApi_GetAttrVal:", "不能找到属性"))
    ]
    if suspected_stage is None:
        if any(row.get("running") is False for row in device_status):
            suspected_stage = "device_offline"
        elif runtime_topology.get("broken_routes", 0) > 0:
            suspected_stage = "topology_disconnected"
        elif any(row.get("error") for row in comm_status):
            suspected_stage = "output_or_plc_mapping_error"
        elif err_lines:
            joined = "\n".join(err_lines[-10:])
            if any(k in joined for k in ("PCP", "串口", "COM", "TCP", "UDP", "写数据出错", "PLC")):
                suspected_stage = "output_or_plc_mapping_error"
            elif any(k in joined for k in ("相机", "图像文件夹", "采图")):
                suspected_stage = "frame_stalled"
            else:
                suspected_stage = "process_error"

    verdict = suspected_stage or "healthy"
    static_ok = bool(static_res.data.get("ok"))
    static_errors = list(static_res.data.get("errors") or [])
    if errors_only or compact:
        slim_data: dict[str, Any] = {
            "project": project,
            "verdict": verdict,
            "transport": transport,
            "static_ok": static_ok,
            "host_running": bool(host_st.get("running")),
            "component_tree_ok": component_tree_ok,
            "loaded_libraries": loaded_libraries,
            "log_error_count": len(err_lines),
        }
        if static_errors:
            slim_data["static_errors"] = static_errors
        if err_lines:
            slim_data["log_errors"] = err_lines[-10:]
        if runtime_topology.get("broken_routes", 0) > 0 or not errors_only:
            slim_data["runtime_topology"] = runtime_topology
        if device_status and (not errors_only or any(row.get("running") is not True for row in device_status)):
            slim_data["device_status"] = device_status
        if comm_status and (not errors_only or any(row.get("error") for row in comm_status)):
            slim_data["comm_status"] = comm_status
        if live_report is not None and (not errors_only or live_report.get("errors") or live_report.get("missing_attrs")):
            slim_data["live"] = live_report
        text = (
            f"诊断结论 [{project}]: verdict={verdict}, transport={transport}, static_ok={static_ok}, "
            f"host_running={host_st.get('running')}, recent_log_errors={len(err_lines)}"
        )
        return CommandResult(data=slim_data, text=text)

    data = {
        "project": project,
        "verdict": verdict,
        "transport": transport,
        "static_ok": static_ok,
        "static_issues": static_res.data.get("issues", []),
        "native_probe": native_probe,
        "license_ok": license_ok,
        "component_tree_ok": component_tree_ok,
        "loaded_libraries": loaded_libraries,
        "capabilities": capabilities,
        "runtime_topology": runtime_topology,
        "device_status": device_status,
        "comm_status": comm_status,
        "host": host_st,
        "log_errors": err_lines[-15:],
        "live": live_report,
        "monitor_profile": obs["monitor_profile"],
        "qapp_bindings": obs["qapp_bindings"],
        "triage_rules": obs["triage_rules"],
    }
    text = (
        f"诊断结论 [{project}]: verdict={verdict}, transport={transport}, static_ok={data['static_ok']}, "
        f"host_running={host_st.get('running')}, recent_log_errors={len(err_lines)}"
    )
    return CommandResult(data=data, text=text)
