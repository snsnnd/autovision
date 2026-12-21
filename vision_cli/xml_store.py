"""Single source of truth for MVPlatform multi-root XML reading, editing, validation, and backup.

MVPlatform Project/*.xml files are multi-root UTF-8 (no BOM) documents whose
<VerifyFileLen> equals the strict GBK byte count of the file, and whose tags
may contain characters outside strict XML 1.0 names (e.g. parentheses).
All mutations preserve original line endings and validate before disk write.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import socket
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from .errors import ConflictError, RuntimeFailure, UsageError, ValidationError

VERIFY_RE = re.compile(r"(<VerifyFileLen>)(\d+)(</VerifyFileLen>)")
COMP_TAG_RE = re.compile(r"<Component\b[^>]*>|</Component>")
NAME_ATTR_RE = re.compile(r'name="([^"]+)"')
INST_RE = re.compile(r"^(.*)-(\d+)$")

_VAL_BODY = r"<Val>(?:(?!</Val>)[\s\S])*?</Val>|<Val\s*/>"
_VAL_CAPTURE = r"(?:<Val>((?:(?!</Val>)[\s\S])*?)</Val>|<Val\s*/>)"
_SLOT_TYPE_CODES = {"1", "2", "3", "4", "6", "10"}
_HOLDERS = {
    "mvplatform",
    "mvp_qapp",
    "mvp_console",
    "mvp_paratuning",
    "pcplatform",
    "virqt",
}

_BLANK_MANAGER = (
    '<Component name="组件管理器" type="2">\r\n'
    '<用户注释 type="1">\r\n<Val>未描述</Val>\r\n<UILevel>0</UILevel>\r\n</用户注释>\r\n'
    '<区域位置 type="1">\r\n<Val>(0,0),(0,0)</Val>\r\n<UILevel>0</UILevel>\r\n</区域位置>\r\n'
    '<已使用的库文件 type="1">\r\n<Val>BasePackage;PowerCV;TCCScript;</Val>\r\n'
    '<UILevel>0</UILevel>\r\n</已使用的库文件>\r\n'
    '<工程界面的组件 type="1">\r\n<Val></Val>\r\n<UILevel>0</UILevel>\r\n</工程界面的组件>\r\n'
    '<产品型号 type="1">\r\n<Val>VS300</Val>\r\n<UILevel>0</UILevel>\r\n</产品型号>\r\n'
    '<辅助线程队列大小 type="1">\r\n<Val>256</Val>\r\n<UILevel>0</UILevel>\r\n</辅助线程队列大小>\r\n'
    '<辅助线程队列内存上限 type="1">\r\n<Val>1024</Val>\r\n<UILevel>0</UILevel>\r\n'
    '</辅助线程队列内存上限>\r\n'
    '<图像存储队列大小 type="1">\r\n<Val>1</Val>\r\n<UILevel>0</UILevel>\r\n</图像存储队列大小>\r\n'
    '<图像存储根目录 type="1">\r\n<Val>d:/</Val>\r\n<UILevel>0</UILevel>\r\n</图像存储根目录>\r\n'
    '<正确图像的保存格式 type="1">\r\n<Val>bmp格式</Val>\r\n<UILevel>0</UILevel>\r\n'
    '</正确图像的保存格式>\r\n'
    '<错误图像的保存格式 type="1">\r\n<Val>bmp格式</Val>\r\n<UILevel>0</UILevel>\r\n'
    '</错误图像的保存格式>\r\n'
    '<所有图像保存天数 type="1">\r\n<Val>7</Val>\r\n<UILevel>0</UILevel>\r\n</所有图像保存天数>\r\n'
    '<错误图像保存天数 type="1">\r\n<Val>30</Val>\r\n<UILevel>0</UILevel>\r\n</错误图像保存天数>\r\n'
    '<保存工作日志 type="1">\r\n<Val>true</Val>\r\n<UILevel>0</UILevel>\r\n</保存工作日志>\r\n'
    '<日志信息保存天数 type="1">\r\n<Val>30</Val>\r\n<UILevel>0</UILevel>\r\n</日志信息保存天数>\r\n'
    '</Component>\r\n'
)


@dataclass(frozen=True)
class ComponentSpan:
    name: str
    depth: int
    top_name: str
    start: int
    end: int
    text: str


@dataclass(frozen=True)
class ValidationReport:
    ok: bool
    errors: tuple[str, ...]
    warnings: tuple[str, ...]
    stats: dict[str, Any]


def newline_of(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


def read_text(path: Path) -> str:
    if not path.is_file():
        raise UsageError(f"工程文件不存在: {path}")
    try:
        with path.open("r", encoding="utf-8", newline="") as handle:
            return handle.read()
    except UnicodeDecodeError as exc:
        raise ValidationError(f"工程文件不是有效 UTF-8: {path}: {exc}") from exc


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with tmp.open("wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def verify_len_of(text: str) -> int:
    try:
        return len(text.encode("gbk"))
    except UnicodeEncodeError as exc:
        raise ValidationError(f"工程包含无法按 GBK 编码计长的字符: {exc}") from exc


def recalc_verify_len(text: str) -> str:
    matches = list(VERIFY_RE.finditer(text))
    if len(matches) != 1:
        raise ValidationError(f"VerifyFileLen 标签数量异常: {len(matches)}")
    zeroed = VERIFY_RE.sub(lambda m: m.group(1) + ("0" * 16) + m.group(3), text, count=1)
    byte_len = verify_len_of(zeroed)
    if byte_len >= 10**16:
        raise ValidationError("工程长度超出 16 位 VerifyFileLen 上限")
    return VERIFY_RE.sub(lambda m: m.group(1) + f"{byte_len:016d}" + m.group(3), zeroed, count=1)


def parse_tree(text: str) -> list[ComponentSpan]:
    """Scan all <Component> blocks in document order with nesting depth."""
    stack: list[tuple[str, int]] = []
    spans: list[ComponentSpan] = []
    for match in COMP_TAG_RE.finditer(text):
        token = match.group()
        if token.startswith("</"):
            if not stack:
                raise ValidationError("发现多余的 </Component> 闭合标签")
            name, start = stack.pop()
            depth = len(stack)
            top_name = stack[0][0] if stack else name
            spans.append(ComponentSpan(name, depth, top_name, start, match.end(), text[start:match.end()]))
        else:
            name_match = NAME_ATTR_RE.search(token)
            if not name_match:
                raise ValidationError(f"Component 标签缺少 name 属性: {token}")
            stack.append((name_match.group(1), match.start()))
    if stack:
        unclosed = ", ".join(name for name, _ in stack)
        raise ValidationError(f"存在未闭合的 <Component> 标签: {unclosed}")
    return spans


def top_components(text: str) -> list[tuple[str, str]]:
    """Return ordered ``[(name, block_text)]`` for depth-0 components."""
    spans = [span for span in parse_tree(text) if span.depth == 0]
    spans.sort(key=lambda item: item.start)
    return [(span.name, span.text) for span in spans]


def top_component_map(text: str) -> dict[str, str]:
    comps = top_components(text)
    seen: set[str] = set()
    dupes: list[str] = []
    out: dict[str, str] = {}
    for name, block in comps:
        if name in seen:
            dupes.append(name)
        seen.add(name)
        out[name] = block
    if dupes:
        raise ValidationError("存在重名顶层组件: " + ", ".join(sorted(set(dupes))))
    return out


def child_blocks(block_text: str) -> list[tuple[str, str]]:
    """Return direct child ``<Component>`` blocks inside one top-level component."""
    spans = [span for span in parse_tree(block_text) if span.depth == 1]
    spans.sort(key=lambda item: item.start)
    return [(span.name, span.text) for span in spans]


def own_text(block_text: str) -> str:
    """Return component text stripped of direct child component blocks."""
    out = block_text
    for _name, sub in child_blocks(block_text):
        out = out.replace(sub, "", 1)
    return out


def _prop_pattern(prop_name: str) -> re.Pattern[str]:
    return re.compile(
        r"(<" + re.escape(prop_name) + r"(?:\s[^>]*)?>\s*)(?:" + _VAL_BODY + r")",
        flags=re.S,
    )


_UNESCAPED_AMP_RE = re.compile(r"&(?!lt;|gt;|amp;|quot;|apos;|#\d+;|#x[0-9a-fA-F]+;)")


def xml_escape_text(value: str) -> str:
    """Escape text for XML <Val>/<LinkAttr> element content."""
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def xml_unescape_text(value: str) -> str:
    """Decode XML character entities in <Val>/<LinkAttr> element content."""
    return value.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def _check_xml_text_syntax(text: str) -> list[str]:
    """Verify <Val>/<LinkAttr> text nodes and normalized element syntax without breaking MVP parenthesized tags."""
    errs: list[str] = []
    for tag in ("Val", "LinkAttr"):
        for m in re.finditer(rf"<{tag}>([\s\S]*?)</{tag}>", text):
            body = m.group(1)
            if "<" in body:
                errs.append(f"<{tag}> 内包含未转义 '<': {body[:40]!r}")
            elif _UNESCAPED_AMP_RE.search(body):
                errs.append(f"<{tag}> 内包含未转义 '&': {body[:40]!r}")
    return errs


def get_prop(block_text: str, prop_name: str) -> str | None:
    pat = re.compile(
        r"<" + re.escape(prop_name) + r"(?:\s[^>]*)?>\s*" + _VAL_CAPTURE,
        flags=re.S,
    )
    match = pat.search(block_text)
    if not match:
        return None
    return "" if match.group(1) is None else xml_unescape_text(match.group(1))


def props_of(block_text: str) -> list[tuple[str, str]]:
    """Extract direct property tags ``(name, value)`` from a block (children excluded)."""
    stripped = own_text(block_text)
    head_end = stripped.find(">")
    if head_end >= 0:
        stripped = stripped[head_end + 1 :]
    pat = re.compile(
        r"<([^\s/>]+)(?:\s[^>]*)?>\s*" + _VAL_CAPTURE + r"[\s\S]*?</\1>",
        flags=re.S,
    )
    return [(m.group(1), "" if m.group(2) is None else xml_unescape_text(m.group(2))) for m in pat.finditer(stripped)]


def set_prop(block_text: str, prop_name: str, value: str) -> str:
    pat = _prop_pattern(prop_name)
    matches = list(pat.finditer(block_text))
    if len(matches) != 1:
        raise ValidationError(f"属性 {prop_name} 不存在或不唯一（命中 {len(matches)} 次）")
    escaped = xml_escape_text(str(value))
    return pat.sub(lambda m: m.group(1) + f"<Val>{escaped}</Val>", block_text, count=1)


def set_own_prop(block_text: str, prop_name: str, value: str) -> str:
    """Replace a property ONLY in the component's own body (never inside child slots)."""
    own = own_text(block_text)
    pat = _prop_pattern(prop_name)
    matches = list(pat.finditer(own))
    if len(matches) != 1:
        raise ValidationError(f"属性 {prop_name} 不存在或不唯一（命中 {len(matches)} 次）")
    old_prop = matches[0].group(0)
    escaped = xml_escape_text(str(value))
    new_prop = matches[0].group(1) + f"<Val>{escaped}</Val>"
    if block_text.count(old_prop) == 1:
        return block_text.replace(old_prop, new_prop, 1)
    # Disambiguate by locating the exact span before any child <Component> block
    children = child_blocks(block_text)
    prefix_end = block_text.find(children[0][1]) if children else len(block_text)
    head = block_text[:prefix_end]
    tail = block_text[prefix_end:]
    if len(list(pat.finditer(head))) == 1:
        return pat.sub(lambda m: m.group(1) + f"<Val>{escaped}</Val>", head, count=1) + tail
    return pat.sub(lambda m: m.group(1) + f"<Val>{escaped}</Val>", block_text, count=1)


