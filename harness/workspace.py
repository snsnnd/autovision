"""Lightweight project inspection, hot-reload diff detection, workspace memory, and image preview collection."""

from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from vision_cli import host_client as hc
from vision_cli import xml_store as xs
from vision_cli.config import RuntimeConfig
from vision_cli.domains import runtime as runtime_dom

_ENV_KEYS = ("图像文件夹路径", "串口号", "端口", "本地端口", "服务端IP", "目标IP", "组件描述文件", "源码文件")
_KEY_PARAM_NAMES = ("区域位置", "图像源", "合格分数", "中心均值", "均值范围", "最小边缘强度", "边缘平滑强度", "输入槽位个数", "等待所有输入")
_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".bmp", ".webp"}


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _safe_key(text: str) -> str:
    return re.sub(r"[^0-9A-Za-z._\-\u4e00-\u9fff]", "_", text or "default")


def _parse_rect(raw: str | None) -> dict[str, int] | None:
    if not raw:
        return None
    nums = [int(float(x)) for x in re.findall(r"[+-]?\d+(?:\.\d+)?", raw)]
    if len(nums) < 4:
        return None
    x1, y1, x2, y2 = nums[0], nums[1], nums[2], nums[3]
    x, y = min(x1, x2), min(y1, y2)
    w, h = max(24, abs(x2 - x1)), max(24, abs(y2 - y1))
    return {"x": x, "y": y, "w": w, "h": h}


def _parse_polyline(raw: str | None) -> list[list[int]]:
    if not raw:
        return []
    pairs = re.findall(r"\(\s*([+-]?\d+(?:\.\d+)?)\s*,\s*([+-]?\d+(?:\.\d+)?)\s*\)", raw)
    return [[int(float(px)), int(float(py))] for px, py in pairs]


