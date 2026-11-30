"""Route and canvas connection line commands: list, check, set, clear."""

from __future__ import annotations

import re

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
    ref_text = xs.read_text(cfg.resolve_project_file(from_project)) if from_project else None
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