def ensure_prop(block_text: str, prop_name: str, value: str) -> str:
    if re.search(r"<" + re.escape(prop_name) + r"(?:\s|>)", own_text(block_text)):
        return set_prop(block_text, prop_name, value)
    nl = newline_of(block_text)
    escaped = xml_escape_text(str(value))
    node = (
        f'<{prop_name} type="1">{nl}'
        f"<Val>{escaped}</Val>{nl}"
        f"<UILevel>0</UILevel>{nl}"
        f"</{prop_name}>{nl}"
    )
    for anchor in ("区域位置", "用户注释"):
        m = re.search(
            r"<" + re.escape(anchor) + r"(?:\s[^>]*)?>[\s\S]*?</" + re.escape(anchor) + r">\s*",
            block_text,
        )
        if m:
            return block_text[: m.end()] + node + block_text[m.end() :]
    head = re.match(r"<Component\b[^>]*>\s*", block_text)
    if not head:
        raise ValidationError("无法定位组件头标签")
    return block_text[: head.end()] + node + block_text[head.end() :]


def set_link_attr(block_text: str, prop_name: str, source: str | None) -> str:
    """Set or clear ``<LinkAttr>source</LinkAttr>`` inside a property block."""
    prop_re = re.compile(
        r"(<" + re.escape(prop_name) + r"(?:\s[^>]*)?>[\s\S]*?)(</" + re.escape(prop_name) + r">)",
        flags=re.S,
    )
    match = prop_re.search(own_text(block_text))
    if not match:
        raise ValidationError(f"属性 {prop_name} 不存在，无法设置 LinkAttr")
    body, closing = match.group(1), match.group(2)
    nl = newline_of(block_text)
    cleaned = re.sub(r"<LinkAttr>[\s\S]*?</LinkAttr>\s*", "", body)
    if source is not None:
        source_clean = source.strip()
        if source_clean.count(".") < 1 or not source_clean.split(".", 1)[0]:
            raise UsageError(f"LinkAttr 源引用格式应为 组件.属性，收到: {source}")
        link_tag = f"<LinkAttr>{xml_escape_text(source_clean)}</LinkAttr>{nl}"
        ui_match = re.search(r"<UILevel\b", cleaned)
        if ui_match:
            cleaned = cleaned[: ui_match.start()] + link_tag + cleaned[ui_match.start() :]
        else:
            if not cleaned.endswith(("\n", "\r")):
                cleaned += nl
            cleaned += link_tag
    new_prop = cleaned + closing
    old_prop = match.group(0)
    if block_text.count(old_prop) != 1:
        raise ValidationError(f"属性 {prop_name} 在组件块中不唯一")
    return block_text.replace(old_prop, new_prop, 1)


def get_list(block_text: str, prop_name: str) -> list[str]:
    raw = get_prop(block_text, prop_name) or ""
    return [item for item in raw.split(";") if item]


def set_list(block_text: str, prop_name: str, items: list[str]) -> str:
    val = ";".join(items) + ";" if items else ""
    return set_prop(block_text, prop_name, val)


def number_owners(text: str) -> dict[int, list[str]]:
    owners: dict[int, list[str]] = {}
    for name in NAME_ATTR_RE.findall(text):
        m = INST_RE.match(name)
        if m:
            owners.setdefault(int(m.group(2)), []).append(name)
    return owners


