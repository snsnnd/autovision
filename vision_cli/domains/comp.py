"""Offline component commands: list, info, add, del, move, get, set, link."""

from __future__ import annotations

from typing import Any

from .. import catalog
from ..config import RuntimeConfig
from ..envelope import CommandResult
from ..errors import UsageError
from .. import xml_store as xs


def comp_list(cfg: RuntimeConfig, project: str) -> CommandResult:
    path = cfg.resolve_project_file(project)
    text = xs.read_text(path)
    comps = xs.top_components(text)
    rows = []
    for name, blk in comps:
        own = xs.own_text(blk)
        rows.append({
            "name": name,
            "is_factory": "<创建的组件" in own,
            "rect": xs.get_prop(own, "区域位置"),
            "props_count": len(xs.props_of(own)),
            "slots_count": len(xs.child_blocks(blk)),
        })
    lines = [f"{r['name']:28s} {'[factory]' if r['is_factory'] else '         '} slots={r['slots_count']} rect={r['rect'] or '-'}" for r in rows]
    return CommandResult(data={"project": path.stem, "components": rows}, text="\n".join(lines))


def comp_info(cfg: RuntimeConfig, project: str, comp: str, *, compact: bool = False) -> CommandResult:
    from . import script as script_dom

    path = cfg.resolve_project_file(project)
    text = xs.read_text(path)
    comps = xs.top_component_map(text)
    if comp not in comps:
        raise UsageError(f"组件不存在: {comp}")
    blk = comps[comp]
    props = [{"name": k, "value": v} for k, v in xs.props_of(xs.own_text(blk))]
    slots = [
        {"name": sn, "props": [{"name": k, "value": v} for k, v in xs.props_of(xs.own_text(sb))]}
        for sn, sb in xs.child_blocks(blk)
    ]

    script_file = next((p["value"].strip() for p in props if p["name"] == "组件源代码文件" and p["value"].strip()), "")
    script_attrs: list[dict[str, Any]] = []
    if script_file and script_file.lower().endswith(".c"):
        try:
            spath = script_dom._resolve_script_path(cfg, script_file, project=path.stem)
            script_attrs = script_dom.extract_c_script_attrs(spath)
        except UsageError:
            script_attrs = []

    shown_props = [p for p in props if p["value"] not in ("", "未描述", "false")] if compact else props
    lines = [f"组件: {comp}"]
    lines.extend(f"  {p['name']} = {p['value']}" for p in shown_props)
    if script_attrs:
        lines.append("  [脚本注册属性]")
        lines.extend(
            f"    {sa['name']} ({sa['type']}, {sa['group'] or '-'}) default={sa['default']}"
            for sa in script_attrs
        )
    if not compact:
        for slot in slots:
            lines.append(f"  [槽位] {slot['name']}")
            lines.extend(f"    {p['name']} = {p['value']}" for p in slot["props"])

    out_data: dict[str, Any] = {
        "component": comp,
        "props": shown_props,
        "slots": [] if compact else slots,
    }
    if script_attrs:
        out_data["script_attributes"] = script_attrs
    return CommandResult(data=out_data, text="\n".join(lines))


def comp_add(
    cfg: RuntimeConfig,
    project: str,
    comp_type: str,
    *,
    as_name: str | None = None,
    from_project: str | None = None,
    from_instance: str | None = None,
    canvas: bool | None = None,
    blank: bool = False,
    apply: bool = False,
) -> CommandResult:
    doc = xs.ProjectDocument.open(cfg.resolve_project_file(project))
    if blank:
        # No donor project/template is available on a clean minimal runtime:
        # build the built-in minimal factory + instance pair in pure Python.
        from .. import component_templates as ct

        src_text = ct.template_text(comp_type)
        from_project = None
        if comp_type == ct.BLOB_TYPE and canvas is None:
            canvas = False
    else:
        if not from_project and comp_type not in xs.top_component_map(doc.text):
            try:
                templates = catalog.show_type(cfg, comp_type).get("templates") or []
            except UsageError:
                templates = []
            if templates:
                from_project = templates[0]["project"]
                from_instance = from_instance or templates[0]["instance"]
        src_text = xs.read_text(cfg.resolve_template_project_file(from_project)) if from_project else None
    new_name = doc.add_component(
        comp_type,
        as_name=as_name,
        from_text=src_text,
        from_instance=from_instance,
        canvas=canvas,
    )
    outcome = doc.commit(apply=apply, backup_root=cfg.backup_dir, strict=True)
    outcome["added"] = new_name
    return CommandResult(data=outcome, text="\n".join(outcome["actions"]))