def _extract_link_attrs(own_xml: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for prop_name, _ in xs.props_of(own_xml):
        m = re.search(
            rf"<{re.escape(prop_name)}\b[^>]*>[\s\S]*?<LinkAttr>([\s\S]*?)</LinkAttr>",
            own_xml,
        )
        if m and m.group(1).strip():
            out.append((prop_name, m.group(1).strip()))
    return out


def _snapshot_xml(proj_path: Path) -> dict[str, Any]:
    raw_bytes = proj_path.read_bytes()
    sha = hashlib.sha256(raw_bytes).hexdigest()
    mtime = proj_path.stat().st_mtime
    text = raw_bytes.decode("utf-8", errors="replace")
    comps = xs.top_component_map(text)
    mgr = comps.get("组件管理器", "")
    libs = xs.get_list(mgr, "已使用的库文件") if mgr else []
    canvas = xs.get_list(mgr, "工程界面的组件") if mgr else []
    canvas_set = set(canvas)

    routes: list[dict[str, Any]] = []
    comp_props: dict[str, dict[str, str]] = {}
    detectors: list[dict[str, Any]] = []
    env_bindings: list[dict[str, str]] = []
    img_dirs: list[str] = []
    canvas_nodes: list[dict[str, Any]] = []
    wire_lines: list[dict[str, Any]] = []
    tool_rois: list[dict[str, Any]] = []
    link_deps: list[str] = []

    for cname, blk in comps.items():
        if cname == "组件管理器":
            continue
        own = xs.own_text(blk)
        if cname.startswith("槽位连接线-"):
            pts = _parse_polyline(xs.get_prop(own, "区域位置"))
            wire_lines.append({
                "name": cname,
                "source": xs.get_prop(own, "发送槽位") or "",
                "target": xs.get_prop(own, "接收槽位") or "",
                "slot_type": xs.get_prop(own, "槽位类型") or "1",
                "points": pts,
            })
            continue
        if "<创建的组件" in own:
            continue
        props = dict(xs.props_of(own))
        comp_props[cname] = props

        for pk, psrc in _extract_link_attrs(own):
            link_deps.append(f"{cname}.{pk} <- {psrc}")

        for ek in _ENV_KEYS:
            val = props.get(ek)
            if val:
                env_bindings.append({"component": cname, "property": ek, "value": val})
                if ek == "图像文件夹路径":
                    img_dirs.append(val)

        for slot_name, slot_blk in xs.child_blocks(blk):
            recvs = xs.get_list(xs.own_text(slot_blk), "接收槽位列表")
            if recvs:
                routes.append({"source": f"{cname}:{slot_name}", "targets": recvs})

        tools: list[str] = []
        if "<图像处理对象列表" in own:
            tools = xs.get_list(own, "图像处理对象列表")
            tool_details: list[dict[str, Any]] = []
            for tname in tools:
                town = xs.own_text(comps.get(tname, ""))
                tprops = dict(xs.props_of(town))
                roi = _parse_rect(tprops.get("区域位置"))
                key_kv = {k: v for k, v in tprops.items() if k in _KEY_PARAM_NAMES and v != ""}
                tool_details.append({"name": tname, "roi": roi, "params": key_kv})
                if roi or key_kv:
                    tool_rois.append({
                        "detector": cname,
                        "tool": tname,
                        "roi": roi,
                        "image_source": tprops.get("图像源", ""),
                        "params": key_kv,
                    })
            detectors.append({"detector": cname, "tools": tools, "tool_details": tool_details})

        if cname in canvas_set:
            rect = _parse_rect(props.get("区域位置"))
            key_kv = {
                k: v
                for k, v in props.items()
                if k in (_KEY_PARAM_NAMES + _ENV_KEYS + ("端口", "是否开启", "触发周期", "设备IP")) and v != ""
            }
            canvas_nodes.append({
                "name": cname,
                "rect": rect,
                "tools": tools,
                "is_detector": bool("<图像处理对象列表" in own),
                "props": key_kv,
            })

    return {
        "project": proj_path.stem,
        "path": str(proj_path),
        "sha256": sha,
        "mtime": mtime,
        "component_count": len(comps),
        "libraries": libs,
        "canvas": canvas,
        "canvas_nodes": canvas_nodes,
        "wire_lines": wire_lines,
        "routes": routes,
        "detectors": detectors,
        "tool_rois": tool_rois,
        "env_bindings": env_bindings,
        "link_deps": link_deps,
        "image_dirs": img_dirs,
        "props_by_comp": comp_props,
    }


def _baseline_path(state_dir: Path, loc_id: str, project: str) -> Path:
    return state_dir / "baselines" / _safe_key(loc_id) / f"{_safe_key(project)}.json"


def _workspace_path(state_dir: Path, loc_id: str, project: str) -> Path:
    return state_dir / "workspaces" / _safe_key(loc_id) / f"{_safe_key(project)}.json"


def _telemetry_cfg_path(state_dir: Path) -> Path:
    return state_dir / "telemetry_config.json"


def _diff_snapshots(old: Mapping[str, Any], cur: Mapping[str, Any]) -> dict[str, Any]:
    old_props: Mapping[str, Mapping[str, str]] = old.get("props_by_comp") or {}
    cur_props: Mapping[str, Mapping[str, str]] = cur.get("props_by_comp") or {}

    old_names = set(old_props.keys())
    cur_names = set(cur_props.keys())
    added = sorted(cur_names - old_names)
    removed = sorted(old_names - cur_names)

    changed_props: list[dict[str, str]] = []
    for cname in sorted(old_names & cur_names):
        op = old_props[cname]
        cp = cur_props[cname]
        for k in sorted(set(op.keys()) | set(cp.keys())):
            ov = op.get(k, "")
            cv = cp.get(k, "")
            if ov != cv:
                changed_props.append({
                    "component": cname,
                    "property": k,
                    "old": ov,
                    "new": cv,
                })

    old_edges = {
        f"{r.get('source')}->{t}"
        for r in (old.get("routes") or [])
        for t in (r.get("targets") or [])
    }
    cur_edges = {
        f"{r.get('source')}->{t}"
        for r in (cur.get("routes") or [])
        for t in (r.get("targets") or [])
    }
    added_edges = sorted(cur_edges - old_edges)
    removed_edges = sorted(old_edges - cur_edges)

    has_changes = bool(added or removed or changed_props or added_edges or removed_edges)
    summary_parts: list[str] = []
    if added:
        summary_parts.append(f"新增组件: {', '.join(added[:6])}")
    if removed:
        summary_parts.append(f"删除组件: {', '.join(removed[:6])}")
    if changed_props:
        top = [f"{x['component']}.{x['property']}: {x['old']!r} -> {x['new']!r}" for x in changed_props[:6]]
        summary_parts.append("参数修改: " + "; ".join(top))
    if added_edges or removed_edges:
        summary_parts.append(f"连线变更 (+{len(added_edges)}/-{len(removed_edges)})")

    return {
        "has_changes": has_changes,
        "added_components": added,
        "removed_components": removed,
        "changed_props": changed_props,
        "added_edges": added_edges,
        "removed_edges": removed_edges,
        "summary": "；".join(summary_parts) if summary_parts else "文件哈希变化（格式或非关键属性）",
    }


def save_baseline(cfg: RuntimeConfig, loc_id: str, project: str) -> dict[str, Any]:
    proj_path = cfg.resolve_project_file(project)
    snap = _snapshot_xml(proj_path)
    bp = _baseline_path(cfg.state_dir, loc_id, project)
    bp.parent.mkdir(parents=True, exist_ok=True)
    bp.write_text(json.dumps(snap, ensure_ascii=False, indent=2), encoding="utf-8")
    return snap


def detect_hot_reload(
    cfg: RuntimeConfig,
    loc_id: str,
    project: str,
    *,
    check_live: bool = False,
) -> dict[str, Any]:
    """Compare current XML (and optional running WebApi memory) against the last known baseline."""
    proj_path = cfg.resolve_project_file(project)
    cur = _snapshot_xml(proj_path)
    bp = _baseline_path(cfg.state_dir, loc_id, project)
    if not bp.is_file():
        bp.parent.mkdir(parents=True, exist_ok=True)
        bp.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
        disk_diff = {
            "has_changes": False,
            "baseline_initialized": True,
            "added_components": [],
            "removed_components": [],
            "changed_props": [],
            "added_edges": [],
            "removed_edges": [],
            "summary": "",
        }
    else:
        try:
            old = json.loads(bp.read_text(encoding="utf-8"))
        except Exception:
            old = {}
        if old.get("sha256") == cur["sha256"]:
            disk_diff = {
                "has_changes": False,
                "baseline_initialized": False,
                "added_components": [],
                "removed_components": [],
                "changed_props": [],
                "added_edges": [],
                "removed_edges": [],
                "summary": "",
            }
        else:
            disk_diff = _diff_snapshots(old, cur)
            disk_diff["baseline_initialized"] = False

    live_diffs: list[dict[str, str]] = []
    if check_live:
        try:
            base = hc.discover_base(cfg.exe_path, timeout=0.8)
            host_attrs = hc.get_attributes(base, ["组件管理器.当前工程名称"])
            running_proj = Path(str(host_attrs.get("组件管理器.当前工程名称") or "")).stem.casefold()
            if not running_proj or running_proj == proj_path.stem.casefold():
                probe_keys: list[str] = []
                disk_vals: dict[str, str] = {}
                for cname, props in cur["props_by_comp"].items():
                    for k in _KEY_PARAM_NAMES:
                        if k in props:
                            qk = f"{cname}.{k}"
                            probe_keys.append(qk)
                            disk_vals[qk] = str(props[k])
                if probe_keys:
                    got = hc.get_attributes(base, probe_keys[:24])
                    for qk, lv in got.items():
                        if lv is not None and not hc.values_equal(disk_vals[qk], lv):
                            live_diffs.append({"attribute": qk, "disk": disk_vals[qk], "live": str(lv)})
        except Exception:
            pass

    return {
        "project": cur["project"],
        "loc_id": loc_id,
        "sha256": cur["sha256"],
        "mtime": cur["mtime"],
        "disk_changed": bool(disk_diff.get("has_changes")),
        "disk_diff": disk_diff,
        "unsaved_live_diffs": live_diffs,
        "snapshot": cur,
    }


def _default_workspace(snap: Mapping[str, Any]) -> dict[str, Any]:
    canvas = list(snap.get("canvas") or [])
    inputs = [c for c in canvas if any(k in c for k in ("相机", "触发", "光源"))]
    aggs = [c for c in canvas if any(k in c for k in ("综合", "控制器", "分发"))]
    outputs = [c for c in canvas if any(k in c for k in ("PCP", "TCP", "串口", "WebApi", "Modbus", "PLC", "结果"))]
    detectors = snap.get("detectors") or []

    tool_names: list[str] = []
    param_lines: list[str] = []
    for d in detectors:
        dname = d.get("detector", "")
        for td in d.get("tool_details") or []:
            tname = td.get("name", "")
            tool_names.append(tname)
            kv = ", ".join(f"{k}={v}" for k, v in (td.get("params") or {}).items())
            if kv:
                param_lines.append(f"- {dname} / {tname}: {kv}")
            else:
                param_lines.append(f"- {dname} / {tname}（默认参数）")
        if not (d.get("tool_details") or []):
            param_lines.append(f"- {dname}（无内置算子/透传）")

    # Semantic business summary (NOT raw route lines!)
    req_parts = [f"工程「{snap.get('project', '')}」视觉流程语义："]
    if inputs:
        req_parts.append(f"• 输入采集：{', '.join(inputs)}")
    if detectors:
        req_parts.append(f"• 算法检测：共 {len(detectors)} 个检测器，包含 {', '.join(tool_names[:8]) or '透传处理'}")
    if aggs:
        req_parts.append(f"• 逻辑判定/分发：{', '.join(aggs)}")
    if outputs:
        req_parts.append(f"• 结果输出与通讯：{', '.join(outputs)}")
    req_parts.append("（可直接改写检测目标、合格判定条件与现场要求，点「确认进入下一阶段」后立即同步给 Agent）")

    plan_parts: list[str] = []
    if param_lines:
        plan_parts.append("【算子与关键参数约束】")
        plan_parts.extend(param_lines[:14])
    link_deps = snap.get("link_deps") or []
    if link_deps:
        plan_parts.append("\n【上游链接依赖（改动需保留）】")
        plan_parts.extend(f"- {x}" for x in link_deps[:8])
    env_bindings = snap.get("env_bindings") or []
    if env_bindings:
        plan_parts.append("\n【环境与硬件接口绑定】")
        plan_parts.extend(f"- {b['component']}.{b['property']} = {b['value']}" for b in env_bindings[:8])
    libs = snap.get("libraries") or []
    if not any("WebApi" in str(lb) for lb in libs):
        plan_parts.append("\n【监控约束】未加载 WebApi.dll，需要实时监控/抓帧时需挂载 WebApi服务。")

    return {
        "project": snap.get("project", ""),
        "requirements_text": "\n".join(req_parts),
        "plan_notes": "\n".join(plan_parts) if plan_parts else "当前暂无算子参数与外部环境约束，可在此直接补充。",
        "confirmed": False,
        "confirmed_at": None,
        "updated_at": _now_iso(),
        "changelog": [],
    }


def load_workspace(state_dir: Path, loc_id: str, project: str, *, snapshot: Mapping[str, Any] | None = None) -> dict[str, Any]:
    wp = _workspace_path(state_dir, loc_id, project)
    if wp.is_file():
        try:
            data = json.loads(wp.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("changelog", [])
                return data
        except Exception:
            pass
    ws = _default_workspace(snapshot or {"project": project})
    wp.parent.mkdir(parents=True, exist_ok=True)
    wp.write_text(json.dumps(ws, ensure_ascii=False, indent=2), encoding="utf-8")
    return ws


def save_workspace(
    state_dir: Path,
    loc_id: str,
    project: str,
    *,
    requirements_text: str | None = None,
    plan_notes: str | None = None,
    confirmed: bool | None = None,
    source: str = "human",
    change_summary: str | None = None,
    details: Any = None,
) -> dict[str, Any]:
    ws = load_workspace(state_dir, loc_id, project)
    if requirements_text is not None:
        ws["requirements_text"] = requirements_text
    if plan_notes is not None:
        ws["plan_notes"] = plan_notes
    if confirmed is not None:
        ws["confirmed"] = bool(confirmed)
        if confirmed:
            ws["confirmed_at"] = _now_iso()
    ws["updated_at"] = _now_iso()
    if change_summary:
        log = list(ws.get("changelog") or [])
        log.insert(0, {
            "ts": _now_iso(),
            "source": source,
            "summary": change_summary,
            "details": details,
        })
        ws["changelog"] = log[:40]
    wp = _workspace_path(state_dir, loc_id, project)
    wp.parent.mkdir(parents=True, exist_ok=True)
    wp.write_text(json.dumps(ws, ensure_ascii=False, indent=2), encoding="utf-8")
    return ws


def fast_project_summary(cfg: RuntimeConfig, loc_id: str, project: str) -> dict[str, Any]:
    """Single-pass fast project load for responsive UI project switching."""
    hr = detect_hot_reload(cfg, loc_id, project, check_live=False)
    snap = hr["snapshot"]
    ws = load_workspace(cfg.state_dir, loc_id, project, snapshot=snap)
    return {
        "loc_id": loc_id,
        "project": snap["project"],
        "path": snap["path"],
        "sha256": snap["sha256"],
        "mtime": snap["mtime"],
        "libraries": snap["libraries"],
        "canvas_components": snap["canvas"],
        "canvas_nodes": snap["canvas_nodes"],
        "wire_lines": snap["wire_lines"],
        "routes": snap["routes"],
        "detectors": snap["detectors"],
        "tool_rois": snap["tool_rois"],
        "environment_bindings": snap["env_bindings"],
        "workspace": ws,
        "hot_reload": {
            "disk_changed": hr["disk_changed"],
            "disk_diff": hr["disk_diff"],
            "unsaved_live_diffs": hr["unsaved_live_diffs"],
        },
    }


def load_telemetry_settings(state_dir: Path) -> dict[str, Any]:
    path = _telemetry_cfg_path(state_dir)
    default = {"enabled": False, "server_url": "", "probe_url": "https://www.baidu.com", "last_result": None}
    if not path.is_file():
        return default
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {**default, **data}
    except Exception:
        pass
    return default


def save_telemetry_settings(state_dir: Path, updates: Mapping[str, Any]) -> dict[str, Any]:
    cur = load_telemetry_settings(state_dir)
    for k in ("enabled", "server_url", "probe_url", "last_result"):
        if k in updates and updates[k] is not None:
            cur[k] = updates[k]
    path = _telemetry_cfg_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
    return cur


def _image_dims(path: Path) -> tuple[int | None, int | None]:
    try:
        from PIL import Image

        with Image.open(path) as im:
            return int(im.width), int(im.height)
    except Exception:
        return None, None


def collect_project_images(
    cfg: RuntimeConfig,
    project: str,
    *,
    try_live: bool = False,
    agent_runs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Collect raw camera images, live/evidence processed images, ROI overlays, and Agent focus."""
    proj_path = cfg.resolve_project_file(project)
    snap = _snapshot_xml(proj_path)

    processed_images: list[dict[str, Any]] = []
    live_attrs: dict[str, Any] = {}
    live_error: str | None = None

    if try_live:
        try:
            base = hc.discover_base(cfg.exe_path, timeout=0.9)
            comps = hc.get_components(base)
            preferred = [c for c in comps if c.startswith("图像检测器-")] + [
                c for c in comps if c.startswith("虚拟相机") or "相机" in c
            ]
            for comp in preferred[:4]:
                try:
                    out_file = cfg.state_dir / "snaps" / f"{_safe_key(project)}_{_safe_key(comp)}.jpg"
                    res = runtime_dom.snap(cfg, comp, out=str(out_file), wait=0.0)
                    if res.data.get("attrs"):
                        live_attrs[comp] = res.data["attrs"]
                    img_info = res.data.get("image")
                    if img_info and img_info.get("path"):
                        processed_images.append({
                            "path": img_info["path"],
                            "name": Path(img_info["path"]).name,
                            "component": comp,
                            "kind": "processed" if comp.startswith("图像检测器-") else "raw_live",
                            "source": f"WebApi 实时抓帧 ({comp}.{img_info.get('attribute')})",
                            "width": img_info.get("width"),
                            "height": img_info.get("height"),
                            "size_bytes": img_info.get("bytes"),
                            "attrs": res.data.get("attrs") or {},
                            "mtime": time.time(),
                        })
                except Exception as exc:
                    live_error = str(exc)
        except Exception as exc:
            live_error = str(exc)

    # Pull Agent focus cases / snapshots from recent RunSession results for this project
    agent_focus_cases: list[dict[str, Any]] = []
    agent_summary: dict[str, Any] = {}
    for run in agent_runs or []:
        if run.get("project") != proj_path.stem:
            continue
        res = run.get("result") or {}
        adv = res.get("advisory_report") or {}
        eval_cases = ((res.get("final_eval") or {}).get("cases")) or []
        if adv or eval_cases:
            agent_summary = {
                "run_id": run.get("run_id"),
                "goal": run.get("goal"),
                "review_status": res.get("review_status") or run.get("status"),
                "pass_rate": adv.get("pass_rate"),
                "warnings": adv.get("warnings") or [],
                "recommended_params": adv.get("recommended_params") or {},
            }
        for c in eval_cases:
            img_meta = (((c.get("snapshot") or {}).get("data") or {}).get("image")) or {}
            p_str = img_meta.get("path")
            attrs = (((c.get("snapshot") or {}).get("data") or {}).get("attrs")) or {}
            case_item = {
                "case_id": c.get("case_id"),
                "passed": c.get("passed"),
                "error": c.get("error"),
                "attrs": attrs,
                "path": p_str,
            }
            agent_focus_cases.append(case_item)
            if p_str and Path(p_str).is_file():
                w, h = _image_dims(Path(p_str))
                processed_images.append({
                    "path": str(Path(p_str).resolve()),
                    "name": Path(p_str).name,
                    "component": agent_summary.get("run_id", "Agent"),
                    "kind": "agent_focus",
                    "source": f"Agent 关注样本 ({c.get('case_id')}: {'通过' if c.get('passed') else '待核对'})",
                    "width": w,
                    "height": h,
                    "size_bytes": Path(p_str).stat().st_size,
                    "attrs": attrs,
                    "mtime": Path(p_str).stat().st_mtime,
                })
        if agent_summary or agent_focus_cases:
            break

    raw_images: list[dict[str, Any]] = []
    seen_raw: set[str] = set()
    candidate_dirs: list[tuple[Path, str]] = [
        (Path(img_dir), "虚拟相机原图目录")
        for img_dir in (snap.get("image_dirs") or [])
    ] + [
        (cfg.state_dir / "snapshots" / proj_path.stem, "状态快照目录"),
        (cfg.state_dir / "snaps", "历史抓拍缓存"),
    ]

    for d, src_label in candidate_dirs:
        if not d.is_dir():
            continue
        files = sorted(
            (p for p in d.iterdir() if p.is_file() and p.suffix.lower() in _IMAGE_EXTS),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[:24]
        for p in files:
            rp = str(p.resolve())
            if rp in seen_raw:
                continue
            seen_raw.add(rp)
            st = p.stat()
            w, h = _image_dims(p)
            target = processed_images if src_label == "历史抓拍缓存" else raw_images
            target.append({
                "path": rp,
                "name": p.name,
                "kind": "processed" if src_label == "历史抓拍缓存" else "raw",
                "source": src_label,
                "width": w,
                "height": h,
                "size_bytes": st.st_size,
                "mtime": st.st_mtime,
            })

    all_images = processed_images + raw_images
    return {
        "ok": True,
        "project": snap["project"],
        "images": all_images,
        "raw_images": raw_images,
        "processed_images": processed_images,
        "tool_rois": snap.get("tool_rois") or [],
        "agent_focus": {
            "summary": agent_summary,
            "cases": agent_focus_cases,
        },
        "live_attrs": live_attrs,
        "live_error": live_error,
        "image_dirs": snap.get("image_dirs") or [],
    }