def next_free_id(text: str) -> int:
    used = set(number_owners(text))
    candidate = 1
    while candidate in used:
        candidate += 1
    return candidate


def check_number_free(text: str, name: str) -> None:
    m = INST_RE.match(name)
    if not m:
        return
    num = int(m.group(2))
    others = [owner for owner in number_owners(text).get(num, []) if owner != name]
    if others:
        raise ValidationError(
            f"组件编号冲突: {name} 的编号 {num} 已被 {', '.join(others)} 占用；"
            f"当前最小可用编号为 {next_free_id(text)}"
        )


def slot_node(name: str, receivers: str | None = None, nl: str = "\r\n") -> str:
    def prop(tag: str, value: str) -> str:
        return f'<{tag} type="1">{nl}<Val>{value}</Val>{nl}<UILevel>0</UILevel>{nl}</{tag}>{nl}'

    body = prop("用户注释", "未描述") + prop("区域位置", "(0,0),(0,0)")
    if receivers is None:
        body += prop("多线程模式", "false") + prop("接收FIFO深度", "2")
    else:
        body += prop("接收槽位列表", receivers)
    return f'<Component name="{name}" type="2">{nl}{body}</Component>{nl}'


def line_node(name: str, source: str, target: str, slot_type: str, coords: str, nl: str = "\r\n") -> str:
    def prop(tag: str, value: str) -> str:
        return f'<{tag} type="1">{nl}<Val>{value}</Val>{nl}<UILevel>0</UILevel>{nl}</{tag}>{nl}'

    props = [
        ("用户注释", "未描述"),
        ("区域位置", coords),
        ("发送槽位", source),
        ("接收槽位", target),
        ("槽位类型", slot_type),
    ]
    body = "".join(prop(k, v) for k, v in props)
    return f'<Component name="{name}" type="2">{nl}{body}</Component>'


def _parse_comp_box(blk: str) -> tuple[int, int, int, int] | None:
    raw = get_prop(own_text(blk), "区域位置") or ""
    m = re.fullmatch(r"\s*\((-?\d+)\s*,\s*(-?\d+)\)\s*,\s*\((-?\d+)\s*,\s*(-?\d+)\)\s*", raw)
    if not m:
        return None
    x1, y1, x2, y2 = (int(m.group(i)) for i in range(1, 5))
    if x2 <= x1 and y2 <= y1:
        return None
    return min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)


def _auto_orthogonal_line_points(
    comps: dict[str, str], send_ref: str, recv_ref: str
) -> str | None:
    send_comp = send_ref.split(":", 1)[0]
    recv_comp = recv_ref.split(":", 1)[0]
    sbox = _parse_comp_box(comps.get(send_comp, ""))
    tbox = _parse_comp_box(comps.get(recv_comp, ""))
    if sbox is None or tbox is None:
        return None
    sx1, sy1, sx2, sy2 = sbox
    tx1, ty1, tx2, ty2 = tbox
    if tx1 <= sx2:
        return None
    sy_mid = (sy1 + sy2) // 2
    ty_mid = (ty1 + ty2) // 2
    if sy_mid == ty_mid:
        raw = f"2,({sx2},{sy_mid}),({tx1},{ty_mid}),"
    else:
        mx = (sx2 + tx1) // 2
        raw = f"4,({sx2},{sy_mid}),({mx},{sy_mid}),({mx},{ty_mid}),({tx1},{ty_mid}),"
    return check_line_points(raw)


def check_line_points(raw: str) -> str:
    if not re.fullmatch(r"\s*\d+\s*,(?:\s*\(-?\d+\s*,\s*-?\d+\)\s*,?)+\s*", raw):
        raise UsageError(f"连线坐标格式应为 n,(x1,y1),(x2,y2),...，收到: {raw}")
    pts = [(int(x), int(y)) for x, y in re.findall(r"\((-?\d+)\s*,\s*(-?\d+)\)", raw)]
    declared = int(raw.split(",", 1)[0].strip())
    if len(pts) < 2 or declared != len(pts):
        raise UsageError(f"连线点数 {declared} 与坐标对数 {len(pts)} 不一致或少于 2")
    for idx, (a, b) in enumerate(zip(pts, pts[1:]), 1):
        if a == b or (a[0] != b[0] and a[1] != b[1]):
            raise ValidationError(f"连线第 {idx} 段必须正交且不能为零长度线段: {a} -> {b}")
        if a[1] == b[1] and b[0] < a[0]:
            raise ValidationError(f"连线第 {idx} 段水平回折向左: {a} -> {b}")
    if pts[-1][0] <= pts[0][0]:
        raise ValidationError("连线必须整体从左向右；请先调整组件布局与槽口锚点")
    return str(len(pts)) + "," + "".join(f"({x},{y})," for x, y in pts)


def unsafe_detector_links(components: dict[str, str]) -> list[str]:
    """Detector comments with LinkAttr can crash SDK catalog enumeration."""
    detectors = get_list(own_text(components.get("图像检测器", "")), "创建的组件")
    unsafe = []
    for name in detectors:
        own = own_text(components.get(name, ""))
        comment = re.search(r"<用户注释\b[^>]*>(.*?)</用户注释>", own, re.S)
        if comment and "<LinkAttr>" in comment.group(1):
            unsafe.append(name)
    return unsafe


