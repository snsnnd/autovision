"""Declarative ProjectBlueprint schema, compilation to sync plans, and XML-to-blueprint export."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Mapping

from . import catalog
from .config import RuntimeConfig
from .errors import UsageError, ValidationError
from .layout import compute_canvas_layout, route_orthogonal_wires
from . import xml_store as xs


@dataclass(frozen=True)
class BlueprintTool:
    type: str
    alias: str | None = None
    from_project: str | None = None
    from_instance: str | None = None
    props: Mapping[str, Any] = field(default_factory=dict)
    links: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class BlueprintNode:
    alias: str
    type: str
    from_project: str | None = None
    from_instance: str | None = None
    rect: str | None = None
    canvas: bool | None = None
    props: Mapping[str, Any] = field(default_factory=dict)
    links: Mapping[str, str] = field(default_factory=dict)
    tools: tuple[BlueprintTool, ...] = ()


@dataclass(frozen=True)
class BlueprintEdge:
    source: str  # "alias:slot" or "exact_name:slot"
    target: str  # "alias:slot" or "exact_name:slot"
    slot_type: str = "1"
    create: bool = True
    points: str | None = None


@dataclass(frozen=True)
class ProjectBlueprint:
    project: str
    default_from_project: str | None = None
    ensure_webapi: bool = True
    webapi_port: int = 8090
    overwrite: bool = False
    nodes: tuple[BlueprintNode, ...] = ()
    edges: tuple[BlueprintEdge, ...] = ()
    runtime_checks: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> "ProjectBlueprint":
        if not isinstance(raw, Mapping) or not str(raw.get("project") or "").strip():
            raise UsageError("蓝图 JSON 必须包含非空 'project' 字段")
        nodes = []
        for n in raw.get("nodes", []):
            if not isinstance(n, Mapping) or not n.get("alias") or not n.get("type"):
                raise UsageError("蓝图每个 node 必须包含 'alias' 与 'type'")
            tools = tuple(
                BlueprintTool(
                    type=t["type"],
                    alias=t.get("alias"),
                    from_project=t.get("from_project"),
                    from_instance=t.get("from_instance"),
                    props=dict(t.get("props") or {}),
                    links=dict(t.get("links") or {}),
                )
                for t in n.get("tools", [])
            )
            nodes.append(
                BlueprintNode(
                    alias=n["alias"],
                    type=n["type"],
                    from_project=n.get("from_project"),
                    from_instance=n.get("from_instance"),
                    rect=n.get("rect"),
                    canvas=n.get("canvas"),
                    props=dict(n.get("props") or {}),
                    links=dict(n.get("links") or {}),
                    tools=tools,
                )
            )
        edges = tuple(
            BlueprintEdge(
                source=e["source"],
                target=e["target"],
                slot_type=str(e.get("slot_type", "1")),
                create=bool(e.get("create", True)),
                points=e.get("points"),
            )
            for e in raw.get("edges", [])
        )
        return cls(
            project=str(raw["project"]),
            default_from_project=raw.get("default_from_project"),
            ensure_webapi=bool(raw.get("ensure_webapi", True)),
            webapi_port=int(raw.get("webapi_port", 8090)),
            overwrite=bool(raw.get("overwrite", False)),
            nodes=tuple(nodes),
            edges=edges,
            runtime_checks=dict(raw.get("runtime_checks") or {}),
        )


def _split_endpoint(raw: str, role: str) -> tuple[str, str]:
    if ":" not in raw:
        raise ValueError(f"edge {role} 必须为 '组件别名:槽位名' 格式，收到: {raw!r}")
    comp, slot = raw.split(":", 1)
    if not comp.strip() or not slot.strip():
        raise ValueError(f"edge {role} 必须包含非空组件名与槽位名，收到: {raw!r}")
    return comp, slot


def _split_link_ref(raw: str, owner: str, prop_name: str) -> tuple[str, str]:
    if "." not in raw:
        raise ValueError(f"{owner}.{prop_name} 的 link 必须为 '组件别名.属性名' 格式，收到: {raw!r}")
    comp, prop = raw.split(".", 1)
    if not comp.strip() or not prop.strip():
        raise ValueError(f"{owner}.{prop_name} 的 link 非法: {raw!r}")
    return comp, prop


def compile_blueprint_plan(
    cfg: RuntimeConfig,
    blueprint: ProjectBlueprint,
    *,
    allow_existing: bool = False,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Resolve templates, allocate unique IDs, compute DAG layout, and emit a ``project sync`` plan."""
    target_path = cfg.resolve_project_file(blueprint.project)
    if target_path.exists() and not blueprint.overwrite and not allow_existing:
        raise FileExistsError(f"目标工程已存在且 overwrite=False: {target_path}")

    cat = catalog.scan_catalog(cfg)
    used_ids: set[int] = set()
    alias_to_name: dict[str, str] = {}
    node_sources: dict[str, str] = {}

    def alloc_name(comp_type: str, alias: str) -> str:
        idx = 1
        while idx in used_ids:
            idx += 1
        used_ids.add(idx)
        name = f"{comp_type}-{idx}"
        alias_to_name[alias] = name
        return name

    if blueprint.ensure_webapi:
        alloc_name("WebApi服务", "__webapi__")

    for node in blueprint.nodes:
        alloc_name(node.type, node.alias)
        src_proj = node.from_project or blueprint.default_from_project
        if not src_proj:
            templates = cat.get(node.type, {}).get("templates") or []
            if not templates:
                raise ValueError(f"找不到组件类型 {node.type} 的模板工程")
            ranked = sorted((bool(t.get("fallback", False)), t["project"]) for t in templates)
            src_proj = ranked[0][1]
        node_sources[node.alias] = src_proj
        for t_idx, tool in enumerate(node.tools):
            t_alias = tool.alias or f"{node.alias}.tool{t_idx}"
            alloc_name(tool.type, t_alias)

    wired_aliases = {_split_endpoint(e.source, "source")[0] for e in blueprint.edges if not e.points} | {
        _split_endpoint(e.target, "target")[0] for e in blueprint.edges if not e.points
    }
    layout_aliases = [n.alias for n in blueprint.nodes if n.canvas is not False or n.alias in wired_aliases]
    dag_edges: list[tuple[str, str]] = []
    wire_tuples: list[tuple[str, str, str, str]] = []
    for edge in blueprint.edges:
        sa, ss = _split_endpoint(edge.source, "source")
        da, ds = _split_endpoint(edge.target, "target")
        dag_edges.append((sa, da))
        if not edge.points:
            wire_tuples.append((sa, ss, da, ds))

    explicit_rects = {n.alias: n.rect for n in blueprint.nodes if n.rect}
    boxes = compute_canvas_layout(layout_aliases, dag_edges, explicit_rects=explicit_rects)
    auto_wires = route_orthogonal_wires(boxes, wire_tuples) if wire_tuples else []

    line_from_project = blueprint.default_from_project
    if not line_from_project:
        search_dirs = [cfg.project_dir]
        fb_dir = (cfg.bin_dir / "Project").resolve()
        if fb_dir.is_dir() and fb_dir != cfg.project_dir.resolve():
            search_dirs.append(fb_dir)
        for idx_dir, sdir in enumerate(search_dirs):
            if not sdir.is_dir():
                continue
            for p in sorted(sdir.glob("*.xml")):
                try:
                    if '<Component name="槽位连接线"' in xs.read_text(p):
                        line_from_project = str(p.resolve()) if idx_dir > 0 else p.stem
                        break
                except Exception:
                    continue
            if line_from_project:
                break

    components_plan = []
    tools_plan = []
    links_plan = []
    for node in blueprint.nodes:
        inst_name = alias_to_name[node.alias]
        rect = boxes[node.alias].rect_str() if node.alias in boxes else node.rect
        components_plan.append({
            "type": node.type,
            "as": inst_name,
            "from_project": node_sources[node.alias],
            "from_instance": node.from_instance,
            "canvas": node.canvas,
            "rect": rect,
            "props": dict(node.props),
        })
        for prop_name, link_src in node.links.items():
            src_comp, src_prop = _split_link_ref(link_src, inst_name, prop_name)
            resolved_src = alias_to_name.get(src_comp, src_comp)
            links_plan.append({"component": inst_name, "property": prop_name, "source": f"{resolved_src}.{src_prop}"})

        for t_idx, tool in enumerate(node.tools):
            t_alias = tool.alias or f"{node.alias}.tool{t_idx}"
            t_inst = alias_to_name[t_alias]
            t_src_proj = tool.from_project
            if not t_src_proj:
                t_templates = cat.get(tool.type, {}).get("templates") or []
                if t_templates:
                    same_proj = [t for t in t_templates if t["project"] == node_sources[node.alias]]
                    if same_proj:
                        t_src_proj = same_proj[0]["project"]
                    else:
                        ranked = sorted((bool(t.get("fallback", False)), t["project"]) for t in t_templates)
                        t_src_proj = ranked[0][1]
                else:
                    t_src_proj = node_sources[node.alias]
            tools_plan.append({
                "detector": inst_name,
                "type": tool.type,
                "as": t_inst,
                "from_project": t_src_proj,
                "from_instance": tool.from_instance,
                "props": dict(tool.props),
            })
            for prop_name, link_src in tool.links.items():
                src_comp, src_prop = _split_link_ref(link_src, t_inst, prop_name)
                resolved_src = alias_to_name.get(src_comp, src_comp)
                links_plan.append({"component": t_inst, "property": prop_name, "source": f"{resolved_src}.{src_prop}"})

    slots_plan: list[dict[str, Any]] = []
    added_slots: set[tuple[str, str]] = set()
    node_types = {n.alias: n.type for n in blueprint.nodes}
    for edge in blueprint.edges:
        da, ds = _split_endpoint(edge.target, "target")
        if node_types.get(da) == "检测结果综合" and ds.startswith("检测结果接收槽位") and ds != "检测结果接收槽位0":
            inst = alias_to_name.get(da, da)
            if (inst, ds) not in added_slots:
                added_slots.add((inst, ds))
                slots_plan.append({"component": inst, "from_slot": "检测结果接收槽位0", "as": ds})

    grouped_routes: dict[tuple[str, str, bool], list[tuple[str, str]]] = {}
    auto_iter = iter(auto_wires)
    for edge in blueprint.edges:
        sa, ss = _split_endpoint(edge.source, "source")
        da, ds = _split_endpoint(edge.target, "target")
        src_ep = f"{alias_to_name.get(sa, sa)}:{ss}"
        dst_ep = f"{alias_to_name.get(da, da)}:{ds}"
        pts = edge.points if edge.points is not None else next(auto_iter)
        grouped_routes.setdefault((src_ep, edge.slot_type, edge.create), []).append((dst_ep, pts))

    routes_plan = [
        {
            "source": src_ep,
            "targets": [t for t, _ in items],
            "create": create_flag,
            "line": True,
            "slot_type": slot_type,
            "points": [p for _, p in items],
            "from_project": line_from_project,
        }
        for (src_ep, slot_type, create_flag), items in grouped_routes.items()
    ]

    plan = {
        "create_blank": True,
        "ensure_webapi": blueprint.ensure_webapi,
        "webapi_port": blueprint.webapi_port,
        "components": components_plan,
        "slots": slots_plan,
        "tools": tools_plan,
        "links": links_plan,
        "routes": routes_plan,
    }
    return plan, alias_to_name


