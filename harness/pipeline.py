"""Modular Harness pipeline stage configuration and unified prompt management."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Mapping

DEFAULT_ANALYZE_SYSTEM_PROMPT = (
    "你是工业视觉系统高级工程师。请阅读给定的 MVPlatform 工程结构、算子工具链、ROI 参数、"
    "LinkAttr 链接依赖、C 脚本与通讯输出配置，提炼出两份简洁、工程化、可人工审校改写的内容：\n"
    "1. requirements_text（AI 需求理解）：用通俗业务语言总结该视觉工程的检测目标、输入图像来源、判定合格标准与外部输出结果动作；禁止简单罗列组件编号。\n"
    "2. plan_notes（方案要点与约束）：列出核心算法策略、关键可调参数阈值及推荐范围、不可破坏的 LinkAttr 上游依赖，以及环境/通讯/WebApi 约束；禁止输出重复的槽位路由列表。"
)

DEFAULT_BLUEPRINT_PROMPT = (
    "You are designing an MVPlatform vision project blueprint (iteration {iteration}).\n"
    "Target project name: {project} (overwrite={overwrite}).\n"
    "User requirement:\n{goal}\n\n"
    "Design & Progressive-Disclosure Rules:\n"
    "- Use your VisionCLI tools (`vcli_skill` / `vcli_read`) to inspect algorithms, Com_dll schemas, and existing projects before guessing.\n"
    "- Available Level-2 skill topics: {topics}.\n"
    "- Never invent slot names, property names, or algorithm names; inspect exact schemas first.\n"
    "- Observability-by-design: keep `ensure_webapi=true` and prefer clean detector/aggregator/output nodes so QApp & `monitor_profile.json` can observe every stage cleanly.\n"
    "- Do NOT compute canvas pixel coordinates; the deterministic compiler auto-layouts nodes and orthogonal wires.\n"
    "- Multi-detector fusion (`检测结果综合`): edges targeting `<synth>:检测结果接收槽位1..N` are auto-expanded into new slots automatically."
)

DEFAULT_REPAIR_PROMPT = (
    "Previous iteration failed at stage [{stage}]: {error}\n"
    "Diagnostic details:\n{details}\n"
    "Please inspect the schemas/constraints via VisionCLI tools, repair component types, slot names, props, tools, or edges, and emit a fixed blueprint JSON."
)

DEFAULT_OPTIMIZER_PROMPT = (
    "You are optimizing MVPlatform algorithm parameters based on sample evaluations.\n"
    "Tunable attributes: {tunable}\n"
    "Current best evaluation: {best_eval}\n"
    "Previous trials: {trials}\n"
    "Return JSON with 'params' mapping qualified attribute names to improved candidate string values."
)

DEFAULT_PI_APPEND_PROMPT = (
    "始终以工程真实磁盘 XML 与 VisionCLI 只读检查结果为准；"
    "所有属性修改只提出经过验证的真实算子与参数范围，不编造不存在的槽位或属性。"
)

PROMPT_DEFINITIONS: list[dict[str, str]] = [
    {
        "key": "blueprint_system",
        "title": "1. 蓝图规划与搭建主提示词 (Loop Plan)",
        "usage": "驱动 Pi 生成 MVPlatform 工程结构蓝图 JSON 的核心系统指令。",
        "placeholders": "{iteration}, {project}, {overwrite}, {goal}, {topics}",
        "default": DEFAULT_BLUEPRINT_PROMPT,
    },
    {
        "key": "repair_feedback",
        "title": "2. 校验/对比/在线失败修复提示词 (Loop Repair)",
        "usage": "当静态校验、结构对比或在线评估失败后，把失败信息反馈给 Pi 修复蓝图。",
        "placeholders": "{stage}, {error}, {details}",
        "default": DEFAULT_REPAIR_PROMPT,
    },
    {
        "key": "optimizer_tune",
        "title": "3. 算子参数自适应试调提示词 (Optimizer)",
        "usage": "在参数优化模块中指导 Pi 基于历史试验结果推荐下一组候选阈值。",
        "placeholders": "{tunable}, {best_eval}, {trials}",
        "default": DEFAULT_OPTIMIZER_PROMPT,
    },
    {
        "key": "workspace_analyze",
        "title": "4. 工程需求理解与约束提炼提示词 (AI Analyze)",
        "usage": "在右侧「需求与改动」点击「AI 提炼理解与约束」时使用的系统提示词。",
        "placeholders": "（自动附带工程结构 JSON）",
        "default": DEFAULT_ANALYZE_SYSTEM_PROMPT,
    },
    {
        "key": "pi_append_system",
        "title": "5. Pi 运行时全局附加提示词 (--append-system-prompt)",
        "usage": "在 Pi 启动时统一追加的系统约束提示词。",
        "placeholders": "（全局生效）",
        "default": DEFAULT_PI_APPEND_PROMPT,
    },
]

DEFAULT_PIPELINE_STAGES: list[dict[str, Any]] = [
    {
        "id": "plan_build",
        "name": "方案规划与自动搭建",
        "description": "由 Pi 结合 Skills/MCP 生成蓝图，并经自动正交排版与静态严格校验生成 XML。",
        "enabled": True,
        "locked": True,
        "params": {"max_iterations": 3, "ensure_webapi": True},
    },
    {
        "id": "compare",
        "name": "基准结构对比",
        "description": "当指定参考工程时，比对生成工程与参考工程的节点、算子和槽位差异。",
        "enabled": True,
        "locked": False,
        "params": {"require_structural_match": False},
    },
    {
        "id": "verify_live",
        "name": "在线宿主采图与诊断",
        "description": "自动拉起 MVPlatform.exe，通过 WebApi 验证组件树并抓取样本运行结果。",
        "enabled": True,
        "locked": False,
        "params": {"window_mode": "minimized"},
    },
    {
        "id": "optimize",
        "name": "算子参数自适应优化",
        "description": "基于可调参数候选网格与 Pi 推理反复试验，寻找更高通过率的参数组合。",
        "enabled": True,
        "locked": False,
        "params": {"max_trials": 8},
    },
    {
        "id": "human_review",
        "name": "软约束人工复核",
        "description": "生成软约束报告与图像快照并暂停等待人工拍板；停用时自动进入固化。",
        "enabled": True,
        "locked": False,
        "params": {"auto_approve": False},
    },
    {
        "id": "deploy_share",
        "name": "固化部署、监控与共享打包",
        "description": "固化写入工程 XML，生成 QApp 监控绑定与 PROJECT_BRIEF 共享包。",
        "enabled": True,
        "locked": False,
        "params": {"export_share": True},
    },
]


def _pipeline_path(state_dir: Path) -> Path:
    return Path(state_dir) / "harness_pipeline.json"


def _prompts_path(state_dir: Path) -> Path:
    return Path(state_dir) / "harness_prompts.json"


def default_pipeline_stages() -> list[dict[str, Any]]:
    return copy.deepcopy(DEFAULT_PIPELINE_STAGES)


def load_pipeline_config(state_dir: Path) -> list[dict[str, Any]]:
    path = _pipeline_path(state_dir)
    defaults = {s["id"]: copy.deepcopy(s) for s in DEFAULT_PIPELINE_STAGES}
    if not path.is_file():
        return default_pipeline_stages()
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(saved, list):
            return default_pipeline_stages()
        result: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in saved:
            if not isinstance(item, Mapping):
                continue
            sid = str(item.get("id") or "")
            if sid not in defaults or sid in seen:
                continue
            seen.add(sid)
            merged = copy.deepcopy(defaults[sid])
            if not merged.get("locked"):
                merged["enabled"] = bool(item.get("enabled", merged["enabled"]))
            if isinstance(item.get("params"), Mapping):
                merged["params"] = {**merged["params"], **dict(item["params"])}
            result.append(merged)
        for sid, base in defaults.items():
            if sid not in seen:
                result.append(copy.deepcopy(base))
        return result
    except Exception:
        return default_pipeline_stages()


def save_pipeline_config(
    state_dir: Path,
    stages: list[Mapping[str, Any]] | None = None,
    *,
    reset: bool = False,
) -> list[dict[str, Any]]:
    path = _pipeline_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    if reset or stages is None:
        clean = default_pipeline_stages()
        path.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
        return clean

    defaults = {s["id"]: copy.deepcopy(s) for s in DEFAULT_PIPELINE_STAGES}
    clean: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in stages:
        if not isinstance(item, Mapping):
            continue
        sid = str(item.get("id") or "")
        if sid not in defaults or sid in seen:
            continue
        seen.add(sid)
        merged = copy.deepcopy(defaults[sid])
        merged["enabled"] = True if merged.get("locked") else bool(item.get("enabled", True))
        if isinstance(item.get("params"), Mapping):
            merged["params"] = {**merged["params"], **dict(item["params"])}
        clean.append(merged)
    for sid, base in defaults.items():
        if sid not in seen:
            clean.append(copy.deepcopy(base))
    path.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
    return clean


def default_prompts_map() -> dict[str, str]:
    return {item["key"]: item["default"] for item in PROMPT_DEFINITIONS}


def load_harness_prompts(state_dir: Path) -> dict[str, str]:
    base = default_prompts_map()
    path = _prompts_path(state_dir)
    if not path.is_file():
        return base
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(saved, Mapping):
            for k in list(base.keys()):
                if k in saved and isinstance(saved[k], str) and saved[k].strip():
                    base[k] = saved[k]
    except Exception:
        pass
    return base


def save_harness_prompts(
    state_dir: Path,
    updates: Mapping[str, Any] | None = None,
    *,
    reset: bool = False,
) -> dict[str, str]:
    path = _prompts_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    if reset or updates is None:
        base = default_prompts_map()
        path.write_text(json.dumps(base, ensure_ascii=False, indent=2), encoding="utf-8")
        return base

    cur = load_harness_prompts(state_dir)
    defaults = default_prompts_map()
    for k in defaults:
        if k in updates and updates[k] is not None:
            val = str(updates[k]).strip()
            cur[k] = val if val else defaults[k]
    path.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
    return cur


def prompt_catalog(state_dir: Path) -> list[dict[str, Any]]:
    cur = load_harness_prompts(state_dir)
    out: list[dict[str, Any]] = []
    for item in PROMPT_DEFINITIONS:
        out.append({
            **item,
            "value": cur.get(item["key"], item["default"]),
        })
    return out


class _SafeFormatDict(dict):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def format_prompt_template(template: str, **kwargs: Any) -> str:
    return template.format_map(_SafeFormatDict(kwargs))
