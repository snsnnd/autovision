"""Live component catalog scanned from Com_dll plugins, tool .ui schemas, user_def_com.desc, and Project XMLs."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from .config import RuntimeConfig
from .errors import UsageError
from . import xml_store as xs

_INTERNAL_TYPES = {"组件管理器", "槽位连接线"}
_INSTALLABLE_KINDS = {"factory", "script"}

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
                    if wt not in enums or len(items) > len(enums[wt]):
                        enums[wt] = items
                    if wt not in seen_in:
                        seen_in.add(wt)
                        inputs.append(wt)
                elif next_out or is_readonly or wt in ("检测结果", "处理时间(us)"):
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

    # 1. Scan Project/*.xml for templates and used factories
    if cfg.project_dir.is_dir():
        for xml_path in sorted(cfg.project_dir.glob("*.xml")):
            try:
                text = xs.read_text(xml_path)
                comps = xs.top_components(text)
            except Exception:
                continue
            mgr = dict(comps).get("组件管理器", "")
            libs = sorted(xs.get_list(mgr, "已使用的库文件")) if mgr else []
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
                        {"project": xml_path.stem, "instance": inst, "libs": libs}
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


def list_types(
    cfg: RuntimeConfig,
    *,
    kind: str | None = None,
    include_internal: bool = False,
    lib_filter: str | None = None,
) -> list[dict[str, Any]]:
    cat = scan_catalog(cfg)
    rows: list[dict[str, Any]] = []
    norm_lib = lib_filter.removesuffix(".dll").lower() if lib_filter else None

    for rec in cat.values():
        if kind and rec["kind"] != kind:
            continue
        if not include_internal and kind is None:
            if rec["kind"] not in _INSTALLABLE_KINDS or rec["name"] in _INTERNAL_TYPES:
                continue

        library_dlls = sorted(rec["library_dlls"])
        if norm_lib and norm_lib not in {d.lower() for d in library_dlls}:
            continue

        templates = sorted(
            {(t["project"], t["instance"], tuple(t["libs"])) for t in rec["templates"]}
        )
        best = {"project": templates[0][0], "instance": templates[0][1], "libs": list(templates[0][2])} if templates else None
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


def show_type(cfg: RuntimeConfig, comp_type: str) -> dict[str, Any]:
    cat = scan_catalog(cfg)
    rec = cat.get(comp_type)
    if rec is None:
        raise UsageError(f"组件目录中不存在类型: {comp_type}")
    templates = sorted(
        {(t["project"], t["instance"], tuple(t["libs"])) for t in rec["templates"]}
    )
    return {
        "name": rec["name"],
        "kind": rec["kind"],
        "description": rec["description"],
        "library_dlls": sorted(rec["library_dlls"]),
        "projects": sorted(rec["projects"]),
        "instances": sorted(rec["instances"]),
        "attributes": dict(rec["props"]),
        "children": sorted(rec["children"]),
        "libs": sorted(rec["libs"]),
        "templates": [{"project": p, "instance": i, "libs": list(libs)} for p, i, libs in templates],
        "ui_schema": rec.get("ui_schema"),
        **({"script": rec["script"]} if "script" in rec else {}),
    }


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


def find_webapi_template(cfg: RuntimeConfig) -> str | None:
    if not cfg.project_dir.is_dir():
        return None
    files = sorted(cfg.project_dir.glob("*.xml"))
    ordered = [p for p in files if p.stem.lower() == "webapi"] + [p for p in files if p.stem.lower() != "webapi"]
    for path in ordered:
        try:
            text = xs.read_text(path)
        except Exception:
            continue
        if '<Component name="WebApi服务"' in text and re.search(r'<Component name="WebApi服务-\d+"', text):
            return text
    return None