def comp_del(cfg: RuntimeConfig, project: str, comp: str, *, force: bool = False, apply: bool = False) -> CommandResult:
    doc = xs.ProjectDocument.open(cfg.resolve_project_file(project))
    dangling = doc.remove_component(comp, force=force)
    outcome = doc.commit(apply=apply, backup_root=cfg.backup_dir, strict=not force)
    outcome["dangling"] = dangling
    return CommandResult(data=outcome, text="\n".join(outcome["actions"]))


def comp_move(
    cfg: RuntimeConfig,
    project: str,
    comp: str,
    *,
    x: int | None = None,
    y: int | None = None,
    w: int | None = None,
    h: int | None = None,
    rect: str | None = None,
    apply: bool = False,
) -> CommandResult:
    doc = xs.ProjectDocument.open(cfg.resolve_project_file(project))
    new_rect = doc.move_component(comp, x=x, y=y, w=w, h=h, rect=rect)
    outcome = doc.commit(apply=apply, backup_root=cfg.backup_dir, strict=True)
    outcome["rect"] = new_rect
    return CommandResult(data=outcome, text="\n".join(outcome["actions"]) or f"无变化: {new_rect}")


def comp_get(cfg: RuntimeConfig, project: str, key: str) -> CommandResult:
    parts = key.split(".")
    if len(parts) < 2 or not parts[0] or not parts[1]:
        raise UsageError(f"属性路径格式应为 组件.属性[.子属性]，收到: {key}")
    path = cfg.resolve_project_file(project)
    comps = xs.top_component_map(xs.read_text(path))
    comp = parts[0]
    if comp not in comps:
        raise UsageError(f"组件不存在: {comp}")
    blk = comps[comp]
    if len(parts) == 2:
        val = xs.get_prop(xs.own_text(blk), parts[1])
    else:
        slots = dict(xs.child_blocks(blk))
        if parts[1] not in slots:
            raise UsageError(f"{comp} 不存在槽位: {parts[1]}")
        val = xs.get_prop(xs.own_text(slots[parts[1]]), ".".join(parts[2:]))
    if val is None:
        raise UsageError(f"属性不存在: {key}")
    return CommandResult(data={"key": key, "value": val}, text=val)


def comp_set(cfg: RuntimeConfig, project: str, pairs: list[str], *, apply: bool = False) -> CommandResult:
    doc = xs.ProjectDocument.open(cfg.resolve_project_file(project))
    for raw in pairs:
        if "=" not in raw:
            raise UsageError(f"格式应为 组件.属性=值，收到: {raw}")
        lhs, val = raw.split("=", 1)
        parts = lhs.split(".")
        if len(parts) < 2 or not parts[0] or not parts[1]:
            raise UsageError(f"格式应为 组件.属性[.子属性]=值，收到: {raw}")
        if len(parts) == 2:
            doc.set_component_prop(parts[0], parts[1], val)
        else:
            doc.set_component_prop(parts[0], ".".join(parts[2:]), val, slot_name=parts[1])
    outcome = doc.commit(apply=apply, backup_root=cfg.backup_dir, strict=True)
    return CommandResult(data=outcome, text="\n".join(outcome["actions"]) or "无变化")


def comp_link(
    cfg: RuntimeConfig,
    project: str,
    target: str,
    source: str | None,
    *,
    clear: bool = False,
    apply: bool = False,
) -> CommandResult:
    if "." not in target:
        raise UsageError(f"目标格式应为 组件.属性，收到: {target}")
    if not clear and not source:
        raise UsageError("请指定源属性 组件.属性，或使用 --clear")
    comp, prop = target.split(".", 1)
    doc = xs.ProjectDocument.open(cfg.resolve_project_file(project))
    doc.set_link(comp, prop, None if clear else source)
    outcome = doc.commit(apply=apply, backup_root=cfg.backup_dir, strict=True)
    return CommandResult(data=outcome, text="\n".join(outcome["actions"]))
