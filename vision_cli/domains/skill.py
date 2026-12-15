"""Progressive-disclosure Skills and live capability context for Agents."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .. import catalog
from .. import command_registry
from ..config import ASSET_ROOT, RuntimeConfig
from ..envelope import CommandResult
from ..errors import UsageError
from .. import xml_store as xs
from . import algo as algo_dom
from . import host as host_dom

SKILL_ROOT = ASSET_ROOT / "skills" / "vcli"
TOPICS_DIR = SKILL_ROOT / "topics"


def skill_list(
    cfg: RuntimeConfig,
    *,
    compact: bool = False,
    commands: bool = False,
    domain: str | None = None,
    mutating: bool | None = None,
    capability: str | None = None,
    effect_tier: str | None = None,
) -> CommandResult:
    index_path = SKILL_ROOT / "SKILL.md"
    topics = sorted(p.stem for p in TOPICS_DIR.glob("*.md")) if TOPICS_DIR.is_dir() else []
    # Any explicit filter implies capability discovery so filters are never silently ignored.
    include_capabilities = commands or any(
        value is not None for value in (domain, mutating, capability, effect_tier)
    )
    capability_data = None
    if include_capabilities:
        try:
            capability_data = command_registry.list_capabilities(
                domain=domain, mutating=mutating, capability=capability,
                effect_tier=effect_tier,
            )
        except ValueError as exc:
            raise UsageError(str(exc)) from exc
    if compact:
        data: dict[str, Any] = {
            "skill_root": str(SKILL_ROOT),
            "topics": topics,
            "hint": "使用 `skill show <topic> --json` 按需加载详情，避免一次拉取全量 Markdown。",
        }
        if capability_data is not None:
            data["command_capabilities"] = capability_data
        return CommandResult(data=data, text=f"可用 Topics ({len(topics)}): {', '.join(topics)}")
    index_text = index_path.read_text(encoding="utf-8") if index_path.is_file() else ""
    data = {
        "skill_root": str(SKILL_ROOT),
        "topics": topics,
        "index_markdown": index_text,
    }
    if capability_data is not None:
        data["command_capabilities"] = capability_data
    text = f"可用 Progressive Topics ({len(topics)}): {', '.join(topics)}\n\n{index_text}"
    return CommandResult(data=data, text=text)


def skill_show(cfg: RuntimeConfig, topic: str) -> CommandResult:
    clean = topic.strip().removesuffix(".md")
    if not clean or "/" in clean or "\\" in clean or ".." in clean:
        raise UsageError(f"非法 topic 名称: {topic}")
    target = TOPICS_DIR / f"{clean}.md"
    if not target.is_file():
        available = sorted(p.stem for p in TOPICS_DIR.glob("*.md")) if TOPICS_DIR.is_dir() else []
        raise UsageError(f"Skill topic 不存在: {clean}（可选: {', '.join(available)}）")
    content = target.read_text(encoding="utf-8")
    return CommandResult(data={"topic": clean, "path": str(target), "markdown": content}, text=content)


def skill_context(
    cfg: RuntimeConfig, *, project: str | None = None, compact: bool = False
) -> CommandResult:
    """Dynamically disclose current ready algorithms, host status, and optional project structure."""
    algos = algo_dom.algo_list(cfg, include_all=False).data["algorithms"]
    ready_algos = [
        {
            "name": a["name"],
            "category": a["category"],
            "library_dlls": a.get("library_dlls", []),
            "template_project": a["template"]["project"] if a.get("template") else None,
        }
        for a in algos
        if a["status"] == "ready"
    ]
    library_algos = [
        {
            "name": a["name"],
            "category": a["category"],
            "status": a["status"],
            "library_dlls": a.get("library_dlls", []),
            "has_ui_schema": bool(a.get("has_ui_schema")),
        }
        for a in algos
        if a.get("library_dlls")
    ]
    all_ready_flow = [
        {
            "name": r["name"],
            "library_dlls": r.get("library_dlls", []),
            "template_project": r["template"]["project"] if r.get("template") else None,
        }
        for r in catalog.list_types(cfg, include_internal=False)
        if r["status"] == "ready" and r["name"] not in {a["name"] for a in ready_algos}
    ]
    host_st = host_dom.host_status(cfg).data

    proj_summary: dict[str, Any] | None = None
    if project:
        p = cfg.resolve_project_file(project)
        text = xs.read_text(p)
        comps = xs.top_component_map(text)
        proj_summary = {
            "name": p.stem,
            "libraries": xs.get_list(comps.get("组件管理器", ""), "已使用的库文件"),
            "canvas": xs.get_list(comps.get("组件管理器", ""), "工程界面的组件"),
            "instances": {
                n: {
                    "tools": xs.get_list(xs.own_text(b), "图像处理对象列表"),
                    "slots": [sn for sn, _ in xs.child_blocks(b)],
                }
                for n, b in comps.items()
                if n != "组件管理器" and "<创建的组件" not in xs.own_text(b) and not n.startswith("槽位连接线-")
            },
        }

    if compact:
        ready_by_cat: dict[str, list[str]] = {}
        for a in ready_algos:
            ready_by_cat.setdefault(a["category"], []).append(a["name"])
        lib_counts_by_cat: dict[str, int] = {}
        for a in library_algos:
            lib_counts_by_cat[a["category"]] = lib_counts_by_cat.get(a["category"], 0) + 1
        data: dict[str, Any] = {
            "compact": True,
            "host": {"running": host_st["running"], "pids": host_st["pids"], "ports": host_st["listening_ports"]},
            "ready_algorithm_count": len(ready_algos),
            "ready_algorithms_by_category": ready_by_cat,
            "library_algorithm_count": len(library_algos),
            "library_counts_by_category": lib_counts_by_cat,
            "ready_flow_components": [r["name"] for r in all_ready_flow],
            "project": proj_summary,
            "hint": "用 algo list --category <cat> --compact / algo info <Type> --compact 按需展开算法详情",
        }
    else:
        data = {
            "host": host_st,
            "ready_algorithms": ready_algos,
            "library_algorithms": library_algos,
            "ready_flow_components": all_ready_flow,
            "project": proj_summary,
        }
    text = (
        f"Host running={host_st['running']}, ready_algorithms={len(ready_algos)}, "
        f"ready_flow={len(all_ready_flow)}"
    )
    return CommandResult(data=data, text=text)