def validate_text(text: str, *, strict: bool = True) -> ValidationReport:
    """Run structural and optional strict semantic checks on an MVP project XML."""
    errors: list[str] = []
    warnings: list[str] = []

    syntax_errors = _check_xml_text_syntax(text)
    errors.extend(syntax_errors)

    verify_matches = list(VERIFY_RE.finditer(text))
    if len(verify_matches) != 1:
        errors.append(f"VerifyFileLen 标签数量异常: {len(verify_matches)}")
        stored_len = None
        calc_len = None
    else:
        stored_len = int(verify_matches[0].group(2))
        calc_len = verify_len_of(text)
        if stored_len != calc_len:
            errors.append(f"VerifyFileLen 不一致: 文件={stored_len}, 实际GBK字节={calc_len}")

    try:
        comps = top_component_map(text)
    except ValidationError as exc:
        errors.append(str(exc))
        return ValidationReport(
            False,
            tuple(errors),
            tuple(warnings),
            {
                "components": 0,
                "syntax_valid": False,
                "mvp_structure_valid": False,
            },
        )

    if "组件管理器" not in comps:
        errors.append("缺少根组件 组件管理器")

    if strict and "组件管理器" in comps:
        if "<LinkAttr>" in text:
            for detector in unsafe_detector_links(comps):
                errors.append(f"{detector}.用户注释 不支持 LinkAttr，可能导致原生宿主退出，请清除该链接")
        # 1. Global unique instance numeric IDs across ALL components & child blocks
        for num, owners in sorted(number_owners(text).items()):
            unique_owners = sorted(set(owners))
            if len(unique_owners) > 1:
                errors.append(f"全局编号 -{num} 冲突: {', '.join(unique_owners)}")

        # 2. Canvas registration & factory registration
        canvas_items = get_list(comps["组件管理器"], "工程界面的组件")
        for item in canvas_items:
            if item not in comps:
                errors.append(f"工程界面的组件引用了不存在的组件: {item}")

        factories: dict[str, list[str]] = {}
        for name, blk in comps.items():
            own = own_text(blk)
            if "<创建的组件" in own:
                made = get_list(own, "创建的组件")
                factories[name] = made
                for inst in made:
                    if inst not in comps:
                        errors.append(f"工厂 {name} 的 创建的组件 引用了不存在的实例: {inst}")

        # Every numbered non-line instance should belong to a factory if that factory exists
        for name in comps:
            m = INST_RE.match(name)
            if not m:
                continue
            typ = m.group(1)
            if typ in factories and name not in factories[typ]:
                errors.append(f"实例 {name} 未登记在工厂 {typ}.创建的组件 中")

        # 3. Detector tool lists & result synthesizer slot counts & LinkAttr references
        slots_by_comp = {name: dict(child_blocks(blk)) for name, blk in comps.items()}
        for name, blk in comps.items():
            own = own_text(blk)
            for prop in ("图像处理对象列表", "工具列表", "结果图像显示工具列表"):
                for tool_name in get_list(own, prop):
                    if tool_name not in comps:
                        errors.append(f"{name}.{prop} 引用了不存在的工具: {tool_name}")
            sel_disp = (get_prop(own, "选择结果显示图像工具") or "").strip()
            if sel_disp and sel_disp not in ("请选择图像工具", "无") and sel_disp not in comps:
                errors.append(f"{name}.选择结果显示图像工具 引用了不存在的工具: {sel_disp}")

            if name.startswith("检测结果综合-"):
                cnt_raw = get_prop(own, "输入槽位个数")
                if cnt_raw and cnt_raw.isdigit():
                    recv_slots = [k for k in slots_by_comp[name] if k.startswith("检测结果接收槽位")]
                    if not slots_by_comp[name]:
                        warnings.append(f"{name} 未保存子槽位，输入槽位个数需运行时确认")
                    elif int(cnt_raw) != len(recv_slots):
                        errors.append(
                            f"{name}.输入槽位个数={cnt_raw} 与实际接收槽位数 {len(recv_slots)} 不一致"
                        )

            scopes = [(name, own)] + [(f"{name}:{sn}", own_text(sb)) for sn, sb in slots_by_comp[name].items()]
            for scope_name, scope_text in scopes:
                for src in re.findall(r"<LinkAttr>([\s\S]*?)</LinkAttr>", scope_text):
                    src = src.strip()
                    comp_ref, dot, prop_ref = src.partition(".")
                    if not dot or not comp_ref or not prop_ref:
                        errors.append(f"{scope_name} 的 LinkAttr 格式非法: {src}")
                    elif comp_ref not in comps:
                        errors.append(f"{scope_name} 的 LinkAttr 源组件不存在: {comp_ref}")

        # 4. Route vs connection line consistency
        routes: set[tuple[str, str]] = set()
        for comp_name, children in slots_by_comp.items():
            child_names = [n for n, _ in child_blocks(comps[comp_name])]
            if len(child_names) != len(set(child_names)):
                errors.append(f"{comp_name} 存在重名子槽位")
            for slot_name, slot_blk in children.items():
                send_ref = f"{comp_name}:{slot_name}"
                for recv_ref in get_list(own_text(slot_blk), "接收槽位列表"):
                    if recv_ref.count(":") != 1 or not all(recv_ref.split(":")):
                        errors.append(f"{send_ref} 路由接收端格式非法: {recv_ref}")
                        continue
                    rc, rs = recv_ref.split(":")
                    if rc not in comps:
                        errors.append(f"{send_ref} 路由接收组件不存在: {recv_ref}")
                    elif slots_by_comp[rc] and rs not in slots_by_comp[rc]:
                        errors.append(f"{send_ref} 路由接收槽位不存在: {recv_ref}")
                    elif not slots_by_comp[rc]:
                        warnings.append(f"{rc} 未保存子槽位，槽位 {rs} 需运行时确认")
                    edge = (send_ref, recv_ref)
                    if edge in routes:
                        errors.append(f"存在重复路由: {send_ref} -> {recv_ref}")
                    routes.add(edge)

        lines: dict[tuple[str, str], str] = {}
        line_names = {n for n in comps if re.fullmatch(r"槽位连接线-\d+", n)}
        line_names.update(factories.get("槽位连接线", []))
        for lname in sorted(line_names):
            if lname not in comps:
                errors.append(f"连线工厂登记的实例不存在: {lname}")
                continue
            lblk = own_text(comps[lname])
            send_ref = (get_prop(lblk, "发送槽位") or "").strip()
            recv_ref = (get_prop(lblk, "接收槽位") or "").strip()
            code = get_prop(lblk, "槽位类型")
            if code not in _SLOT_TYPE_CODES:
                errors.append(f"{lname} 槽位类型非法: {code}")
            edge = (send_ref, recv_ref)
            if edge in lines:
                errors.append(f"重复画布连线 {lines[edge]} / {lname}: {send_ref} -> {recv_ref}")
            lines[edge] = lname
            if edge not in routes:
                errors.append(f"画布连线 {lname} 缺少对应真实路由: {send_ref} -> {recv_ref}")
            coords = get_prop(lblk, "区域位置")
            if coords:
                try:
                    check_line_points(coords)
                except (UsageError, ValidationError) as exc:
                    errors.append(f"{lname} 坐标校验失败: {exc}")

        for send_ref, recv_ref in sorted(routes - set(lines)):
            errors.append(f"真实路由缺少画布连线: {send_ref} -> {recv_ref}")

    stats = {
        "components": len(comps),
        "verify_stored": stored_len,
        "verify_calc": calc_len,
        "syntax_valid": not syntax_errors,
        "mvp_structure_valid": not errors,
        "libraries": get_list(comps["组件管理器"], "已使用的库文件") if "组件管理器" in comps else [],
        "canvas_components": get_list(comps["组件管理器"], "工程界面的组件") if "组件管理器" in comps else [],
    }
    return ValidationReport(not errors, tuple(errors), tuple(warnings), stats)


def holder_names() -> list[str]:
    """Return currently running holder process names using psutil (no PowerShell spawn)."""
    import psutil

    found: set[str] = set()
    for proc in psutil.process_iter(["name"]):
        try:
            raw = proc.info.get("name") or ""
            stem = raw.rsplit(".", 1)[0].lower()
            if stem in _HOLDERS:
                found.add(raw)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return sorted(found)


def assert_no_holders() -> None:
    holders = holder_names()
    if holders:
        raise ConflictError(
            f"检测到工程持有进程仍在运行: {', '.join(holders)}；请先关闭后再写入工程文件",
            details={"holders": holders},
        )


def fingerprint(path: Path) -> dict[str, Any]:
    raw = path.read_bytes()
    return {
        "sha256": hashlib.sha256(raw).hexdigest(),
        "md5": hashlib.md5(raw).hexdigest(),
        "size": len(raw),
        "mtime_ns": path.stat().st_mtime_ns,
    }


_LOCK_DIRNAME = ".locks"
_LOCK_TIMEOUT_S = 10.0
_LOCK_POLL_S = 0.05
_THREAD_LOCKS: dict[str, threading.Lock] = {}
_THREAD_LOCKS_GUARD = threading.Lock()


def _lock_dir() -> Path:
    """Machine-level lock directory shared by every ``--state-dir``.

    The lock is keyed by the resolved project path, which only excludes
    concurrent writers when all of them share one lock directory; putting it
    under ``backup_root`` gave each state dir its own private lock.
    """
    return Path.home() / ".vision_cli" / _LOCK_DIRNAME


def _lock_name_for(path: Path) -> str:
    resolved = str(path.resolve()).casefold()
    digest = hashlib.sha1(resolved.encode("utf-8", errors="replace")).hexdigest()[:16]
    safe = re.sub(r"[^0-9A-Za-z_.-]+", "_", path.stem).strip("_") or "project"
    return f"{safe}_{digest}.lock"