_EXPORT_SKIP_PROPS = frozenset({"区域位置", "用户注释", "图像处理对象列表"})


def _extract_links(own_xml: str) -> dict[str, str]:
    links: dict[str, str] = {}
    for m in re.finditer(r"<([^>\s/]+)(?:\s[^>]*)?>([\s\S]*?)</\1>", own_xml):
        prop_name, body = m.group(1), m.group(2)
        if prop_name in ("Val", "UILevel", "LinkAttr"):
            continue
        lm = re.search(r"<LinkAttr>([\s\S]*?)</LinkAttr>", body)
        if lm:
            links[prop_name] = xs.xml_unescape_text(lm.group(1)).strip()
    return links


def _filter_props(own_xml: str, *, full: bool) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, val in xs.props_of(own_xml):
        if key in _EXPORT_SKIP_PROPS:
            continue
        if not full and val in ("", "未描述", "false"):
            continue
        out[key] = val
    return out


def export_project_blueprint(cfg: RuntimeConfig, project: str, *, full: bool = False) -> dict[str, Any]:
    """Reverse-engineer an existing MVPlatform project XML into a declarative ProjectBlueprint dict."""
    path = cfg.resolve_project_file(project)
    text = xs.read_text(path)
    comps = xs.top_component_map(text)

    mgr = comps.get("组件管理器", "")
    canvas_set = set(xs.get_list(xs.own_text(mgr), "工程界面的组件")) if mgr else set()

    # Track factory component ownership and tool ownership
    tool_owners: set[str] = set()
    detector_tools: dict[str, list[str]] = {}
    for name, blk in comps.items():
        tools = xs.get_list(xs.own_text(blk), "图像处理对象列表")
        if tools:
            detector_tools[name] = tools
            tool_owners.update(tools)

    webapi_port = 8090
    has_webapi = False
    nodes: list[dict[str, Any]] = []
    wires_by_pair: dict[tuple[str, str], tuple[str, str | None]] = {}
    edges: list[dict[str, Any]] = []

    for name, blk in comps.items():
        if re.fullmatch(r"槽位连接线-\d+", name):
            own = xs.own_text(blk)
            src = xs.get_prop(own, "发送槽位")
            dst = xs.get_prop(own, "接收槽位")
            stype = xs.get_prop(own, "槽位类型") or "1"
            pts = xs.get_prop(own, "区域位置")
            if src and dst:
                wires_by_pair[(src, dst)] = (stype, pts)
            continue

    for name, blk in comps.items():
        own = xs.own_text(blk)
        if name == "组件管理器" or "<创建的组件" in own:
            continue
        if re.fullmatch(r"槽位连接线-\d+", name) or name in tool_owners:
            continue
        if re.fullmatch(r"WebApi服务-\d+", name):
            has_webapi = True
            raw_port = xs.get_prop(own, "服务端口号")
            if raw_port and raw_port.isdigit():
                webapi_port = int(raw_port)
            continue

        comp_type = name.rsplit("-", 1)[0] if "-" in name else name
        tool_entries: list[dict[str, Any]] = []
        for tname in detector_tools.get(name, []):
            tblk = comps.get(tname)
            if tblk is None:
                continue
            town = xs.own_text(tblk)
            ttype = tname.rsplit("-", 1)[0] if "-" in tname else tname
            t_entry: dict[str, Any] = {"alias": tname, "type": ttype}
            t_props = _filter_props(town, full=full)
            if t_props:
                t_entry["props"] = t_props
            t_links = _extract_links(town)
            if t_links:
                t_entry["links"] = t_links
            tool_entries.append(t_entry)

        rect = xs.get_prop(own, "区域位置")
        node_entry: dict[str, Any] = {
            "alias": name,
            "type": comp_type,
            "canvas": name in canvas_set,
        }
        if full and rect:
            node_entry["rect"] = rect
        n_props = _filter_props(own, full=full)
        if n_props:
            node_entry["props"] = n_props
        n_links = _extract_links(own)
        if n_links:
            node_entry["links"] = n_links
        if tool_entries:
            node_entry["tools"] = tool_entries
        nodes.append(node_entry)

        for slot_name, slot_blk in xs.child_blocks(blk):
            receivers = xs.get_list(xs.own_text(slot_blk), "接收槽位列表")
            src_ep = f"{name}:{slot_name}"
            for dst_ep in receivers:
                stype, pts = wires_by_pair.get((src_ep, dst_ep), ("1", None))
                edge_obj: dict[str, Any] = {"source": src_ep, "target": dst_ep, "slot_type": stype}
                if full and pts:
                    edge_obj["points"] = pts
                edges.append(edge_obj)

    return {
        "project": path.stem,
        "ensure_webapi": has_webapi,
        "webapi_port": webapi_port,
        "overwrite": False,
        "nodes": nodes,
        "edges": edges,
    }
