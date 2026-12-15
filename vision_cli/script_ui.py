"""Declarative C-script + Qt .ui twin generator and QApp toolbar binding utilities."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import xml_store as xs
from .config import RuntimeConfig
from .envelope import read_stdin_text
from .errors import UsageError, ValidationError

DEFAULT_BIN_UI_ROOT = Path(r"D:\vision_work\bin_win64\Project\class\ui")

DEFAULT_IMAGE_PARAMS: list[dict[str, Any]] = [
    {"name": "二值阈值", "type": "int", "default": 128, "group": "算法参数", "min": 0, "max": 255, "desc": "灰度二值化阈值"},
    {"name": "判定结果", "type": "string", "default": "未运行", "group": "输出结果", "output": True, "readonly": True, "desc": "脚本判定状态输出"},
]

DEFAULT_FLOW_PARAMS: list[dict[str, Any]] = [
    {"name": "累计次数", "type": "int", "default": 0, "group": "运行状态", "desc": "触发累计计数"},
]

_TYPE_MAP = {
    "int": ("int", "ATTRIBUT_TYPE_INT"),
    "integer": ("int", "ATTRIBUT_TYPE_INT"),
    "dword": ("dword", "ATTRIBUT_TYPE_DWORD"),
    "uint": ("dword", "ATTRIBUT_TYPE_DWORD"),
    "float": ("float", "ATTRIBUT_TYPE_FLOAT"),
    "double": ("float", "ATTRIBUT_TYPE_FLOAT"),
    "enum": ("enum", "ATTRIBUT_TYPE_ENUM"),
    "bool": ("bool", "ATTRIBUT_TYPE_BOOL"),
    "boolean": ("bool", "ATTRIBUT_TYPE_BOOL"),
    "string": ("string", "ATTRIBUT_TYPE_STRING"),
    "str": ("string", "ATTRIBUT_TYPE_STRING"),
}


@dataclass(frozen=True)
class ParamSpec:
    """Normalized declarative attribute specification shared across C & Qt .ui generation."""

    name: str
    ptype: str
    c_type: str
    default: Any = None
    group: str = ""
    choices: tuple[str, ...] = ()
    readonly: bool = False
    output: bool = False
    desc: str = ""
    min_val: float | None = None
    max_val: float | None = None
    step: float | None = None
    decimals: int = 3


@dataclass(frozen=True)
class UiWriteGuardResult:
    """Path metadata after checking hard write boundary against D:\\vision_work\\bin_win64."""

    target: Path
    exists: bool


def _is_under(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def ensure_safe_ui_path(target: Path) -> Path:
    """Normalize target UI path (direct writes are permitted with backup + holder lock checks)."""
    return target.resolve()


def _guard_ui_write(cfg: RuntimeConfig, target: Path) -> None:
    """Assert no running MVPlatform/QApp holder holds files before overwriting bin_dir/project_dir UIs."""
    if _is_under(target, cfg.bin_dir) or _is_under(target, cfg.project_dir):
        xs.assert_no_holders()


def _short_hash(seed: str) -> str:
    return hashlib.sha1(seed.encode("utf-8")).hexdigest()[:12]


def _c_escape(text: str) -> str:
    return (
        str(text)
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r", "\\r")
        .replace("\n", "\\n")
        .replace("\t", "\\t")
    )


def _c_var_name(index: int, name: str) -> str:
    ascii_part = re.sub(r"[^A-Za-z0-9_]+", "_", name).strip("_").lower()
    if ascii_part:
        return f"v_{index}_{ascii_part[:24]}"
    return f"v_{index}_{_short_hash(name)[:6]}"


def _default_for_type(ptype: str, choices: tuple[str, ...]) -> Any:
    if ptype in ("int", "dword"):
        return 0
    if ptype == "float":
        return 0.0
    if ptype == "bool":
        return False
    if ptype == "enum":
        return choices[0] if choices else ""
    return ""


def parse_params_json(raw_json_or_path: str | None, *, mode: str = "image") -> list[ParamSpec]:
    """Parse --params-json (file path, '-' stdin, or inline JSON array/object) into ParamSpec list."""
    if raw_json_or_path is None or not str(raw_json_or_path).strip():
        items: Any = DEFAULT_IMAGE_PARAMS if mode == "image" else DEFAULT_FLOW_PARAMS
    else:
        raw_arg = str(raw_json_or_path).strip()
        if raw_arg == "-":
            text = read_stdin_text("参数声明 JSON")
        elif Path(raw_arg).is_file():
            text = Path(raw_arg).read_text(encoding="utf-8-sig")
        else:
            text = raw_arg
        try:
            loaded = json.loads(text)
        except json.JSONDecodeError as exc:
            raise UsageError(f"--params-json 解析失败（既非有效文件路径也非合法 JSON）: {exc}") from exc
        if isinstance(loaded, dict):
            if isinstance(loaded.get("params"), list):
                items = loaded["params"]
            else:
                # Allow {"二值阈值": {"type": "int", "default": 128}, ...} shorthand
                items = [
                    ({"name": k, **v} if isinstance(v, dict) else {"name": k, "default": v})
                    for k, v in loaded.items()
                ]
        elif isinstance(loaded, list):
            items = loaded
        else:
            raise UsageError("--params-json 必须是参数对象数组、含 params 键的对象或键值映射")

    specs: list[ParamSpec] = []
    seen_names: set[str] = set()
    for idx, entry in enumerate(items):
        if not isinstance(entry, dict):
            raise UsageError(f"第 {idx} 项参数定义必须为 JSON 对象")
        name = str(entry.get("name") or "").strip()
        if not name:
            raise UsageError(f"第 {idx} 项参数缺少非空 name")
        if name in seen_names:
            raise UsageError(f"重复声明的参数名: {name}")
        seen_names.add(name)

        raw_type = str(entry.get("type") or "").strip().lower()
        if not raw_type:
            default_probe = entry.get("default")
            if isinstance(default_probe, bool):
                raw_type = "bool"
            elif isinstance(default_probe, int):
                raw_type = "int"
            elif isinstance(default_probe, float):
                raw_type = "float"
            elif entry.get("choices") or entry.get("options"):
                raw_type = "enum"
            else:
                raw_type = "string"
        mapped = _TYPE_MAP.get(raw_type)
        if mapped is None:
            raise UsageError(f"参数 `{name}` 的 type={raw_type!r} 不支持（可选 int/dword/float/enum/bool/string）")
        ptype, c_type = mapped

        raw_choices = entry.get("choices") if entry.get("choices") is not None else entry.get("options")
        choices: tuple[str, ...] = ()
        if raw_choices is not None:
            if isinstance(raw_choices, str):
                choices = tuple(x.strip() for x in raw_choices.split(";") if x.strip())
            elif isinstance(raw_choices, (list, tuple)):
                choices = tuple(str(x).strip() for x in raw_choices if str(x).strip())
            else:
                raise UsageError(f"参数 `{name}` 的 choices 必须为字符串数组或分号分隔字符串")
        if ptype == "enum" and not choices:
            raise UsageError(f"枚举参数 `{name}` 必须提供至少一个 choices 选项")

        default_val = entry.get("default")
        if default_val is None:
            default_val = _default_for_type(ptype, choices)
        elif ptype in ("int", "dword"):
            default_val = int(default_val)
        elif ptype == "float":
            default_val = float(default_val)
        elif ptype == "bool":
            if isinstance(default_val, str):
                default_val = default_val.strip().lower() not in ("0", "false", "no", "off", "")
            else:
                default_val = bool(default_val)
        else:
            default_val = str(default_val)

        specs.append(
            ParamSpec(
                name=name,
                ptype=ptype,
                c_type=c_type,
                default=default_val,
                group=str(entry.get("group") or "").strip(),
                choices=choices,
                readonly=bool(entry.get("readonly", False)),
                output=bool(entry.get("output", False)),
                desc=str(entry.get("desc") or entry.get("tooltip") or "").strip(),
                min_val=float(entry["min"]) if entry.get("min") is not None else None,
                max_val=float(entry["max"]) if entry.get("max") is not None else None,
                step=float(entry["step"]) if entry.get("step") is not None else None,
                decimals=int(entry["decimals"]) if entry.get("decimals") is not None else 3,
            )
        )
    return specs


def render_c_scaffold(
    params: list[ParamSpec],
    *,
    mode: str = "image",
    factory_name: str = "",
) -> str:
    """Render MVPScriptTest-verified C scaffold registering all declarative attributes."""
    lines: list[str] = [
        "// 注意: 保存为 GBK/ANSI 编码以正确支持中文属性名",
    ]
    if factory_name:
        lines.append(f"// 工具/组件工厂名: {factory_name}")
    lines.extend([
        '#include "mvp.h"',
        "",
        "void main(MVP_HANDLE hOwner)",
        "{",
    ])
    for p in params:
        qname = _c_escape(p.name)
        if p.group:
            lines.append(f'    ADD_ATTR_IN_GROUP("{qname}", {p.c_type}, "{_c_escape(p.group)}");')
        else:
            lines.append(f'    ADD_ATTR("{qname}", {p.c_type});')
        if p.ptype == "enum" and p.choices:
            opts = _c_escape(";".join(p.choices))
            lines.append(f'    SET_ENUM_ELEMENT("{qname}", "{opts}")')
        props: list[str] = []
        if p.output:
            props.append("ATTR_PROP_OUTPUT")
        if p.readonly:
            props.append("ATTR_PROP_READONLY")
        if props:
            lines.append(f'    SET_ATTR_PROP("{qname}", {" | ".join(props)});')
        if p.ptype in ("int", "dword"):
            lines.append(f'    SET_ATTR_INT("{qname}", {int(p.default)});')
        elif p.ptype == "float":
            lines.append(f'    SET_ATTR_FLOAT("{qname}", {float(p.default):.6g});')
        elif p.ptype == "bool":
            lines.append(f'    SET_ATTR_BOOL("{qname}", {"true" if p.default else "false"});')
        else:
            lines.append(f'    SET_ATTR_VAL("{qname}", "{_c_escape(str(p.default))}");')

    if mode == "flow":
        lines.append('    ADD_RECV_SLOT("输入触发", SLOT_TYPE_TRIGGER);')
        lines.append('    ADD_SEND_SLOT("输出触发", SLOT_TYPE_TRIGGER);')
    lines.append("}")
    lines.append("")

    if mode == "image":
        lines.extend([
            "bool OnImageProc(MVP_HANDLE hOwner, unsigned char* ROIBuff, REGION_HANDLE hRegion)",
            "{",
            "    (void)ROIBuff;",
            "    (void)hRegion;",
        ])
        for idx, p in enumerate(params):
            if p.output:
                continue
            vname = _c_var_name(idx, p.name)
            qname = _c_escape(p.name)
            if p.ptype in ("int", "dword"):
                lines.append(f'    int {vname} = GET_ATTR_INT("{qname}"); /* {p.name} */')
            elif p.ptype == "float":
                lines.append(f'    double {vname} = GET_ATTR_FLOAT("{qname}"); /* {p.name} */')
            elif p.ptype == "bool":
                lines.append(f'    bool {vname} = GET_ATTR_BOOL("{qname}"); /* {p.name} */')
            else:
                lines.append(f'    const char* {vname} = GET_ATTR_VAL("{qname}"); /* {p.name} */')
            lines.append(f"    (void){vname};")
        lines.append("    // TODO: 在此处补充核心图像处理与输出属性回写逻辑")
        for p in params:
            if not p.output:
                continue
            qname = _c_escape(p.name)
            if p.ptype in ("int", "dword"):
                lines.append(f'    SET_ATTR_INT("{qname}", {int(p.default)});')
            elif p.ptype == "float":
                lines.append(f'    SET_ATTR_FLOAT("{qname}", {float(p.default):.6g});')
            elif p.ptype == "bool":
                lines.append(f'    SET_ATTR_BOOL("{qname}", {"true" if p.default else "false"});')
            else:
                lines.append(f'    SET_ATTR_VAL("{qname}", "OK");')
        lines.extend([
            "    return true;",
            "}",
            "",
        ])
    else:
        lines.extend([
            "void OnRecvData(MVP_HANDLE hOwner, char *szSlotName, void *hMVPData)",
            "{",
            "    (void)szSlotName;",
        ])
        for idx, p in enumerate(params):
            if p.output:
                continue
            vname = _c_var_name(idx, p.name)
            qname = _c_escape(p.name)
            if p.ptype in ("int", "dword"):
                lines.append(f'    int {vname} = GET_ATTR_INT("{qname}"); /* {p.name} */')
            elif p.ptype == "float":
                lines.append(f'    double {vname} = GET_ATTR_FLOAT("{qname}"); /* {p.name} */')
            elif p.ptype == "bool":
                lines.append(f'    bool {vname} = GET_ATTR_BOOL("{qname}"); /* {p.name} */')
            else:
                lines.append(f'    const char* {vname} = GET_ATTR_VAL("{qname}"); /* {p.name} */')
            lines.append(f"    (void){vname};")
        lines.extend([
            "    // TODO: 在此处补充画布组件逻辑并通过 SendData 转发",
            "    RELEASE_MVPDATA(hMVPData);",
            "}",
            "",
        ])
    return "\n".join(lines)


def _add_font_prop(parent: ET.Element) -> None:
    prop = ET.SubElement(parent, "property", {"name": "font"})
    font = ET.SubElement(prop, "font")
    ET.SubElement(font, "family").text = "微软雅黑"
    ET.SubElement(font, "pointsize").text = "10"
    ET.SubElement(font, "bold").text = "false"


def _add_prop_string(parent: ET.Element, name: str, value: str) -> None:
    prop = ET.SubElement(parent, "property", {"name": name})
    ET.SubElement(prop, "string").text = value


def _add_prop_bool(parent: ET.Element, name: str, value: bool) -> None:
    prop = ET.SubElement(parent, "property", {"name": name})
    ET.SubElement(prop, "bool").text = "true" if value else "false"


def _add_prop_number(parent: ET.Element, name: str, value: int) -> None:
    prop = ET.SubElement(parent, "property", {"name": name})
    ET.SubElement(prop, "number").text = str(value)


def _add_prop_double(parent: ET.Element, name: str, value: float) -> None:
    prop = ET.SubElement(parent, "property", {"name": name})
    ET.SubElement(prop, "double").text = str(value)


def _add_min_size(parent: ET.Element, width: int, height: int) -> None:
    prop = ET.SubElement(parent, "property", {"name": "minimumSize"})
    sz = ET.SubElement(prop, "size")
    ET.SubElement(sz, "width").text = str(width)
    ET.SubElement(sz, "height").text = str(height)


def render_tool_ui_xml(params: list[ParamSpec], *, factory_name: str) -> str:
    """Generate an AutoToolPage QScrollArea/QFormLayout Qt .ui XML matching MVPlatform whatsThis binding."""
    ui = ET.Element("ui", {"version": "4.0"})
    ET.SubElement(ui, "class").text = "AutoToolPage"
    page = ET.SubElement(ui, "widget", {"class": "QWidget", "name": "auto_tool_page"})
    outer_layout = ET.SubElement(page, "layout", {"class": "QVBoxLayout", "name": "auto_tool_page_layout"})
    outer_item = ET.SubElement(outer_layout, "item")
    scroll = ET.SubElement(outer_item, "widget", {"class": "QScrollArea", "name": "auto_tool_page_scroll"})
    _add_prop_bool(scroll, "widgetResizable", True)
    body = ET.SubElement(scroll, "widget", {"class": "QWidget", "name": "auto_tool_page_body"})
    form = ET.SubElement(body, "layout", {"class": "QFormLayout", "name": "auto_tool_page_form"})

    p_align = ET.SubElement(form, "property", {"name": "formAlignment"})
    ET.SubElement(p_align, "set").text = "Qt::AlignLeft|Qt::AlignTop"
    p_wrap = ET.SubElement(form, "property", {"name": "rowWrapPolicy"})
    ET.SubElement(p_wrap, "enum").text = "QFormLayout::WrapLongRows"
    p_growth = ET.SubElement(form, "property", {"name": "fieldGrowthPolicy"})
    ET.SubElement(p_growth, "enum").text = "QFormLayout::AllNonFixedFieldsGrow"
    _add_prop_number(form, "verticalSpacing", 8)
    _add_prop_number(form, "horizontalSpacing", 12)

    for row_idx, param in enumerate(params):
        h = _short_hash(f"{factory_name}::{param.name}")
        item_label = ET.SubElement(form, "item", {"row": str(row_idx), "column": "0"})
        lbl = ET.SubElement(item_label, "widget", {"class": "QLabel", "name": f"auto_field_{h}_label"})
        _add_font_prop(lbl)
        _add_prop_string(lbl, "text", param.name)

        item_ctrl = ET.SubElement(form, "item", {"row": str(row_idx), "column": "1"})
        is_locked = param.readonly or param.output
        tooltip = param.desc or (f"{param.name}（只读输出属性）" if is_locked else param.name)

        if is_locked:
            ctrl = ET.SubElement(item_ctrl, "widget", {"class": "QLineEdit", "name": f"auto_field_{h}"})
            _add_prop_bool(ctrl, "enabled", False)
            _add_min_size(ctrl, 240, 30)
            _add_font_prop(ctrl)
            _add_prop_string(ctrl, "toolTip", tooltip)
            _add_prop_bool(ctrl, "readOnly", True)
            _add_prop_string(ctrl, "whatsThis", param.name)
            _add_prop_string(ctrl, "text", str(param.default))
        elif param.ptype in ("int", "dword"):
            ctrl = ET.SubElement(item_ctrl, "widget", {"class": "QSpinBox", "name": f"auto_field_{h}"})
            _add_min_size(ctrl, 240, 30)
            _add_font_prop(ctrl)
            _add_prop_number(ctrl, "minimum", int(param.min_val if param.min_val is not None else (-2147483648 if param.ptype == "int" else 0)))
            _add_prop_number(ctrl, "maximum", int(param.max_val if param.max_val is not None else 2147483647))
            if param.step is not None:
                _add_prop_number(ctrl, "singleStep", max(1, int(param.step)))
            _add_prop_number(ctrl, "value", int(param.default))
            _add_prop_string(ctrl, "toolTip", tooltip)
            _add_prop_string(ctrl, "whatsThis", param.name)
        elif param.ptype == "float":
            ctrl = ET.SubElement(item_ctrl, "widget", {"class": "QDoubleSpinBox", "name": f"auto_field_{h}"})
            _add_min_size(ctrl, 240, 30)
            _add_font_prop(ctrl)
            _add_prop_number(ctrl, "decimals", param.decimals)
            _add_prop_double(ctrl, "minimum", float(param.min_val if param.min_val is not None else -1e9))
            _add_prop_double(ctrl, "maximum", float(param.max_val if param.max_val is not None else 1e9))
            if param.step is not None:
                _add_prop_double(ctrl, "singleStep", float(param.step))
            _add_prop_double(ctrl, "value", float(param.default))
            _add_prop_string(ctrl, "toolTip", tooltip)
            _add_prop_string(ctrl, "whatsThis", param.name)
        elif param.ptype == "bool":
            ctrl = ET.SubElement(item_ctrl, "widget", {"class": "QCheckBox", "name": f"auto_field_{h}"})
            _add_min_size(ctrl, 240, 28)
            _add_font_prop(ctrl)
            _add_prop_string(ctrl, "text", "启用")
            _add_prop_bool(ctrl, "checked", bool(param.default))
            _add_prop_string(ctrl, "toolTip", tooltip)
            _add_prop_string(ctrl, "whatsThis", param.name)
        elif param.ptype == "enum":
            ctrl = ET.SubElement(item_ctrl, "widget", {"class": "QComboBox", "name": f"auto_field_{h}"})
            _add_min_size(ctrl, 240, 30)
            _add_font_prop(ctrl)
            _add_prop_string(ctrl, "toolTip", tooltip)
            _add_prop_string(ctrl, "whatsThis", param.name)
            for choice in param.choices:
                it = ET.SubElement(ctrl, "item")
                _add_prop_string(it, "text", choice)
            if str(param.default) in param.choices:
                _add_prop_number(ctrl, "currentIndex", param.choices.index(str(param.default)))
        else:
            ctrl = ET.SubElement(item_ctrl, "widget", {"class": "QLineEdit", "name": f"auto_field_{h}"})
            _add_min_size(ctrl, 240, 30)
            _add_font_prop(ctrl)
            _add_prop_string(ctrl, "toolTip", tooltip)
            _add_prop_string(ctrl, "whatsThis", param.name)
            _add_prop_string(ctrl, "text", str(param.default))

    ET.indent(ui, space=" ")
    xml_body = ET.tostring(ui, encoding="unicode")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + xml_body + "\n"


def extract_ui_whatsthis(ui_xml_text: str) -> list[str]:
    """Return ordered list of whatsThis attribute names bound inside a Qt .ui document."""
    root = ET.fromstring(ui_xml_text)
    names: list[str] = []
    for widget in root.findall(".//widget"):
        for prop in widget.findall("./property"):
            if prop.attrib.get("name") == "whatsThis":
                txt = prop.findtext("string")
                if txt and txt.strip():
                    names.append(txt.strip())
    return names


def inspect_ui_param_consistency(attr_names: list[str], ui_xml_text: str) -> dict[str, Any]:
    """Compare declared ADD_ATTR names against Qt .ui whatsThis bindings."""
    bound = extract_ui_whatsthis(ui_xml_text)
    bound_set = set(bound)
    attr_set = set(attr_names)
    missing_in_ui = [a for a in attr_names if a not in bound_set]
    extra_in_ui = [b for b in bound if b not in attr_set]
    return {
        "ok": not missing_in_ui,
        "bound_count": len(bound),
        "attr_count": len(attr_names),
        "missing_in_ui": missing_in_ui,
        "extra_in_ui": extra_in_ui,
        "bound_whatsthis": bound,
    }


def _atomic_write_utf8(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _backup_ui_file(cfg: RuntimeConfig, target: Path) -> str | None:
    if not target.is_file():
        return None
    stamp = time.strftime("%Y%m%d_%H%M%S")
    backup_dir = (cfg.state_dir / "ui_backups").resolve()
    backup_dir.mkdir(parents=True, exist_ok=True)
    dest = backup_dir / f"{target.stem}_{stamp}_{_short_hash(str(target))}{target.suffix}"
    shutil.copy2(target, dest)
    return str(dest)


def bind_tool_to_main_ui(
    cfg: RuntimeConfig,
    factory_name: str,
    main_ui_path: Path,
    *,
    bootstrap_ui: bool = False,
    apply: bool = False,
) -> dict[str, Any]:
    """Ensure a checkable QPushButton (whatsThis=factory_name) exists in f_mainFrame.ui's f_ImgObjToolBar."""
    fname = factory_name.strip()
    if not fname:
        raise UsageError("factory_name 不能为空")

    target = ensure_safe_ui_path(main_ui_path)
    bootstrapped_from: str | None = None

    if target.is_file():
        raw_text = target.read_text(encoding="utf-8-sig")
    elif bootstrap_ui:
        template_candidates = [
            cfg.project_dir / "class" / "ui" / "f_mainFrame.ui",
            DEFAULT_BIN_UI_ROOT / "f_mainFrame.ui",
        ]
        tpl = next((p for p in template_candidates if p.is_file()), None)
        if tpl is None:
            raise UsageError("启用了 --bootstrap-ui，但未找到可参考的 f_mainFrame.ui 模板")
        raw_text = tpl.read_text(encoding="utf-8-sig")
        bootstrapped_from = str(tpl)
    else:
        raise UsageError(f"目标主界面 UI 不存在: {target}（可传 --bootstrap-ui 从只读模板复制到隔离目录）")

    try:
        root = ET.fromstring(raw_text)
    except ET.ParseError as exc:
        raise ValidationError(f"f_mainFrame.ui XML 解析失败: {exc}") from exc

    toolbar = root.find(".//widget[@name='f_ImgObjToolBar']")
    if toolbar is None:
        raise ValidationError(f"{target} 中未找到 f_ImgObjToolBar 容器，无法挂载图像检测工具按钮")

    layout = toolbar.find(".//layout[@class='QGridLayout']")
    if layout is None:
        layout = toolbar.find(".//layout")
    if layout is None:
        raise ValidationError(f"{target} 的 f_ImgObjToolBar 下未找到 layout 节点")

    existing_buttons: list[str] = []
    already_bound = False
    for btn in toolbar.findall(".//widget[@class='QPushButton']"):
        wt = None
        for prop in btn.findall("./property"):
            if prop.attrib.get("name") == "whatsThis":
                wt = (prop.findtext("string") or "").strip()
                break
        if wt:
            existing_buttons.append(wt)
            if wt == fname:
                already_bound = True

    max_row = -1
    for item in layout.findall("./item"):
        r_str = item.attrib.get("row")
        if r_str is not None:
            try:
                max_row = max(max_row, int(r_str))
            except ValueError:
                pass
    next_row = max_row + 1

    backup_path: str | None = None
    applied_flag = False
    if not already_bound:
        item_el = ET.SubElement(layout, "item", {"row": str(next_row), "column": "0"})
        btn_el = ET.SubElement(item_el, "widget", {"class": "QPushButton", "name": f"auto_tool_{_short_hash(fname)}"})
        _add_min_size(btn_el, 0, 34)
        _add_font_prop(btn_el)
        _add_prop_bool(btn_el, "checkable", True)
        _add_prop_string(btn_el, "toolTip", fname)
        _add_prop_string(btn_el, "whatsThis", fname)
        _add_prop_string(btn_el, "text", fname)

    ET.indent(root, space=" ")
    rendered_xml = '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n"

    if apply:
        _guard_ui_write(cfg, target)
        if target.is_file() and not already_bound:
            backup_path = _backup_ui_file(cfg, target)
        if not target.is_file() or not already_bound:
            _atomic_write_utf8(target, rendered_xml)
        applied_flag = True

    return {
        "main_ui_path": str(target),
        "factory": fname,
        "already_bound": already_bound,
        "inserted_row": None if already_bound else next_row,
        "existing_toolbar_tools": len(existing_buttons),
        "bootstrapped_from": bootstrapped_from,
        "backup_path": backup_path,
        "applied": applied_flag,
        "bytes": len(rendered_xml.encode("utf-8")),
    }


