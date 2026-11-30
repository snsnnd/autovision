"""Built-in MVPlatform vision algorithms discovery, schema inspection, and attachment."""

from __future__ import annotations

import re
from typing import Any

from .. import catalog
from ..config import RuntimeConfig
from ..envelope import CommandResult
from ..errors import RuntimeFailure, UsageError
from .. import host_client as hc
from .. import xml_store as xs

_CATEGORY_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("locate", ("匹配", "直线", "圆查找", "多点园", "椭圆", "交点", "定位", "标定", "刚体", "位姿", "补偿")),
    ("measure", ("测量", "距离", "卡尺", "统计", "跨线计数")),
    ("inspect", ("缺陷", "雾斑", "斑点", "识别", "OCR", "二维码", "一维码", "条码", "模糊查找")),
    ("preprocess", ("预处理", "翻转", "旋转", "裁剪", "剪裁", "缩放", "拼合", "累积", "位面", "查找表", "畸变", "深度图32转8")),
    ("script", ("脚本", "ACP", "关联检测", "文字显示")),
]


def _categorize(name: str, kind: str) -> str:
    if kind == "script":
        return "script"
    for cat, keywords in _CATEGORY_RULES:
        if any(kw in name for kw in keywords):
            return cat
    return "flow"


def algo_list(
    cfg: RuntimeConfig,
    *,
    category: str | None = None,
    lib_filter: str | None = None,
    ready_only: bool = False,
    include_all: bool = False,
) -> CommandResult:
    rows = catalog.list_types(cfg, include_internal=False, lib_filter=lib_filter)
    enriched: list[dict[str, Any]] = []
    for row in rows:
        cat = _categorize(row["name"], row["kind"])
        if not include_all and cat == "flow":
            continue
        if category and cat != category:
            continue
        if ready_only and row["status"] != "ready":
            continue
        item = dict(row)
        item["category"] = cat
        enriched.append(item)

    lines = [
        f"{r['name']:24s} [{r['category']:10s}] {r['status']:16s} "
        f"dlls={','.join(r.get('library_dlls') or []) or '-'} "
        f"tpl={r['template']['project'] if r.get('template') else '-'}"
        for r in enriched
    ]
    return CommandResult(
        data={"count": len(enriched), "algorithms": enriched},
        text="\n".join(lines) or "(无匹配算法)",
    )


def algo_info(
    cfg: RuntimeConfig,
    algo_type: str,
    *,
    live: bool = False,
    url: str | None = None,
) -> CommandResult:
    info = catalog.show_type(cfg, algo_type)
    info["category"] = _categorize(info["name"], info["kind"])

    # Extract sample <LinkAttr> hints from the best template instance if available
    templates = info.get("templates") or []
    sample_links: dict[str, str] = {}
    sample_props: list[dict[str, str]] = []
    if templates:
        tpl_proj = templates[0]["project"]
        tpl_inst = templates[0]["instance"]
        try:
            comps = xs.top_component_map(xs.read_text(cfg.resolve_project_file(tpl_proj)))
            blk = comps.get(tpl_inst, "")
            own = xs.own_text(blk)
            sample_props = [{"name": k, "default": v} for k, v in xs.props_of(own)]
            for pm in re.finditer(r"<([^\s/>]+)(?:\s[^>]*)?>[\s\S]*?<LinkAttr>([\s\S]*?)</LinkAttr>[\s\S]*?</\1>", own):
                sample_links[pm.group(1)] = pm.group(2).strip()
        except Exception:
            pass

    info["sample_props"] = sample_props
    info["sample_links"] = sample_links

    if live:
        try:
            base = hc.discover_base(cfg.exe_path, url=url, timeout=1.0)
            names = hc.get_components(base)
            match = next(
                (n for n in names if n == algo_type or ((m := xs.INST_RE.match(n)) and m.group(1) == algo_type)),
                None,
            )
            if match:
                rt = hc.get_component_info(base, match)
                info["live_schema"] = {"instance": match, "attributes": rt["attributes"]}
        except RuntimeFailure as exc:
            info["live_schema_error"] = str(exc)

    lines = [
        f"算法: {info['name']} ({info['category']}) library_dlls={info.get('library_dlls')}",
        f"模板: {templates[:3]}",
    ]
    ui_schema = info.get("ui_schema") or {}
    if ui_schema:
        lines.append(
            f"UI Schema: inputs={len(ui_schema.get('inputs', []))} "
            f"links={ui_schema.get('links', [])} outputs={ui_schema.get('outputs', [])}"
        )
    lines.extend(f"  {p['name']:24s} = {p['default']}" for p in sample_props[:20])
    if len(sample_props) > 20:
        lines.append(f"  ... 共 {len(sample_props)} 个属性")
    return CommandResult(data=info, text="\n".join(lines))


def algo_add(
    cfg: RuntimeConfig,
    project: str,
    detector: str,
    algo_type: str,
    *,
    as_name: str | None = None,
    from_project: str | None = None,
    from_instance: str | None = None,
    params: list[str] | None = None,
    links: list[str] | None = None,
    apply: bool = False,
) -> CommandResult:
    """Attach a built-in MVP algorithm tool to a detector and configure params/links in one transaction."""
    doc = xs.ProjectDocument.open(cfg.resolve_project_file(project))
    if not from_project:
        info = catalog.show_type(cfg, algo_type)
        templates = info.get("templates") or []
        if templates:
            from_project = templates[0]["project"]
            from_instance = from_instance or templates[0]["instance"]

    src_text = xs.read_text(cfg.resolve_project_file(from_project)) if from_project else None
    added = doc.add_tool(
        detector,
        algo_type,
        as_name=as_name,
        from_text=src_text,
        from_instance=from_instance,
    )
    for raw in params or []:
        if "=" not in raw:
            raise UsageError(f"--param 格式应为 属性=值，收到: {raw}")
        k, v = raw.split("=", 1)
        doc.set_component_prop(added, k.strip(), v)
    for raw in links or []:
        if "=" not in raw:
            raise UsageError(f"--link 格式应为 属性=源组件.源属性，收到: {raw}")
        k, src = raw.split("=", 1)
        doc.set_link(added, k.strip(), src.strip())

    outcome = doc.commit(apply=apply, backup_root=cfg.backup_dir, strict=True)
    outcome["added"] = added
    return CommandResult(data=outcome, text="\n".join(outcome["actions"]))