def _lock_fd(fd: int) -> None:
    """Take a non-blocking OS-level exclusive lock; raise OSError when contended."""
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_fd(fd: int) -> None:
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


def _read_lock_info_fd(fd: int) -> dict[str, Any]:
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        raw = os.read(fd, 4096)
        data = json.loads(raw.decode("utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_lock_info(fd: int, path: Path) -> None:
    info = {
        "pid": os.getpid(),
        "host": socket.gethostname(),
        "path": str(path),
        "created": datetime.now().isoformat(timespec="seconds"),
        "time": time.time(),
    }
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        os.ftruncate(fd, 0)
        os.write(fd, json.dumps(info, ensure_ascii=False).encode("utf-8"))
        os.fsync(fd)
    except OSError:
        pass


@contextmanager
def project_write_lock(
    path: Path,
    *,
    timeout: float = _LOCK_TIMEOUT_S,
) -> Iterator[Path]:
    """Cross-process exclusive write lock for one project, keyed by resolved path.

    The lock file lives in a machine-level ``~/.vision_cli/.locks`` directory so
    that two CLIs pointed at the same project with different ``--state-dir``
    values still contend on one lock. OS-level byte-range locks (``msvcrt`` on
    Windows, ``flock`` on POSIX) are released automatically by the kernel when a
    process exits, so a crashed holder cannot leave an unsafe stale lock behind.
    Lock files are intentionally never unlinked (unlinking a lock file while a
    waiter holds an open handle can create two independent locks).
    """
    lock_dir = _lock_dir()
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_path = lock_dir / _lock_name_for(path)
    key = str(lock_path.resolve()).casefold()

    with _THREAD_LOCKS_GUARD:
        thread_lock = _THREAD_LOCKS.setdefault(key, threading.Lock())

    deadline = time.monotonic() + max(0.0, float(timeout))
    if not thread_lock.acquire(timeout=max(0.0, float(timeout))):
        raise ConflictError(
            f"工程文件写入锁被本进程其他线程占用: {path}",
            details={"lock_file": str(lock_path), "path": str(path), "timeout_s": timeout},
        )

    fd: int | None = None
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR)
        while True:
            try:
                _lock_fd(fd)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    holder = _read_lock_info_fd(fd)
                    raise ConflictError(
                        f"工程文件写入锁被其他进程占用: {path}",
                        details={
                            "lock_file": str(lock_path),
                            "path": str(path),
                            "timeout_s": timeout,
                            "holder": holder or None,
                        },
                    )
                time.sleep(min(_LOCK_POLL_S, max(0.001, deadline - time.monotonic())))
        _write_lock_info(fd, path)
        yield lock_path
    finally:
        if fd is not None:
            try:
                _unlock_fd(fd)
            except Exception:
                pass
            try:
                os.close(fd)
            except OSError:
                pass
        thread_lock.release()


def unique_backup_dir(backup_root: Path, tag: str) -> Path:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe = re.sub(r"[^0-9A-Za-z_.-]+", "_", tag).strip("_") or "backup"
    for _ in range(8):
        candidate = backup_root / f"{stamp}_{safe}_{uuid.uuid4().hex[:6]}"
        try:
            candidate.mkdir(parents=True, exist_ok=False)
            return candidate
        except FileExistsError:
            continue
    raise RuntimeFailure(f"无法创建唯一备份目录: {backup_root}")


def backup_file(path: Path, backup_root: Path, tag: str) -> tuple[Path, dict[str, Any]]:
    dest = unique_backup_dir(backup_root, tag)
    target = dest / path.name
    shutil.copy2(path, target)
    fp = fingerprint(path)
    if target.read_bytes() != path.read_bytes():
        raise RuntimeFailure(f"备份校验不一致: {target}")
    manifest = {"file": str(path), "name": path.name, "fingerprint": fp}
    (dest / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return dest, fp


@dataclass
class ProjectDocument:
    """In-memory transactional editor for an MVP project XML."""

    path: Path
    text: str
    baseline: str | None
    is_new: bool = False
    actions: list[str] = field(default_factory=list)

    @classmethod
    def open(cls, path: Path) -> "ProjectDocument":
        raw = read_text(path)
        return cls(path=path, text=raw, baseline=raw, is_new=False)

    @classmethod
    def blank(cls, path: Path) -> "ProjectDocument":
        if path.exists():
            raise UsageError(f"目标工程已存在: {path}")
        raw = recalc_verify_len(f'<VerifyFileLen>{"0" * 16}</VerifyFileLen>\r\n{_BLANK_MANAGER}')
        return cls(
            path=path,
            text=raw,
            baseline=None,
            is_new=True,
            actions=["创建空白工程骨架（仅组件管理器）"],
        )

    def _comps(self) -> dict[str, str]:
        return top_component_map(self.text)

    def _replace_block(self, comp_name: str, new_block: str) -> None:
        comps = self._comps()
        if comp_name not in comps:
            raise UsageError(f"顶层组件不存在: {comp_name}")
        old_block = comps[comp_name]
        if self.text.count(old_block) != 1:
            raise ValidationError(f"组件块 {comp_name} 在工程中不唯一")
        self.text = self.text.replace(old_block, new_block, 1)

    def add_component(
        self,
        comp_type: str,
        *,
        as_name: str | None = None,
        from_text: str | None = None,
        from_instance: str | None = None,
        canvas: bool | None = None,
    ) -> str:
        comps = self._comps()
        src_doc = from_text if from_text is not None else self.text
        src_comps = top_component_map(src_doc)
        if comp_type not in src_comps:
            raise UsageError(f"源工程中缺少类型 {comp_type} 的工厂块")

        if from_instance is None:
            candidates = [
                n for n in src_comps
                if (m := INST_RE.match(n)) and m.group(1) == comp_type
            ]
            if not candidates:
                raise UsageError(f"源工程中没有 {comp_type} 的实例可供复制")
            from_instance = sorted(candidates)[0]
        elif from_instance not in src_comps:
            raise UsageError(f"源工程中不存在实例: {from_instance}")

        if comp_type not in comps:
            fab = set_list(src_comps[comp_type], "创建的组件", [])
            nl = newline_of(self.text)
            self.text = self.text.rstrip("\r\n") + nl + fab + nl
            self.actions.append(f"导入工厂块: {comp_type}")

        new_name = as_name or f"{comp_type}-{next_free_id(self.text)}"
        if new_name in self._comps():
            raise UsageError(f"组件实例名已存在: {new_name}")
        check_number_free(self.text, new_name)

        blk = src_comps[from_instance]
        new_blk = blk.replace(f'<Component name="{from_instance}"', f'<Component name="{new_name}"', 1)
        if from_text is not None:
            # Strip donor-project LinkAttr bindings so clones don't carry dangling cross-project refs.
            new_blk = re.sub(r"[ \t]*<LinkAttr>[\s\S]*?</LinkAttr>\r?\n?", "", new_blk)
            for list_prop in ("图像处理对象列表", "工具列表", "结果图像显示工具列表"):
                if f"<{list_prop}" in own_text(new_blk):
                    new_blk = set_list(new_blk, list_prop, [])
            if "<选择结果显示图像工具" in own_text(new_blk):
                new_blk = set_own_prop(new_blk, "选择结果显示图像工具", "")
            for slot_name, slot_blk in child_blocks(new_blk):
                if "<接收槽位列表" in own_text(slot_blk):
                    cleared_slot = set_list(slot_blk, "接收槽位列表", [])
                    new_blk = new_blk.replace(slot_blk, cleared_slot, 1)
            if comp_type == "C语言脚本组件" and "<组件源代码文件" in own_text(new_blk):
                new_blk = set_own_prop(new_blk, "组件源代码文件", "")
        if comp_type == "WebApi服务" and "<启动服务" not in own_text(new_blk):
            new_blk = ensure_prop(new_blk, "启动服务", "true")

        if canvas is None:
            canvas = comp_type not in _inferred_tool_types(src_doc) and comp_type != "WebApi服务"

        nl = newline_of(self.text)
        self.text = self.text.rstrip("\r\n") + nl + new_blk + nl

        if canvas:
            mgr = self._comps()["组件管理器"]
            cur_canvas = get_list(mgr, "工程界面的组件")
            self._replace_block("组件管理器", set_list(mgr, "工程界面的组件", cur_canvas + [new_name]))

        fab_blk = self._comps()[comp_type]
        cur_made = get_list(fab_blk, "创建的组件")
        self._replace_block(comp_type, set_list(fab_blk, "创建的组件", cur_made + [new_name]))

        if from_text is not None:
            src_libs = get_list(src_comps["组件管理器"], "已使用的库文件")
            mgr = self._comps()["组件管理器"]
            dst_libs = get_list(mgr, "已使用的库文件")
            added = [lib for lib in src_libs if lib not in dst_libs]
            if added:
                self._replace_block("组件管理器", set_list(mgr, "已使用的库文件", dst_libs + added))

        self.actions.append(f"新增组件: {new_name} (模板={from_instance}, canvas={canvas})")
        return new_name

    def remove_component(self, name: str, *, force: bool = False) -> list[str]:
        if name == "组件管理器":
            raise UsageError("组件管理器是工程根，不能删除")
        comps = self._comps()
        if name not in comps:
            raise UsageError(f"不存在组件: {name}")
        blk = comps[name]
        nl = newline_of(self.text)
        if (nl + blk) in self.text:
            self.text = self.text.replace(nl + blk, "", 1)
        else:
            self.text = self.text.replace(blk, "", 1)

        mgr = self._comps()["组件管理器"]
        canvas = [x for x in get_list(mgr, "工程界面的组件") if x != name]
        self._replace_block("组件管理器", set_list(mgr, "工程界面的组件", canvas))

        for cname, fab in list(self._comps().items()):
            own = own_text(fab)
            if "<创建的组件" in own:
                made = get_list(own, "创建的组件")
                if name in made:
                    self._replace_block(cname, set_list(fab, "创建的组件", [x for x in made if x != name]))

        dangling = _dangling_references(self.text, name)
        if dangling and not force:
            raise ValidationError(
                f"删除 {name} 后仍有 {len(dangling)} 处悬空引用（确认删除请传 --force）",
                details={"dangling": dangling},
            )
        self.actions.append(f"删除组件: {name}")
        return dangling

    def move_component(
        self,
        name: str,
        *,
        x: int | None = None,
        y: int | None = None,
        w: int | None = None,
        h: int | None = None,
        rect: str | None = None,
    ) -> str:
        if re.fullmatch(r"槽位连接线-\d+", name):
            raise UsageError("不能用 comp move 直接移动槽位连接线；请使用 route set --line --points")
        blk = self._comps().get(name)
        if blk is None:
            raise UsageError(f"不存在组件: {name}")
        cur = get_prop(own_text(blk), "区域位置") or "(0,0),(0,0)"
        if rect is not None:
            new_rect = rect
        else:
            nums = [int(v) for v in re.findall(r"-?\d+", cur)][:4]
            while len(nums) < 4:
                nums.append(0)
            for idx, val in ((0, x), (1, y), (2, w), (3, h)):
                if val is not None:
                    nums[idx] = val
            new_rect = f"({nums[0]},{nums[1]}),({nums[2]},{nums[3]})"
        if new_rect == cur:
            return cur
        self._replace_block(name, set_own_prop(blk, "区域位置", new_rect))
        self.actions.append(f"移动组件 {name}: {cur} -> {new_rect}")
        return new_rect

    def set_component_prop(self, comp_name: str, prop_name: str, value: str, *, slot_name: str | None = None) -> None:
        blk = self._comps().get(comp_name)
        if blk is None:
            raise UsageError(f"不存在组件: {comp_name}")
        if slot_name is None:
            new_blk = set_own_prop(blk, prop_name, value)
            target_label = f"{comp_name}.{prop_name}"
        else:
            children = dict(child_blocks(blk))
            if slot_name not in children:
                raise UsageError(f"{comp_name} 不存在槽位: {slot_name}")
            old_sub = children[slot_name]
            new_sub = set_prop(old_sub, prop_name, value)
            if blk.count(old_sub) != 1:
                raise ValidationError(f"槽位 {comp_name}:{slot_name} 在块内不唯一")
            new_blk = blk.replace(old_sub, new_sub, 1)
            target_label = f"{comp_name}.{slot_name}.{prop_name}"
        self._replace_block(comp_name, new_blk)
        self.actions.append(f"设置属性 {target_label} = {value}")

    def set_link(self, comp_name: str, prop_name: str, source: str | None) -> None:
        blk = self._comps().get(comp_name)
        if blk is None:
            raise UsageError(f"不存在组件: {comp_name}")
        new_blk = set_link_attr(blk, prop_name, source)
        self._replace_block(comp_name, new_blk)
        label = source if source is not None else "(清除)"
        self.actions.append(f"属性链接 {comp_name}.{prop_name} -> {label}")

    def add_tool(
        self,
        detector: str,
        tool_type: str,
        *,
        as_name: str | None = None,
        from_text: str | None = None,
        from_instance: str | None = None,
    ) -> str:
        blk = self._comps().get(detector)
        if blk is None:
            raise UsageError(f"检测器不存在: {detector}")
        if "<图像处理对象列表" not in own_text(blk):
            self._replace_block(detector, ensure_prop(blk, "图像处理对象列表", ""))
        tool_name = self.add_component(
            tool_type,
            as_name=as_name,
            from_text=from_text,
            from_instance=from_instance,
            canvas=False,
        )
        if from_text is not None:
            t_blk = self._comps().get(tool_name, "")
            t_own = own_text(t_blk)
            if tool_type == "C语言脚本对象" or "<组件源代码文件" in t_own:
                slot_blk = dict(child_blocks(blk)).get("图像接收槽", "")
                w_str = get_prop(own_text(slot_blk), "图像宽度") if slot_blk else None
                h_str = get_prop(own_text(slot_blk), "图像高度") if slot_blk else None
                if w_str and h_str and w_str.isdigit() and h_str.isdigit() and int(w_str) > 0 and int(h_str) > 0:
                    if "<区域位置" in t_own:
                        self.set_component_prop(tool_name, "区域位置", f"(0,0),({int(w_str)},{int(h_str)})")
                for clr_key, clr_val in (
                    ("组件源代码文件", ""),
                    ("文字源属性", ""),
                    ("显示文字", "false"),
                    ("文字内容", ""),
                    ("保存路径", ""),
                ):
                    if f"<{clr_key}" in t_own:
                        self.set_component_prop(tool_name, clr_key, clr_val)
                if (get_prop(t_own, "输出图像") or "").strip() == "用户自绘图形":
                    self.set_component_prop(tool_name, "输出图像", "图像处理结果")
        det_blk = self._comps()[detector]
        tools = get_list(own_text(det_blk), "图像处理对象列表")
        self._replace_block(detector, set_list(det_blk, "图像处理对象列表", tools + [tool_name]))
        self.actions.append(f"挂载工具: {detector}.图像处理对象列表 += {tool_name}")
        return tool_name

    def add_slot(
        self,
        comp_name: str,
        *,
        from_slot: str | None = None,
        as_name: str | None = None,
    ) -> str:
        """Clone an existing child slot inside ``comp_name`` and update synthesizer input count."""
        blk = self._comps().get(comp_name)
        if blk is None:
            raise UsageError(f"组件不存在: {comp_name}")
        slots = child_blocks(blk)
        if not slots:
            raise UsageError(f"{comp_name} 没有可复制的子槽位")
        if from_slot is None:
            if len(slots) != 1:
                raise UsageError(f"请指定源槽位（候选: {', '.join(n for n, _ in slots)}）")
            from_slot = slots[0][0]
        slot_map = dict(slots)
        if from_slot not in slot_map:
            raise UsageError(f"{comp_name} 不存在槽位 {from_slot}")
        src_blk = slot_map[from_slot]

        if as_name is None:
            base = re.sub(r"\d+$", "", from_slot)
            idx = 1
            while f"{base}{idx}" in slot_map:
                idx += 1
            as_name = f"{base}{idx}"
        if as_name in slot_map:
            raise UsageError(f"槽位名已存在: {comp_name}:{as_name}")

        new_sub = src_blk.replace(f'<Component name="{from_slot}"', f'<Component name="{as_name}"', 1)
        if "<接收槽位列表" in own_text(new_sub):
            new_sub = set_list(new_sub, "接收槽位列表", [])
        pos = blk.find(src_blk)
        nl = newline_of(blk)
        new_blk = blk[: pos + len(src_blk)] + nl + new_sub + blk[pos + len(src_blk) :]
        if comp_name.startswith("检测结果综合-") and "<输入槽位个数" in own_text(new_blk):
            recv_count = sum(1 for n, _ in child_blocks(new_blk) if n.startswith("检测结果接收槽位"))
            new_blk = set_own_prop(new_blk, "输入槽位个数", str(recv_count))
        self._replace_block(comp_name, new_blk)
        self.actions.append(f"新增槽位: {comp_name}:{as_name} (复制自 {from_slot})")
        return as_name

    def remove_tool(self, detector: str, tool_name: str, *, purge: bool = False, force: bool = False) -> None:
        blk = self._comps().get(detector)
        if blk is None:
            raise UsageError(f"检测器不存在: {detector}")
        own = own_text(blk)
        tools = get_list(own, "图像处理对象列表")
        if tool_name not in tools:
            raise UsageError(f"{detector} 未挂载工具 {tool_name}")
        new_blk = set_list(blk, "图像处理对象列表", [t for t in tools if t != tool_name])
        if "<结果图像显示工具列表" in own:
            disp_list = [t for t in get_list(own, "结果图像显示工具列表") if t != tool_name]
            new_blk = set_list(new_blk, "结果图像显示工具列表", disp_list)
        if "<选择结果显示图像工具" in own and (get_prop(own, "选择结果显示图像工具") or "").strip() == tool_name:
            new_blk = set_own_prop(new_blk, "选择结果显示图像工具", "")
        self._replace_block(detector, new_blk)
        self.actions.append(f"摘除工具: {detector}.图像处理对象列表 -= {tool_name}")
        if purge and tool_name in self._comps():
            self.remove_component(tool_name, force=force)

    def move_tool(self, detector: str, tool_name: str, pos: str) -> int:
        blk = self._comps().get(detector)
        if blk is None:
            raise UsageError(f"检测器不存在: {detector}")
        tools = get_list(own_text(blk), "图像处理对象列表")
        if tool_name not in tools:
            raise UsageError(f"{detector} 未挂载工具 {tool_name}")
        idx = tools.index(tool_name)
        key = pos.strip().lower()
        if key in ("up", "down", "first", "last"):
            target = {"up": max(0, idx - 1), "down": min(len(tools) - 1, idx + 1), "first": 0, "last": len(tools) - 1}[key]
        elif key.isdigit() and 1 <= int(key) <= len(tools):
            target = int(key) - 1
        else:
            raise UsageError(f"工具目标位置应为 1..{len(tools)} 或 up/down/first/last，收到: {pos}")
        if target != idx:
            tools.insert(target, tools.pop(idx))
            self._replace_block(detector, set_list(blk, "图像处理对象列表", tools))
            self.actions.append(f"调整工具顺序 {detector}.{tool_name}: {idx + 1} -> {target + 1}")
        return target + 1

    def set_route(
        self,
        send_ref: str,
        receivers: list[str],
        *,
        create_prop: bool = False,
        line: bool = False,
        slot_type: str = "1",
        line_points: list[str] | None = None,
        line_factory_from: str | None = None,
    ) -> list[str]:
        if send_ref.count(":") != 1 or not all(send_ref.split(":")):
            raise UsageError(f"发送端格式应为 组件:槽位，收到: {send_ref}")
        if len(receivers) != len(set(receivers)):
            raise UsageError("接收端存在重复项")
        for ep in receivers:
            if ep.count(":") != 1 or not all(ep.split(":")):
                raise UsageError(f"接收端格式应为 组件:槽位，收到: {ep}")
        if line and slot_type not in _SLOT_TYPE_CODES:
            raise UsageError(f"槽位类型必须为 {'/'.join(sorted(_SLOT_TYPE_CODES))}")
        if line_points is not None and len(line_points) != len(receivers):
            raise UsageError(f"--points 数量({len(line_points)})必须与接收端数量({len(receivers)})一致")

        checked_points = [check_line_points(p) for p in line_points] if line_points is not None else None
        comps = self._comps()
        send_comp, send_slot = send_ref.split(":")
        if send_comp not in comps:
            raise UsageError(f"发送组件不存在: {send_comp}")
        send_children = dict(child_blocks(comps[send_comp]))
        if send_slot not in send_children:
            raise UsageError(f"{send_comp} 不存在槽位: {send_slot}")
        for ep in receivers:
            rc, rs = ep.split(":")
            if rc not in comps:
                raise UsageError(f"接收组件不存在: {rc}")
            rc_children = dict(child_blocks(comps[rc]))
            if rc_children and rs not in rc_children:
                raise UsageError(f"{rc} 不存在接收槽位: {rs}")

        slot_blk = send_children[send_slot]
        val = ";".join(receivers) + (";" if receivers else "")
        if "<接收槽位列表" not in own_text(slot_blk):
            if not create_prop:
                raise ValidationError(f"{send_ref} 缺少 <接收槽位列表>；如需自动补建请加 --create")
            new_slot_blk = ensure_prop(slot_blk, "接收槽位列表", val)
        else:
            new_slot_blk = set_prop(slot_blk, "接收槽位列表", val)

        parent_blk = comps[send_comp]
        if parent_blk.count(slot_blk) != 1:
            raise ValidationError(f"槽位 {send_ref} 在组件内不唯一")
        self._replace_block(send_comp, parent_blk.replace(slot_blk, new_slot_blk, 1))
        self.actions.append(f"设置路由 {send_ref} -> {val or '(空)'}")

        created_lines: list[str] = []
        if line:
            # Remove lines from this send_ref whose receivers are no longer in `receivers`
            to_remove = [
                n for n, b in self._comps().items()
                if re.fullmatch(r"槽位连接线-\d+", n)
                and (get_prop(own_text(b), "发送槽位") or "").strip() == send_ref
                and (get_prop(own_text(b), "接收槽位") or "").strip() not in receivers
            ]
            for lname in to_remove:
                self.remove_component(lname, force=True)

            for idx, recv_ref in enumerate(receivers):
                pts = checked_points[idx] if checked_points is not None else None
                lname = self._upsert_line(send_ref, recv_ref, slot_type, pts, line_factory_from)
                created_lines.append(lname)
        elif not receivers:
            to_remove = [
                n for n, b in self._comps().items()
                if re.fullmatch(r"槽位连接线-\d+", n)
                and (get_prop(own_text(b), "发送槽位") or "").strip() == send_ref
            ]
            for lname in to_remove:
                self.remove_component(lname, force=True)
        return created_lines

    def _upsert_line(
        self,
        send_ref: str,
        recv_ref: str,
        slot_type: str,
        points: str | None,
        factory_from: str | None,
    ) -> str:
        comps = self._comps()
        existing = next(
            (
                n for n, b in comps.items()
                if re.fullmatch(r"槽位连接线-\d+", n)
                and (get_prop(own_text(b), "发送槽位") or "").strip() == send_ref
                and (get_prop(own_text(b), "接收槽位") or "").strip() == recv_ref
            ),
            None,
        )
        if existing:
            blk = comps[existing]
            cur_type = get_prop(own_text(blk), "槽位类型")
            if cur_type != slot_type:
                raise ValidationError(f"已有连线 {existing} 槽位类型为 {cur_type}，与 {slot_type} 冲突")
            if points is not None:
                self._replace_block(existing, set_prop(blk, "区域位置", points))
                self.actions.append(f"更新连线坐标 {existing}: {points}")
            return existing

        if points is None:
            points = _auto_orthogonal_line_points(comps, send_ref, recv_ref)
        if points is None:
            raise UsageError(
                f"新建连线 {send_ref} -> {recv_ref} 无法自动生成左向右正交连线，请显式传入 --points \"n,(x1,y1),(x2,y2),...\""
            )

        if "槽位连接线" not in comps:
            if not factory_from:
                raise UsageError("工程缺少 槽位连接线 工厂块，请提供 --from-project 引入")
            src_comps = top_component_map(factory_from)
            if "槽位连接线" not in src_comps:
                raise UsageError("参照工程中也没有 槽位连接线 工厂块")
            fab = set_list(src_comps["槽位连接线"], "创建的组件", [])
            nl = newline_of(self.text)
            self.text = self.text.rstrip("\r\n") + nl + fab + nl
            self.actions.append("导入工厂块: 槽位连接线")

        lname = f"槽位连接线-{next_free_id(self.text)}"
        nl = newline_of(self.text)
        node = line_node(lname, send_ref, recv_ref, slot_type, points, nl=nl)
        self.text = self.text.rstrip("\r\n") + nl + node + nl
        fab_blk = self._comps()["槽位连接线"]
        made = get_list(own_text(fab_blk), "创建的组件")
        self._replace_block("槽位连接线", set_list(fab_blk, "创建的组件", made + [lname]))
        self.actions.append(f"新建连线 {lname}: {send_ref} -> {recv_ref} ({points})")
        return lname

    def ensure_webapi(self, template_text: str, port: int = 8090) -> str:
        comps = self._comps()
        existing = sorted(n for n in comps if re.fullmatch(r"WebApi服务-\d+", n))
        target = existing[0] if existing else self.add_component(
            "WebApi服务", from_text=template_text, canvas=False
        )
        self.set_component_prop(target, "启动服务", "true")
        self.set_component_prop(target, "服务端口号", str(port))
        return target

    def commit(
        self,
        *,
        apply: bool,
        backup_root: Path,
        strict: bool = True,
    ) -> dict[str, Any]:
        """Validate BEFORE touching disk; write atomically only when ``apply=True``."""
        final_text = recalc_verify_len(self.text)
        report = validate_text(final_text, strict=strict)
        if not report.ok:
            raise ValidationError(
                "工程静态校验未通过，拒绝写入:\n  " + "\n  ".join(report.errors),
                details={
                    "errors": list(report.errors),
                    "warnings": list(report.warnings),
                    "actions": list(self.actions),
                },
            )

        backup_dir_path: Path | None = None
        if not apply:
            holders = holder_names()
            return {
                "applied": False,
                "effect_tier": "previewed",
                "persisted_to_disk": False,
                "holders": holders,
                "path": str(self.path),
                "actions": list(self.actions),
                "validation": {
                    "ok": report.ok,
                    "errors": list(report.errors),
                    "warnings": list(report.warnings),
                    "stats": report.stats,
                },
                "backup_dir": None,
            }

        with project_write_lock(self.path):

            assert_no_holders()
            if not self.is_new:
                if self.baseline is not None and read_text(self.path) != self.baseline:
                    raise ConflictError("工程文件在读取后已被外部修改，已中止写入")
                backup_dir_path, expected_fp = backup_file(self.path, backup_root, self.path.stem)
                if fingerprint(self.path) != expected_fp:
                    raise ConflictError("备份后文件发生外部变动，已中止写入")
            elif self.path.exists():
                raise ConflictError(f"目标工程已存在，拒绝覆盖: {self.path}")

            atomic_write_bytes(self.path, final_text.encode("utf-8"))
            on_disk = read_text(self.path)
            post = validate_text(on_disk, strict=strict)
            if not post.ok:
                raise ValidationError(
                    "写盘后复检失败，请从备份恢复:\n  " + "\n  ".join(post.errors),
                    details={"backup_dir": str(backup_dir_path) if backup_dir_path else None},
                )
        self.text = final_text
        self.baseline = on_disk
        self.is_new = False
        return {
            "applied": True,
            "effect_tier": "applied_to_disk",
            "persisted_to_disk": True,
            "holders": [],
            "path": str(self.path),
            "actions": list(self.actions),
            "validation": {
                "ok": post.ok,
                "errors": list(post.errors),
                "warnings": list(post.warnings),
                "stats": post.stats,
            },
            "backup_dir": str(backup_dir_path) if backup_dir_path else None,
        }


def _inferred_tool_types(text: str) -> set[str]:
    out: set[str] = set()
    for _name, blk in top_components(text):
        for tool_name in get_list(own_text(blk), "图像处理对象列表"):
            m = INST_RE.match(tool_name)
            if m:
                out.add(m.group(1))
    return out


def _dangling_references(text: str, name: str) -> list[str]:
    hits: list[str] = []
    for comp_name, blk in top_components(text):
        own = own_text(blk)
        if comp_name == "组件管理器" and name in get_list(own, "工程界面的组件"):
            hits.append(f"界面: 组件管理器.工程界面的组件 含 {name}")
        for prop in ("图像处理对象列表", "工具列表", "结果图像显示工具列表"):
            if name in get_list(own, prop):
                hits.append(f"列表: {comp_name}.{prop} 含 {name}")
        if (get_prop(own, "选择结果显示图像工具") or "").strip() == name:
            hits.append(f"显示工具: {comp_name}.选择结果显示图像工具 = {name}")
        if re.fullmatch(r"槽位连接线-\d+", comp_name):
            for prop in ("发送槽位", "接收槽位"):
                v = get_prop(own, prop) or ""
                if v.startswith(name + ":"):
                    hits.append(f"画布连线: {comp_name}.{prop} = {v}")
        for slot_name, slot_blk in child_blocks(blk):
            for recv in get_list(own_text(slot_blk), "接收槽位列表"):
                if recv.startswith(name + ":"):
                    hits.append(f"路由: {comp_name}:{slot_name} -> {recv}")
    return hits
