# -*- coding: utf-8 -*-
"""mvp_project_lib.py - safe text-level helpers for MVP Project/*.xml files.

MVP project files are multi-root "XML-like" documents (<VerifyFileLen> plus N
sibling <Component> blocks, some tag names are not valid XML names). Never run
them through a general XML parser/serializer. Read with newline="" and keep the
original line endings byte-for-byte.

Typical flow (after project_guard.assert_no_holders() and a backup):
    import mvp_project_lib as mvp
    s = mvp.read_project(path)
    blk = mvp.block(s, "虚拟相机设备-1")
    blk = mvp.set_prop(blk, "定时间隔(ms)", "2000")
    s = s.replace(mvp.block(s, "虚拟相机设备-1"), blk, 1)
    s = mvp.route(s, "图像发送槽", "图像检测器-2:图像接收槽;")   # careful: works on whole doc or a block
    mvp.write_project(path, s)          # recalculates VerifyFileLen + validates
"""
import os
import re

VERIFY_PATTERN = r"(<VerifyFileLen>)\d+(</VerifyFileLen>)"


def validate(s):
    """Minimum structural checks: tag pairing + unique top-level names."""
    opens, closes = len(re.findall(r"<Component[ >]", s)), s.count("</Component>")
    assert opens == closes, "Component tags unbalanced: %d opens vs %d closes" % (opens, closes)
    comps = components(s)
    names = [n for n, _ in comps]
    dupes = sorted({n for n in names if names.count(n) > 1})
    assert not dupes, "duplicate top-level component names: %s" % "; ".join(dupes)


def recalc_verify_len(s):
    """Recompute VerifyFileLen (= GBK byte length of the whole file, 16 digits).

    Zero-placeholder first, then measure, then write back - so the digit count
    change cannot invalidate the checksum.
    """
    assert len(re.findall(VERIFY_PATTERN, s)) == 1, "VerifyFileLen missing or duplicated"
    s = re.sub(VERIFY_PATTERN, lambda m: m.group(1) + "0" * 16 + m.group(2), s, count=1)
    length = len(s.encode("gbk"))  # strict GBK; never use errors=ignore/replace
    assert length < 10 ** 16
    s = re.sub(VERIFY_PATTERN, lambda m: m.group(1) + "%016d" % length + m.group(2), s, count=1)
    validate(s)
    return s


def read_project(path):
    with open(path, encoding="utf-8", newline="") as f:  # newline="" is mandatory
        return f.read()


def write_project(path, s):
    """Recalculate checksum, validate and write back unchanged-newline bytes.

    落盘先写同目录临时文件再 os.replace：中途失败不会留下被截断的工程文件。
    """
    s = recalc_verify_len(s)
    data = s.encode("utf-8")
    tmp = str(path) + ".tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    assert read_project(path) == s, "write/read mismatch"
    return s


def components(s):
    """Ordered [(name, top-level block)] of the document's <Component> blocks."""
    stack, result = [], []
    for m in re.finditer(r"<Component\b[^>]*>|</Component>", s):
        if m.group().startswith("</"):
            assert stack, "unbalanced Component nesting: unexpected </Component>"
            start = stack.pop()
            if not stack:
                blk = s[start:m.end()]
                result.append((re.search(r'name="([^"]+)"', blk).group(1), blk))
        else:
            stack.append(m.start())
    assert not stack, "unbalanced Component nesting"
    return result


def block(s, name):
    found = dict(components(s))
    assert name in found, "top-level component not found: %s" % name
    return found[name]


def all_blocks(s):
    """Every <Component> block at ANY depth (child closes before its parent)."""
    stack, result = [], []
    for m in re.finditer(r"<Component\b[^>]*>|</Component>", s):
        if m.group().startswith("</"):
            assert stack, "unbalanced Component nesting: unexpected </Component>"
            start = stack.pop()
            blk = s[start:m.end()]
            result.append((re.search(r'name="([^"]+)"', blk).group(1), blk))
        else:
            stack.append(m.start())
    assert not stack, "unbalanced Component nesting"
    return result


def child_block(text, name):
    """Find a (possibly nested) Component block by name inside `text`.

    Slot child names (图像发送槽 etc.) may repeat across components, so this
    requires the name to be unique within the given text; pass a specific
    parent block when ambiguous.
    """
    hits = [blk for n, blk in all_blocks(text) if n == name]
    assert len(hits) == 1, "expected exactly one '%s' in text, found %d" % (name, len(hits))
    return hits[0]


def set_prop(text, name, value):
    """Replace the <Val> of one property node inside a component block.

    Matches tags with or without attributes (<定时间隔(ms) type="1"> and
    <VerifyFileLen>).
    """
    pattern = r"(<" + re.escape(name) + r"(?:\s[^>]*)?>\s*)(?:<Val>.*?</Val>|<Val\s*/>)"
    updated, n = re.subn(pattern, lambda m: m.group(1) + "<Val>" + value + "</Val>",
                         text, count=1, flags=re.S)
    assert n == 1, "property not found (or not unique): %s" % name
    return updated


def get_prop(text, name):
    m = re.search(r"<" + re.escape(name) + r"(?:\s[^>]*)?>\s*<Val>(.*?)</Val>",
                  text, flags=re.S)
    return m.group(1) if m else None


def route(text, slot_name, endpoints):
    """Set 接收槽位列表 of a send-slot child inside a component block.

    The send slot's 接收槽位列表 is the real data route; the 槽位连接线 instance
    only draws/registers the line. Both must exist (see AGENTS.md 5.1).
    """
    child = child_block(text, slot_name)
    updated = set_prop(child, "接收槽位列表", endpoints)
    assert text.count(child) == 1, "slot block text is not unique in document"
    return text.replace(child, updated, 1)


def prop_node(name, value):
    return ('<%s type="1">\r\n<Val>%s</Val>\r\n<UILevel>0</UILevel>\r\n</%s>\r\n'
            % (name, value, name))


def slot_node(name, receivers=None):
    """Build a slot child block: receive-slot (receivers=None) or send-slot."""
    text = '<Component name="%s" type="2">\r\n' % name
    text += prop_node("用户注释", "未描述") + prop_node("区域位置", "(0,0),(0,0)")
    if receivers is None:
        text += prop_node("多线程模式", "false") + prop_node("接收FIFO深度", "2")
    else:
        text += prop_node("接收槽位列表", receivers)
    return text + "</Component>\r\n"


def line_node(name, source, target, kind, coords):
    """Build one 槽位连接线 instance. kind: 1=image 2=trigger 3=int 6=bool."""
    text = '<Component name="%s" type="2">\r\n' % name
    for k, v in [("用户注释", "未描述"), ("区域位置", coords),
                 ("发送槽位", source), ("接收槽位", target), ("槽位类型", kind)]:
        text += prop_node(k, v)
    return text + "</Component>"