def check_user_def_com_desc(cfg: RuntimeConfig, factory_name: str, *, extra_search_dirs: list[Path] | None = None) -> dict[str, Any]:
    """Check whether user_def_com.desc exists and whether it registers factory_name."""
    cands: list[Path] = []
    for d in extra_search_dirs or []:
        cands.append(d / "user_def_com.desc")
    cands.extend([
        cfg.user_def_desc,
        cfg.bin_dir / "user_def_com.desc",
        cfg.bin_dir / "Project" / "user_def_com.desc",
        cfg.project_dir / "user_def_com.desc",
    ])
    hit = next((p for p in cands if p.is_file()), None)
    if hit is None:
        return {"found_file": False, "path": None, "registered": False}
    raw = hit.read_bytes()
    text = raw.decode("gbk", errors="replace")
    return {
        "found_file": True,
        "path": str(hit),
        "registered": factory_name in text,
    }


def emit_tool_ui(
    cfg: RuntimeConfig,
    project: str,
    factory_name: str,
    params: list[ParamSpec],
    *,
    ui_dir: str | None = None,
    apply: bool = False,
) -> tuple[dict[str, Any], str]:
    """Render (and optionally persist) <factory_name>.ui into a safe staging or user UI directory."""
    safe_dir = (
        ensure_safe_ui_path(Path(ui_dir))
        if ui_dir
        else ensure_safe_ui_path(cfg.state_dir / "ui_staging" / Path(project).stem)
    )
    ui_path = ensure_safe_ui_path(safe_dir / f"{factory_name}.ui")
    ui_xml = render_tool_ui_xml(params, factory_name=factory_name)
    consistency = inspect_ui_param_consistency([p.name for p in params], ui_xml)

    backup_path: str | None = None
    applied_flag = False
    if apply:
        _guard_ui_write(cfg, ui_path)
        backup_path = _backup_ui_file(cfg, ui_path)
        _atomic_write_utf8(ui_path, ui_xml)
        applied_flag = True

    info = {
        "ui_path": str(ui_path),
        "factory": factory_name,
        "bytes": len(ui_xml.encode("utf-8")),
        "applied": applied_flag,
        "backup_path": backup_path,
        "consistency": consistency,
    }
    return info, ui_xml
