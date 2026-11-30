"""Engineering-grade Project Brief & portable Project Share Bundle generator."""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any, Mapping

from vision_cli.config import RuntimeConfig
from vision_cli import xml_store as xs

from .observability import analyze_project_observability, write_monitoring_files


def _extract_links(own_xml: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for prop_name, _ in xs.props_of(own_xml):
        m = re.search(
            rf"<{re.escape(prop_name)}\b[^>]*>[\s\S]*?<LinkAttr>([\s\S]*?)</LinkAttr>",
            own_xml,
        )
        if m and m.group(1).strip():
            out.append((prop_name, m.group(1).strip()))
    return out


def _extract_routes(comps: Mapping[str, str]) -> list[tuple[str, str, list[str]]]:
    routes: list[tuple[str, str, list[str]]] = []
    for cname, blk in comps.items():
        if cname == "组件管理器" or cname.startswith("槽位连接线-") or "<创建的组件" in xs.own_text(blk):
            continue
        for slot_name, slot_blk in xs.child_blocks(blk):
            recvs = xs.get_list(xs.own_text(slot_blk), "接收槽位列表")
            if recvs:
                routes.append((cname, slot_name, recvs))
    return routes


def build_project_brief_markdown(
    cfg: RuntimeConfig,
    project: str,
    *,
    goal: str = "",
    blueprint: Mapping[str, Any] | None = None,
    advisory_report: Mapping[str, Any] | None = None,
    review_status: str = "pending_human_review",
    obs_plan: Mapping[str, Any] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Synthesize a concise, engineering-first PROJECT_BRIEF.md and environment manifest."""
    proj_path = cfg.resolve_project_file(project)
    text = xs.read_text(proj_path)
    comps = xs.top_component_map(text)
    mgr = comps.get("组件管理器", "")
    libs = xs.get_list(mgr, "已使用的库文件") if mgr else []
    canvas = xs.get_list(mgr, "工程界面的组件") if mgr else []

    obs = dict(obs_plan) if obs_plan is not None else analyze_project_observability(cfg, project)
    routes = _extract_routes(comps)

    env_bindings: list[dict[str, str]] = []
    detectors_md: list[str] = []
    special_notes: list[str] = []

    for name, blk in comps.items():
        if name == "组件管理器" or name.startswith("槽位连接线-"):
            continue
        own = xs.own_text(blk)
        if "<创建的组件" in own:
            continue
        props = dict(xs.props_of(own))
        for env_key in ("图像文件夹路径", "串口号", "端口", "本地端口", "服务端IP", "目标IP", "组件描述文件", "源码文件"):
            if env_key in props and props[env_key]:
                env_bindings.append({"component": name, "property": env_key, "value": props[env_key]})

        if "<图像处理对象列表" in own:
            tools = xs.get_list(own, "图像处理对象列表")
            tool_lines = []
            for t in tools:
                t_own = xs.own_text(comps.get(t, ""))
                t_props = dict(xs.props_of(t_own))
                links = _extract_links(t_own)
                key_kv = [
                    f"{k}={v}"
                    for k, v in t_props.items()
                    if k in ("区域位置", "图像源", "合格分数", "中心均值", "均值范围", "最小边缘强度", "边缘平滑强度")
                ]
                link_txt = "; ".join(f"{pk} <- {ps}" for pk, ps in links)
                if links:
                    special_notes.append(f"`{t}` 依赖上游链接：{link_txt}，调参或替换上游组件时需保留对应属性。")
                tool_lines.append(
                    f"  - `{t}`: {', '.join(key_kv) or '(默认参数)'}"
                    + (f" | LinkAttr: {link_txt}" if link_txt else "")
                )
            detectors_md.append(f"- **`{name}`**（{len(tools)} 个算法工具）\n" + ("\n".join(tool_lines) if tool_lines else "  - （透传/无工具）"))

        if name.startswith("检测结果综合-") and props.get("输入槽位个数"):
            special_notes.append(
                f"`{name}` 配置 `输入槽位个数={props['输入槽位个数']}`、`等待所有输入={props.get('等待所有输入', 'true')}`，"
                "新增或删减检测器连线时须同步增减接收槽位与计数。"
            )

    if any(b["property"] == "图像文件夹路径" for b in env_bindings):
        special_notes.append("虚拟相机图像目录为本机路径，跨机器复用共享包时需按 `share_manifest.json` 更新。")
    if not any("WebApi" in lib for lib in libs):
        special_notes.append("工程未启用 `WebApi` 库，运行时在线监控需先附加 `WebApi服务`。")

    # Mermaid flowchart
    mermaid_lines = ["```mermaid", "flowchart LR"]
    edge_id = 0
    for src_comp, src_slot, recvs in routes:
        for recv in recvs:
            dst_comp, dst_slot = recv.split(":", 1) if ":" in recv else (recv, "")
            edge_id += 1
            s_node = re.sub(r"[^0-9A-Za-z_\u4e00-\u9fff]", "_", src_comp)
            d_node = re.sub(r"[^0-9A-Za-z_\u4e00-\u9fff]", "_", dst_comp)
            mermaid_lines.append(f'    {s_node}["{src_comp}"] -->|"{src_slot} -> {dst_slot}"| {d_node}["{dst_comp}"]')
    if edge_id == 0:
        mermaid_lines.append(f'    P["{proj_path.stem} (暂无连线)"]')
    mermaid_lines.append("```")

    lines = [
        f"# 工程交付与共享简报：{proj_path.stem}",
        "",
        "## 1. 工程定位与总览",
        f"- **工程名**：`{proj_path.stem}`",
        f"- **复核状态**：`{review_status}`",
        f"- **使用组件库**：`{', '.join(libs) or '(无)'}`",
        f"- **画布组件（{len(canvas)}）**：`{', '.join(canvas) or '(无)'}`",
    ]
    if goal:
        lines.append(f"- **业务需求目标**：{goal.strip()}")
    if blueprint and blueprint.get("rationale"):
        lines.append(f"- **搭建思路**：{blueprint['rationale']}")

    lines.extend([
        "",
        "## 2. 系统数据流拓扑",
        *mermaid_lines,
        "",
        "## 3. 检测器算法链与关键参数",
        *(detectors_md or ["- （当前工程无图像检测器工具链）"]),
        "",
        "## 4. 关键注意点与跨环境依赖",
        *([f"- {n}" for n in special_notes] or ["- （无额外特殊约束）"]),
    ])
    if env_bindings:
        lines.append("")
        lines.append("| 组件 | 环境依赖属性 | 当前值 |")
        lines.append("|---|---|---|")
        for b in env_bindings:
            lines.append(f"| `{b['component']}` | `{b['property']}` | `{b['value']}` |")

    lines.extend([
        "",
        "## 5. MVP / QApp 监控观测与故障排查",
        f"- **心跳监控属性**：`{obs['monitor_profile'].get('heartbeat_attr') or '(待定)'}`",
        f"- **快速诊断命令**：`python -m vision_cli diagnose {proj_path.stem} --live`",
        "- **QApp 主界面推荐观测绑定（`输出显示_推荐.txt`）**：",
        *([f"  - `{line}`" for line in (obs["qapp_bindings"].get("output_display_lines") or [])[:12]] or ["  - （暂无输出属性绑定）"]),
        "",
        "| 环节 | 典型故障现象 | 排查对象 | 处置建议 |",
        "|---|---|---|---|",
    ])
    for r in obs.get("triage_rules", []):
        targets = ", ".join(r.get("check_targets") or []) or "-"
        lines.append(f"| {r['stage']} | {r['symptom']} | `{targets}` | {r['next_action']} |")

    if advisory_report:
        lines.extend([
            "",
            "## 6. 软约束诊断参考（供人工拍板）",
            f"- **评估模式**：`{advisory_report.get('mode')}` | **样本通过率**：`{advisory_report.get('pass_rate')}`（参考阈值 `{advisory_report.get('min_pass_rate_hint')}`）",
            f"- **推荐参数**：`{json.dumps(advisory_report.get('recommended_params') or {}, ensure_ascii=False)}`",
        ])
        for w in advisory_report.get("warnings") or []:
            lines.append(f"- **提示**：{w}")

    manifest = {
        "project": proj_path.stem,
        "review_status": review_status,
        "libraries": libs,
        "canvas": canvas,
        "routes": [{"source": f"{s}:{sl}", "targets": t} for s, sl, t in routes],
        "environment_bindings": env_bindings,
        "heartbeat_attr": obs["monitor_profile"].get("heartbeat_attr"),
    }
    return "\n".join(lines) + "\n", manifest


def export_project_share_bundle(
    cfg: RuntimeConfig,
    project: str,
    out_dir: str | Path,
    *,
    goal: str = "",
    blueprint: Mapping[str, Any] | None = None,
    advisory_report: Mapping[str, Any] | None = None,
    review_status: str = "pending_human_review",
) -> dict[str, Any]:
    """Export a clean, portable project share bundle (XML + aux + monitoring + PROJECT_BRIEF.md)."""
    proj_path = cfg.resolve_project_file(project)
    if not proj_path.is_file():
        raise FileNotFoundError(f"工程文件不存在: {proj_path}")

    dest = Path(out_dir).resolve()
    dest.mkdir(parents=True, exist_ok=True)

    # 1. Copy XML + auxiliary folder if present
    copied_xml = dest / proj_path.name
    shutil.copy2(proj_path, copied_xml)

    aux_src = proj_path.parent / proj_path.stem
    copied_aux: list[str] = []
    if aux_src.is_dir():
        aux_dst = dest / proj_path.stem
        shutil.copytree(aux_src, aux_dst, dirs_exist_ok=True)
        copied_aux = [str(p.relative_to(dest)) for p in sorted(aux_dst.rglob("*")) if p.is_file()]

    # 2. Generate monitoring artifacts
    obs_plan = analyze_project_observability(cfg, project)
    mon_files = write_monitoring_files(obs_plan, dest)

    # 3. Generate PROJECT_BRIEF.md + share_manifest.json
    brief_md, manifest = build_project_brief_markdown(
        cfg,
        project,
        goal=goal,
        blueprint=blueprint,
        advisory_report=advisory_report,
        review_status=review_status,
        obs_plan=obs_plan,
    )
    brief_path = dest / "PROJECT_BRIEF.md"
    brief_path.write_text(brief_md, encoding="utf-8")

    manifest["xml_file"] = proj_path.name
    manifest["auxiliary_files"] = copied_aux
    manifest["monitoring_files"] = {k: Path(v).name for k, v in mon_files.items()}
    manifest_path = dest / "share_manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    return {
        "ok": True,
        "project": proj_path.stem,
        "share_dir": str(dest),
        "brief_path": str(brief_path),
        "manifest_path": str(manifest_path),
        "monitoring_files": mon_files,
        "xml_file": str(copied_xml),
        "auxiliary_count": len(copied_aux),
    }


def import_shared_project(
    share_dir: str | Path,
    cfg: RuntimeConfig,
    *,
    target_name: str | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Import a shared project bundle into cfg.project_dir cleanly."""
    src = Path(share_dir).resolve()
    manifest_path = src / "share_manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"共享包缺少 share_manifest.json: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    src_xml = src / manifest["xml_file"]
    if not src_xml.is_file():
        raise FileNotFoundError(f"共享包缺少工程 XML: {src_xml}")

    dest_stem = target_name or manifest["project"]
    dest_xml = cfg.resolve_project_file(dest_stem)
    if dest_xml.exists() and not overwrite:
        raise FileExistsError(f"目标工程已存在且 overwrite=False: {dest_xml}")
    dest_xml.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src_xml, dest_xml)

    src_aux = src / manifest["project"]
    if src_aux.is_dir():
        dest_aux = dest_xml.parent / dest_stem
        shutil.copytree(src_aux, dest_aux, dirs_exist_ok=True)

    return {
        "ok": True,
        "project": dest_stem,
        "xml_path": str(dest_xml),
        "environment_bindings_to_review": manifest.get("environment_bindings", []),
    }
