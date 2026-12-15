"""Live component catalog scanned from Com_dll plugins, tool .ui schemas, user_def_com.desc, and Project XMLs."""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import RuntimeConfig
from .errors import UsageError
from . import xml_store as xs

_INTERNAL_TYPES = {"组件管理器", "槽位连接线"}
_INSTALLABLE_KINDS = {"factory", "script"}
CATEGORIES: tuple[str, ...] = (
    "camera",
    "detector",
    "preprocess",
    "locate",
    "measure",
    "inspect",
    "script",
    "flow",
    "comm",
)
VISION_ALGO_CATEGORIES: frozenset[str] = frozenset({"preprocess", "locate", "measure", "inspect", "script"})

_TYPE_CATEGORY_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("camera", ("相机", "触发器", "光源", "采集")),
    ("detector", ("检测器",)),
    ("comm", ("通讯", "串口", "TCP", "UDP", "OPC", "PLC", "PCP", "Modbus", "Socket", "HTTP", "数据保存", "结果控制")),
    ("locate", ("匹配", "直线", "圆查找", "多点园", "椭圆", "交点", "定位", "标定", "刚体", "位姿", "补偿", "对位", "贴合")),
    ("measure", ("测量", "距离", "卡尺", "统计", "跨线计数", "面积", "角度", "高度", "体积")),
    ("inspect", ("缺陷", "雾斑", "斑点", "识别", "OCR", "二维码", "一维码", "条码", "模糊查找", "字符", "读码")),
    ("preprocess", ("预处理", "翻转", "旋转", "裁剪", "剪裁", "缩放", "拼合", "累积", "位面", "查找表", "畸变", "深度图32转8", "滤波", "二值")),
    ("script", ("脚本", "ACP", "关联检测", "文字显示")),
]


def categorize_type(name: str, kind: str | None = None) -> str:
    """Classify a component/algorithm type into the unified 9-category taxonomy."""
    if kind == "script":
        return "script"
    for cat, keywords in _TYPE_CATEGORY_RULES:
        if any(kw in name for kw in keywords):
            return cat
    return "flow"

_DLL_FACTORY_SUFFIXES = (
    "工具",
    "组件",
    "检测器",
    "综合",
    "设备",
    "触发器",
    "对象",
    "最优解",
    "补偿",
    "校正",
    "变换",
    "剪裁",
    "裁剪",
    "缩放",
    "拼合",
    "选择",
)
_DLL_NON_FACTORY_HINTS = (
    "不能",
    "没有",
    "失败",
    "错误",
    "支持",
    "必须",
    "需要",
    "创建",
    "找到",
    "设置",
    "写入",
    "连接",
    "打开",
    "目前",
    "使用",
    "进行",
    "用于",
    "允许",
    "可能",
    "计算出的",
    "启用",
    "被代理",
    "执行",
    "无选择",
    "未挂接",
    "辅助组件",
    "所有AI组件",
    "输出AI组件",
    "选择相机设备",
    "WebApi客户",
    "极性选择",
    "系统选择",
    "线型选择",
    "点字符选择",
    "边缘点选择",
    "圆弧选择",
    "轮廓",
    "比例缩放",
    "实际横向",
    "实际纵向",
    "拼接统计",
    "偏置校正",
    "仿射变换",
    "刚体变换",
    "投影变换",
    "相似变换",
    "平面查找",
    "图案查找",
    "像素选择",
    "图像平面选择",
)
_DLL_FACTORY_RE = re.compile(
    r"^(?:[A-Za-z0-9_]+)?[\u4e00-\u9fff][\u4e00-\u9fffA-Za-z0-9_ -]{1,22}[\u4e00-\u9fff]$"
)
_CSTR_GBK_RE = re.compile(rb"\x00((?:[\xb0-\xf7][\xa1-\xfe]|[A-Za-z0-9_ -]){4,36})\x00")


_KNOWN_UI_INPUT_NAMES = frozenset({
    "区域形状",
    "图像源",
    "引用区域组合",
    "输出图像",
    "位置参考",
    "组件源代码文件",
    "扩展库文件",
    "作为全局定位器",
    "并行处理等级",
    "是否启用",
    "检测错误屏蔽",
    "启用检测",
})
_KNOWN_UI_OUTPUT_NAMES = frozenset({
    "检测结果",
    "处理时间(us)",
    "总处理时间",
    "错误对象列表",
    "当前位置",
    "当前斑点个数",
})


