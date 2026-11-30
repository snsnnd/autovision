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


def _snapshot_xml(proj_path: Path) -> dict[str, Any]:
    raw_bytes = proj_path.read_bytes()
    sha = hashlib.sha256(raw_bytes).hexdigest()
    mtime = proj_path.stat().st_mtime
    text = raw_bytes.decode("utf-8", errors="replace")
    comps = xs.top_component_map(text)
    mgr = comps.get("组件管理器", "")
    libs = xs.get_list(mgr, "已使用的库文件") if mgr else []
    canvas = xs.get_list(mgr, "工程界面的组件") if mgr else []

    routes: list[dict[str, Any]] = []
    comp_props: dict[str, dict[str, str]] = {}
    detectors: list[dict[str, Any]] = []
    env_bindings: list[dict[str, str]] = []
    img_dirs: list[str] = []

    for cname, blk in comps.items():
        if cname == "组件管理器" or cname.startswith("槽位连接线-"):
            continue
        own = xs.own_text(blk)
        if "<创建的组件" in own:
            continue
        props = dict(xs.props_of(own))
        comp_props[cname] = props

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

        if "<图像处理对象列表" in own:
            tools = xs.get_list(own, "图像处理对象列表")
            detectors.append({"detector": cname, "tools": tools})

    return {
        "project": proj_path.stem,
        "path": str(proj_path),
        "sha256": sha,
        "mtime": mtime,
        "component_count": len(comps),
        "libraries": libs,
        "canvas": canvas,
        "routes": routes,
        "detectors": detectors,
        "env_bindings": env_bindings,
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
    det_desc = ", ".join(
        f"{d['detector']}({len(d.get('tools') or [])}工具)"
        for d in (snap.get("detectors") or [])[:6]
    ) or "暂无检测器"
    libs = ", ".join(snap.get("libraries") or []) or "基础库"
    routes_txt = "\n".join(
        f"- {r['source']} -> {', '.join(r.get('targets') or [])}"
        for r in (snap.get("routes") or [])[:10]
    ) or "- （暂无槽位路由）"
    return {
        "project": snap.get("project", ""),
        "requirements_text": (
            f"工程 `{snap.get('project', '')}` 当前包含 {len(snap.get('canvas') or [])} 个画布组件"
            f"（使用库: {libs}；检测器: {det_desc}）。\n"
            "请在此补充或直接修改检测目标、判定标准与现场输入/输出要求。"
        ),
        "plan_notes": f"当前数据流路由：\n{routes_txt}",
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
        "routes": snap["routes"],
        "detectors": snap["detectors"],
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


def collect_project_images(
    cfg: RuntimeConfig,
    project: str,
    *,
    try_live: bool = False,
) -> dict[str, Any]:
    """Collect optional live WebApi frame plus local camera/snapshot images for UI preview."""
    proj_path = cfg.resolve_project_file(project)
    snap = _snapshot_xml(proj_path)

    live_capture: dict[str, Any] | None = None
    live_attrs: dict[str, Any] = {}
    live_error: str | None = None

    if try_live:
        try:
            base = hc.discover_base(cfg.exe_path, timeout=0.9)
            comps = hc.get_components(base)
            # Pick a detector or camera component in the running host
            preferred = [c for c in comps if c.startswith("图像检测器-")] + [
                c for c in comps if c.startswith("虚拟相机") or "相机" in c
            ] + [c for c in comps if c != "组件管理器"]
            for comp in preferred[:3]:
                try:
                    out_file = cfg.state_dir / "snaps" / f"{_safe_key(project)}_{_safe_key(comp)}.jpg"
                    res = runtime_dom.snap(cfg, comp, out=str(out_file), wait=0.0)
                    live_attrs = res.data.get("attrs") or {}
                    img_info = res.data.get("image")
                    if img_info and img_info.get("path"):
                        live_capture = {
                            "path": img_info["path"],
                            "name": Path(img_info["path"]).name,
                            "source": f"WebApi 实时抓帧 ({comp}.{img_info.get('attribute')})",
                            "width": img_info.get("width"),
                            "height": img_info.get("height"),
                            "size_bytes": img_info.get("bytes"),
                            "mtime": time.time(),
                        }
                        break
                except Exception as exc:
                    live_error = str(exc)
        except Exception as exc:
            live_error = str(exc)

    gallery: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    if live_capture:
        seen_paths.add(str(Path(live_capture["path"]).resolve()))
        gallery.append(live_capture)

    # 1. State snapshots / recent run evidence images for this project
    candidate_dirs: list[tuple[Path, str]] = [
        (cfg.state_dir / "snaps", "历史抓拍缓存"),
        (cfg.state_dir / "snapshots" / proj_path.stem, "状态快照目录"),
    ]
    for img_dir in snap.get("image_dirs") or []:
        candidate_dirs.append((Path(img_dir), "虚拟相机图像目录"))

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
            if rp in seen_paths:
                continue
            seen_paths.add(rp)
            st = p.stat()
            gallery.append({
                "path": rp,
                "name": p.name,
                "source": src_label,
                "size_bytes": st.st_size,
                "mtime": st.st_mtime,
            })

    return {
        "ok": True,
        "project": snap["project"],
        "images": gallery,
        "live_attrs": live_attrs,
        "live_error": live_error,
        "image_dirs": snap.get("image_dirs") or [],
    }
