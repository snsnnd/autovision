"""Built-in MVPlatform vision algorithms discovery, schema inspection, and attachment."""

from __future__ import annotations

import ast
import math
import re
import shutil
import statistics
import tempfile
import time
from typing import Any

from .. import catalog
from ..config import RuntimeConfig
from ..envelope import CommandResult
from ..errors import RuntimeFailure, UsageError, ValidationError
from .. import host_client as hc
from .. import xml_store as xs

def _categorize(name: str, kind: str) -> str:
    return catalog.categorize_type(name, kind)


def algo_list(
    cfg: RuntimeConfig,
    *,
    category: str | None = None,
    lib_filter: str | None = None,
    ready_only: bool = False,
    include_all: bool = False,
    search: str | None = None,
    compact: bool = False,
    names_only: bool = False,
) -> CommandResult:
    rows = catalog.list_types(
        cfg,
        include_internal=False,
        lib_filter=lib_filter,
        category=category,
        search=search,
    )
    enriched: list[dict[str, Any]] = []
    for row in rows:
        cat = row.get("category") or _categorize(row["name"], row["kind"])
        if not include_all and not category and cat not in catalog.VISION_ALGO_CATEGORIES:
            continue
        if ready_only and row["status"] != "ready":
            continue
        if compact or names_only:
            item = catalog.compact_type_row(row)
        else:
            item = dict(row)
            item["category"] = cat
        enriched.append(item)

    if names_only:
        names = [r["name"] for r in enriched]
        return CommandResult(data={"count": len(names), "names": names}, text="\n".join(names) or "(无匹配算法)")

    lines = [
        f"{r['name']:24s} [{r['category']:10s}] {r['status']:16s} "
        f"dlls={','.join(r.get('library_dlls') or []) or '-'} "
        f"tpl={r.get('template_project') or (r['template']['project'] if r.get('template') else '-')}"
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
    with_doc: bool = False,
    compact: bool = False,
    native_schema: bool = False,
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
            comps = xs.top_component_map(xs.read_text(cfg.resolve_template_project_file(tpl_proj)))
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

    if native_schema:
        from .. import native_client as nc

        try:
            probe = nc.probe_schema(cfg, algo_type)
            info["native_schema"] = probe
            try:
                catalog.save_native_schema_cache_entry(cfg, algo_type, probe)
            except Exception:
                pass
        except RuntimeFailure as exc:
            info["native_schema_error"] = str(exc)

    dlls = info.get("library_dlls") or []
    dlls_present = bool(dlls) and all(catalog.com_dll_exists(cfg.com_dll_dir, d) for d in dlls)
    has_ui_or_live = bool(info.get("ui_schema") or info.get("live_schema") or info.get("cached_native_schema"))
    schema_static_available = bool(dlls_present and has_ui_or_live)
    runtime_schema = info.get("native_schema") or info.get("live_schema")
    # Static DLL strings, .ui files, and cached native schemas are hints, not live runtime schemas.
    schema_verified = bool(runtime_schema)
    if runtime_schema:
        schema_source = "native_runtime"
    elif info.get("cached_native_schema"):
        schema_source = "native_schema_cache"
    elif info.get("ui_schema"):
        schema_source = "ui_schema"
    elif dlls_present:
        schema_source = "static_dll"
    else:
        schema_source = "project_xml" if info.get("templates") else "none"
    info["schema_verified"] = schema_verified
    info["verified"] = schema_verified
    info["schema_static_available"] = schema_static_available
    info["schema_source"] = schema_source
    info["property_validation"] = (
        "native_runtime" if schema_verified else ("static_evidence" if schema_static_available else "syntactic_only")
    )
    if not schema_verified:
        info["warning"] = (
            "属性来源为静态证据（DLL/.ui/XML），未经 native runtime Schema 校验；"
            "可运行 `algo info <type> --native-schema` 用真实内核探测"
            if schema_static_available
            else "模板属性仅按 XML 语法呈现，未经厂商 Schema 校验"
        )

    lines = [
        f"算法: {info['name']} ({info['category']}) library_dlls={info.get('library_dlls')} schema_verified={schema_verified}",
        f"模板: {templates[:3]}",
    ]
    if with_doc:
        try:
            from . import doc as doc_dom

            ds = doc_dom.doc_search(cfg, info["name"], source="chm", limit=1)
            hits = ds.data.get("matches") or []
            if hits:
                dshow = doc_dom.doc_show(cfg, hits[0]["title"], source="chm", max_chars=2400)
                info["chm_doc"] = {
                    "title": dshow.data.get("title"),
                    "text": dshow.data.get("text"),
                    "truncated": bool(dshow.data.get("truncated")),
                }
        except Exception:
            pass
    if info.get("warning"):
        lines.append(f"WARN: {info['warning']}")
    ui_schema = info.get("ui_schema") or {}
    if ui_schema:
        lines.append(
            f"UI Schema: inputs={len(ui_schema.get('inputs', []))} "
            f"links={ui_schema.get('links', [])} outputs={ui_schema.get('outputs', [])}"
        )
    if compact:
        compact_data: dict[str, Any] = catalog.compact_type_detail(info)
        compact_data["schema_verified"] = schema_verified
        compact_data["verified"] = info["verified"]
        compact_data["schema_static_available"] = info["schema_static_available"]
        compact_data["schema_source"] = info["schema_source"]
        compact_data["property_validation"] = info["property_validation"]
        compact_data["sample_links"] = sample_links
        if info.get("warning"):
            compact_data["warning"] = info["warning"]
        if "live_schema" in info:
            compact_data["live_schema"] = info["live_schema"]
        if "live_schema_error" in info:
            compact_data["live_schema_error"] = info["live_schema_error"]
        if "native_schema" in info:
            compact_data["native_schema"] = info["native_schema"]
        if "native_schema_error" in info:
            compact_data["native_schema_error"] = info["native_schema_error"]
        if "chm_doc" in info:
            compact_data["chm_doc"] = info["chm_doc"]
        return CommandResult(data=compact_data, text="\n".join(lines[:4]))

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

    src_text = xs.read_text(cfg.resolve_template_project_file(from_project)) if from_project else None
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
    info = catalog.show_type(cfg, algo_type)
    dlls = info.get("library_dlls") or []
    dlls_present = bool(dlls) and all(catalog.com_dll_exists(cfg.com_dll_dir, d) for d in dlls)
    outcome["added"] = added
    # Writing into project XML cannot prove the vendor runtime schema.
    outcome["schema_verified"] = False
    outcome["schema_static_available"] = bool(dlls_present and info.get("ui_schema"))
    outcome["property_validation"] = "static_evidence" if outcome["schema_static_available"] else "syntactic_only"
    if not outcome["schema_static_available"]:
        outcome["warning"] = "未找到对应算法 DLL 或 UI Schema，属性仅完成 XML 语法校验"
    else:
        outcome["warning"] = "属性按静态 DLL/.ui 证据写入 XML，未经 native runtime Schema 校验"
    return CommandResult(data=outcome, text="\n".join(outcome["actions"]))


def algo_template_inspect(
    cfg: RuntimeConfig,
    mem_path: str,
    *,
    export_image: str | None = None,
    export_mask: str | None = None,
) -> CommandResult:
    """Decode an MVPlatform binary `.mem` template file and optionally export PNG previews."""
    from pathlib import Path
    from .. import template_mem as tm

    info = tm.inspect_mem_file(
        Path(mem_path),
        export_image=Path(export_image) if export_image else None,
        export_mask=Path(export_mask) if export_mask else None,
    )
    text = (
        f".mem 模板: mode={info['mode']} size={info['width']}x{info['height']} "
        f"bbox={info['bbox']} bytes={info['file_bytes']} xml_val={info['xml_val_bytes']} "
        f"verify_len_ok={info['verify_len_ok']}"
    )
    return CommandResult(data=info, text=text)


def algo_template_make(
    cfg: RuntimeConfig,
    *,
    mode: str,
    images: list[str],
    out: str | None = None,
    mask: str | None = None,
    bbox: str | None = None,
    threshold: int | None = None,
    invert: bool = False,
    morph_close: bool = False,
    align_shift: int = 8,
    denoise: float = 0.6,
    anchor: str | None = None,
    preview: str | None = None,
) -> CommandResult:
    """Build a `.mem` template: `shape` (image + [0,255] mask) or `ncc` (multi-frame aligned average + denoise)."""
    import re
    import time
    from pathlib import Path
    from .. import template_mem as tm

    if not images:
        raise UsageError("template-make 至少需要一张 --image 输入图像")

    parsed_box = tm.parse_bbox(bbox) if bbox else None
    parsed_anchor: tuple[int, int] | None = None
    if anchor:
        nums = [int(x) for x in re.findall(r"-?\d+", anchor)]
        if len(nums) != 2:
            raise UsageError(f"--anchor 格式应为 x,y，收到: {anchor!r}")
        parsed_anchor = (nums[0], nums[1])

    out_mem = (
        Path(out).resolve()
        if out
        else (cfg.state_dir / "templates" / f"{mode}_{time.strftime('%Y%m%d_%H%M%S')}.mem").resolve()
    )
    pv_path = Path(preview).resolve() if preview else out_mem.with_suffix(".png")

    if mode == "shape":
        if len(images) != 1:
            raise UsageError("mode=shape 当前接受 1 张基准图像（配合 --mask 或 --threshold 构建掩码）")
        res = tm.make_shape_template(
            image_path=Path(images[0]),
            out_mem=out_mem,
            mask_path=Path(mask) if mask else None,
            bbox=parsed_box,
            threshold=threshold,
            invert=invert,
            morph_close=morph_close,
            anchor=parsed_anchor,
            preview_path=pv_path,
        )
    elif mode == "ncc":
        if mask is not None or threshold is not None:
            raise UsageError("mode=ncc（模版匹配工具）不支持掩码参数；请传多张 --image 进行对齐平均降噪")
        res = tm.make_ncc_template(
            image_paths=[Path(p) for p in images],
            out_mem=out_mem,
            bbox=parsed_box,
            align_shift=align_shift,
            denoise_radius=denoise,
            anchor=parsed_anchor,
            preview_path=pv_path,
        )
    else:
        raise UsageError(f"无效 mode={mode!r}，可选: shape / ncc")

    return CommandResult(
        data=res,
        text=(
            f"已生成 {res['target_tool_type']} 模板: {res['mem_path']} "
            f"({res['width']}x{res['height']}, bytes={res['mem_bytes']}, xml_val={res['xml_val_bytes']})"
        ),
    )


def algo_template_attach(
    cfg: RuntimeConfig,
    project: str,
    tool_instance: str,
    mem_path: str,
    *,
    slot_name: str = "Pt0-模板图像",
    apply: bool = False,
) -> CommandResult:
    """Attach a `.mem` template to `<project>/<tool_instance>-<slot>.mem` and update project XML."""
    from pathlib import Path
    from .. import template_mem as tm

    res = tm.attach_mem_to_project(
        cfg,
        project,
        tool_instance,
        Path(mem_path),
        slot_name=slot_name,
        apply=apply,
    )
    text = (
        f"{'已挂载' if apply else '预览挂载'}模板 {res['dest_mem']} -> {tool_instance}.{slot_name} "
        f"(Val={res['mem']['xml_val_bytes']})"
    )
    return CommandResult(data=res, text=text)


def _bench_param_dict(items: list[str], *, label: str = "--param") -> dict[str, str]:
    out: dict[str, str] = {}
    for raw in items:
        if "=" not in raw:
            raise UsageError(f"{label} 格式应为 属性=值，收到: {raw}")
        key, value = raw.split("=", 1)
        if not key.strip():
            raise UsageError(f"{label} 属性名为空: {raw}")
        out[key.strip()] = value
    return out


def _extract_link_attrs(block_text: str) -> dict[str, str]:
    """Extract ``<属性><LinkAttr>源组件.源属性</LinkAttr>`` bindings from one component."""
    own = xs.own_text(block_text)
    links: dict[str, str] = {}
    for prop, _value in xs.props_of(own):
        match = re.search(
            r"<" + re.escape(prop) + r"(?:\s[^>]*)?>[\s\S]*?<LinkAttr>([\s\S]*?)</LinkAttr>[\s\S]*?</"
            + re.escape(prop) + r">",
            own,
            flags=re.S,
        )
        if not match:
            continue
        source = xs.xml_unescape_text(match.group(1).strip())
        if source:
            links[prop] = source
    return links


def _resolve_component_tune_context(
    cfg: RuntimeConfig,
    project: str,
    component: str,
    *,
    allow_non_algorithm: bool = False,
) -> dict[str, Any]:
    """Resolve a project component into the operator-tuning input surface.

    This is deliberately a thin adapter: it extracts the algorithm type, fixed
    links and ROI from project XML, then hands them to the same operator tuning
    core used by ``algo auto-tune``. It does not claim that a single-operator
    sandbox reproduces a whole project; component-level live evaluation is a
    separate backend.

    ``allow_non_algorithm`` is for the live-host backend: a deployed component
    may be a custom AI/flow component that the static catalog cannot classify as
    a standard sandbox operator, yet it can still expose tunable attributes.
    """
    path = cfg.resolve_project_file(project)
    text = xs.read_text(path)
    comps = xs.top_component_map(text)
    if component not in comps:
        raise UsageError(f"组件不存在: {component}")
    block = comps[component]
    own = xs.own_text(block)
    props = dict(xs.props_of(own))
    match = xs.INST_RE.match(component)
    algo_type = match.group(1).strip() if match else ""
    if not algo_type:
        raise UsageError(f"无法从组件名推断算法类型: {component}")
    try:
        info = catalog.show_type(cfg, algo_type)
        category = _categorize(algo_type, info.get("kind"))
    except Exception:  # noqa: BLE001 - missing catalog evidence must not block tuning
        category = None
    if not allow_non_algorithm and category in {"camera", "detector", "flow", "comm"}:
        raise UsageError(
            f"组件 {component} 属于 {category}，不是可复用单算子沙盒调参的算法工具；"
            "请使用运行态组件调参后端"
        )
    baseline_params = {
        key: value
        for key, value in props.items()
        if key not in {"区域位置", "用户注释", "组件源代码文件"}
    }
    return {
        "project": path.stem,
        "component": component,
        "algo": algo_type,
        "links": _extract_link_attrs(block),
        "roi": (props.get("区域位置") or "").strip() or None,
        "baseline_params": baseline_params,
    }


def _bench_default_roi(image: str) -> str | None:
    """Match eval_sandbox's auto ROI so a single image file can drive the camera."""
    from pathlib import Path

    src = Path(image)
    probe = src if src.is_file() else None
    if probe is None and src.is_dir():
        for ext in (".bmp", ".png", ".jpg", ".jpeg", ".tif", ".tiff"):
            hits = sorted(src.glob(f"*{ext}"))
            if hits:
                probe = hits[0]
                break
    if probe is None:
        return None
    try:
        from PIL import Image

        with Image.open(probe) as im:
            width, height = im.size
        if width > 1 and height > 1:
            return f"(0,0),({width - 1},{height - 1})"
    except Exception:
        return None
    return None


def _bench_image_dir(image: str) -> str:
    from pathlib import Path

    src = Path(image).resolve()
    return str(src.parent if src.is_file() else src)


_IMAGE_SUFFIXES = (".bmp", ".png", ".jpg", ".jpeg", ".tif", ".tiff")
_OBJECTIVE_GOALS = ("target", "minimize", "maximize")
_AGGREGATE_STATS = ("mean", "std", "min", "max")
_EXPRESSION_FUNCS = frozenset({
    "metric", "abs", "min", "max", "sqrt", "log", "exp", "pow", "clamp",
    "normalize", "target_diff",
})
_EXPRESSION_NODES = (
    ast.Expression, ast.BinOp, ast.UnaryOp, ast.Call, ast.Name, ast.Constant,
    ast.Load, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Pow, ast.Mod,
    ast.USub, ast.UAdd,
)


class _MissingMetric(Exception):
    pass


def _validate_expression(expression: str) -> None:
    try:
        tree = ast.parse(expression, mode="eval")
    except SyntaxError as exc:
        raise UsageError(f"objective.expression 语法错误: {exc}") from exc
    for node in ast.walk(tree):
        if not isinstance(node, _EXPRESSION_NODES):
            raise UsageError(f"objective.expression 不允许的语法: {type(node).__name__}")
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in _EXPRESSION_FUNCS:
                raise UsageError(f"objective.expression 不允许的函数: {ast.unparse(node.func)}")
            if node.keywords:
                raise UsageError("objective.expression 不支持关键字参数")
        if isinstance(node, ast.Name) and node.id not in _EXPRESSION_FUNCS:
            raise UsageError(f"objective.expression 不允许的变量: {node.id}")


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _normalize(value: float, low: float, high: float) -> float:
    if high <= low:
        raise ValueError("normalize 需要 high > low")
    return _clamp((value - low) / (high - low), 0.0, 1.0)


def _target_diff(value: float, target: float, tolerance: float = 0.0) -> float:
    diff = abs(value - target)
    return 0.0 if diff <= tolerance else diff


def _score_expression(
    expression: str,
    outputs: dict[str, Any],
    aggregate_stats: dict[str, dict[str, float]] | None,
) -> tuple[float | None, dict[str, Any] | None, str | None]:
    """Evaluate a whitelisted arithmetic expression over metric outputs.

    ``metric("名称"[, "mean|std|min|max"])`` resolves an aggregated metric.
    The expression is intentionally not arbitrary Python: no attributes, imports,
    subscripts, comprehensions or unapproved functions.
    """
    tree = ast.parse(expression, mode="eval")
    used: dict[str, float] = {}

    def _metric(name: Any, stat: Any = "mean") -> float:
        key = str(name)
        stat_name = str(stat or "mean").strip().lower()
        if stat_name not in _AGGREGATE_STATS:
            raise ValueError(f"metric stat 可选 mean/std/min/max: {stat_name}")
        stats = (aggregate_stats or {}).get(key)
        value = float(stats[stat_name]) if stats and stat_name in stats else _numeric_value(outputs.get(key))
        if value is None:
            raise _MissingMetric(key)
        used[key] = value
        return value

    env = {
        "metric": _metric,
        "abs": abs,
        "min": min,
        "max": max,
        "sqrt": math.sqrt,
        "log": math.log,
        "exp": math.exp,
        "pow": pow,
        "clamp": _clamp,
        "normalize": _normalize,
        "target_diff": _target_diff,
    }
    try:
        value = float(eval(compile(tree, "<auto-tune-objective>", "eval"), {"__builtins__": {}}, env))
    except _MissingMetric as exc:
        return None, None, str(exc)
    except Exception as exc:  # noqa: BLE001
        return None, None, f"expression_error:{type(exc).__name__}:{exc}"
    if not math.isfinite(value):
        return None, None, "expression_non_finite"
    return value, {"expression": expression, "score": value, "metrics": dict(used)}, None
_RUNTIME_STATUS_BY_CODE = {
    "MVP_NO_FRAME": "no_frame",
    "BRIDGE_TIMEOUT": "timeout",
    "BRIDGE_CRASHED": "bridge_crashed",
}


def _collect_images(image: str, image_limit: int | None = None) -> list[str]:
    """Resolve a file or directory into an ordered list of image files."""
    from pathlib import Path

    if image_limit is not None:
        if isinstance(image_limit, bool) or not isinstance(image_limit, int) or image_limit <= 0:
            raise UsageError("image_limit 必须是正整数")
    src = Path(image)
    if src.is_dir():
        files = [
            path
            for path in src.iterdir()
            if path.is_file() and path.suffix.lower() in _IMAGE_SUFFIXES
        ]
        if not files:
            raise UsageError(f"目录中未找到图像文件: {image}")
        images = [str(path.resolve()) for path in sorted(files, key=lambda p: (p.name.lower(), p.name))]
    else:
        # Keep the historical single-path behaviour: a missing path is still one
        # image slot and the runtime reports the real failure.
        images = [str(src.resolve())]
    if image_limit is not None:
        images = images[:image_limit]
    return images


def _preflight_image_dataset(
    images: list[str],
    *,
    allow_invalid_images: bool,
    cache_dir: Any = None,
) -> dict[str, Any]:
    """Decode/hash images before any warm session starts.

    Corrupt or missing images are fatal by default; ``allow_invalid_images``
    keeps them in the dataset so the runtime can report per-image failures.
    Duplicate hashes are always informational.

    ``cache_dir`` points at ``<state_dir>/cache`` so repeated bench/auto-tune runs
    reuse SHA-256 and decode metadata for unchanged files (path+size+mtime keyed).
    """
    from ..image_dataset import inspect_images

    dataset = inspect_images(images, cache_dir=cache_dir)
    if dataset["invalid"] and not allow_invalid_images:
        details = [
            f"{row.get('path')}: {row.get('error')}"
            for row in dataset["images"]
            if not row.get("ok")
        ]
        raise ValidationError(
            f"图像预检失败: {dataset['invalid']}/{dataset['total']} 张无效"
            "（可加 --allow-invalid-images 继续）: " + "; ".join(details[:5]),
            details={"dataset": dataset},
        )
    return dataset


def _dataset_preflight_fingerprint(dataset: dict[str, Any]) -> str:
    """Stable content fingerprint for one preflighted dataset split.

    Uses the resolved path plus staged SHA-256 for every row (invalid rows keep
    an empty digest), so a changed/removed image changes the fingerprint while
    input order stays significant.
    """
    import hashlib
    import json

    rows = [
        {
            "path": row.get("path"),
            "sha256": row.get("sha256"),
            "ok": bool(row.get("ok")),
        }
        for row in dataset.get("images") or []
    ]
    payload = json.dumps(rows, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _dataset_preflight_summary(dataset: dict[str, Any] | None) -> dict[str, Any] | None:
    """Compact plan/run-record provenance for a validation/test split."""
    if dataset is None:
        return None
    return {
        "ok": dataset.get("ok"),
        "total": dataset.get("total"),
        "valid": dataset.get("valid"),
        "invalid": dataset.get("invalid"),
        "duplicates": dataset.get("duplicates"),
        "summary": dataset.get("summary"),
        "warnings": list(dataset.get("warnings") or []),
        "fingerprint": _dataset_preflight_fingerprint(dataset),
        "cache": dataset.get("cache"),
    }


def _auto_tune_metrics(
    rows: list[dict[str, Any]],
    best: dict[str, Any] | None,
) -> dict[str, Any]:
    durations = [
        float(row["duration_ms"])
        for row in rows
        if isinstance(row.get("duration_ms"), (int, float))
    ]
    total = round(sum(durations), 2)
    valid = [
        row for row in rows if row.get("status") == "ok" and row.get("score") is not None
    ]
    best_duration = best.get("duration_ms") if best else None
    return {
        "candidates": len(rows),
        "valid": len(valid),
        "best_score": best.get("score") if best else None,
        "best_params": dict(best.get("params") or {}) if best else None,
        "total_candidate_ms": total,
        "mean_candidate_ms": round(total / len(durations), 2) if durations else 0.0,
        "best_candidate_ms": (
            round(float(best_duration), 2)
            if isinstance(best_duration, (int, float))
            else None
        ),
    }


def _bench_metrics(results: list[dict[str, Any]]) -> dict[str, Any]:
    durations = [
        float(row["duration_ms"])
        for row in results
        if isinstance(row.get("duration_ms"), (int, float))
    ]
    total = round(sum(durations), 2)
    ok = sum(1 for row in results if row.get("status") == "ok")
    return {
        "cases": len(results),
        "ok": ok,
        "failed": len(results) - ok,
        "total_case_ms": total,
        "mean_case_ms": round(total / len(durations), 2) if durations else 0.0,
        "case_durations_ms": [round(value, 2) for value in durations],
    }


def _row_is_full_fidelity(row: dict[str, Any], total_images: int) -> bool:
    """Whether a result row covers the full search image set.

    A planned ``fidelity`` fraction of 1.0 is full fidelity.  Tiny datasets can
    also make a nominal fraction cover every image (``ceil(n * f) == n``), so the
    evaluated image count is accepted as equivalent evidence.
    """
    if int(row.get("images_evaluated") or 0) >= int(total_images):
        return True
    fidelity = row.get("fidelity")
    if fidelity is None:
        return True
    try:
        return float(fidelity) >= 1.0 - 1e-12
    except (TypeError, ValueError):
        return True


def _auto_tune_result_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    keys = (
        "candidate_id",
        "status",
        "score",
        "params",
        "duration_ms",
        "images_evaluated",
        "fidelity",
        "round",
        "bracket",
    )
    return [{key: row.get(key) for key in keys} for row in rows]


def _bench_result_rows(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    keys = ("case", "status", "params", "duration_ms", "frames_sent", "outputs")
    rows: list[dict[str, Any]] = []
    for row in results:
        item = {key: row.get(key) for key in keys}
        if row.get("error"):
            item["error"] = row["error"]
        rows.append(item)
    return rows


def _write_run_record(
    cfg: RuntimeConfig,
    kind: str,
    *,
    no_run_record: bool,
    **kwargs: Any,
) -> dict[str, Any]:
    if no_run_record:
        return {"run_id": None, "run_dir": None}
    from .. import tune_run_store

    return tune_run_store.write_run_record(state_dir=cfg.state_dir, kind=kind, **kwargs)


def _source_single_image_dir(image: str) -> str | None:
    """Return a directory that contains exactly the single requested image.

    The native bridge only accepts an image *folder*, so single-image sources keep
    the legacy directory argument. Multi-image sources return ``None`` and are
    isolated into a temporary one-image folder per evaluation.
    """
    from pathlib import Path

    src = Path(image)
    if src.is_dir():
        count = sum(
            1
            for path in src.iterdir()
            if path.is_file() and path.suffix.lower() in _IMAGE_SUFFIXES
        )
        return str(src.resolve()) if count == 1 else None
    # Legacy behaviour: a file is passed as its parent directory; a missing path
    # keeps the old non-directory argument so the runtime reports the real error.
    return _bench_image_dir(image)


def _finite_number(value: Any, label: str) -> float:
    if isinstance(value, bool):
        raise UsageError(f"{label} 必须是有限数值")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise UsageError(f"{label} 必须是有限数值")
    if not math.isfinite(number):
        raise UsageError(f"{label} 必须是有限数值")
    return number


def _numeric_value(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        number = float(raw)
    else:
        try:
            number = float(str(raw).strip().removesuffix(";"))
        except (TypeError, ValueError):
            return None
    return number if math.isfinite(number) else None


def _format_number(value: float) -> str:
    if float(value).is_integer():
        return str(int(value))
    return f"{value:.10g}"


def _normalize_script_objective(objective: dict[str, Any]) -> dict[str, Any]:
    """Validate a trusted local scoring-script objective and resolve its path.

    Relative paths are resolved against the current working directory. The file
    must exist; ``plan_only`` validates this without executing anything.
    """
    from pathlib import Path

    raw_path = objective.get("script")
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise UsageError("objective.script 必须是非空字符串路径")
    path = Path(raw_path.strip())
    if not path.is_absolute():
        path = Path.cwd() / path
    path = path.resolve()
    if not path.is_file():
        raise UsageError(f"objective.script 文件不存在: {path}")

    timeout = _finite_number(objective.get("timeout_seconds", 5.0), "objective.timeout_seconds")
    if timeout <= 0:
        raise UsageError("objective.timeout_seconds 必须为正数")

    args = objective.get("args")
    if args is not None and not isinstance(args, dict):
        raise UsageError("objective.args 必须是 JSON 对象")

    return {
        "aggregate": "script",
        "script": str(path),
        "timeout_seconds": timeout,
        "args": args,
        "terms": [],
    }


def _normalize_objective(objective: dict[str, Any]) -> dict[str, Any]:
    """Validate and canonicalise single-metric, weighted_sum, expression or script objectives."""
    if not isinstance(objective, dict):
        raise UsageError("objective 必须是 JSON 对象")

    if objective.get("script") is not None:
        for key in ("expression", "terms", "metric"):
            if objective.get(key) is not None:
                raise UsageError(f"objective.script 不能与 {key} 同时使用")
        if objective.get("aggregate") not in (None, "script"):
            raise UsageError("objective.script 不能与 aggregate 同时使用")
        if objective.get("pareto"):
            raise UsageError("objective.script 暂不支持 pareto")
        return _normalize_script_objective(objective)

    if objective.get("expression") is not None:
        if objective.get("terms") is not None or objective.get("metric") is not None:
            raise UsageError("objective.expression 不能与 terms/metric 同时使用")
        if objective.get("pareto"):
            raise UsageError("objective.expression 暂不支持 pareto")
        expression = str(objective.get("expression") or "").strip()
        if not expression:
            raise UsageError("objective.expression 不能为空")
        _validate_expression(expression)
        return {"aggregate": "expression", "expression": expression, "terms": []}

    aggregate = objective.get("aggregate")
    if aggregate is not None and aggregate != "weighted_sum":
        raise UsageError('objective.aggregate 仅支持 "weighted_sum"')

    pareto = False
    if objective.get("pareto") is not None:
        if not isinstance(objective.get("pareto"), bool):
            raise UsageError("objective.pareto 必须是布尔值")
        pareto = bool(objective.get("pareto"))

    raw_terms = objective.get("terms")
    if raw_terms is None:
        raw_terms = [objective]
    if not isinstance(raw_terms, list) or not raw_terms:
        raise UsageError("objective.terms 不能为空")

    terms: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_terms, start=1):
        label = f"objective.terms[{index}]"
        if not isinstance(raw, dict):
            raise UsageError(f"{label} 必须是 JSON 对象")
        metric = str(raw.get("metric") or "").strip()
        if not metric:
            raise UsageError(f"{label}.metric 不能为空")
        goal = str(raw.get("goal") or "target").strip().lower()
        if goal not in _OBJECTIVE_GOALS:
            raise UsageError(f"{label}.goal 可选 target / minimize / maximize")

        weight = _finite_number(raw.get("weight", 1.0), f"{label}.weight")
        if weight <= 0:
            raise UsageError(f"{label}.weight 必须为正数")

        stat = str(raw.get("stat") or "mean").strip().lower()
        if stat not in _AGGREGATE_STATS:
            raise UsageError(f"{label}.stat 可选 mean / std / min / max")

        target: float | None = None
        tolerance = 0.0
        if raw.get("tolerance") is not None:
            tolerance = _finite_number(raw["tolerance"], f"{label}.tolerance")
            if tolerance < 0:
                raise UsageError(f"{label}.tolerance 不能为负数")
        if goal == "target":
            if raw.get("target") is None:
                raise UsageError(f"{label}.target 在 goal=target 时必填")
            target = _finite_number(raw["target"], f"{label}.target")

        normalize = raw.get("normalize")
        normalized_range: dict[str, float] | None = None
        if normalize is not None:
            if not isinstance(normalize, dict) or "min" not in normalize or "max" not in normalize:
                raise UsageError(f"{label}.normalize 需要同时提供 min 和 max")
            low = _finite_number(normalize["min"], f"{label}.normalize.min")
            high = _finite_number(normalize["max"], f"{label}.normalize.max")
            if low >= high:
                raise UsageError(f"{label}.normalize 必须满足 min < max")
            normalized_range = {"min": low, "max": high}

        terms.append({
            "metric": metric,
            "goal": goal,
            "target": target,
            "tolerance": tolerance,
            "weight": weight,
            "stat": stat,
            "normalize": normalized_range,
        })
    return {"aggregate": "weighted_sum", "pareto": pareto, "terms": terms}


def _raw_term_score(goal: str, value: float, target: float | None, tolerance: float) -> float:
    if goal == "maximize":
        return -value
    if goal == "minimize":
        return value
    diff = abs(value - float(target))
    return 0.0 if diff <= tolerance else diff


def _run_score_script(
    objective: dict[str, Any],
    outputs: dict[str, Any],
    aggregate_stats: dict[str, dict[str, float]] | None,
    params: dict[str, str] | None,
    images: list[str] | None,
) -> tuple[float | None, Any, str | None]:
    """Execute a trusted local scoring script and parse its JSON verdict.

    SECURITY: this is an explicitly opted-in trusted local plugin. The script
    runs with the caller's privileges and is intentionally *not* sandboxed.
    Any failure (timeout, non-zero exit, bad JSON, non-finite score) is returned
    as a failure reason so a single candidate cannot abort the search.
    """
    import json
    import os
    import subprocess
    import sys
    from pathlib import Path

    script_path = str(objective.get("script") or "")
    path = Path(script_path)
    if not path.is_file():
        return None, None, f"script_missing:{script_path}"
    try:
        timeout = float(objective.get("timeout_seconds", 5.0))
    except (TypeError, ValueError):
        return None, None, "script_invalid_timeout"
    if not math.isfinite(timeout) or timeout <= 0:
        return None, None, "script_invalid_timeout"

    payload: dict[str, Any] = {
        "outputs": outputs,
        "stats": aggregate_stats or {},
        "params": dict(params or {}),
        "images": list(images or []),
    }
    if objective.get("args") is not None:
        payload["args"] = objective.get("args")

    is_python = path.suffix.lower() == ".py"
    command = [sys.executable, str(path)] if is_python else [str(path)]
    env = None
    if is_python:
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
    try:
        completed = subprocess.run(
            command,
            input=json.dumps(payload, ensure_ascii=True),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return None, None, f"script_timeout:{_format_number(timeout)}"
    except OSError as exc:
        return None, None, f"script_error:{type(exc).__name__}:{exc}"
    except Exception as exc:  # noqa: BLE001 - never abort the candidate search
        return None, None, f"script_error:{type(exc).__name__}:{exc}"

    if completed.returncode != 0:
        stderr = (completed.stderr or "").strip().replace("\n", " ")
        detail = f" script_stderr:{stderr[:200]}" if stderr else ""
        return None, None, f"script_exit_code:{completed.returncode}{detail}"

    stdout = (completed.stdout or "").strip()
    try:
        result = json.loads(stdout)
    except (TypeError, ValueError) as exc:
        return None, None, f"script_invalid_json:{exc}"
    if not isinstance(result, dict):
        return None, None, "script_invalid_output:expected JSON object"

    raw_score = result.get("score")
    if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)):
        return None, None, "script_invalid_output:score must be a finite number"
    score = float(raw_score)
    if not math.isfinite(score):
        return None, None, "script_non_finite_score"
    return score, result.get("terms"), None


def _score_objective(
    outputs: dict[str, Any],
    objective: dict[str, Any],
    aggregate_stats: dict[str, dict[str, float]] | None = None,
    *,
    params: dict[str, str] | None = None,
    images: list[str] | None = None,
) -> tuple[float | None, list[dict[str, Any]] | None, str | None]:
    """Return (score, per-term diagnostics, failure detail). Lower is better."""
    if objective.get("aggregate") == "expression":
        score, diagnostics, missing = _score_expression(
            str(objective.get("expression") or ""), outputs, aggregate_stats
        )
        return score, ([diagnostics] if diagnostics is not None else None), missing
    if objective.get("aggregate") == "script":
        score, script_terms, failure = _run_score_script(
            objective, outputs, aggregate_stats, params, images
        )
        if score is None:
            return None, None, failure
        diagnostics: dict[str, Any] = {
            "script": str(objective.get("script") or ""),
            "score": score,
        }
        if script_terms is not None:
            diagnostics["terms"] = script_terms
        return score, [diagnostics], None
    terms = objective.get("terms") or []
    if not terms:
        return None, None, "objective.terms"
    term_scores: list[dict[str, Any]] = []
    total = 0.0
    for term in terms:
        metric = str(term.get("metric") or "")
        stats = (aggregate_stats or {}).get(metric)
        stat_name = str(term.get("stat") or "mean")
        if stats is not None and stat_name in stats:
            value = float(stats[stat_name])
        else:
            value = _numeric_value(outputs.get(metric))
        if value is None:
            return None, None, metric

        goal = str(term.get("goal") or "target")
        tolerance = float(term.get("tolerance") or 0.0)
        raw_score = _raw_term_score(goal, value, term.get("target"), tolerance)
        normalize = term.get("normalize")
        if normalize:
            low = float(normalize["min"])
            high = float(normalize["max"])
            span = high - low
            normalized_value = (value - low) / span
            normalized_target = None
            if goal == "target":
                normalized_target = (float(term["target"]) - low) / span
            normalized_score = _raw_term_score(
                goal, normalized_value, normalized_target, tolerance / span
            )
        else:
            normalized_value = None
            normalized_score = raw_score
        weight = float(term.get("weight") or 0.0)
        contribution = weight * normalized_score
        total += contribution
        term_scores.append({
            "metric": metric,
            "stat": stat_name,
            "goal": goal,
            "value": value,
            "raw_score": raw_score,
            "normalized_value": normalized_value,
            "normalized_score": normalized_score,
            "weight": weight,
            "contribution": contribution,
        })
    return total, term_scores, None


def _aggregate_outputs(
    per_image: list[dict[str, Any]],
    objective: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, dict[str, float]]]:
    """Aggregate successful per-image outputs into strings plus numeric statistics."""
    order: list[str] = []
    numeric: dict[str, list[float]] = {}
    non_numeric: dict[str, Any] = {}
    for row in per_image:
        for key, raw in (row.get("outputs") or {}).items():
            if key not in order:
                order.append(key)
            value = _numeric_value(raw)
            if value is None:
                non_numeric.setdefault(key, raw)
            else:
                numeric.setdefault(key, []).append(value)

    stat_by_metric: dict[str, str] = {}
    for term in objective.get("terms") or []:
        stat_by_metric.setdefault(str(term.get("metric") or ""), str(term.get("stat") or "mean"))

    outputs: dict[str, Any] = {}
    aggregate_stats: dict[str, dict[str, float]] = {}
    for key in order:
        values = numeric.get(key)
        if values:
            stats = {
                "mean": float(statistics.fmean(values)),
                "std": float(statistics.pstdev(values)) if len(values) > 1 else 0.0,
                "min": float(min(values)),
                "max": float(max(values)),
                "count": float(len(values)),
            }
            aggregate_stats[key] = stats
            outputs[key] = _format_number(stats[stat_by_metric.get(key, "mean")])
        else:
            outputs[key] = non_numeric.get(key)
    return outputs, aggregate_stats


def _per_image_summary(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    summary: list[dict[str, Any]] = []
    for item in entries:
        row = {
            "image": item.get("image"),
            "status": item.get("status"),
            "frames_sent": item.get("frames_sent", 0),
        }
        outputs = item.get("outputs") or {}
        if outputs:
            row["outputs"] = outputs
        if item.get("failure_reason"):
            row["failure_reason"] = item["failure_reason"]
        if item.get("error_code"):
            row["error_code"] = item["error_code"]
        summary.append(row)
    return summary


def _constraint_ok(outputs: dict[str, Any], constraints: list[dict[str, Any]]) -> tuple[bool, str | None]:
    for constraint in constraints:
        metric = str(constraint.get("metric") or "")
        raw = outputs.get(metric)
        if raw is None:
            return False, f"{metric}:missing"
        if "eq" in constraint and str(raw) != str(constraint["eq"]):
            return False, f"{metric}:eq"
        try:
            value = float(str(raw).strip())
        except (TypeError, ValueError):
            if "min" in constraint or "max" in constraint:
                return False, f"{metric}:non_numeric"
            continue
        if "min" in constraint and value < float(constraint["min"]):
            return False, f"{metric}:min"
        if "max" in constraint and value > float(constraint["max"]):
            return False, f"{metric}:max"
    return True, None


def _evaluate_candidate(
    *,
    session: Any,
    session_usable: bool,
    candidate_id: str,
    params: dict[str, str],
    images: list[str],
    wait_ms: int,
    render_root: Any,
    objective: dict[str, Any],
    constraints: list[dict[str, Any]],
    roi: str | None,
    render_stem: str | None = None,
    single_image_dir: str | None = None,
    links: dict[str, str] | None = None,
    base_params: dict[str, str] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Run one parameter set over every image and aggregate outputs. Never raises.

    ``mvp_bridge`` expects a folder per ``eval.run``. A genuinely single-image
    source keeps the legacy folder argument; multi-image runs copy each image into
    its own temporary folder so exactly one image is evaluated per call.
    """
    import time as _t
    from pathlib import Path

    started = _t.monotonic()
    params_map = dict(base_params or {})
    params_map.update(params)
    if roi and not any(key.split(".", 1)[-1].endswith("区域位置") for key in params_map):
        params_map["区域位置"] = roi
    row: dict[str, Any] = {
        "candidate_id": candidate_id,
        "params": params,
        "status": "runtime_failed",
        "outputs": {},
        "score": None,
        "failure_reason": None,
        "images_evaluated": 0,
        "failed_images": [],
        "per_image": [],
        "aggregate_stats": {},
    }
    if not session_usable or session is None:
        row["failure_reason"] = "无法建立常驻 native session，auto-tune 需要 warm batch"
        row["duration_ms"] = round((_t.monotonic() - started) * 1000, 2)
        return row, session_usable

    successful: list[dict[str, Any]] = []
    first_run: dict[str, Any] | None = None
    stem = render_stem or candidate_id
    aborted_at: int | None = None
    for index, image_path in enumerate(images):
        out_img = (render_root / f"{stem}_img{index:02d}.png") if render_root else None
        entry: dict[str, Any] = {
            "image": image_path,
            "status": "runtime_failed",
            "frames_sent": 0,
            "outputs": {},
            "failure_reason": None,
            "error_code": None,
        }
        try:
            run_dir = single_image_dir if (single_image_dir is not None and len(images) == 1) else None
            temp_dir = None
            if run_dir is None:
                temp_dir = tempfile.TemporaryDirectory(prefix="vision-autotune-")
                shutil.copy2(image_path, Path(temp_dir.name) / Path(image_path).name)
                run_dir = temp_dir.name
            try:
                run = session.run_case(
                    params=params_map,
                    links=links or None,
                    image=run_dir,
                    wait_ms=wait_ms,
                    out=str(out_img) if out_img else None,
                )
            finally:
                if temp_dir is not None:
                    try:
                        temp_dir.cleanup()
                    except Exception:  # noqa: BLE001 - Windows may briefly lock the image
                        pass
        except RuntimeFailure as exc:
            code = str((exc.details or {}).get("code") or "")
            entry["status"] = _RUNTIME_STATUS_BY_CODE.get(code, "runtime_failed")
            entry["failure_reason"] = str(exc)
            entry["error_code"] = code or None
            row["failed_images"].append(dict(entry))
            row["per_image"].append(entry)
            if code in {"bridge_timeout", "bridge_crashed", "BRIDGE_TIMEOUT", "BRIDGE_CRASHED"}:
                session_usable = False
                aborted_at = index + 1
                break
            continue
        except Exception as exc:  # noqa: BLE001 - one image must not abort the batch
            entry["status"] = "runtime_failed"
            entry["failure_reason"] = f"{type(exc).__name__}: {exc}"
            row["failed_images"].append(dict(entry))
            row["per_image"].append(entry)
            continue

        frames = int(run.get("frames_sent") or 0)
        entry["frames_sent"] = frames
        entry["outputs"] = dict(run.get("outputs") or {})
        if frames < 1:
            entry["status"] = "no_frame"
            entry["failure_reason"] = "MVP_NO_FRAME"
            row["failed_images"].append(dict(entry))
            row["per_image"].append(entry)
            continue
        entry["status"] = "ok"
        successful.append(entry)
        if first_run is None:
            first_run = run
        row["per_image"].append(entry)

    if aborted_at is not None:
        for image_path in images[aborted_at:]:
            skipped = {
                "image": image_path,
                "status": "runtime_failed",
                "frames_sent": 0,
                "outputs": {},
                "failure_reason": "session lost before image was evaluated",
                "error_code": None,
            }
            row["failed_images"].append(dict(skipped))
            row["per_image"].append(skipped)

    row["images_evaluated"] = len(successful)
    if not successful:
        row["status"] = "runtime_failed"
        if row["failed_images"]:
            row["failure_reason"] = row["failed_images"][0].get("failure_reason")
        else:
            row["failure_reason"] = "no images evaluated"
        row["duration_ms"] = round((_t.monotonic() - started) * 1000, 2)
        return row, session_usable

    outputs, aggregate_stats = _aggregate_outputs(successful, objective)
    total_frames = sum(int(item.get("frames_sent") or 0) for item in successful)
    row.update({
        "outputs": outputs,
        "aggregate_stats": aggregate_stats,
        "frames_sent": total_frames,
        "shapes": first_run.get("shapes") if first_run else None,
        "image": first_run.get("image") if first_run else None,
        "frame_sync_status": "capture_window_stable" if total_frames >= 1 else "unknown",
    })

    ok, reason = _constraint_ok(outputs, constraints)
    score, term_scores, missing_metric = _score_objective(
        outputs, objective, aggregate_stats, params=params, images=images
    )
    if term_scores is not None:
        row["term_scores"] = term_scores
        if objective.get("aggregate") == "script":
            row["script_terms"] = term_scores[0].get("terms")
    if not ok:
        row["status"] = "rejected_constraint"
        row["failure_reason"] = reason
    elif score is None:
        row["status"] = "invalid_output"
        if objective.get("aggregate") == "script":
            row["failure_reason"] = f"objective script rejected candidate: {missing_metric}"
        else:
            row["failure_reason"] = f"objective metric missing or non-numeric: {missing_metric}"
    else:
        row["status"] = "ok"
        row["score"] = score
    row["duration_ms"] = round((_t.monotonic() - started) * 1000, 2)
    return row, session_usable


def _evaluate_validation(
    *,
    session: Any,
    session_usable: bool,
    params: dict[str, str],
    validation_image: str | None = None,
    images: list[str] | None = None,
    label: str = "validation",
    image_limit: int | None = None,
    wait_ms: int,
    render_root: Any,
    objective: dict[str, Any],
    roi: str | None,
    links: dict[str, str] | None = None,
    base_params: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Evaluate chosen parameters on a held-out set without touching the host.

    ``images`` accepts an already-resolved dataset split (manifest path); when it
    is omitted the legacy ``validation_image`` file/directory is collected with
    the existing ``image_limit`` semantics.
    """
    explicit_images = images is not None
    try:
        if images is None:
            if validation_image is None:
                raise UsageError("validation 需要 images 或 validation_image")
            images = _collect_images(validation_image, image_limit)
        elif image_limit is not None:
            images = list(images)[:image_limit]
        if not images:
            raise UsageError("validation 没有可用图片")
    except Exception as exc:  # noqa: BLE001 - validation must never mask search results
        return {
            "status": "failed",
            "params": params,
            "outputs": {},
            "score": None,
            "term_scores": None,
            "images_evaluated": 0,
            "per_image": [],
            "aggregate_stats": {},
            "failed_images": [],
            "failure_reason": f"{type(exc).__name__}: {exc}",
        }
    row, _ = _evaluate_candidate(
        session=session,
        session_usable=session_usable,
        candidate_id=label,
        params=params,
        images=images,
        wait_ms=wait_ms,
        render_root=render_root,
        objective=objective,
        constraints=[],
        roi=roi,
        render_stem=label,
        single_image_dir=(
            _source_single_image_dir(validation_image)
            if not explicit_images and validation_image is not None
            else None
        ),
        links=links,
        base_params=base_params,
    )
    ok = row["status"] == "ok" and row["score"] is not None
    result: dict[str, Any] = {
        "status": "ok" if ok else "failed",
        "params": params,
        "outputs": row["outputs"],
        "score": row["score"],
        "term_scores": row.get("term_scores"),
        "script_terms": row.get("script_terms"),
        "images_evaluated": row["images_evaluated"],
        "per_image": _per_image_summary(row["per_image"]),
        "aggregate_stats": row.get("aggregate_stats"),
        "failed_images": row.get("failed_images"),
    }
    if not ok:
        result["failure_reason"] = row.get("failure_reason") or "validation failed"
    return result


def _generate_candidates(space: dict[str, list[str]], strategy: str, limit: int, seed: int) -> list[dict[str, str]]:
    import itertools
    import random

    if not space:
        raise UsageError("auto-tune 需要非空参数空间")
    keys = sorted(space)
    for key in keys:
        values = [str(v) for v in space[key] if str(v).strip() != ""]
        if not values:
            raise UsageError(f"参数 {key} 没有候选值")
        space[key] = values
    if strategy == "grid":
        combos = itertools.product(*(space[k] for k in keys))
        return [dict(zip(keys, combo)) for combo in itertools.islice(combos, limit)]
    if strategy == "random":
        rng = random.Random(seed)
        out: list[dict[str, str]] = []
        seen: set[tuple[str, ...]] = set()
        attempts = 0
        while len(out) < limit and attempts < limit * 50:
            attempts += 1
            combo = tuple(rng.choice(space[k]) for k in keys)
            if combo in seen:
                continue
            seen.add(combo)
            out.append(dict(zip(keys, combo)))
        return out
    if strategy == "coordinate":
        # Greedy coordinate descent: first value as the start, then sweep each axis.
        current = {k: space[k][0] for k in keys}
        candidates: list[dict[str, str]] = [dict(current)]
        for _round in range(2):
            for key in keys:
                for value in space[key]:
                    if value == current[key]:
                        continue
                    trial = dict(current)
                    trial[key] = value
                    candidates.append(trial)
                    if len(candidates) >= limit:
                        return candidates
        return candidates
    raise UsageError(f"未知搜索策略: {strategy}（可选 grid / coordinate / random）")


_AUTO_TUNE_STRATEGIES = (
    "grid",
    "coordinate",
    "random",
    "tpe",
    "bayesian",
    "evolution",
    "successive_halving",
    "hyperband",
)
# Kept for callers that imported this constant (e.g. isolated tuning).  Auto-tune
# itself uses ``_auto_tune_is_adaptive`` so a search module that exposes ``gp``
# is picked up without changing this legacy constant.
_AUTO_TUNE_ADAPTIVE_STRATEGIES = frozenset({"tpe", "bayesian", "evolution"})
_AUTO_TUNE_MULTI_FIDELITY_STRATEGIES = frozenset({"successive_halving", "hyperband"})
_AUTO_TUNE_SEQUENTIAL_STRATEGIES = frozenset(
    {"grid", "coordinate", "random", "tpe", "bayesian", "evolution", "gp"}
)


def auto_tune_strategy_choices() -> tuple[str, ...]:
    """CLI/validation strategy names, including ``gp`` when search exposes it."""
    from ..search_strategies import STRATEGIES

    choices = list(_AUTO_TUNE_STRATEGIES)
    if "gp" in STRATEGIES and "gp" not in choices:
        insert_at = choices.index("evolution") + 1
        choices.insert(insert_at, "gp")
    return tuple(choices)


def _auto_tune_is_adaptive(strategy: str) -> bool:
    """True for history-driven strategies available in the search module."""
    from ..search_strategies import STRATEGIES

    canonical = _canonical_auto_tune_strategy(strategy)
    if canonical in ("tpe", "evolution"):
        return True
    return canonical == "gp" and "gp" in STRATEGIES


def _canonical_auto_tune_strategy(strategy: str) -> str:
    key = str(strategy or "").strip().lower()
    return "tpe" if key == "bayesian" else key


def _normalize_auto_tune_space(
    space: dict[str, list[str]] | None,
    space_schema: dict[str, Any] | None,
) -> tuple[dict[str, Any], str, str]:
    """Normalise exactly one input space and return (schema, fingerprint, source)."""
    from ..search_space import validate_space

    if space is not None and space_schema is not None:
        raise UsageError("--space 与 --space-schema 只能提供一个")
    if space_schema is not None:
        report = validate_space(space_schema)
        return report["schema"], report["fingerprint"], "schema"
    if space is None:
        raise UsageError("需要 --space 或 --space-schema")
    if not space:
        raise UsageError("auto-tune 需要非空参数空间")
    report = validate_space(space)
    return report["schema"], report["fingerprint"], "legacy"


def _auto_tune_initial_candidates(
    schema: dict[str, Any],
    strategy: str,
    limit: int,
    seed: int,
    legacy_space: dict[str, list[str]] | None = None,
) -> list[dict[str, str]]:
    """Initial/plan-only candidate stream; legacy trio keeps byte-for-byte parity."""
    from ..search_strategies import create_suggester

    canonical = _canonical_auto_tune_strategy(strategy)
    if canonical in ("grid", "coordinate", "random") and legacy_space is not None:
        return _generate_candidates(dict(legacy_space), canonical, limit, seed)
    return create_suggester(schema, canonical, seed=seed).suggest([], limit)


def _auto_tune_fidelity_plan(
    strategy: str,
    initial_candidates: int,
    rounds: int,
    reduction_factor: float,
) -> Any:
    """Return a successive-halving list or a Hyperband bracket dict."""
    from ..search_strategies import hyperband_plan, successive_halving_plan

    if strategy == "successive_halving":
        return successive_halving_plan(
            initial_candidates,
            rounds=rounds,
            reduction_factor=reduction_factor,
        )
    resources = float(reduction_factor) ** max(0, int(rounds) - 1)
    return hyperband_plan(
        max_resources=resources,
        eta=reduction_factor,
        min_resource=1.0,
    )


def _plan_round_total(plan: list[dict[str, Any]]) -> int:
    return sum(int(item["candidates"]) for item in plan)


def _normalize_round_candidates(
    plan: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Make planned round counts match the executable promotion chain.

    A non-integer reduction factor can round ``keep`` above the next round's
    planned candidate count (or below it).  Execution can only evaluate the
    promoted ``keep`` from the previous round, so the effective count is
    ``min(next.candidates, previous.keep)``.  Normalising here keeps the budget
    estimate and the executed schedule identical.
    """
    normalized: list[dict[str, Any]] = []
    for item in plan:
        current = dict(item)
        if normalized:
            current["candidates"] = min(
                int(current["candidates"]), int(normalized[-1]["keep"])
            )
        normalized.append(current)
    return normalized


def _auto_tune_budget_fields(
    *,
    max_evals: int,
    multi_fidelity: bool,
    allocated: int,
    used: int,
    budget_truncated: bool,
    insufficient_budget: bool = False,
) -> dict[str, Any]:
    """Flat budget contract shared by plan, data and run records.

    ``budget_mode="total"`` means ``max_evals`` caps all evaluations (including
    promoted re-evaluations) for multi-fidelity strategies.  Sequential/adaptive
    strategies keep ``budget_mode="evaluations"`` where it caps candidates.
    """
    remaining = max(0, int(max_evals) - int(used))
    unallocated = max(0, int(max_evals) - int(allocated))
    return {
        "budget_mode": "total" if multi_fidelity else "evaluations",
        "requested_max_evals": int(max_evals),
        "allocated_evaluations": int(allocated),
        "evaluations_used": int(used),
        "budget_truncated": bool(budget_truncated),
        # Budget left after what was actually evaluated.  ``unallocated`` is the
        # plan-time counterpart (requested minus scheduled).
        "budget_remaining": int(remaining),
        "budget_unallocated": int(unallocated),
        "insufficient_budget": bool(insufficient_budget),
    }


def _fit_successive_halving_budget(
    max_evals: int,
    *,
    rounds: int,
    reduction_factor: float,
    fidelity_levels: list[float] | None = None,
    candidate_limit: int | None = None,
    requested_rounds: int | None = None,
) -> dict[str, Any] | None:
    """Largest successive-halving plan whose total candidate count fits.

    The requested rounds are kept when any initial count fits; otherwise rounds
    are reduced (fidelity levels still end at the full-fidelity round) until a
    one-candidate plan fits.  Returns ``None`` only when no positive budget plan
    can exist.  ``candidate_limit`` caps the initial count to what the space can
    actually sample.
    """
    from ..search_strategies import successive_halving_plan

    if isinstance(max_evals, bool) or not isinstance(max_evals, int) or max_evals < 1:
        return None
    requested = int(rounds) if requested_rounds is None else int(requested_rounds)
    requested = max(1, requested)
    if isinstance(rounds, bool) or not isinstance(rounds, int) or rounds < 1:
        return None
    effective_rounds = min(int(rounds), max_evals)
    levels = None
    if fidelity_levels is not None:
        levels = [float(item) for item in fidelity_levels]
        if not levels:
            return None
        effective_rounds = min(effective_rounds, len(levels))
        levels = levels[-effective_rounds:]

    def build(initial: int) -> tuple[int, list[dict[str, Any]]]:
        plan = successive_halving_plan(
            initial,
            rounds=effective_rounds,
            reduction_factor=float(reduction_factor),
            fidelity_levels=levels,
        )
        plan = _normalize_round_candidates(plan)
        return _plan_round_total(plan), plan

    minimum, _minimum_plan = build(1)
    if minimum > max_evals:
        return None

    limit = (
        max_evals
        if candidate_limit is None
        else max(1, min(int(candidate_limit), max_evals))
    )
    low, high = 1, limit
    best_initial = 1
    best_total = minimum
    best_plan = _minimum_plan
    while low <= high:
        middle = (low + high) // 2
        total, plan = build(middle)
        if total <= max_evals:
            best_initial = middle
            best_total = total
            best_plan = plan
            low = middle + 1
        else:
            high = middle - 1
    if candidate_limit is not None:
        best_initial = min(best_initial, int(candidate_limit))
        best_total, best_plan = build(best_initial)
    return {
        "initial_candidates": best_initial,
        "rounds": effective_rounds,
        "requested_rounds": requested,
        "plan": best_plan,
        "allocated_evaluations": best_total,
        "budget_truncated": effective_rounds < requested,
    }


def _fit_hyperband_budget(
    max_evals: int,
    *,
    rounds: int,
    reduction_factor: float,
) -> dict[str, Any]:
    """Fit Hyperband brackets, in order, into one total evaluation budget.

    The bracket template still comes from :func:`hyperband_plan` (via
    ``_auto_tune_fidelity_plan``).  Each bracket is fitted with the successive
    halving helper against the budget left by earlier brackets.  A bracket whose
    full round schedule cannot fit is skipped and recorded; its budget stays
    available for later (smaller) brackets.
    """
    base = _auto_tune_fidelity_plan("hyperband", 1, rounds, reduction_factor)
    assert isinstance(base, dict)
    remaining = int(max_evals)
    allocated = 0
    fitted_brackets: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    truncated = False
    for bracket in base["brackets"]:
        required_rounds = len(bracket["rounds"])
        if remaining < required_rounds:
            skipped.append(
                {
                    "bracket": int(bracket["bracket"]),
                    "reason": "insufficient_budget",
                    "required_rounds": required_rounds,
                    "required_min_evaluations": required_rounds,
                    "remaining": remaining,
                }
            )
            truncated = True
            continue
        levels = [float(item["fidelity"]) for item in bracket["rounds"]]
        fit = _fit_successive_halving_budget(
            remaining,
            rounds=required_rounds,
            reduction_factor=float(base.get("eta") or reduction_factor),
            fidelity_levels=levels,
            requested_rounds=required_rounds,
        )
        if fit is None or fit["allocated_evaluations"] <= 0:
            skipped.append(
                {
                    "bracket": int(bracket["bracket"]),
                    "reason": "insufficient_budget",
                    "required_rounds": required_rounds,
                    "required_min_evaluations": required_rounds,
                    "remaining": remaining,
                }
            )
            truncated = True
            continue
        fitted = {
            **bracket,
            "requested_initial_candidates": int(bracket["initial_candidates"]),
            "initial_candidates": fit["initial_candidates"],
            "rounds": fit["plan"],
            "allocated_evaluations": fit["allocated_evaluations"],
        }
        fitted_brackets.append(fitted)
        allocated += fit["allocated_evaluations"]
        remaining -= fit["allocated_evaluations"]
        if fit["budget_truncated"]:
            truncated = True
        if remaining <= 0:
            break

    if not fitted_brackets and max_evals >= 1:
        # Always give the smallest bracket a chance: one candidate at full
        # fidelity keeps the "best_fidelity" contract meaningful.
        bracket = base["brackets"][-1]
        levels = [float(item["fidelity"]) for item in bracket["rounds"]]
        fit = _fit_successive_halving_budget(
            max_evals,
            rounds=len(bracket["rounds"]),
            reduction_factor=float(base.get("eta") or reduction_factor),
            fidelity_levels=levels,
            requested_rounds=len(bracket["rounds"]),
        )
        if fit is not None:
            fitted_brackets.append(
                {
                    **bracket,
                    "requested_initial_candidates": int(bracket["initial_candidates"]),
                    "initial_candidates": fit["initial_candidates"],
                    "rounds": fit["plan"],
                    "allocated_evaluations": fit["allocated_evaluations"],
                }
            )
            allocated = fit["allocated_evaluations"]
            remaining = int(max_evals) - allocated

    return {
        "kind": "hyperband",
        "eta": base.get("eta"),
        "max_resources": base.get("max_resources"),
        "min_resource": base.get("min_resource"),
        "s_max": base.get("s_max"),
        "brackets": fitted_brackets,
        "skipped_brackets": skipped,
        "budget_mode": "total",
        "requested_max_evals": int(max_evals),
        "allocated_evaluations": allocated,
        "budget_truncated": truncated,
        "insufficient_budget": not fitted_brackets,
    }


def _prepare_multi_fidelity_plan(
    schema: dict[str, Any],
    strategy: str,
    max_evals: int,
    seed: int,
    rounds: int,
    reduction_factor: float,
) -> dict[str, Any]:
    """Build the fitted multi-fidelity plan and its deterministic candidates.

    Both ``--plan-only`` and execution call this helper, so the reported budget
    estimate and the executed schedule cannot drift apart.
    """
    from ..search_space import sample_candidates

    if strategy == "successive_halving":
        fit = _fit_successive_halving_budget(
            max_evals, rounds=rounds, reduction_factor=reduction_factor
        )
        if fit is None:
            raise UsageError("评估预算不足以执行 successive_halving")
        candidates = sample_candidates(schema, fit["initial_candidates"], seed)
        if not candidates:
            raise UsageError("参数空间没有可用候选")
        if len(candidates) < fit["initial_candidates"]:
            refit = _fit_successive_halving_budget(
                max_evals,
                rounds=rounds,
                reduction_factor=reduction_factor,
                candidate_limit=len(candidates),
            )
            if refit is not None:
                fit = refit
            candidates = candidates[: fit["initial_candidates"]]
        return {
            "strategy": strategy,
            "fidelity_plan": fit["plan"],
            "candidates": candidates,
            "candidates_by_bracket": None,
            "initial_candidates": len(candidates),
            "allocated_evaluations": _plan_round_total(fit["plan"]),
            "effective_rounds": fit["rounds"],
            "requested_rounds": fit["requested_rounds"],
            "budget_truncated": bool(fit["budget_truncated"]),
            "insufficient_budget": False,
        }

    fitted = _fit_hyperband_budget(
        max_evals, rounds=rounds, reduction_factor=reduction_factor
    )
    candidates_by_bracket: dict[int, list[dict[str, str]]] = {}
    flat: list[dict[str, str]] = []
    rebuilt_brackets: list[dict[str, Any]] = []
    allocated = 0
    for bracket in fitted["brackets"]:
        bracket_index = int(bracket["bracket"])
        requested = int(bracket["initial_candidates"])
        samples = sample_candidates(
            schema, requested, seed + bracket_index * 1000
        )
        if not samples:
            continue
        if len(samples) < requested:
            refit = _fit_successive_halving_budget(
                int(bracket.get("allocated_evaluations") or requested),
                rounds=len(bracket["rounds"]),
                reduction_factor=float(fitted.get("eta") or reduction_factor),
                fidelity_levels=[
                    float(item["fidelity"]) for item in bracket["rounds"]
                ],
                candidate_limit=len(samples),
                requested_rounds=len(bracket["rounds"]),
            )
            if refit is not None:
                bracket = {
                    **bracket,
                    "initial_candidates": refit["initial_candidates"],
                    "rounds": refit["plan"],
                    "allocated_evaluations": refit["allocated_evaluations"],
                }
                samples = samples[: refit["initial_candidates"]]
        candidates_by_bracket[bracket_index] = samples
        flat.extend(samples)
        allocated += int(bracket.get("allocated_evaluations") or 0)
        rebuilt_brackets.append(bracket)
    if not flat:
        raise UsageError("参数空间没有可用候选")
    plan = {
        **fitted,
        "brackets": rebuilt_brackets,
        "allocated_evaluations": allocated,
        "budget_truncated": bool(fitted.get("budget_truncated")),
        "insufficient_budget": not rebuilt_brackets,
    }
    return {
        "strategy": strategy,
        "fidelity_plan": plan,
        "candidates": flat,
        "candidates_by_bracket": candidates_by_bracket,
        "initial_candidates": len(flat),
        "allocated_evaluations": allocated,
        "effective_rounds": None,
        "requested_rounds": None,
        "budget_truncated": bool(plan["budget_truncated"]),
        "insufficient_budget": bool(plan["insufficient_budget"]),
    }


def _fidelity_image_subset(images: list[str], fraction: Any) -> list[str]:
    """Deterministically take the first ``ceil(len(images) * fraction)`` images."""
    if not images:
        return []
    try:
        value = float(fraction)
    except (TypeError, ValueError):
        return list(images)
    if not math.isfinite(value) or value >= 1.0:
        return list(images)
    if value <= 0.0:
        value = 1.0 / len(images)
    count = max(1, int(math.ceil(len(images) * value - 1e-12)))
    return list(images[: min(len(images), count)])


def _dataset_manifest_summary(
    manifest: dict[str, Any],
    manifest_path: str,
    *,
    search_split: str | None,
    search_images: list[str],
    validation_split: str | None,
    validation_images: list[str] | None,
    test_split: str | None,
    test_images: list[str] | None,
) -> dict[str, Any]:
    """Compact, read-only manifest provenance stored in plan/run records."""
    from pathlib import Path

    counts = manifest.get("counts")
    counts = dict(counts) if isinstance(counts, dict) else {}
    split_counts = counts.get("by_split")
    split_counts = dict(split_counts) if isinstance(split_counts, dict) else {}

    def split_info(split: str | None, paths: list[str] | None) -> dict[str, Any] | None:
        if not split:
            return None
        return {
            "split": str(split),
            "images": len(paths or []),
            "declared": split_counts.get(str(split)),
        }

    return {
        "path": str(Path(manifest_path).resolve()),
        "fingerprint": manifest.get("fingerprint"),
        "dataset_id": manifest.get("dataset_id"),
        "split_counts": split_counts,
        "counts": counts,
        "search": split_info(search_split, search_images),
        "validation": split_info(validation_split, validation_images),
        "test": split_info(test_split, test_images),
    }


def _term_vector(row: dict[str, Any], term_count: int) -> tuple[float, ...] | None:
    """Objective vector for Pareto dominance: normalized_score, else raw_score."""
    terms = row.get("term_scores") or []
    if term_count <= 0 or len(terms) != term_count:
        return None
    vector: list[float] = []
    for term in terms:
        value = term.get("normalized_score")
        if value is None:
            value = term.get("raw_score")
        number = _numeric_value(value)
        if number is None:
            return None
        vector.append(number)
    return tuple(vector)


def _dominates(left: tuple[float, ...], right: tuple[float, ...]) -> bool:
    """Component-wise dominance for 'lower is better' objectives."""
    return all(a <= b for a, b in zip(left, right)) and any(a < b for a, b in zip(left, right))


def _assign_pareto_ranks(rows: list[dict[str, Any]], term_count: int) -> list[str]:
    """Mark Pareto ranks and return the first (non-dominated) front's candidate ids.

    Every term score is 'lower is better', so plain component-wise dominance is
    used. Only valid candidates participate; others keep ``pareto_rank=None``.
    The first front is rank 1, the next among the remainder rank 2, and so on.
    """
    for row in rows:
        row["pareto_rank"] = None
        row["dominated"] = None

    remaining: list[tuple[dict[str, Any], tuple[float, ...]]] = []
    for row in rows:
        if row.get("status") != "ok" or row.get("score") is None:
            continue
        vector = _term_vector(row, term_count)
        if vector is not None:
            remaining.append((row, vector))

    front: list[str] = []
    rank = 1
    while remaining:
        front_indexes: list[int] = []
        dominated_indexes: set[int] = set()
        for index, (_, vector) in enumerate(remaining):
            if any(
                _dominates(other, vector)
                for other_index, (_, other) in enumerate(remaining)
                if other_index != index
            ):
                dominated_indexes.add(index)
            else:
                front_indexes.append(index)
        if not front_indexes:  # defensive: finite sets always have maximal elements
            front_indexes = list(range(len(remaining)))
        for index in front_indexes:
            row = remaining[index][0]
            row["pareto_rank"] = rank
            row["dominated"] = rank > 1
            if rank == 1:
                front.append(str(row.get("candidate_id")))
        # Ties / mutual trade-offs leave several non-dominated rows; they all
        # belong to this front. Stop once nobody is left to peel off.
        if not dominated_indexes:
            break
        # The next rank is computed among the rows dominated in this round.
        remaining = [
            item for index, item in enumerate(remaining) if index in dominated_indexes
        ]
        rank += 1
    return front


def algo_auto_tune(
    cfg: RuntimeConfig,
    algo_type: str | None,
    *,
    image: str | None = None,
    space: dict[str, list[str]] | None = None,
    space_schema: dict[str, Any] | None = None,
    dataset_manifest: str | None = None,
    dataset_search_split: str = "train",
    dataset_validation_split: str | None = "validation",
    dataset_test_split: str | None = None,
    objective: dict[str, Any],
    constraints: list[dict[str, Any]] | None = None,
    strategy: str = "grid",
    max_evals: int = 32,
    seed: int = 0,
    libs: str = "BasePackage;PowerCV;",
    wait_ms: int = 2500,
    out_dir: str | None = None,
    apply: bool = False,
    apply_component: str | None = None,
    persist: bool = False,
    image_limit: int | None = None,
    plan_only: bool = False,
    validation_image: str | None = None,
    early_stop_patience: int = 0,
    min_delta: float = 0.0,
    halving_rounds: int = 3,
    reduction_factor: float = 2.0,
    params: list[str] | None = None,
    links: dict[str, str] | None = None,
    roi: str | None = None,
    component: str | None = None,
    project: str | None = None,
    allow_invalid_images: bool = False,
    no_run_record: bool = False,
    cli_argv: list[str] | None = None,
) -> CommandResult:
    """Adaptive, multi-fidelity search in one warm native session.

    Strategies: ``grid`` / ``random`` / ``coordinate`` (legacy parity),
    ``tpe`` (alias ``bayesian``), ``evolution`` (evaluated sequentially), and
    ``successive_halving`` / ``hyperband`` for image-fraction multi-fidelity.

    Objectives accept the legacy single-metric form, a composite
    ``{"aggregate": "weighted_sum", "terms": [...]}`` form, a whitelisted
    arithmetic ``{"expression": "..."}``, or a trusted local scoring script
    ``{"script": "<path>", "timeout_seconds": 5, "args": {...}}``. Lower score is
    better. Script objectives execute the given file with the caller's privileges
    (no sandbox) and receive a JSON payload on stdin; this is an explicit trust
    boundary. ``pareto: true`` on a weighted_sum objective additionally reports
    the non-dominated front without changing ``best`` (weighted total).

    ``image`` may be a file or directory; when ``dataset_manifest`` is supplied
    it may be omitted and the search/validation/test image sets come from the
    manifest splits (read-only). ``plan_only`` resolves images/candidates/objective
    without starting a session and never executes a scoring script.
    ``validation_image`` remains the legacy held-out source when no manifest is
    supplied. ``early_stop_patience=0`` disables early stopping.

    ``max_evals`` semantics: number of sequential candidate evaluations for
    grid/random/coordinate/tpe/bayesian/evolution; initial candidate budget for
    successive_halving (total evaluations are larger because promotions are
    re-evaluated at higher fidelity); per-bracket initial candidate cap for
    hyperband.
    """
    from pathlib import Path
    from ..native_session import NativeSession

    started = time.monotonic()
    context: dict[str, Any] | None = None
    if component:
        if not project:
            raise UsageError("--component 需要同时指定 --project")
        context = _resolve_component_tune_context(cfg, project, component)
        if algo_type and algo_type != context["algo"]:
            raise UsageError(
                f"组件 {component} 的算法类型为 {context['algo']}，与指定的 {algo_type} 不一致"
            )
        algo_type = str(context["algo"])
    if not algo_type:
        raise UsageError("需要指定算子类型或 --component")
    if max_evals <= 0:
        raise UsageError("--max-evals 必须大于 0")
    strategy_key = str(strategy or "").strip().lower()
    strategy_choices = auto_tune_strategy_choices()
    if strategy_key not in strategy_choices:
        raise UsageError(
            "--strategy 可选 " + " / ".join(strategy_choices)
        )
    if isinstance(early_stop_patience, bool) or not isinstance(early_stop_patience, int) or early_stop_patience < 0:
        raise UsageError("--early-stop-patience 必须是非负整数")
    if strategy_key in _AUTO_TUNE_MULTI_FIDELITY_STRATEGIES:
        if (
            isinstance(halving_rounds, bool)
            or not isinstance(halving_rounds, int)
            or halving_rounds < 1
        ):
            raise UsageError("--halving-rounds 必须是正整数")
        try:
            reduction_value = float(reduction_factor)
        except (TypeError, ValueError) as exc:
            raise UsageError("--reduction-factor 必须是数字") from exc
        if not math.isfinite(reduction_value) or reduction_value <= 1.0:
            raise UsageError("--reduction-factor 必须大于 1")
    try:
        min_delta_value = float(min_delta)
    except (TypeError, ValueError) as exc:
        raise UsageError("--min-delta 必须是数字") from exc
    if not math.isfinite(min_delta_value) or min_delta_value < 0:
        raise UsageError("--min-delta 必须是非负有限数字")
    if image_limit is not None:
        if isinstance(image_limit, bool) or not isinstance(image_limit, int) or image_limit <= 0:
            raise UsageError("image_limit 必须是正整数")
    if image is not None and dataset_manifest is not None:
        raise UsageError("--image 与 --dataset-manifest 只能提供一个")
    if image is None and dataset_manifest is None:
        raise UsageError("需要 --image 或 --dataset-manifest")
    if dataset_manifest is not None and validation_image is not None:
        raise UsageError(
            "使用 --dataset-manifest 时请用 --dataset-validation-split，而不是 --validation-image"
        )
    if dataset_manifest is None and dataset_test_split:
        raise UsageError("--dataset-test-split 需要 --dataset-manifest")

    normalized_schema, space_fingerprint_value, space_source = _normalize_auto_tune_space(
        space, space_schema
    )
    canonical_strategy = _canonical_auto_tune_strategy(strategy_key)

    manifest: dict[str, Any] | None = None
    manifest_info: dict[str, Any] | None = None
    validation_images: list[str] | None = None
    test_images: list[str] | None = None
    if dataset_manifest is not None:
        from ..experiment_data import load_manifest, split_paths

        if not dataset_search_split:
            raise UsageError("--dataset-search-split 不能为空")
        manifest = load_manifest(dataset_manifest)
        images = split_paths(manifest, dataset_search_split, require_exists=True)
        if image_limit is not None:
            images = images[:image_limit]
        if not images:
            raise UsageError(f"搜索 split 没有可用图片: {dataset_search_split}")
        if dataset_validation_split:
            # Keep missing paths so the preflight below can report them instead
            # of silently shrinking a broken validation set.
            validation_images = split_paths(
                manifest,
                dataset_validation_split,
                only_ok=False,
                require_exists=False,
            )
            if image_limit is not None:
                validation_images = validation_images[:image_limit]
        if dataset_test_split:
            test_images = split_paths(
                manifest,
                dataset_test_split,
                only_ok=False,
                require_exists=False,
            )
            if image_limit is not None:
                test_images = test_images[:image_limit]
        manifest_info = _dataset_manifest_summary(
            manifest,
            dataset_manifest,
            search_split=dataset_search_split,
            search_images=images,
            validation_split=dataset_validation_split,
            validation_images=validation_images,
            test_split=dataset_test_split,
            test_images=test_images,
        )
    else:
        images = _collect_images(image, image_limit)

    cache_dir = cfg.state_dir / "cache"
    dataset = _preflight_image_dataset(
        images,
        allow_invalid_images=allow_invalid_images,
        cache_dir=cache_dir,
    )

    # Validation/test splits are preflighted before any session starts: a long
    # search must never end with a broken held-out set.  Missing paths are kept
    # in the split (``require_exists=False``) so the same allow-invalid switch
    # governs them.
    validation_dataset: dict[str, Any] | None = None
    test_dataset: dict[str, Any] | None = None
    if validation_images is not None:
        validation_dataset = _preflight_image_dataset(
            validation_images,
            allow_invalid_images=allow_invalid_images,
            cache_dir=cache_dir,
        )
    elif validation_image is not None:
        legacy_validation_images = _collect_images(validation_image, image_limit)
        validation_dataset = _preflight_image_dataset(
            legacy_validation_images,
            allow_invalid_images=allow_invalid_images,
            cache_dir=cache_dir,
        )
    if test_images is not None:
        test_dataset = _preflight_image_dataset(
            test_images,
            allow_invalid_images=allow_invalid_images,
            cache_dir=cache_dir,
        )
    validation_dataset_summary = _dataset_preflight_summary(validation_dataset)
    test_dataset_summary = _dataset_preflight_summary(test_dataset)
    if manifest_info is not None:
        manifest_info["validation_dataset"] = validation_dataset_summary
        manifest_info["test_dataset"] = test_dataset_summary

    normalized_objective = _normalize_objective(objective)
    pareto_enabled = (
        normalized_objective.get("aggregate") == "weighted_sum"
        and bool(normalized_objective.get("pareto"))
    )
    legacy_space = space if space_source == "legacy" else None
    constraints = list(constraints or [])
    effective_links = dict(context.get("links") or {}) if context else {}
    effective_links.update(links or {})
    base_params = _bench_param_dict(list(params or []))
    effective_roi = roi or (str(context.get("roi") or "") if context else "") or _bench_default_roi(images[0])
    roi = effective_roi or None
    apply_component = apply_component or component
    single_image_dir = _source_single_image_dir(image) if image is not None else None
    render_root = Path(out_dir).resolve() if out_dir else None
    space_arg = dict(space) if space is not None else None

    if plan_only:
        fidelity_plan: Any = None
        multi_fidelity_prepared: dict[str, Any] | None = None
        is_multi_fidelity = strategy_key in _AUTO_TUNE_MULTI_FIDELITY_STRATEGIES
        if is_multi_fidelity:
            multi_fidelity_prepared = _prepare_multi_fidelity_plan(
                normalized_schema,
                strategy_key,
                max_evals,
                seed,
                halving_rounds,
                reduction_factor,
            )
            fidelity_plan = multi_fidelity_prepared["fidelity_plan"]
            candidates = multi_fidelity_prepared["candidates"]
            evaluation_estimate = int(
                multi_fidelity_prepared["allocated_evaluations"]
            )
        else:
            candidates = _auto_tune_initial_candidates(
                normalized_schema,
                strategy_key,
                max_evals,
                seed,
                legacy_space=legacy_space,
            )
            evaluation_estimate = len(candidates)
            if _auto_tune_is_adaptive(strategy_key):
                evaluation_estimate = max(len(candidates), max_evals)
        budget_fields = _auto_tune_budget_fields(
            max_evals=max_evals,
            multi_fidelity=is_multi_fidelity,
            allocated=int(evaluation_estimate),
            used=0,
            budget_truncated=bool(
                multi_fidelity_prepared
                and (
                    multi_fidelity_prepared.get("budget_truncated")
                    or multi_fidelity_prepared.get("insufficient_budget")
                )
            ),
        )
        plan = {
            "images": images,
            "candidates": candidates,
            "candidates_count": len(candidates),
            "objective": normalized_objective,
            "constraints": constraints,
            "strategy": strategy,
            "strategy_impl": canonical_strategy,
            "max_evals": max_evals,
            "estimated_candidates": len(candidates),
            "evaluation_estimate": int(evaluation_estimate),
            "image_limit": image_limit,
            "roi": roi,
            "links": effective_links,
            "base_params": base_params,
            "component": component,
            "project": project,
            "validation_image": validation_image,
            "pareto": pareto_enabled,
            "dataset": dataset,
            "validation_dataset": validation_dataset_summary,
            "test_dataset": test_dataset_summary,
            "space_schema": normalized_schema,
            "space_fingerprint": space_fingerprint_value,
            "space_source": space_source,
            "fidelity_plan": fidelity_plan,
            "dataset_manifest": manifest_info,
            "early_stop_patience": early_stop_patience,
            "min_delta": min_delta_value,
            "halving_rounds": halving_rounds,
            "reduction_factor": reduction_factor,
            **budget_fields,
            "budget": dict(budget_fields),
        }
        lines = [
            f"auto-tune plan [{algo_type}] strategy={strategy} "
            f"images={len(images)} candidates={len(candidates)} "
            f"estimate={evaluation_estimate} "
            f"pareto={pareto_enabled} (plan_only)"
        ]
        lines.append(
            f"  space fingerprint={space_fingerprint_value[:16]} source={space_source}"
        )
        if manifest_info is not None:
            lines.append(
                f"  dataset {manifest_info.get('dataset_id')} "
                f"fingerprint={str(manifest_info.get('fingerprint') or '')[:16]} "
                f"splits={manifest_info.get('split_counts')}"
            )
        if fidelity_plan is not None:
            lines.append(f"  fidelity_plan={fidelity_plan}")
        lines.extend(f"  {candidate}" for candidate in candidates)
        plan_metrics = {
            "candidates": len(candidates),
            "valid": 0,
            "best_score": None,
            "best_params": None,
            "total_candidate_ms": 0.0,
            "mean_candidate_ms": 0.0,
            "best_candidate_ms": None,
        }
        run_record = _write_run_record(
            cfg,
            "auto-tune",
            no_run_record=no_run_record,
            algo=algo_type,
            args={
                "image": image,
                "space": space_arg,
                "space_schema": normalized_schema,
                "space_fingerprint": space_fingerprint_value,
                "space_source": space_source,
                "dataset_manifest": manifest_info,
                "dataset_search_split": dataset_search_split,
                "dataset_validation_split": dataset_validation_split,
                "dataset_test_split": dataset_test_split,
                "validation_dataset": validation_dataset_summary,
                "test_dataset": test_dataset_summary,
                "objective": objective,
                "constraints": constraints,
                "strategy": strategy,
                "strategy_impl": canonical_strategy,
                "max_evals": max_evals,
                "evaluation_estimate": int(evaluation_estimate),
                **budget_fields,
                "image_limit": image_limit,
                "validation_image": validation_image,
                "early_stop_patience": early_stop_patience,
                "min_delta": min_delta_value,
                "halving_rounds": halving_rounds,
                "reduction_factor": reduction_factor,
                "links": links,
                "params": params,
                "roi": roi,
                "component": component,
                "project": project,
                "plan_only": True,
                "allow_invalid_images": allow_invalid_images,
            },
            dataset=dataset,
            duration_ms=(time.monotonic() - started) * 1000,
            status="plan_only",
            metrics=plan_metrics,
            seed=seed,
            cli_argv=cli_argv,
            results=[],
        )
        if run_record["run_id"]:
            lines.append(f"  RUN {run_record['run_id']} -> {run_record['run_dir']}")
        return CommandResult(
            data={
                "algo": algo_type,
                "strategy": strategy,
                "objective": objective,
                "objective_normalized": normalized_objective,
                "constraints": constraints,
                "links": effective_links,
                "base_params": base_params,
                "roi": roi,
                "component": component,
                "project": project,
                "context": context,
                "plan_only": True,
                "plan": plan,
                "dataset": dataset,
                "dataset_manifest": manifest_info,
                "validation_dataset": validation_dataset_summary,
                "test_dataset": test_dataset_summary,
                "space_schema": normalized_schema,
                "space_fingerprint": space_fingerprint_value,
                "space_source": space_source,
                "strategy_impl": canonical_strategy,
                "fidelity_plan": fidelity_plan,
                "evaluation_estimate": int(evaluation_estimate),
                **budget_fields,
                "budget": dict(budget_fields),
                "early_stop": {
                    "enabled": bool(early_stop_patience),
                    "stop": False,
                    "reason": "plan_only",
                    "no_improvement": 0,
                    "patience": early_stop_patience,
                    "min_delta": min_delta_value,
                },
                "metrics": plan_metrics,
                "run_id": run_record["run_id"],
                "run_dir": run_record["run_dir"],
                "candidates_evaluated": 0,
                "valid_count": 0,
                "results": [],
                "best": None,
                "recommendation": None,
                "validation": None,
                "test": None,
                "apply": None,
                "pareto_enabled": pareto_enabled,
                "pareto_front": [],
                "execution_mode": "plan_only",
                "out_dir": str(render_root) if render_root else None,
            },
            text="\n".join(lines),
            returncode=0,
            phase="ok",
            partial=False,
            error=None,
        )

    rows: list[dict[str, Any]] = []
    valid: list[dict[str, Any]] = []
    best: dict[str, Any] | None = None
    validation: dict[str, Any] | None = None
    test_result: dict[str, Any] | None = None
    final_round_rows: list[dict[str, Any]] = []
    is_multi_fidelity = strategy_key in _AUTO_TUNE_MULTI_FIDELITY_STRATEGIES
    multi_fidelity_prepared: dict[str, Any] | None = None
    if is_multi_fidelity:
        # Build the fitted plan before the session exists; plan-only used the
        # exact same helper, so budget/estimate and execution agree.
        multi_fidelity_prepared = _prepare_multi_fidelity_plan(
            normalized_schema,
            strategy_key,
            max_evals,
            seed,
            halving_rounds,
            reduction_factor,
        )
    fidelity_plan_executed: Any = (
        multi_fidelity_prepared["fidelity_plan"]
        if multi_fidelity_prepared is not None
        else None
    )
    round_best_history: list[dict[str, Any]] = []
    early_stop_summary: dict[str, Any] = {
        "enabled": bool(early_stop_patience),
        "stop": False,
        "reason": "patience_disabled" if early_stop_patience == 0 else "patience_pending",
        "no_improvement": 0,
        "patience": early_stop_patience,
        "min_delta": min_delta_value,
    }
    session: NativeSession | None = None
    used_session = False
    try:
        session = NativeSession(cfg, local=True, serve_supported=True, timeout=max(wait_ms / 1000 + 20, 30))
        session.open()
        session.prepare(algo_type, libs=libs)
        used_session = True
    except Exception:  # noqa: BLE001
        if session is not None:
            try:
                session.close()
            except Exception:
                pass
        session = None
    try:
        from ..search_strategies import should_early_stop

        if _auto_tune_is_adaptive(strategy_key):
            from ..search_strategies import create_suggester

            suggester = create_suggester(
                normalized_schema, canonical_strategy, seed=seed
            )
            for index in range(1, max_evals + 1):
                suggestions = suggester.suggest(rows, 1)
                if not suggestions:
                    break
                params = suggestions[0]
                row, used_session = _evaluate_candidate(
                    session=session,
                    session_usable=used_session,
                    candidate_id=f"c{index:03d}",
                    params=params,
                    images=images,
                    wait_ms=wait_ms,
                    render_root=render_root,
                    objective=normalized_objective,
                    constraints=constraints,
                    roi=roi,
                    render_stem=f"candidate_{index:02d}",
                    single_image_dir=single_image_dir,
                    links=effective_links or None,
                    base_params=base_params,
                )
                rows.append(row)
                decision = should_early_stop(
                    rows,
                    patience=early_stop_patience,
                    min_delta=min_delta_value,
                    lower_is_better=True,
                )
                early_stop_summary = decision
                if decision["stop"]:
                    break

        elif strategy_key in _AUTO_TUNE_MULTI_FIDELITY_STRATEGIES:
            assert multi_fidelity_prepared is not None
            stopped = False

            def _after_round(
                scored_rows: list[dict[str, Any]],
                round_info: dict[str, Any],
                bracket_index: int | None = None,
            ) -> bool:
                """Apply early stopping only after a complete multi-fidelity round."""
                nonlocal early_stop_summary, stopped
                if not scored_rows:
                    return False
                round_best = scored_rows[0]
                entry = {
                    "score": round_best["score"],
                    "params": dict(round_best.get("params") or {}),
                    "status": "ok",
                    "metric": "round_best_score",
                    "round": int(round_info["round"]),
                    "fidelity": float(round_info["fidelity_fraction"]),
                    "fidelity_raw": float(round_info["fidelity"]),
                    "candidate_id": round_best.get("candidate_id"),
                    "images_evaluated": round_best.get("images_evaluated"),
                }
                if bracket_index is not None:
                    entry["bracket"] = int(bracket_index)
                round_best_history.append(entry)
                decision = should_early_stop(
                    round_best_history,
                    patience=early_stop_patience,
                    min_delta=min_delta_value,
                    lower_is_better=True,
                )
                decision["metric"] = "round_best_score"
                decision["early_stopped"] = bool(decision["stop"])
                decision["round_best_score"] = entry["score"]
                decision["round_best_params"] = entry["params"]
                decision["round"] = entry["round"]
                decision["fidelity"] = entry["fidelity"]
                if bracket_index is not None:
                    decision["bracket"] = int(bracket_index)
                early_stop_summary = decision
                stopped = bool(decision["stop"])
                return stopped

            if strategy_key == "successive_halving":
                current = list(multi_fidelity_prepared["candidates"])
                for round_info in multi_fidelity_prepared["fidelity_plan"]:
                    # Never evaluate more than the planned round budget: with a
                    # non-integer reduction factor ``keep`` can round above the
                    # next round's planned count.
                    current = current[: int(round_info["candidates"])]
                    subset = _fidelity_image_subset(
                        images, round_info["fidelity_fraction"]
                    )
                    round_rows: list[dict[str, Any]] = []
                    for index, params in enumerate(current, start=1):
                        candidate_id = (
                            f"r{int(round_info['round'])}c{index:03d}"
                        )
                        row, used_session = _evaluate_candidate(
                            session=session,
                            session_usable=used_session,
                            candidate_id=candidate_id,
                            params=params,
                            images=subset,
                            wait_ms=wait_ms,
                            render_root=render_root,
                            objective=normalized_objective,
                            constraints=constraints,
                            roi=roi,
                            render_stem=candidate_id,
                            single_image_dir=(
                                single_image_dir
                                if len(subset) == len(images)
                                else None
                            ),
                            links=effective_links or None,
                            base_params=base_params,
                        )
                        row["round"] = int(round_info["round"])
                        row["fidelity"] = float(
                            round_info["fidelity_fraction"]
                        )
                        row["fidelity_raw"] = float(round_info["fidelity"])
                        rows.append(row)
                        round_rows.append(row)
                    scored = [
                        item
                        for item in round_rows
                        if item["status"] == "ok" and item["score"] is not None
                    ]
                    scored.sort(
                        key=lambda item: (item["score"], item["candidate_id"])
                    )
                    if _after_round(scored, round_info):
                        break
                    if not scored:
                        break
                    keep = int(round_info["keep"])
                    current = [
                        item["params"] for item in scored[:keep]
                    ]
                    if not current:
                        break
            else:
                candidates_by_bracket = (
                    multi_fidelity_prepared["candidates_by_bracket"] or {}
                )
                for bracket in multi_fidelity_prepared["fidelity_plan"]["brackets"]:
                    bracket_index = int(bracket["bracket"])
                    current = list(
                        candidates_by_bracket.get(bracket_index) or []
                    )
                    if not current:
                        continue
                    for round_info in bracket["rounds"]:
                        current = current[: int(round_info["candidates"])]
                        subset = _fidelity_image_subset(
                            images, round_info["fidelity_fraction"]
                        )
                        round_rows = []
                        for index, params in enumerate(current, start=1):
                            candidate_id = (
                                f"b{bracket_index}"
                                f"r{int(round_info['round'])}c{index:03d}"
                            )
                            row, used_session = _evaluate_candidate(
                                session=session,
                                session_usable=used_session,
                                candidate_id=candidate_id,
                                params=params,
                                images=subset,
                                wait_ms=wait_ms,
                                render_root=render_root,
                                objective=normalized_objective,
                                constraints=constraints,
                                roi=roi,
                                render_stem=candidate_id,
                                single_image_dir=(
                                    single_image_dir
                                    if len(subset) == len(images)
                                    else None
                                ),
                                links=effective_links or None,
                                base_params=base_params,
                            )
                            row["bracket"] = bracket_index
                            row["round"] = int(round_info["round"])
                            row["fidelity"] = float(
                                round_info["fidelity_fraction"]
                            )
                            row["fidelity_raw"] = float(
                                round_info["fidelity"]
                            )
                            rows.append(row)
                            round_rows.append(row)
                        scored = [
                            item
                            for item in round_rows
                            if item["status"] == "ok"
                            and item["score"] is not None
                        ]
                        scored.sort(
                            key=lambda item: (
                                item["score"],
                                item["candidate_id"],
                            )
                        )
                        if _after_round(
                            scored, round_info, bracket_index
                        ):
                            break
                        if not scored:
                            break
                        keep = int(round_info["keep"])
                        current = [
                            item["params"] for item in scored[:keep]
                        ]
                        if not current:
                            break
                    if stopped or not current:
                        break

        else:
            candidates = _auto_tune_initial_candidates(
                normalized_schema,
                strategy_key,
                max_evals,
                seed,
                legacy_space=legacy_space,
            )
            for index, params in enumerate(candidates, start=1):
                row, used_session = _evaluate_candidate(
                    session=session,
                    session_usable=used_session,
                    candidate_id=f"c{index:03d}",
                    params=params,
                    images=images,
                    wait_ms=wait_ms,
                    render_root=render_root,
                    objective=normalized_objective,
                    constraints=constraints,
                    roi=roi,
                    render_stem=f"candidate_{index:02d}",
                    single_image_dir=single_image_dir,
                    links=effective_links or None,
                    base_params=base_params,
                )
                rows.append(row)
                decision = should_early_stop(
                    rows,
                    patience=early_stop_patience,
                    min_delta=min_delta_value,
                    lower_is_better=True,
                )
                early_stop_summary = decision
                if decision["stop"]:
                    break

        if is_multi_fidelity and not round_best_history:
            decision = should_early_stop(
                [],
                patience=early_stop_patience,
                min_delta=min_delta_value,
                lower_is_better=True,
            )
            decision["metric"] = "round_best_score"
            decision["early_stopped"] = False
            early_stop_summary = decision

        valid = [row for row in rows if row["status"] == "ok" and row["score"] is not None]
        full_fidelity_rows: list[dict[str, Any]] = []
        if is_multi_fidelity:
            full_fidelity_rows = [
                row for row in valid if _row_is_full_fidelity(row, len(images))
            ]
            best_pool = full_fidelity_rows or valid
        else:
            best_pool = valid
        best = (
            min(best_pool, key=lambda row: (row["score"], row["candidate_id"]))
            if best_pool
            else None
        )
        best_fidelity: float | None = None
        if best is not None:
            if is_multi_fidelity:
                best_fidelity = (
                    1.0
                    if _row_is_full_fidelity(best, len(images))
                    else float(best.get("fidelity") or 0.0)
                )
            else:
                best_fidelity = 1.0
        full_fidelity_available = (
            bool(full_fidelity_rows) if is_multi_fidelity else bool(valid)
        )
        early_stopped = bool(early_stop_summary.get("stop"))
        early_stop_summary["early_stopped"] = early_stopped
        early_stop_summary["remaining_budget"] = max(0, max_evals - len(rows))
        early_stop_summary["full_fidelity_available"] = full_fidelity_available
        early_stop_summary["best_fidelity"] = best_fidelity
        early_stopped_without_full_fidelity = bool(
            early_stopped and is_multi_fidelity and not full_fidelity_available
        )
        early_stop_summary["early_stopped_without_full_fidelity"] = (
            early_stopped_without_full_fidelity
        )
        if early_stopped_without_full_fidelity:
            early_stop_summary["reason_detail"] = (
                "early_stopped_without_full_fidelity"
            )
        pareto_front: list[str] = []
        if pareto_enabled:
            pareto_front = _assign_pareto_ranks(
                rows, len(normalized_objective.get("terms") or [])
            )
        for row in rows:
            row["best"] = row is best

        if best is not None:
            if validation_images is not None:
                validation = _evaluate_validation(
                    session=session,
                    session_usable=used_session,
                    params=best["params"],
                    images=validation_images,
                    label="validation",
                    wait_ms=wait_ms,
                    render_root=render_root,
                    objective=normalized_objective,
                    roi=roi,
                    links=effective_links or None,
                    base_params=base_params,
                )
            elif validation_image:
                validation = _evaluate_validation(
                    session=session,
                    session_usable=used_session,
                    params=best["params"],
                    validation_image=validation_image,
                    image_limit=image_limit,
                    wait_ms=wait_ms,
                    render_root=render_root,
                    objective=normalized_objective,
                    roi=roi,
                    links=effective_links or None,
                    base_params=base_params,
                )
            if test_images is not None:
                test_result = _evaluate_validation(
                    session=session,
                    session_usable=used_session,
                    params=best["params"],
                    images=test_images,
                    label="test",
                    wait_ms=wait_ms,
                    render_root=render_root,
                    objective=normalized_objective,
                    roi=roi,
                    links=effective_links or None,
                    base_params=base_params,
                )
    finally:
        if session is not None:
            try:
                if used_session:
                    session.close_eval()
            except Exception:
                pass
            try:
                session.close()
            except Exception:
                pass

    apply_result: dict[str, Any] | None = None
    if apply:
        if best is None:
            raise ValidationError("没有满足约束的候选，拒绝 apply")
        if not apply_component:
            raise UsageError("--apply 需要 --apply-component 指定运行中宿主的算法实例")
        from . import runtime as rt_dom

        checkpoint = rt_dom.attr_checkpoint(cfg, [apply_component])
        checkpoint_id = str(checkpoint.data.get("checkpoint_id") or "")
        pairs = [f"{apply_component}.{key}={value}" for key, value in best["params"].items()]
        try:
            applied = rt_dom.attr_set(cfg, pairs, strict=True, persist=persist)
            apply_result = {
                "applied": True,
                "checkpoint_id": checkpoint_id,
                "pairs": pairs,
                "persist": bool(persist),
                "result": applied.data,
            }
        except Exception as exc:  # noqa: BLE001
            rollback = None
            if checkpoint_id:
                try:
                    rollback = rt_dom.attr_rollback(cfg, checkpoint_id).data
                except Exception as rollback_exc:  # noqa: BLE001
                    rollback = {"error": str(rollback_exc)}
            apply_result = {
                "applied": False,
                "checkpoint_id": checkpoint_id,
                "pairs": pairs,
                "error": f"{type(exc).__name__}: {exc}",
                "rollback": rollback,
            }

    # A requested write-back that failed must not be reported as a successful
    # tuning run: search success and apply success are separate facts.
    apply_failed = bool(apply and apply_result is not None and not apply_result.get("applied"))

    if multi_fidelity_prepared is not None:
        evaluation_estimate = int(
            multi_fidelity_prepared["allocated_evaluations"]
        )
    else:
        evaluation_estimate = len(rows)
    budget_fields = _auto_tune_budget_fields(
        max_evals=max_evals,
        multi_fidelity=is_multi_fidelity,
        allocated=(
            evaluation_estimate if is_multi_fidelity else len(rows)
        ),
        used=len(rows),
        budget_truncated=bool(
            multi_fidelity_prepared
            and (
                multi_fidelity_prepared.get("budget_truncated")
                or multi_fidelity_prepared.get("insufficient_budget")
            )
        ),
        insufficient_budget=bool(
            multi_fidelity_prepared
            and multi_fidelity_prepared.get("insufficient_budget")
        ),
    )
    metrics = _auto_tune_metrics(rows, best)
    run_record = _write_run_record(
        cfg,
        "auto-tune",
        no_run_record=no_run_record,
        algo=algo_type,
        args={
            "image": image,
            "space": space_arg,
            "space_schema": normalized_schema,
            "space_fingerprint": space_fingerprint_value,
            "space_source": space_source,
            "dataset_manifest": manifest_info,
            "dataset_search_split": dataset_search_split,
            "dataset_validation_split": dataset_validation_split,
            "dataset_test_split": dataset_test_split,
            "validation_dataset": validation_dataset_summary,
            "test_dataset": test_dataset_summary,
            "objective": objective,
            "constraints": constraints,
            "strategy": strategy,
            "strategy_impl": canonical_strategy,
            "max_evals": max_evals,
            "evaluation_estimate": int(evaluation_estimate),
            **budget_fields,
            "image_limit": image_limit,
            "validation_image": validation_image,
            "early_stop_patience": early_stop_patience,
            "min_delta": min_delta_value,
            "early_stop": early_stop_summary,
            "best_fidelity": best_fidelity,
            "early_stopped_without_full_fidelity": early_stopped_without_full_fidelity,
            "halving_rounds": halving_rounds,
            "reduction_factor": reduction_factor,
            "links": links,
            "params": params,
            "roi": roi,
            "component": component,
            "project": project,
            "plan_only": False,
            "allow_invalid_images": allow_invalid_images,
        },
        dataset=dataset,
        duration_ms=(time.monotonic() - started) * 1000,
        status="apply_failed" if apply_failed else ("ok" if best is not None else "no_best"),
        metrics=metrics,
        seed=seed,
        cli_argv=cli_argv,
        results=_auto_tune_result_rows(rows),
        rendered_dir=str(render_root) if render_root else None,
    )

    lines = [
        f"auto-tune [{algo_type}] strategy={strategy} evaluated={len(rows)} valid={len(valid)} "
        f"images={len(images)} session={'warm' if used_session else 'none'}"
    ]
    for row in rows:
        failed = f" failed_images={len(row.get('failed_images') or [])}" if row.get("failed_images") else ""
        fidelity = (
            f" fidelity={row['fidelity']} round={row.get('round')}"
            if row.get("fidelity") is not None
            else ""
        )
        lines.append(
            f"  {row['candidate_id']} status={row['status']} score={row['score']} "
            f"images={row.get('images_evaluated')}{fidelity} "
            f"params={row['params']} outputs={row['outputs']}{failed}"
        )
    if best is not None:
        lines.append(f"  BEST {best['candidate_id']}: {best['params']}")
    if strategy_key in _AUTO_TUNE_MULTI_FIDELITY_STRATEGIES:
        lines.append(
            f"  FIDELITY plan={fidelity_plan_executed} "
            f"winner_images={best.get('images_evaluated') if best else None}"
        )
    lines.append(
        f"  EARLY_STOP stop={early_stop_summary.get('stop')} "
        f"reason={early_stop_summary.get('reason')} "
        f"no_improvement={early_stop_summary.get('no_improvement')}"
    )
    if pareto_enabled:
        lines.append(f"  PARETO front={','.join(pareto_front) if pareto_front else '-'}")
    if validation is not None:
        lines.append(
            f"  VALIDATION status={validation['status']} score={validation['score']} "
            f"images={validation['images_evaluated']}"
        )
    if test_result is not None:
        lines.append(
            f"  TEST status={test_result['status']} score={test_result['score']} "
            f"images={test_result['images_evaluated']}"
        )
    if apply_failed:
        lines.append(f"  APPLY FAILED: {apply_result.get('error')}")
    if run_record["run_id"]:
        lines.append(f"  RUN {run_record['run_id']} -> {run_record['run_dir']}")
    if best is None:
        returncode, phase, error = 1, "check", "没有满足约束的候选"
    elif apply_failed:
        returncode, phase, error = 4, "validation", f"最佳参数写回在线宿主失败: {apply_result.get('error')}"
    else:
        returncode, phase, error = 0, "ok", None
    return CommandResult(
        data={
            "algo": algo_type,
            "strategy": strategy,
            "strategy_impl": canonical_strategy,
            "objective": objective,
            "objective_normalized": normalized_objective,
            "constraints": constraints,
            "images": images,
            "image_limit": image_limit,
            "space_schema": normalized_schema,
            "space_fingerprint": space_fingerprint_value,
            "space_source": space_source,
            "dataset_manifest": manifest_info,
            "validation_dataset": validation_dataset_summary,
            "test_dataset": test_dataset_summary,
            "fidelity_plan": fidelity_plan_executed,
            "evaluation_estimate": int(evaluation_estimate),
            **budget_fields,
            "budget": dict(budget_fields),
            "early_stop": early_stop_summary,
            "early_stopped": early_stopped,
            "early_stop_reason": early_stop_summary.get("reason"),
            "early_stopped_without_full_fidelity": early_stopped_without_full_fidelity,
            "best_fidelity": best_fidelity,
            "stop_reason": early_stop_summary.get("reason"),
            "no_improvement": early_stop_summary.get("no_improvement"),
            "links": effective_links,
            "base_params": base_params,
            "roi": roi,
            "component": component,
            "project": project,
            "context": context,
            "plan_only": False,
            "candidates_evaluated": len(rows),
            "valid_count": len(valid),
            "results": rows,
            "best": best,
            "recommendation": best["params"] if best else None,
            "validation": validation,
            "test": test_result,
            "apply": apply_result,
            "write_state": (
                "unknown" if apply_failed
                else ("verified" if apply_result and apply_result.get("applied") else "unchanged")
            ),
            "scope_states": {
                "runtime": (
                    "unknown" if apply_failed
                    else ("verified" if apply_result and apply_result.get("applied") else "unchanged")
                ),
                "disk": "verified",
            },
            "pareto_enabled": pareto_enabled,
            "pareto_front": pareto_front,
            "execution_mode": "native_session" if used_session else "unavailable",
            "out_dir": str(render_root) if render_root else None,
            "dataset": dataset,
            "metrics": metrics,
            "run_id": run_record["run_id"],
            "run_dir": run_record["run_dir"],
        },
        text="\n".join(lines),
        returncode=returncode,
        phase=phase,
        partial=bool(
            apply_failed
            or (
                best is not None
                and any(row["status"] != "ok" or row.get("failed_images") for row in rows)
            )
        ),
        error=error,
    )


def algo_bench(
    cfg: RuntimeConfig,
    algo_type: str,
    *,
    image: str,
    params: list[str] | None = None,
    links: list[str] | None = None,
    sweep: str | None = None,
    libs: str = "BasePackage;PowerCV;",
    out_dir: str | None = None,
    wait_ms: int = 2500,
    timeout: float = 25.0,
    render_all: bool = False,
    render_failures: bool = False,
    render_best: bool = False,
    allow_invalid_images: bool = False,
    no_run_record: bool = False,
    cli_argv: list[str] | None = None,
) -> CommandResult:
    """Benchmark an algorithm in one warm native session; per-case failures survive."""
    from pathlib import Path
    import time as _t
    from .. import native_client as nc
    from ..native_session import NativeSession

    started = time.monotonic()
    base_params = list(params or ())
    cases: list[list[str]] = [base_params]
    if sweep:
        if "=" not in sweep:
            raise UsageError("--sweep 格式应为 属性名=值1,值2,...")
        sk, svals = sweep.split("=", 1)
        vals = [v.strip() for v in svals.split(",") if v.strip()]
        if not sk.strip() or not vals:
            raise UsageError("--sweep 必须包含属性名和至少一个候选值")
        cases = [[*base_params, f"{sk.strip()}={v}"] for v in vals]

    images = _collect_images(image)
    dataset = _preflight_image_dataset(
        images,
        allow_invalid_images=allow_invalid_images,
        cache_dir=cfg.state_dir / "cache",
    )

    safe_algo = re.sub(r"[^0-9A-Za-z_一-鿿-]+", "_", algo_type)
    save_root = (
        Path(out_dir).resolve()
        if out_dir
        else (cfg.state_dir / "algo_bench" / f"{safe_algo}_{_t.strftime('%Y%m%d_%H%M%S')}").resolve()
    )
    should_render = bool(out_dir or render_all or render_failures or render_best)
    roi = _bench_default_roi(image)
    links_map = _bench_param_dict(list(links or [])) if links else {}
    image_dir = _bench_image_dir(image)

    results: list[dict[str, Any]] = []
    session: NativeSession | None = None
    used_session = False
    fallback_reason: str | None = None
    try:
        session = NativeSession(cfg, local=True, serve_supported=True, timeout=max(timeout, 30.0))
        session.open()
        session.prepare(algo_type, libs=libs)
        used_session = True
    except Exception as exc:  # noqa: BLE001 - any session failure falls back to one-shot sandbox
        fallback_reason = f"{type(exc).__name__}: {exc}"
        if session is not None:
            try:
                session.close()
            except Exception:
                pass
        session = None

    try:
        for idx, cparams in enumerate(cases, start=1):
            params_map = _bench_param_dict(cparams)
            if roi and not any(key.split(".", 1)[-1].endswith("区域位置") for key in params_map):
                params_map["区域位置"] = roi
            out_img = (save_root / f"case_{idx:02d}.png") if should_render else None
            started = _t.monotonic()
            row: dict[str, Any] = {
                "case": idx,
                "params": cparams,
                "status": "runtime_failed",
                "frames_sent": 0,
                "outputs": {},
                "metrics": {},
                "shapes": None,
                "image": None,
            }
            try:
                if used_session and session is not None:
                    run = session.run_case(
                        params=params_map,
                        links=links_map or None,
                        image=image_dir,
                        wait_ms=wait_ms,
                        out=str(out_img) if out_img else None,
                    )
                    row.update({
                        "status": "ok",
                        "frames_sent": int(run.get("frames_sent") or 0),
                        "outputs": dict(run.get("outputs") or {}),
                        "metrics": dict(run.get("outputs") or {}),
                        "shapes": run.get("shapes"),
                        "image": run.get("image"),
                    })
                    if row["frames_sent"] < 1:
                        row["status"] = "no_frame"
                else:
                    ev = nc.eval_sandbox(
                        cfg,
                        algo_type=algo_type,
                        image_path=image,
                        params=cparams,
                        links=links,
                        libs=libs,
                        out_img=str(out_img) if out_img else None,
                        wait_ms=wait_ms,
                        timeout=timeout,
                    )
                    schema_attrs = (ev.get("algo_schema") or {}).get("attributes") or []
                    outputs = {a["name"]: a["value"] for a in schema_attrs if a.get("output")}
                    frames = int(ev.get("frames_sent") or 0)
                    row.update({
                        "status": "ok" if frames >= 1 else "no_frame",
                        "frames_sent": frames,
                        "outputs": outputs,
                        "metrics": dict(outputs),
                        "shapes": None,
                        "image": ev.get("image") if should_render else None,
                    })
            except RuntimeFailure as exc:
                code = str((exc.details or {}).get("code") or "")
                row["status"] = {
                    "MVP_NO_FRAME": "no_frame",
                    "BRIDGE_TIMEOUT": "timeout",
                    "BRIDGE_CRASHED": "bridge_crashed",
                }.get(code, "runtime_failed")
                row["error"] = str(exc)
                row["error_code"] = code or None
                if used_session and code in {"BRIDGE_TIMEOUT", "BRIDGE_CRASHED", "bridge_timeout", "bridge_crashed"}:
                    # The warm worker is no longer trustworthy; do not reuse it.
                    used_session = False
            except Exception as exc:  # noqa: BLE001 - one case must not abort the batch
                row["status"] = "runtime_failed"
                row["error"] = f"{type(exc).__name__}: {exc}"
            row["duration_ms"] = round((_t.monotonic() - started) * 1000, 2)
            results.append(row)
    finally:
        if session is not None:
            try:
                if used_session:
                    session.close_eval()
            except Exception:
                pass
            try:
                session.close()
            except Exception:
                pass

    if render_failures and not render_all and not render_best:
        for row in results:
            if row["status"] == "ok" and isinstance(row.get("image"), dict):
                img_path = Path(str(row["image"].get("path") or ""))
                try:
                    if img_path.is_file() and save_root in img_path.parents:
                        img_path.unlink()
                except OSError:
                    pass
                row["image"] = None
    if render_best and not render_all:
        def score(row: dict[str, Any]) -> tuple[Any, ...]:
            outputs = row.get("outputs") or {}
            passed = 0 if str(outputs.get("检测结果")) == "通过" else 1
            try:
                duration = float(outputs.get("处理时间(us)") or "inf")
            except (TypeError, ValueError):
                duration = float("inf")
            return (0 if row["status"] == "ok" else 1, passed, duration, row["case"])

        best = min(results, key=score) if results else None
        for row in results:
            if best is not None and row is best:
                continue
            if isinstance(row.get("image"), dict):
                img_path = Path(str(row["image"].get("path") or ""))
                try:
                    if img_path.is_file() and save_root in img_path.parents:
                        img_path.unlink()
                except OSError:
                    pass
                row["image"] = None
        if best is not None:
            for row in results:
                row["best"] = row is best

    ok_count = sum(1 for row in results if row["status"] == "ok")
    failed_count = len(results) - ok_count
    metrics = _bench_metrics(results)
    run_record = _write_run_record(
        cfg,
        "bench",
        no_run_record=no_run_record,
        algo=algo_type,
        args={
            "image": image,
            "params": list(params or []),
            "links": list(links or []),
            "sweep": sweep,
            "libs": libs,
            "out_dir": out_dir,
            "wait_ms": wait_ms,
            "timeout": timeout,
            "render_all": render_all,
            "render_failures": render_failures,
            "render_best": render_best,
            "allow_invalid_images": allow_invalid_images,
        },
        dataset=dataset,
        duration_ms=(time.monotonic() - started) * 1000,
        status="ok" if failed_count == 0 else "check",
        metrics=metrics,
        seed=None,
        cli_argv=cli_argv,
        results=_bench_result_rows(results),
        rendered_dir=str(save_root) if should_render else None,
    )
    lines = [
        f"algo bench [{algo_type}] ({len(results)} 组用例, "
        f"{'warm session' if used_session else 'one-shot sandbox'}):"
    ]
    for row in results:
        lines.append(
            f"  case#{row['case']} status={row['status']} params={row['params']} "
            f"frames={row['frames_sent']} outputs={row['outputs']}"
        )
    if run_record["run_id"]:
        lines.append(f"  RUN {run_record['run_id']} -> {run_record['run_dir']}")
    return CommandResult(
        data={
            "algo": algo_type,
            "libs": libs,
            "out_dir": str(save_root) if should_render else None,
            "execution_mode": "native_session" if used_session else "native_one_shot",
            "fallback_reason": fallback_reason,
            "total_cases": len(results),
            "ok_count": ok_count,
            "failed_count": failed_count,
            "results": results,
            "dataset": dataset,
            "metrics": metrics,
            "run_id": run_record["run_id"],
            "run_dir": run_record["run_dir"],
        },
        text="\n".join(lines),
        returncode=0 if failed_count == 0 else 1,
        phase="ok" if failed_count == 0 else "check",
        partial=failed_count > 0,
        error=None if failed_count == 0 else f"{failed_count} 组用例失败（前面的结果已保留）",
    )