def _is_ui_output_widget(wt: str, *, is_readonly: bool, in_output_tab: bool) -> bool:
    if wt in _KNOWN_UI_INPUT_NAMES or wt.startswith("选择"):
        return False
    if wt in _KNOWN_UI_OUTPUT_NAMES or wt.startswith(("当前", "实际", "匹配")):
        return True
    return in_output_tab or is_readonly


def _extract_ui_schema(ui_path: Path) -> dict[str, Any] | None:
    try:
        root = ET.fromstring(ui_path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return None

    inputs: list[str] = []
    links: list[str] = []
    outputs: list[str] = []
    enums: dict[str, list[str]] = {}
    seen_in: set[str] = set()
    seen_link: set[str] = set()
    seen_out: set[str] = set()

    def _walk(elem: ET.Element, in_output_tab: bool = False) -> None:
        next_out = in_output_tab
        if elem.tag == "widget":
            cls = elem.attrib.get("class", "")
            props: dict[str, str] = {}
            is_readonly = False
            for pr in elem.findall("property"):
                pname = pr.attrib.get("name", "")
                if pname == "readOnly":
                    is_readonly = (pr.findtext("bool") or "").strip().lower() == "true"
                elif pname in ("whatsThis", "title"):
                    props[pname] = "".join(pr.itertext()).strip()
            for attr in elem.findall("attribute"):
                if attr.attrib.get("name") == "title":
                    title_txt = "".join(attr.itertext()).strip()
                    if any(k in title_txt for k in ("输出", "结果")):
                        next_out = True

            wt = props.get("whatsThis", "")
            if wt:
                if wt.startswith("link@"):
                    lp = wt[5:].strip()
                    if lp and lp not in seen_link:
                        seen_link.add(lp)
                        links.append(lp)
                elif cls == "QComboBox":
                    items = [
                        (it.findtext("property/string") or "".join(it.itertext())).strip()
                        for it in elem.findall("item")
                    ]
                    items = [x for x in items if x]
                    if items and (wt not in enums or len(items) > len(enums[wt])):
                        enums[wt] = items
                    if wt not in seen_in:
                        seen_in.add(wt)
                        inputs.append(wt)
                elif _is_ui_output_widget(wt, is_readonly=is_readonly, in_output_tab=next_out):
                    if wt not in seen_out:
                        seen_out.add(wt)
                        outputs.append(wt)
                elif cls in ("QLineEdit", "QSpinBox", "QDoubleSpinBox", "QCheckBox", "QTextEdit", "QPushButton"):
                    if wt not in seen_in:
                        seen_in.add(wt)
                        inputs.append(wt)

        for child in elem:
            _walk(child, next_out)

    _walk(root)
    return {
        "ui_file": str(ui_path),
        "inputs": inputs,
        "links": links,
        "enums": enums,
        "outputs": outputs,
    }


def _scan_ui_schemas(cfg: RuntimeConfig) -> dict[str, dict[str, Any]]:
    schemas: dict[str, dict[str, Any]] = {}
    search_dirs: list[Path] = []
    tpl_ui = cfg.bin_dir / "UITemplate" / "template_ui"
    if tpl_ui.is_dir():
        search_dirs.append(tpl_ui)
    if cfg.project_dir.is_dir():
        for p in sorted(cfg.project_dir.iterdir()):
            ui_sub = p / "ui"
            if ui_sub.is_dir():
                search_dirs.append(ui_sub)

    for folder in search_dirs:
        for ui_path in sorted(folder.glob("*.ui")):
            stem = ui_path.stem
            if stem.startswith(("f_", "s_")) or not any("\u4e00" <= c <= "\u9fff" for c in stem):
                continue
            parsed = _extract_ui_schema(ui_path)
            if parsed and stem not in schemas:
                schemas[stem] = parsed
    return schemas


def _scan_com_dlls(cfg: RuntimeConfig, known_names: set[str]) -> tuple[dict[str, set[str]], set[str]]:
    """Scan Com_dll/*.dll for component library factories and exact DLL ownership."""
    dll_owners: dict[str, set[str]] = {}
    discovered_from_dll: set[str] = set()
    if not cfg.com_dll_dir.is_dir():
        return dll_owners, discovered_from_dll

    for dll_path in sorted(cfg.com_dll_dir.glob("*.dll")):
        lib_stem = dll_path.stem
        try:
            raw = dll_path.read_bytes()
        except Exception:
            continue
        if b"MVP_GetDLLEntry" not in raw:
            continue

        # 1. Exact ownership for any already known factory name
        for name in known_names:
            try:
                needle = b"\x00" + name.encode("gbk") + b"\x00"
            except UnicodeEncodeError:
                continue
            if needle in raw:
                dll_owners.setdefault(name, set()).add(lib_stem)

        # 2. Discover component-library factories directly from DLL null-terminated GBK strings
        for m in _CSTR_GBK_RE.finditer(raw):
            try:
                s = m.group(1).decode("gbk")
            except UnicodeDecodeError:
                continue
            if s in ("C语言脚本组件工厂演示", "HCV脚本组件工厂演示"):
                continue
            if not _DLL_FACTORY_RE.match(s):
                continue
            if not s.endswith(_DLL_FACTORY_SUFFIXES):
                continue
            if any(bad in s for bad in _DLL_NON_FACTORY_HINTS):
                continue
            discovered_from_dll.add(s)
            dll_owners.setdefault(s, set()).add(lib_stem)

    return dll_owners, discovered_from_dll


def scan_catalog(cfg: RuntimeConfig) -> dict[str, dict[str, Any]]:
    """Scan Com_dll/*.dll, tool .ui schemas, user_def_com.desc, and Project/*.xml without caching stale data."""
    catalog: dict[str, dict[str, Any]] = {}

    def entry(key: str) -> dict[str, Any]:
        return catalog.setdefault(
            key,
            {
                "name": key,
                "kind": None,
                "description": "",
                "projects": set(),
                "instances": set(),
                "props": {},
                "children": set(),
                "libs": set(),
                "library_dlls": set(),
                "templates": [],
                "ui_schema": None,
            },
        )

    def _scan_xml_dir(xml_dir: Path, *, fallback: bool) -> None:
        if not xml_dir.is_dir():
            return
        for xml_path in sorted(xml_dir.glob("*.xml")):
            try:
                text = xs.read_text(xml_path)
                comps = xs.top_components(text)
            except Exception:
                continue
            mgr = dict(comps).get("组件管理器", "")
            libs = sorted(xs.get_list(mgr, "已使用的库文件")) if mgr else []
            proj_ref = str(xml_path.resolve()) if fallback else xml_path.stem
            for name, blk in comps:
                m = xs.INST_RE.match(name)
                key = m.group(1) if m else name
                own = xs.own_text(blk)
                rec = entry(key)
                rec["projects"].add(xml_path.stem)
                rec["libs"].update(libs)
                if "<创建的组件" in own:
                    rec["kind"] = "factory"
                    made = xs.get_list(own, "创建的组件")
                    rec["instances"].update(made)
                    rec["templates"].extend(
                        {"project": proj_ref, "instance": inst, "libs": libs, "fallback": fallback}
                        for inst in made
                    )
                elif key == "组件管理器":
                    rec["kind"] = "global"
                    rec["instances"].add(name)
                else:
                    rec["instances"].add(name)

                for prop_name, prop_val in xs.props_of(own):
                    if prop_name in ("创建的组件", "UILevel") or len(prop_val) > 80:
                        continue
                    rec["props"].setdefault(prop_name, prop_val)
                rec["children"].update(cn for cn, _ in xs.child_blocks(blk))

    # 1. Scan active workspace Project/*.xml first, then read-only fallback <bin_dir>/Project/*.xml
    _scan_xml_dir(cfg.project_dir, fallback=False)
    fallback_proj_dir = (cfg.bin_dir / "Project").resolve()
    if fallback_proj_dir.is_dir() and fallback_proj_dir != cfg.project_dir.resolve():
        _scan_xml_dir(fallback_proj_dir, fallback=True)

    # 2. Scan custom C scripts in user_def_com.desc
    if cfg.user_def_desc.is_file():
        raw = cfg.user_def_desc.read_text(encoding="utf-8", errors="replace")
        for m in re.finditer(r'<([^/>\s]+)\s+type="(\d+)"([^>]*)>', raw):
            name, typ, attrs = m.group(1), m.group(2), m.group(3)
            if name == "C语言脚本":
                continue
            desc_m = re.search(r'desc="([^"]*)"', attrs)
            src_m = re.search(r'sourcefile="([^"]*)"', attrs)
            lib_m = re.search(r'libfile="([^"]*)"', attrs)
            rec = entry(name)
            rec["kind"] = "script"
            rec["description"] = desc_m.group(1) if desc_m else ""
            rec["library_dlls"].add("TCCScript")
            rec["script"] = {
                "type": int(typ),
                "sourcefile": src_m.group(1) if src_m else None,
                "libfile": lib_m.group(1) if lib_m else None,
            }

    # 3. Scan native .ui schemas (UITemplate + Project/*/ui)
    ui_schemas = _scan_ui_schemas(cfg)
    for ui_name, schema in ui_schemas.items():
        if ui_name in _INTERNAL_TYPES:
            continue
        rec = entry(ui_name)
        if rec["kind"] is None:
            rec["kind"] = "factory"
        rec["ui_schema"] = schema

    # 4. Scan Com_dll/*.dll component library plugins
    known = set(catalog.keys()) - _INTERNAL_TYPES
    dll_owners, dll_discovered = _scan_com_dlls(cfg, known)
    for name in dll_discovered:
        rec = entry(name)
        if rec["kind"] is None:
            rec["kind"] = "factory"
    for name, dlls in dll_owners.items():
        if name in catalog:
            catalog[name]["library_dlls"].update(dlls)

    for rec in catalog.values():
        if rec["kind"] is None:
            rec["kind"] = "used"
    return catalog


_OFFICIAL_TPL_PREFIXES = ("mvpproject", "demo", "class", "webapi", "new", "test")
_TRANSIENT_TPL_MARKERS = ("board_pins", "cli_", "route_probe", "harness_", "acpcrash", "2026")


def _template_rank(project: str, fallback: bool) -> tuple[int, int, str]:
    low = project.strip().lower()
    is_transient = any(m in low for m in _TRANSIENT_TPL_MARKERS)
    if not is_transient and any(low.startswith(p) for p in _OFFICIAL_TPL_PREFIXES):
        tier = 0
    elif not is_transient:
        tier = 1
    else:
        tier = 2
    return (1 if fallback else 0, tier, project)


def _sort_templates(raw_templates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    unique = {
        (bool(t.get("fallback", False)), t["project"], t["instance"], tuple(t["libs"]))
        for t in raw_templates
    }
    ordered = sorted(unique, key=lambda item: (_template_rank(item[1], item[0]), item[2]))
    return [{"project": p, "instance": i, "libs": list(libs)} for _, p, i, libs in ordered]


def list_types(
    cfg: RuntimeConfig,
    *,
    kind: str | None = None,
    include_internal: bool = False,
    lib_filter: str | None = None,
    category: str | None = None,
    search: str | None = None,
) -> list[dict[str, Any]]:
    cat = scan_catalog(cfg)
    rows: list[dict[str, Any]] = []
    norm_lib = lib_filter.removesuffix(".dll").lower() if lib_filter else None
    needle = search.strip().lower() if search else None

    for rec in cat.values():
        if kind and rec["kind"] != kind:
            continue
        if not include_internal and kind is None:
            if rec["kind"] not in _INSTALLABLE_KINDS or rec["name"] in _INTERNAL_TYPES:
                continue

        library_dlls = sorted(rec["library_dlls"])
        if norm_lib and norm_lib not in {d.lower() for d in library_dlls}:
            continue
        type_cat = categorize_type(rec["name"], rec["kind"])
        if category and type_cat != category:
            continue
        if needle:
            hay = " ".join([rec["name"], type_cat, rec.get("description", ""), " ".join(library_dlls)]).lower()
            if needle not in hay:
                continue

        templates = _sort_templates(rec["templates"])
        best = templates[0] if templates else None
        libs = sorted(best["libs"]) if best else (library_dlls or sorted(rec["libs"]))
        missing_libs = [
            lib for lib in libs
            if not (cfg.com_dll_dir / (lib if lib.lower().endswith(".dll") else lib + ".dll")).is_file()
        ]
        has_ui = rec.get("ui_schema") is not None
        if missing_libs:
            status = "missing-library"
        elif best or "script" in rec:
            status = "ready"
        elif library_dlls and has_ui:
            status = "library-ui-ready"
        elif library_dlls:
            status = "library-only"
        else:
            status = "no-template"

        row: dict[str, Any] = {
            "name": rec["name"],
            "kind": rec["kind"],
            "category": type_cat,
            "description": rec["description"],
            "status": status,
            "libs": libs,
            "library_dlls": library_dlls,
            "missing_libs": missing_libs,
            "has_ui_schema": has_ui,
            "template": best,
            "template_count": len(templates),
            "children": sorted(rec["children"]),
        }
        if "script" in rec:
            row["script"] = rec["script"]
        rows.append(row)
    rank = {"factory": 0, "script": 1, "global": 2, "used": 3}
    return sorted(rows, key=lambda r: (rank.get(r["kind"], 9), r["name"]))


def compact_type_row(row: dict[str, Any]) -> dict[str, Any]:
    """Return a slim summary projection of a catalog/algo row to save agent tokens."""
    out: dict[str, Any] = {
        "name": row["name"],
        "kind": row["kind"],
        "category": row.get("category") or categorize_type(row["name"], row.get("kind")),
        "status": row["status"],
        "library_dlls": row.get("library_dlls") or [],
        "has_ui_schema": bool(row.get("has_ui_schema")),
    }
    tpl = row.get("template")
    if isinstance(tpl, dict) and tpl.get("project"):
        out["template_project"] = tpl["project"]
    if row.get("description"):
        out["description"] = row["description"]
    return out


def summarize_catalog(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate counts by unified category and readiness status for progressive discovery."""
    by_cat: dict[str, dict[str, Any]] = {}
    for row in rows:
        c = row.get("category") or categorize_type(row["name"], row.get("kind"))
        bucket = by_cat.setdefault(c, {"category": c, "count": 0, "ready": 0, "with_ui": 0})
        bucket["count"] += 1
        if row.get("status") == "ready":
            bucket["ready"] += 1
        if row.get("has_ui_schema"):
            bucket["with_ui"] += 1
    ordered = [by_cat[c] for c in CATEGORIES if c in by_cat] + [
        by_cat[c] for c in sorted(by_cat) if c not in CATEGORIES
    ]
    return {"total": len(rows), "categories": ordered}


def compact_type_detail(info: dict[str, Any]) -> dict[str, Any]:
    """Return a concise schema view of show_type without multi-project template/prop bloat."""
    templates = info.get("templates") or []
    out: dict[str, Any] = {
        "name": info["name"],
        "kind": info["kind"],
        "category": info.get("category") or categorize_type(info["name"], info.get("kind")),
        "library_dlls": info.get("library_dlls") or [],
        "children": info.get("children") or [],
        "ui_schema": info.get("ui_schema"),
        "template": templates[0] if templates else None,
        "template_count": len(templates),
    }
    if info.get("description"):
        out["description"] = info["description"]
    if "script" in info:
        out["script"] = info["script"]
    if "cached_native_schema" in info:
        out["cached_native_schema"] = info["cached_native_schema"]
    if "schema_stale" in info:
        out["schema_stale"] = info["schema_stale"]
        out["schema_freshness"] = info.get("schema_freshness")
    if info.get("schema_warning"):
        out["schema_warning"] = info["schema_warning"]
    return out


def native_cache_path(cfg: RuntimeConfig) -> Path:
    return (cfg.state_dir / "native_catalog_cache.json").resolve()


def load_native_schema_cache(cfg: RuntimeConfig) -> dict[str, dict[str, Any]]:
    path = native_cache_path(cfg)
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        entries = raw.get("schemas") if isinstance(raw, dict) else None
        if isinstance(entries, dict):
            return {str(k): dict(v) for k, v in entries.items() if isinstance(v, dict)}
    except Exception:
        pass
    return {}


def save_native_schema_cache_entry(
    cfg: RuntimeConfig,
    comp_type: str,
    schema_data: dict[str, Any],
) -> Path:
    import time as _time

    path = native_cache_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    current = load_native_schema_cache(cfg)
    cached_row = {
        "factory": str(schema_data.get("factory") or comp_type),
        "attributes": list(schema_data.get("attributes") or []),
        "slots": list(schema_data.get("slots") or []),
        "describe": str(schema_data.get("describe") or ""),
        "source": "native_schema_cache",
        "cached_at": _time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    current[comp_type] = cached_row
    payload = {"version": 1, "schemas": current}
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    return path


def refresh_native_catalog(
    cfg: RuntimeConfig,
    *,
    types: list[str] | None = None,
    libs: str = "BasePackage;PowerCV;HKDriver;DHDriver;BaslerDriver;ITekDriver;AVTDriver;AuxCom;",
    include_all: bool = False,
) -> dict[str, Any]:
    """Probe selected or catalog-discovered factories natively and store schemas in native_catalog_cache.json."""
    from . import native_client as nc
    from .native_session import NativeSession

    target_types: list[str] = list(dict.fromkeys(t for t in (types or []) if t))
    if not target_types:
        rows = list_types(cfg, include_internal=include_all)
        target_types = [r["name"] for r in rows if r.get("kind") == "factory"]

    updated: list[str] = []
    failed: dict[str, str] = {}
    with NativeSession(cfg, local=True, serve_supported=True, timeout=30.0) as sess:
        for tname in target_types:
            try:
                resp = sess.request("schema-probe", factory=tname, libs=libs, timeout=20.0)
                res = resp.get("data") if isinstance(resp.get("data"), dict) else resp
                save_native_schema_cache_entry(cfg, tname, res)
                updated.append(tname)
            except Exception as exc:
                failed[tname] = str(exc)

    return {
        "cache_path": str(native_cache_path(cfg)),
        "requested_count": len(target_types),
        "updated_count": len(updated),
        "updated": updated,
        "failed_count": len(failed),
        "failed": failed,
        "source": "native_schema_cache",
    }


def _iso_mtime(ts: float | None) -> str | None:
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(ts).isoformat(timespec="seconds")
    except (OverflowError, OSError, ValueError):
        return None


def _native_schema_freshness(cfg: RuntimeConfig, rec: dict[str, Any]) -> dict[str, Any]:
    """Compare the native schema cache mtime against the relevant Com_dll DLLs."""
    cache_path = native_cache_path(cfg)
    try:
        cache_mtime: float | None = cache_path.stat().st_mtime
    except OSError:
        cache_mtime = None

    relevant = sorted(str(x) for x in (rec.get("library_dlls") or []))
    dll_paths: list[Path] = []
    if relevant:
        for lib in relevant:
            fname = lib if lib.lower().endswith(".dll") else f"{lib}.dll"
            candidate = cfg.com_dll_dir / fname
            if candidate.is_file():
                dll_paths.append(candidate)
    elif cfg.com_dll_dir.is_dir():
        dll_paths = sorted(p for p in cfg.com_dll_dir.glob("*.dll") if p.is_file())

    newest: Path | None = None
    newest_mtime: float | None = None
    for candidate in dll_paths:
        try:
            ts = candidate.stat().st_mtime
        except OSError:
            continue
        if newest_mtime is None or ts > newest_mtime:
            newest, newest_mtime = candidate, ts

    if cache_mtime is None:
        stale, reason = False, "cache_mtime_unavailable"
    elif newest_mtime is None:
        stale, reason = False, ("dll_not_found" if relevant else "no_dlls")
    elif newest_mtime > cache_mtime:
        stale, reason = True, "dll_newer_than_cache"
    else:
        stale, reason = False, "fresh"

    return {
        "cache_path": str(cache_path),
        "cache_mtime": _iso_mtime(cache_mtime),
        "cache_mtime_epoch": cache_mtime,
        "newest_dll": newest.name if newest is not None else None,
        "newest_dll_mtime": _iso_mtime(newest_mtime),
        "newest_dll_mtime_epoch": newest_mtime,
        "dlls_checked": [p.name for p in dll_paths],
        "reason": reason,
        "stale": stale,
    }


def show_type(cfg: RuntimeConfig, comp_type: str) -> dict[str, Any]:
    cat = scan_catalog(cfg)
    rec = cat.get(comp_type)
    if rec is None:
        raise UsageError(f"组件目录中不存在类型: {comp_type}")
    templates = _sort_templates(rec["templates"])
    native_cache = load_native_schema_cache(cfg)
    cached_entry = native_cache.get(comp_type)
    out = {
        "name": rec["name"],
        "kind": rec["kind"],
        "category": categorize_type(rec["name"], rec["kind"]),
        "description": rec["description"],
        "library_dlls": sorted(rec["library_dlls"]),
        "projects": sorted(rec["projects"]),
        "instances": sorted(rec["instances"]),
        "attributes": dict(rec["props"]),
        "children": sorted(rec["children"]),
        "libs": sorted(rec["libs"]),
        "templates": templates,
        "ui_schema": rec.get("ui_schema"),
        **({"cached_native_schema": cached_entry} if cached_entry is not None else {}),
        **({"script": rec["script"]} if "script" in rec else {}),
    }
    if cached_entry is not None:
        freshness = _native_schema_freshness(cfg, rec)
        out["schema_stale"] = bool(freshness["stale"])
        out["schema_freshness"] = freshness
        if freshness["stale"]:
            warning = (
                f"native schema 缓存已过期（{freshness['reason']}）："
                f"{freshness['newest_dll'] or 'DLL'} 的修改时间晚于 {native_cache_path(cfg).name}；"
                "请运行 `catalog native-refresh` 刷新"
            )
            out["schema_warning"] = warning
            out["warnings"] = [warning]
    return out


def com_dll_exists(com_dll_dir: Path, lib_name: str) -> bool:
    """Return True if ``lib_name`` (with or without ``.dll`` suffix) exists inside ``com_dll_dir``."""
    raw = str(lib_name).strip()
    if not raw:
        return False
    fname = raw if raw.lower().endswith(".dll") else f"{raw}.dll"
    return (com_dll_dir / fname).is_file()


def list_libraries(cfg: RuntimeConfig) -> list[dict[str, Any]]:
    """Return every plugin DLL in Com_dll/ along with its discovered component count."""
    if not cfg.com_dll_dir.is_dir():
        return []
    rows = list_types(cfg, include_internal=False)
    counts: dict[str, int] = {}
    for r in rows:
        for dll in r.get("library_dlls") or []:
            counts[dll] = counts.get(dll, 0) + 1
    libs: list[dict[str, Any]] = []
    for dll_path in sorted(cfg.com_dll_dir.glob("*.dll")):
        stem = dll_path.stem
        libs.append({
            "name": stem,
            "file": dll_path.name,
            "component_count": counts.get(stem, 0),
        })
    return libs


def find_webapi_template(cfg: RuntimeConfig) -> str:
    """Return a donor WebApi project text, falling back to the built-in template.

    Donor scan order: active ``project_dir`` first, then read-only
    ``<bin_dir>/Project``, preferring a file literally named ``webapi.xml``.
    When a clean minimal runtime has no donor project we return
    :func:`vision_cli.component_templates.webapi_template_text` instead of
    ``None`` so ``--with-webapi`` / ``--ensure-webapi`` work without a donor.
    Callers that need the ``port`` should still pass it to
    ``ProjectDocument.ensure_webapi(template, port=...)``; the built-in default
    is only a placeholder.
    """
    search_dirs: list[Path] = []
    if cfg.project_dir.is_dir():
        search_dirs.append(cfg.project_dir)
    fallback_dir = (cfg.bin_dir / "Project").resolve()
    if fallback_dir.is_dir() and fallback_dir != cfg.project_dir.resolve():
        search_dirs.append(fallback_dir)
    for directory in search_dirs:
        files = sorted(directory.glob("*.xml"))
        ordered = [p for p in files if p.stem.lower() == "webapi"] + [p for p in files if p.stem.lower() != "webapi"]
        for path in ordered:
            try:
                text = xs.read_text(path)
            except Exception:
                continue
            if '<Component name="WebApi服务"' in text and re.search(r'<Component name="WebApi服务-\d+"', text):
                return text
    # Lazy import avoids a catalog <-> component_templates import cycle.
    from .component_templates import webapi_template_text

    return webapi_template_text()
