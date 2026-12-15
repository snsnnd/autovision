"""Route and canvas connection line commands: list, check, set, clear."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .. import catalog
from ..config import RuntimeConfig
from ..envelope import CommandResult
from .. import xml_store as xs


def route_list(cfg: RuntimeConfig, project: str) -> CommandResult:
    path = cfg.resolve_project_file(project)
    comps = xs.top_component_map(xs.read_text(path))
    routes = []
    for comp_name, blk in comps.items():
        for slot_name, slot_blk in xs.child_blocks(blk):
            receivers = xs.get_list(xs.own_text(slot_blk), "接收槽位列表")
            if receivers:
                routes.append({"source": f"{comp_name}:{slot_name}", "targets": receivers})
    lines = []
    for n, blk in comps.items():
        if re.fullmatch(r"槽位连接线-\d+", n):
            own = xs.own_text(blk)
            lines.append({
                "name": n,
                "source": xs.get_prop(own, "发送槽位"),
                "target": xs.get_prop(own, "接收槽位"),
                "slot_type": xs.get_prop(own, "槽位类型"),
                "points": xs.get_prop(own, "区域位置"),
            })
    text_lines = [f"{r['source']} -> {', '.join(r['targets'])}" for r in routes]
    return CommandResult(data={"routes": routes, "lines": lines}, text="\n".join(text_lines) or "(无路由)")


_IMAGE_SEND_HINTS = ("图像发送槽",)
_CAMERA_FACTORY_HINTS = ("相机设备", "虚拟相机设备", "TCP相机设备", "海康相机设备", "相机")


_CAMERA_PROP_HINTS = ("触发模式", "图像文件夹路径", "指定相机编号", "采集时间补偿", "图像缓冲深度")


def _looks_like_camera(blk: str, name: str) -> bool:
    """Camera evidence from XML: an image send slot plus acquisition properties.

    Frame counters are runtime-only in some projects, so they cannot be the sole
    structural signal. A name hint alone is never sufficient.
    """
    own = xs.own_text(blk)
    has_send = any(
        any(hint in slot_name for hint in _IMAGE_SEND_HINTS)
        for slot_name, _ in xs.child_blocks(blk)
    )
    if not has_send and "<发送帧数" not in own:
        return False
    has_acquisition_props = any(f"<{prop}" in own for prop in _CAMERA_PROP_HINTS)
    return has_acquisition_props or any(hint in name for hint in _CAMERA_FACTORY_HINTS)


def trace_image_source(
    cfg: RuntimeConfig,
    project: str,
    *,
    algo: str | None = None,
) -> CommandResult:
    """Trace target algorithm -> detector -> image receive slot -> upstream camera.

    Uses only offline XML topology evidence. Multiple candidates are reported
    as ambiguity; names are never used to pick one arbitrarily.
    """
    from collections import defaultdict

    path = cfg.resolve_project_file(project)
    comps = xs.top_component_map(xs.read_text(path))

    slots: dict[str, dict[str, Any]] = {}
    inbound: dict[str, list[str]] = defaultdict(list)
    for comp_name, blk in comps.items():
        for slot_name, slot_blk in xs.child_blocks(blk):
            own = xs.own_text(slot_blk)
            full = f"{comp_name}:{slot_name}"
            receivers = [str(x) for x in xs.get_list(own, "接收槽位列表")]
            slots[full] = {"component": comp_name, "slot": slot_name, "receivers": receivers}
            for target in receivers:
                if ":" in target:
                    inbound[target].append(full)

    detectors: list[str] = []
    if algo:
        for comp_name, blk in comps.items():
            own = xs.own_text(blk)
            tools = [str(x) for x in xs.get_list(own, "图像处理对象列表")]
            if any(t == algo or t.startswith(f"{algo}-") for t in tools):
                detectors.append(comp_name)
        if algo in comps and algo.startswith("图像检测器-"):
            detectors.append(algo)
    else:
        detectors = [n for n in comps if n.startswith("图像检测器-")]

    if not detectors:
        return CommandResult(
            data={
                "project": Path(path).stem,
                "algo": algo,
                "detector": None,
                "path": [],
                "sources": [],
                "ambiguous": False,
                "reason": "detector_not_found" if algo else "no_image_detector",
                "confidence": "none",
            },
            text="未找到目标算法所属图像检测器",
        )

    detector = sorted(detectors)[0]
    edges_used: list[dict[str, str]] = []
    terminal_sources: list[dict[str, Any]] = []
    unresolved: list[dict[str, Any]] = []

    def upstream_edges(comp_name: str) -> list[tuple[str, str]]:
        found: list[tuple[str, str]] = []
        for slot_name, _ in xs.child_blocks(comps.get(comp_name, "")):
            full = f"{comp_name}:{slot_name}"
            for src_full in inbound.get(full, []):
                found.append((src_full, full))
        return found

    def add_terminal(src_full: str, target_comp: str) -> None:
        terminal_sources.append({
            "camera_id": src_full.split(":", 1)[0],
            "component": src_full.split(":", 1)[0],
            "slot": src_full.split(":", 1)[1],
            "counter": f"{src_full.split(':', 1)[0]}.发送帧数",
            "image_attrs": ["输出图像", "图像"],
            "status_attr": "工作状态",
            "upstream_of": [target_comp],
            "confidence": "topology",
        })

    def walk(comp_name: str, seen: set[str]) -> None:
        if comp_name in seen:
            unresolved.append({"component": comp_name, "reason": "cycle"})
            return
        seen.add(comp_name)
        edges = upstream_edges(comp_name)
        if not edges:
            unresolved.append({"component": comp_name, "reason": "no_upstream_route"})
            return
        for src_full, dst_full in edges:
            edges_used.append({"source": src_full, "target": dst_full})
            src_comp = src_full.split(":", 1)[0]
            if _looks_like_camera(comps.get(src_comp, ""), src_comp):
                add_terminal(src_full, comp_name)
            else:
                walk(src_comp, seen)

    for slot_name, _ in xs.child_blocks(comps.get(detector, "")):
        full = f"{detector}:{slot_name}"
        for src_full in inbound.get(full, []):
            edges_used.append({"source": src_full, "target": full})
            src_comp = src_full.split(":", 1)[0]
            if _looks_like_camera(comps.get(src_comp, ""), src_comp):
                add_terminal(src_full, detector)
            else:
                walk(src_comp, {detector})

    # Deduplicate terminals while preserving evidence order.
    unique: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for item in terminal_sources:
        key = f"{item['component']}:{item['slot']}"
        if key not in seen_ids:
            seen_ids.add(key)
            unique.append(item)

    ambiguous = len(unique) > 1
    reason = None
    if ambiguous:
        reason = "ambiguous_multiple_image_sources"
    elif not unique:
        reason = "no_camera_upstream"

    lines = [
        f"topology {Path(path).stem}: detector={detector} algo={algo or '-'}",
        *[
            f"  {'->'.join([e['source'], e['target']])}"
            for e in edges_used
        ],
        *[f"  camera: {s['component']} slot={s['slot']}" for s in unique],
        *([f"  AMBIGUOUS: {reason}"] if ambiguous else []),
    ]
    return CommandResult(
        data={
            "project": Path(path).stem,
            "algo": algo,
            "detector": detector,
            "path": edges_used,
            "sources": [] if ambiguous else unique,
            "candidates": unique,
            "ambiguous": ambiguous,
            "reason": reason,
            "confidence": "topology" if unique and not ambiguous else "none",
            "unresolved": unresolved,
        },
        text="\n".join(lines),
        partial=ambiguous,
    )


def route_check(cfg: RuntimeConfig, project: str) -> CommandResult:
    from .project import project_validate

    return project_validate(cfg, project, strict=True)


def route_set(
    cfg: RuntimeConfig,
    project: str,
    source: str,
    targets: list[str],
    *,
    create_prop: bool = False,
    line: bool = False,
    slot_type: str = "1",
    points: list[str] | None = None,
    from_project: str | None = None,
    apply: bool = False,
) -> CommandResult:
    doc = xs.ProjectDocument.open(cfg.resolve_project_file(project))
    if line and not from_project and "槽位连接线" not in xs.top_component_map(doc.text):
        try:
            templates = catalog.show_type(cfg, "槽位连接线").get("templates") or []
        except Exception:
            templates = []
        if templates:
            from_project = templates[0]["project"]
    ref_text = xs.read_text(cfg.resolve_template_project_file(from_project)) if from_project else None
    lines_created = doc.set_route(
        source,
        targets,
        create_prop=create_prop,
        line=line,
        slot_type=slot_type,
        line_points=points,
        line_factory_from=ref_text,
    )
    outcome = doc.commit(apply=apply, backup_root=cfg.backup_dir, strict=True)
    outcome["lines"] = lines_created
    return CommandResult(data=outcome, text="\n".join(outcome["actions"]))


def route_clear(cfg: RuntimeConfig, project: str, source: str, *, apply: bool = False) -> CommandResult:
    doc = xs.ProjectDocument.open(cfg.resolve_project_file(project))
    doc.set_route(source, [], create_prop=False, line=False)
    outcome = doc.commit(apply=apply, backup_root=cfg.backup_dir, strict=True)
    return CommandResult(data=outcome, text="\n".join(outcome["actions"]))


def route_slot_add(
    cfg: RuntimeConfig,
    project: str,
    comp: str,
    *,
    from_slot: str | None = None,
    as_name: str | None = None,
    apply: bool = False,
) -> CommandResult:
    doc = xs.ProjectDocument.open(cfg.resolve_project_file(project))
    added = doc.add_slot(comp, from_slot=from_slot, as_name=as_name)
    outcome = doc.commit(apply=apply, backup_root=cfg.backup_dir, strict=True)
    outcome["added_slot"] = added
    return CommandResult(data=outcome, text="\n".join(outcome["actions"]))
