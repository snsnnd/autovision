"""Detector tool chain commands: list, info, add, del, move, set."""

from __future__ import annotations

import re

from .. import catalog
from ..config import RuntimeConfig
from ..envelope import CommandResult
from ..errors import UsageError
from .. import xml_store as xs


def tool_list(cfg: RuntimeConfig, project: str, detector: str | None = None) -> CommandResult:
    path = cfg.resolve_project_file(project)
    comps = xs.top_component_map(xs.read_text(path))
    rows = []
    for name, blk in comps.items():
        if detector and name != detector:
            continue
        tools = xs.get_list(xs.own_text(blk), "图像处理对象列表")
        if tools or detector == name:
            rows.append({"detector": name, "tools": tools})
    if detector and not rows:
        raise UsageError(f"检测器不存在: {detector}")
    lines = [f"{r['detector']}: {', '.join(r['tools']) or '(空)'}" for r in rows]
    return CommandResult(data={"project": path.stem, "detectors": rows}, text="\n".join(lines))


def tool_info(cfg: RuntimeConfig, project: str, tool: str, *, compact: bool = False) -> CommandResult:
    from .comp import comp_info

    return comp_info(cfg, project, tool, compact=compact)


def tool_add(
    cfg: RuntimeConfig,
    project: str,
    detector: str,
    tool_type: str,
    *,
    as_name: str | None = None,
    from_project: str | None = None,
    from_instance: str | None = None,
    apply: bool = False,
) -> CommandResult:
    doc = xs.ProjectDocument.open(cfg.resolve_project_file(project))
    if not from_project and tool_type not in xs.top_component_map(doc.text):
        try:
            templates = catalog.show_type(cfg, tool_type).get("templates") or []
        except UsageError:
            templates = []
        if templates:
            from_project = templates[0]["project"]
            from_instance = from_instance or templates[0]["instance"]
    src_text = xs.read_text(cfg.resolve_template_project_file(from_project)) if from_project else None
    new_tool = doc.add_tool(
        detector,
        tool_type,
        as_name=as_name,
        from_text=src_text,
        from_instance=from_instance,
    )
    outcome = doc.commit(apply=apply, backup_root=cfg.backup_dir, strict=True)
    outcome["added"] = new_tool
    return CommandResult(data=outcome, text="\n".join(outcome["actions"]))


def tool_del(
    cfg: RuntimeConfig,
    project: str,
    detector: str,
    tool: str,
    *,
    purge: bool = False,
    force: bool = False,
    apply: bool = False,
) -> CommandResult:
    doc = xs.ProjectDocument.open(cfg.resolve_project_file(project))
    doc.remove_tool(detector, tool, purge=purge, force=force)
    outcome = doc.commit(apply=apply, backup_root=cfg.backup_dir, strict=not force)
    return CommandResult(data=outcome, text="\n".join(outcome["actions"]))


def tool_move(
    cfg: RuntimeConfig,
    project: str,
    detector: str,
    tool: str,
    pos: str,
    *,
    apply: bool = False,
) -> CommandResult:
    doc = xs.ProjectDocument.open(cfg.resolve_project_file(project))
    new_pos = doc.move_tool(detector, tool, pos)
    outcome = doc.commit(apply=apply, backup_root=cfg.backup_dir, strict=True)
    outcome["position"] = new_pos
    return CommandResult(data=outcome, text="\n".join(outcome["actions"]) or f"位置未变化: {new_pos}")


def tool_set(
    cfg: RuntimeConfig,
    project: str,
    pairs: list[str],
    *,
    select: str | None = None,
    all_tools: bool = False,
    apply: bool = False,
) -> CommandResult:
    doc = xs.ProjectDocument.open(cfg.resolve_project_file(project))
    if not select and not all_tools:
        for raw in pairs:
            if "=" not in raw:
                raise UsageError(f"格式应为 工具名.属性=值，收到: {raw}")
            lhs, val = raw.split("=", 1)
            if "." not in lhs:
                raise UsageError(f"格式应为 工具名.属性=值，收到: {raw}")
            tool_name, prop = lhs.split(".", 1)
            doc.set_component_prop(tool_name, prop, val)
    else:
        mounted: list[str] = []
        for _n, blk in xs.top_components(doc.text):
            for t in xs.get_list(xs.own_text(blk), "图像处理对象列表"):
                if t not in mounted:
                    mounted.append(t)
        if select:
            try:
                pat = re.compile(select)
            except re.error as exc:
                raise UsageError(f"--select 正则不合法: {exc}") from exc
            targets = [t for t in mounted if pat.search(t)]
        else:
            targets = mounted
        if not targets:
            raise UsageError("未匹配到任何已挂载工具")
        comps = xs.top_component_map(doc.text)
        for raw in pairs:
            if "=" not in raw:
                raise UsageError(f"批量模式格式应为 属性=值，收到: {raw}")
            prop, val = raw.split("=", 1)
            if "." in prop:
                raise UsageError(f"批量模式不要带工具前缀: {prop}")
            hit_any = False
            for t in targets:
                if t in comps and xs.get_prop(xs.own_text(comps[t]), prop) is not None:
                    doc.set_component_prop(t, prop, val)
                    hit_any = True
            if not hit_any:
                raise UsageError(f"匹配的工具均不含属性 {prop}")

    outcome = doc.commit(apply=apply, backup_root=cfg.backup_dir, strict=True)
    return CommandResult(data=outcome, text="\n".join(outcome["actions"]) or "无变化")
