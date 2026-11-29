#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Generate QApp widgets from an MVP project; no QApp runtime script required.

Python 3.8+. Default: preview/check. --apply: back up and write generated UI.
Native pages and custom captions/styles are retained; generated layouts are repaired.
"""
import argparse
import copy
import hashlib
import html
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
from datetime import datetime
import xml.etree.ElementTree as ET

# 本文件是 UITemplate 的内置副本，位于 VisionCLI/tools/uitemplate/。
# 原版假定自己位于 <bin_win64>/UITemplate/，用 Path(__file__).parent.parent 取
# bin_win64 作为包根；这里显式算出来，保持同样的语义。
PACKAGE_ROOT = Path(__file__).resolve().parents[3]


STATE = 'ui_sync_state.json'
WHITELIST = '可编辑参数.txt'
OUTPUTS = '输出显示.txt'
LAYOUT_MODES = ('preserve', 'standard')
IMAGE_EXTENSIONS = {'.bmp', '.png', '.jpg', '.jpeg'}
WL_BEGIN = '# ==== 参数清单（每次同步自动更新；请勿在本段内手工编辑） ===='
WL_USER = '# ==== 用户白名单（本段内的裸行生效，# 开头是注释；本段每次原样保留） ===='
WL_HEADER = '''# 可编辑参数白名单（UTF-8）
#
# 默认规则：布尔值（勾选框）、数字、以“路径/目录”结尾的参数可直接编辑；
# 字符串/枚举参数只读。放开白名单后，若该属性在对应组件的原生属性页里有
# 下拉选项，界面会生成下拉框（选项逐字取自原生页，不凭空猜测）；没有权威
# 选项的枚举仍为文本框，必须输入与 MVPlatform 属性面板完全一致的取值，
# 否则写入会被平台拒绝或忽略。
#
# 若想全部锁死、只放开白名单里的参数：在用户白名单段写一行  默认只读
#
# 用法：在“用户白名单”段写裸行（不加 #），然后运行 同步界面.cmd 并重开 QApp。
#   默认只读        全部锁死，只放开白名单条目（放在白名单行之前或之后均可）
#   触摸输入        可编辑字段改用触摸屏输入：数字弹数字键盘，文本弹名称键盘
#                   （按《QT用户界面定制手册》3.3 的 cursor/statusTip 约定；桌面不必开）
#   界面标题 名称   主界面左上角的标题文字（默认“视觉检测”），过长时自动缩小字号并换行
#   属性名          对该属性的所有组件生效，如：触发模式
#   组件名.属性名   只对指定组件生效，如：虚拟相机设备-1.用户注释
#
# 参数清单列出每个组件的全部可同步属性、当前值和可编辑状态，
# Ctrl+F 搜索属性名，把想放开的照抄到用户白名单段即可。'''
OUTPUT_USER = '# ==== 用户输出配置（本段内的裸行生效；# 开头是注释；本段每次原样保留） ===='
OUTPUT_BEGIN = '# ==== 输出候选清单（每次同步自动更新；请勿在本段内手工编辑） ===='
OUTPUT_END = '# ==== 清单结束 ===='
OUTPUT_HEADER = '''# 输出显示配置（UTF-8）
#
# 作用：把运行时属性复制到 QApp 主界面的“输出显示”区，只读显示。
#
# 配置格式：组件名.属性名=显示标签   或   组件名.属性名 显示标签
# 显示标签可省略，省略时使用属性名；标签里可以带空格。
#
# 示例：
#   检测结果综合-4.检测总数=总检测数
#   边缘测量工具-25.检测结果=边缘结果
#   C语言脚本组件-9.YoloLabels 口味
#
# 运行时属性可以来自检测器、工具、通讯组件或 C 脚本组件。
# 在用户配置区写一行  显示全部输出  可自动启用全部已发现的运行时输出。
# 同步时会反查每个条目能否在工程/运行时清单里找到，找不到会打印 WARN。
# 下方清单分两段：工程配置属性（来自工程 XML）和运行时输出属性（来自
# 原生工具页绑定与 C 脚本 ADD_ATTR，只在运行时有值），均只用于查找名称。
'''
NUMERIC_RE = re.compile(r'^-?\d+(\.\d+)?$')
WL_END = '# ==== 清单结束 ===='
SKIP = {'用户注释', '区域位置', '创建的组件', '图像处理对象列表',
        '输入槽位列表', '输出槽位列表', '接收槽位列表', '组件描述文件'}
# Buttons left in the vendor shell that no QApp code path references: neither
# name appears anywhere in MVP_QApp.exe, and both break the f_ naming contract,
# so clicking them does nothing but mislead the customer.
DEAD_BUTTONS = ('configGuideBtn', 'c_imageRecordBtn')
# Attributes MVP-QApp exposes at runtime but which never appear in the project
# XML, so a binding check must not treat them as typos.  Keyed by factory (for
# 检测结果综合) and by component (for 组件管理器,手册 3.2).
PLATFORM_RUNTIME_ATTRS = {
    '检测结果综合': ('检测总数', '不合格数', '当前用时'),
    '组件管理器': ('当前工程名称', '当前牌号名称'),
}
RESET = '\033[0m'
RED = '\033[31m'
YELLOW = '\033[33m'


def console_color(stream):
    """Whether ANSI colors are safe for this stream.

    Redirected output stays plain so logs and pipes keep clean bytes; Windows
    consoles need virtual-terminal processing enabled explicitly.
    """
    if os.environ.get('NO_COLOR'):
        return False
    try:
        if not stream.isatty():
            return False
    except (AttributeError, ValueError):
        return False
    if os.name != 'nt':
        return True
    try:
        import ctypes
        handle = ctypes.windll.kernel32.GetStdHandle(-12 if stream is sys.stderr else -11)
        mode = ctypes.c_uint32()
        if not ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        # ENABLE_VIRTUAL_TERMINAL_PROCESSING
        return bool(ctypes.windll.kernel32.SetConsoleMode(handle, mode.value | 0x0004))
    except (AttributeError, OSError, ValueError):
        return False


def paint(text, color, enabled):
    return color + text + RESET if enabled else text


def editable_state(attr, value, whitelist, component='', default_readonly=False):
    """Decide customer editability from serialized XML alone.

    Booleans become checkboxes and numbers/paths become editable fields by
    default; a 默认只读 directive in the whitelist file locks everything
    except explicitly whitelisted entries.
    """
    full = component + '.' + attr if component else ''
    whitelisted = attr in whitelist or (full and full in whitelist)
    if whitelisted:
        return True, value in ('true', 'false')
    if default_readonly:
        return False, False
    if value in ('true', 'false'):
        return True, True
    if NUMERIC_RE.match(value.strip()):
        return True, False
    if attr.endswith(('路径', '目录')):
        return True, False
    return False, False


def uid(kind, key):
    return 'auto_' + kind + '_' + hashlib.sha256(key.encode('utf-8')).hexdigest()[:12]


def prop(node, key, default=''):
    p = node.find("property[@name='%s']" % key)
    return default if p is None or len(p) == 0 else (p[0].text or '')


def put(node, key, value, tag='string'):
    p = node.find("property[@name='%s']" % key)
    if p is None:
        p = ET.Element('property', name=key)
        node.insert(0, p)
    p[:] = []
    ET.SubElement(p, tag).text = str(value)


def unset(node, key):
    """Remove a property so an option switched off leaves no stale value."""
    p = node.find("property[@name='%s']" % key)
    if p is not None:
        node.remove(p)


def set_font(node, pointsize=10, family='微软雅黑', bold=False):
    put(node, 'font', '', 'font')
    font = node.find("property[@name='font']/font")
    ET.SubElement(font, 'family').text = family
    ET.SubElement(font, 'pointsize').text = str(pointsize)
    ET.SubElement(font, 'bold').text = 'true' if bold else 'false'


def set_minimum_size(node, width, height):
    put(node, 'minimumSize', '', 'size')
    size = node.find("property[@name='minimumSize']/size")
    ET.SubElement(size, 'width').text = str(width)
    ET.SubElement(size, 'height').text = str(height)


def image_size(path):
    """Read common camera image dimensions without a third-party library."""
    with Path(path).open('rb') as stream:
        head = stream.read(32)
        if head.startswith(b'\x89PNG\r\n\x1a\n') and len(head) >= 24:
            return struct.unpack('>II', head[16:24])
        if head[:2] == b'BM' and len(head) >= 26:
            width, height = struct.unpack('<ii', head[18:26])
            return abs(width), abs(height)
        if head[:2] != b'\xff\xd8':
            return None
        data = head + stream.read(1024 * 1024)
    if data[:2] == b'\xff\xd8':
        pos = 2
        while pos + 9 < len(data):
            if data[pos] != 0xff:
                pos += 1
                continue
            marker = data[pos + 1]
            pos += 2
            if marker in (0xd8, 0xd9):
                continue
            if pos + 2 > len(data):
                break
            length = struct.unpack('>H', data[pos:pos + 2])[0]
            if marker in range(0xc0, 0xc4) or marker in range(0xc5, 0xc8) or marker in range(0xc9, 0xcc) or marker in range(0xcd, 0xd0):
                if pos + 7 <= len(data):
                    height, width = struct.unpack('>HH', data[pos + 3:pos + 7])
                    return width, height
            pos += length
    return None


def resolve_source_path(value):
    value = value.strip().strip('"')
    if not value:
        return None
    candidates = [Path(value)]
    match = re.match(r'^([A-Za-z]):[\\/](.*)$', value)
    if match:
        candidates.append(Path('/mnt') / match.group(1).lower() / match.group(2).replace('\\', '/'))
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


def first_camera_image(value):
    source = resolve_source_path(value)
    if source is None:
        return None
    if source.is_file() and source.suffix.lower() in IMAGE_EXTENSIONS:
        return source
    if source.is_dir():
        for path in sorted(source.rglob('*')):
            if path.is_file() and path.suffix.lower() in IMAGE_EXTENSIONS:
                return path
    return None


def fit_aspect(max_width, max_height, aspect):
    if max_width <= 0 or max_height <= 0 or aspect <= 0:
        return max_width, max_height
    width = max_width
    height = round(width / aspect)
    if height > max_height:
        height = max_height
        width = round(height * aspect)
    return max(1, width), max(1, height)


def widget(cls, name, text=None):
    w = ET.Element('widget', {'class': cls, 'name': name})
    if text is not None:
        put(w, 'text', text)
    return w


def combo_items(node):
    """Texts of a QComboBox's options, in order."""
    return [''.join(item.itertext()).strip() for item in node.findall('item')]


def enum_options(options, attr, value):
    """Authoritative option list for this attribute, or None.

    Only a list that contains the project's current value is used: QComboBox
    renders blank for a value outside its items, which would hide information
    the read-only text box preserved.
    """
    items = (options or {}).get(attr)
    if not items or value not in items:
        return None
    return items


def set_combo(node, items, value):
    """Rewrite a combo's items and select the project value."""
    for item in list(node.findall('item')):
        node.remove(item)
    for text in items:
        put(ET.SubElement(node, 'item'), 'text', text)
    put(node, 'currentIndex', items.index(value) if value in items else 0, 'number')


def parse_project(path):
    # MVP is multi-root XML and has non-XML tag names such as 定时间隔(ms).
    text = path.read_bytes().decode('utf-8-sig')
    stack, records = [], []
    for m in re.finditer(r'<Component\b[^>]*>|</Component>', text):
        if m.group().startswith('</'):
            if not stack:
                raise ValueError('工程 XML 的 </Component> 与 <Component> 不配对')
            start, name, chunks = stack.pop()
            chunks.append(text[start:m.start()])
            if not stack:
                attrs = {}
                for a in re.finditer(r'<([^\s<>]+)\s+type="1">(.*?)</\1>', ''.join(chunks), re.S):
                    v = re.search(r'<Val\s*/>|<Val>(.*?)</Val>', a[2], re.S)
                    if v:
                        attrs[a[1]] = html.unescape(v[1] or '')
                records.append({'name': name, 'attrs': attrs})
            else:
                stack[-1][0] = m.end()
        else:
            if stack:
                stack[-1][2].append(text[stack[-1][0]:m.start()])
            name = re.search(r'\bname="([^"]+)"', m.group())
            if name is None:
                raise ValueError('工程 XML 里有 <Component> 缺少 name 属性')
            stack.append([m.end(), html.unescape(name[1]), []])
    if stack:
        raise ValueError('工程 XML 里有未闭合的 <Component>')
    by_name = {r['name']: r for r in records}
    if len(by_name) != len(records):
        raise ValueError('工程 XML 里有重名的顶层组件')
    manager = by_name.get('组件管理器')
    if manager is None:
        raise ValueError('工程 XML 里缺少「组件管理器」')
    factories = {}
    for r in records:
        for name in r['attrs'].get('创建的组件', '').split(';'):
            if name:
                factories[name] = r['name']
    for r in records:
        r['factory'] = factories.get(r['name'], '')
    canvas = [by_name[n] for n in manager['attrs'].get('工程界面的组件', '').split(';') if n in by_name]
    inspectors = [r for r in canvas if '图像处理对象列表' in r['attrs']]
    summaries = [r for r in canvas if r['factory'] == '检测结果综合']
    tools = {}
    for r in inspectors:
        for name in r['attrs']['图像处理对象列表'].split(';'):
            if name in by_name:
                tool = by_name[name]
                if tool['factory']:
                    tools.setdefault(tool['factory'], []).append(tool)
    return canvas, inspectors, summaries, tools, by_name


def scalar_fields(attrs):
    return [(k, v) for k, v in attrs.items()
            if k not in SKIP and not k.endswith('列表') and len(v) <= 160
            and not any(c in v for c in ('\n', '\r', ';', '<', '>'))
            and not re.match(r'^\([^)]*\),', v)]


def decode_c_string_literal(value):
    """Decode the small C string-literal subset used by TCC scripts.

    The scripts are GBK files, and some attribute names are written as
    ``\\xNN`` GBK bytes inside a macro.  Decoding the source as text first
    would otherwise turn those bytes into Latin-1 characters.
    """
    out = bytearray()
    i = 0
    escapes = {'a': 7, 'b': 8, 'f': 12, 'n': 10, 'r': 13,
               't': 9, 'v': 11, '\\': 92, '"': 34, "'": 39}
    while i < len(value):
        if value[i] != '\\':
            out.extend(value[i].encode('gbk', errors='replace'))
            i += 1
            continue
        i += 1
        if i >= len(value):
            out.append(92)
            break
        if value[i] == 'x' and i + 2 < len(value):
            digits = value[i + 1:i + 3]
            if re.match(r'^[0-9A-Fa-f]{2}$', digits):
                out.append(int(digits, 16))
                i += 3
                continue
        if value[i] in escapes:
            out.append(escapes[value[i]])
            i += 1
            continue
        if value[i] in '01234567':
            match = re.match(r'[0-7]{1,3}', value[i:])
            out.append(int(match.group(0), 8))
            i += len(match.group(0))
            continue
        out.extend(value[i].encode('gbk', errors='replace'))
        i += 1
    return bytes(out).decode('gbk', errors='replace')


def c_script_attributes(text):
    """Return names passed to ADD_ATTR* in a decoded GBK C source file."""
    macros = {}
    for match in re.finditer(
            r'^\s*#define\s+([A-Za-z_]\w*)\s+"((?:\\.|[^"\\])*)"',
            text, re.M):
        macros[match.group(1)] = decode_c_string_literal(match.group(2))

    names = []
    seen = set()
    call = re.compile(
        r'\bADD_ATTR(?:_IN_GROUP|_WITH_DESC)?\s*\(\s*'
        r'("(?:\\.|[^"\\])*"|[A-Za-z_]\w*)')
    for match in call.finditer(text):
        arg = match.group(1)
        if arg.startswith('"'):
            name = decode_c_string_literal(arg[1:-1])
        else:
            name = macros.get(arg, '')
        if name and name not in seen:
            seen.add(name)
            names.append(name)
    return names


def remove(root, node):
    parents = {c: p for p in root.iter() for c in p}
    parent = parents.get(node)
    if parent is None:
        return
    if parent.tag == 'item' and len(parent) == 1:
        parents[parent].remove(parent)
    else:
        parent.remove(node)


def find(root, name):
    return next((n for n in root.iter() if n.get('name') == name and n.tag in ('widget', 'layout')), None)


def clean_refs(root):
    names = {n.get('name') for n in root.iter('widget')}
    for parent in list(root.iter()):
        for child in list(parent):
            if child.tag in ('zorder', 'tabstop') and child.text not in names:
                parent.remove(child)
            elif child.tag == 'connection':
                if child.findtext('sender') not in names or child.findtext('receiver') not in names:
                    parent.remove(child)


def indent_xml(node, level=0):
    # Indent element-only content; never modify stylesheets, labels or values.
    if len(node):
        if not node.text or not node.text.strip():
            node.text = '\n' + ' ' * (level + 1)
        for child in node:
            indent_xml(child, level + 1)
        node[-1].tail = '\n' + ' ' * level
    if level and (not node.tail or not node.tail.strip()):
        node.tail = '\n' + ' ' * level


def semantic_bytes(root):
    root = copy.deepcopy(root)
    for node in root.iter():
        node.tail = None
        if len(node) and (not node.text or not node.text.strip()):
            node.text = None
    return ET.tostring(root)


def wrap_title(text, points, budget=198):
    """Split the caption into lines that fit the run-info panel.

    QLabel's wordWrap only breaks at word boundaries, so a long run without
    spaces (e.g. a batch code) overflows and gets clipped. The split is
    computed here from measured 微软雅黑 advances at each point size: CJK ~2.05 em,
    A-Z ~1.4, digits ~1.2, space ~0.65, everything else ~1.1.
    Returns the wrapped text and its line count.
    """
    def advance(ch):
        if ord(ch) > 0x2E80:
            return 2.05 * points
        if 'A' <= ch <= 'Z':
            return 1.4 * points
        if ch.isdigit():
            return 1.2 * points
        if ch == ' ':
            return 0.65 * points
        return 1.1 * points

    lines, current, used = [], '', 0.0
    for ch in text:
        if ch == '\n':
            lines.append(current)
            current, used = '', 0.0
            continue
        glyph = advance(ch)
        if current and used + glyph > budget:
            lines.append(current)
            current, used = '', 0.0
        current += ch
        used += glyph
    if current:
        lines.append(current)
    return '\n'.join(lines), len(lines)


class Generator:
    def __init__(self, folder, previous, layout_mode='standard', title=None):
        self.folder = folder
        self.trees = {}
        self.original = {}
        self.desired = {}
        self.previous = previous
        if layout_mode not in LAYOUT_MODES:
            raise ValueError('未知的布局模式：' + str(layout_mode))
        self.layout_mode = layout_mode
        self.preserve_layout = layout_mode == 'preserve'
        self.image_layout = {'mode': layout_mode, 'sources': []}
        self.generic = set(previous.get('generic_pages', []))
        self.pending_txt = {}
        self.default_readonly = False
        self.touch_input = False
        self.title = title.strip() if title and title.strip() else None
        self.enums = {}
        self.enum_choices = []
        self.binding_warnings = []
        self.whitelist = set()
        wl = folder / WHITELIST
        if wl.exists():
            for line in wl.read_text(encoding='utf-8-sig').splitlines():
                line = line.strip()
                if not line or line.startswith('#'):
                    continue
                if line == '默认只读':
                    self.default_readonly = True
                elif line == '触摸输入':
                    self.touch_input = True
                elif line.startswith('界面标题'):
                    value = line[len('界面标题'):].strip()
                    if value and self.title is None:  # an explicit --title wins
                        self.title = value
                else:
                    self.whitelist.add(line)
        self.outputs = []
        self.show_all_outputs = False
        self.runtime_outputs = []
        of = folder / OUTPUTS
        if of.exists():
            text = of.read_text(encoding='utf-8-sig')
            if OUTPUT_USER in text:
                text = text.split(OUTPUT_USER, 1)[1]
                if OUTPUT_BEGIN in text:
                    text = text.split(OUTPUT_BEGIN, 1)[0]
                lines = text.splitlines()
            else:
                # Migrate the original comment-only format and preserve its active lines.
                lines = [line for line in text.splitlines()
                         if line.strip() and not line.strip().startswith('#')]
            seen = set()
            for line in lines:
                line = line.strip()
                if not line or line.startswith('#'):
                    continue
                if line == '显示全部输出':
                    self.show_all_outputs = True
                    continue
                if '=' in line:
                    binding, _, label = line.partition('=')
                else:
                    # Space form 组件名.属性名 显示标签: component/attribute
                    # names never contain whitespace, so the rest is the label.
                    pieces = line.split(None, 1)
                    binding = pieces[0]
                    label = pieces[1] if len(pieces) > 1 else ''
                parts = binding.strip().split('.', 1)
                if len(parts) != 2 or not parts[0].strip() or not parts[1].strip():
                    raise ValueError(OUTPUTS + ': 每行需为 组件名.属性名=显示标签、组件名.属性名 显示标签 或 显示全部输出: ' + line)
                key = parts[0].strip() + '.' + parts[1].strip()
                if key in seen:
                    raise ValueError(OUTPUTS + ': 重复输出属性: ' + key)
                seen.add(key)
                self.outputs.append((parts[0].strip(), parts[1].strip(), label.strip() or parts[1].strip()))

    def load(self, filename):
        if filename not in self.trees:
            data = (self.folder / filename).read_bytes()
            self.original[filename] = data
            self.trees[filename] = ET.fromstring(data)
        return self.trees[filename]

    def need(self, filename, name):
        node = find(self.load(filename), name)
        if node is None:
            raise ValueError('%s：缺少必需的容器控件 %s' % (filename, name))
        return node

    def upsert(self, filename, parent, name, cls='QWidget', text=None):
        root = self.load(filename)
        self.desired.setdefault(filename, set()).add(name)
        node = find(root, name)
        if node is not None:
            return node
        node = widget(cls, name, text)
        if parent.tag == 'layout':
            if parent.get('class') in ('QGridLayout', 'QFormLayout'):
                rows = [int(i.get('row', '0')) for i in parent.findall('item')]
                item = ET.SubElement(parent, 'item', row=str(max(rows, default=-1) + 1), column='0', colspan='2')
            else:
                item = ET.SubElement(parent, 'item')
            item.append(node)
        else:
            parent.append(node)
        return node

    def layout(self, parent, name, cls='QVBoxLayout'):
        # After scroll wrapping, generated content lives in the scroll body;
        # keep targeting it so repeated syncs stay idempotent.
        body = find(parent, 'sync_content_' + parent.get('name', ''))
        if body is not None:
            parent = body
        layout = parent.find('layout')
        if layout is None:
            # Absolute-positioned native panels must not sit underneath newly
            # generated layout items; auto_ widgets are adopted by the caller.
            children = [child for child in parent.findall('widget')
                        if not child.get('name', '').startswith('auto_')]
            layout = ET.SubElement(parent, 'layout', {'class': cls, 'name': name})
            if children:
                canvas = widget('QWidget', 'sync_fixed_' + parent.get('name'))
                width, height = 0, 0
                for child in children:
                    rect = child.find("property[@name='geometry']/rect")
                    if rect is not None:
                        width = max(width, int(rect.findtext('x', '0')) + int(rect.findtext('width', '0')))
                        height = max(height, int(rect.findtext('y', '0')) + int(rect.findtext('height', '0')))
                    parent.remove(child)
                    canvas.append(child)
                set_minimum_size(canvas, width, height)
                ET.SubElement(layout, 'item').append(canvas)
        return layout

    def bound(self, parent, binding):
        return next((n for n in parent.iter('widget')
                     if prop(n, 'whatsThis') == binding), None)

    def mark(self, filename, node):
        self.desired.setdefault(filename, set()).add(node.get('name'))
        root = self.load(filename)
        parents = {c: p for p in root.iter() for c in p}
        ancestor = parents.get(node)
        while ancestor is not None:
            if ancestor.tag == 'widget' and ancestor.get('name', '').startswith('auto_'):
                self.desired[filename].add(ancestor.get('name'))
            ancestor = parents.get(ancestor)
        label = find(root, node.get('name', '') + '_label')
        if label is not None:
            self.desired[filename].add(label.get('name'))

    def preserve_button(self, filename, parent, kind, binding, text, index, status=None):
        node = next((n for n in parent.iter('widget')
                     if prop(n, 'whatsThis') == binding
                     and (status is None or prop(n, 'statusTip') == status)), None)
        if node is not None:
            self.mark(filename, node)
            return node
        # preserve never creates layouts; keep the pre-repair behavior.
        key = uid(kind, binding + ('/' + status if status is not None else ''))
        layout = parent.find('layout')
        if layout is not None:
            node = find(self.load(filename), key)
            if node is not None:
                self.mark(filename, node)
                return node
            node = self.upsert(filename, layout, key, 'QPushButton', text)
        else:
            node = find(self.load(filename), key)
            if node is None:
                node = self.upsert(filename, parent, key, 'QPushButton', text)
                self.place_direct(parent, node, 150, 32)
            else:
                self.mark(filename, node)
                return node
        put(node, 'whatsThis', binding)
        set_font(node, 10)
        set_minimum_size(node, 130, 32)
        return node

    def place_direct(self, parent, node, width, height):
        bottom = 0
        for sibling in parent.findall('widget'):
            if sibling is node:
                continue
            rect = sibling.find("property[@name='geometry']/rect")
            if rect is not None:
                y = int(rect.findtext('y', '0'))
                h = int(rect.findtext('height', str(height)))
                bottom = max(bottom, y + h)
        put(node, 'geometry', '', 'rect')
        geometry = node.find("property[@name='geometry']/rect")
        ET.SubElement(geometry, 'x').text = '8'
        ET.SubElement(geometry, 'y').text = str(bottom + 8)
        ET.SubElement(geometry, 'width').text = str(width)
        ET.SubElement(geometry, 'height').text = str(height)

    def preserve_value(self, filename, parent, kind, binding, text, index):
        node = self.bound(parent, binding)
        if node is not None:
            self.mark(filename, node)
            return node
        # preserve keeps the pre-repair placement: absolute, like the vendor form.
        node = self.upsert(filename, parent, uid(kind, binding), 'QLineEdit', text)
        self.place_direct(parent, node, 220, 30)
        put(node, 'whatsThis', binding)
        put(node, 'readOnly', 'true', 'bool')
        put(node, 'enabled', 'false', 'bool')
        set_font(node, 10)
        return node

    def pair_row(self, form, label, field):
        li = next((i for i in form.findall('item') if label in list(i)), None)
        fi = next((i for i in form.findall('item') if field in list(i)), None)
        if li is not None and fi is not None:
            row = li.get('row', '0')
            li.attrib = {'row': row, 'column': '0'}
            fi.attrib = {'row': row, 'column': '1'}

    def readable_layout(self, form):
        put(form, 'horizontalSpacing', 12, 'number')
        put(form, 'verticalSpacing', 8, 'number')
        put(form, 'fieldGrowthPolicy', 'QFormLayout::AllNonFixedFieldsGrow', 'enum')
        put(form, 'rowWrapPolicy', 'QFormLayout::WrapLongRows', 'enum')
        put(form, 'formAlignment', 'Qt::AlignLeft|Qt::AlignTop', 'set')

    def scroll_container(self, parent):
        """Keep native names/bindings and make overflowing layout content reachable."""
        name = parent.get('name')
        body = find(parent, 'sync_content_' + name)
        if body is not None:
            self.transparent_scroll(find(parent, 'sync_scroll_' + name), body)
            return
        layout = parent.find('layout')
        if layout is None:
            return
        parent.remove(layout)
        outer = ET.SubElement(parent, 'layout', {'class': 'QVBoxLayout', 'name': 'sync_outer_' + name})
        for margin in ('leftMargin', 'rightMargin', 'topMargin', 'bottomMargin'):
            put(outer, margin, 0, 'number')
        scroll = widget('QScrollArea', 'sync_scroll_' + name)
        put(scroll, 'widgetResizable', 'true', 'bool')
        put(scroll, 'frameShape', 'QFrame::NoFrame', 'enum')
        ET.SubElement(outer, 'item').append(scroll)
        body = widget('QWidget', 'sync_content_' + name)
        scroll.append(body)
        body.append(layout)
        self.transparent_scroll(scroll, body)
        put(layout, 'sizeConstraint', 'QLayout::SetMinAndMaxSize', 'enum')

    def transparent_scroll(self, scroll, body):
        # QScrollArea.setWidget enables autoFillBackground on its contents.
        # A transparent stylesheet also suppresses that fill after QUiLoader
        # attaches the widget, allowing the original f_ panel color to show.
        selector = 'QScrollArea#' + scroll.get('name')
        put(scroll, 'styleSheet', '''
{s} {{ background: transparent; border: none; }}
{s} QScrollBar:vertical {{ background: transparent; width: 12px; margin: 0px; }}
{s} QScrollBar:horizontal {{ background: transparent; height: 12px; margin: 0px; }}
{s} QScrollBar::handle:vertical {{ background: rgba(40,40,24,130); min-height: 24px; border-radius: 4px; margin: 2px; }}
{s} QScrollBar::handle:horizontal {{ background: rgba(40,40,24,130); min-width: 24px; border-radius: 4px; margin: 2px; }}
{s} QScrollBar::add-line, {s} QScrollBar::sub-line {{ width: 0px; height: 0px; }}
{s} QScrollBar::add-page, {s} QScrollBar::sub-page {{ background: transparent; }}
'''.format(s=selector))
        put(body, 'styleSheet', 'QWidget#%s { background: transparent; }' % body.get('name'))
        put(body, 'autoFillBackground', 'false', 'bool')

    def fit_inspector_skin(self, toolbar):
        style = prop(toolbar, 'styleSheet')
        marker = '/* sync: scalable inspector skin */'
        if marker in style or not all(image in style for image in ('inspector_up.png', 'inspector_down.png')):
            return
        # The vendor artwork is 138x25. Background images do not scale with a
        # layout-managed button. Nine-slice borders preserve the camera/edges
        # and stretch the middle, with the caption inside the painted tab.
        put(toolbar, 'styleSheet', style + '''
/* sync: scalable inspector skin */
QPushButton {
    background-image: none;
    border-style: solid;
    border-width: 0px 14px 0px 34px;
    border-image: url(inspector_up.png) 0 14 0 34 stretch stretch;
    padding: 4px 8px 4px 4px;
}
QPushButton:checked {
    background-image: none;
    border-image: url(inspector_down.png) 0 14 0 34 stretch stretch;
}
''')

    def finish_layouts(self):
        for filename, root in self.trees.items():
            # Compact only generated forms; native parameter pages stay intact.
            for form in root.iter('layout'):
                if form.get('class') != 'QFormLayout' or not form.get('name', '').startswith('auto_'):
                    continue
                for field in list(form.iter('widget')):
                    label = find(root, field.get('name', '') + '_label')
                    if label is not None:
                        self.pair_row(form, label, field)
                rows = sorted({int(i.get('row', '0')) for i in form.findall('item')})
                for item in form.findall('item'):
                    item.set('row', str(rows.index(int(item.get('row', '0')))))
                self.readable_layout(form)
            containers = ('f_InpectorToolBar', 'f_ImgObjToolBar', 'f_runInfoFrame') if filename == 'f_mainFrame.ui' else ('f_buttonGroupFrame',)
            for name in containers:
                parent = find(root, name)
                if parent is None or not any(w.get('name', '').startswith('auto_') for w in parent.iter('widget')):
                    continue
                layout = self.layout(parent, 'sync_layout_' + name)
                # Older preserve versions placed generated buttons directly in
                # the container. Adopt them before wrapping the layout.
                for child in list(parent.findall('widget')):
                    if child.get('name', '').startswith('auto_'):
                        parent.remove(child)
                        if layout.get('class') == 'QGridLayout':
                            row = max((int(i.get('row', '0')) for i in layout.findall('item')), default=-1) + 1
                            ET.SubElement(layout, 'item', row=str(row), column='0').append(child)
                        else:
                            ET.SubElement(layout, 'item').append(child)
                items = layout.findall('item')
                if items and all(i.find('widget') is not None and i.find('widget').get('name', '').startswith('auto_') for i in items):
                    if layout.get('class') == 'QGridLayout':
                        columns = 4 if name == 'f_InpectorToolBar' else 1
                        for index, item in enumerate(items):
                            item.attrib = {'row': str(index // columns), 'column': str(index % columns)}
                    for item in items:
                        button = item.find('widget')
                        if button.get('class') == 'QPushButton':
                            set_minimum_size(button, 0, 34)
                    put(layout, 'spacing', 6, 'number')
                    if name == 'f_InpectorToolBar':
                        set_minimum_size(parent, 0, 48)
                        put(parent, 'maximumSize', '', 'size')
                        size = parent.find("property[@name='maximumSize']/size")
                        ET.SubElement(size, 'width').text = '16777215'
                        ET.SubElement(size, 'height').text = '136'
                self.scroll_container(parent)
                if name == 'f_InpectorToolBar':
                    self.fit_inspector_skin(parent)
        self.fit_device_shell()

    def fit_device_shell(self):
        """Upgrade the shipped absolute-positioned shell, retaining its pages."""
        root = self.load('f_deviceParaDlg.ui')
        dialog = root.find('widget')
        expected = {'titleFrame', 'f_buttonGroupFrame', 'f_devParaStackedWidget'}
        if dialog.find('layout') is not None or {w.get('name') for w in dialog.findall('widget')} != expected:
            return
        group = find(root, 'f_buttonGroupFrame')
        buttons = [w for w in group.iter('widget') if w.get('class') == 'QPushButton']
        if not buttons or any(not w.get('name', '').startswith('auto_') for w in buttons):
            return
        title = find(root, 'titleFrame')
        header_names = ('f_editCheckBox', 'windowTitle', 'exitButton')
        if {w.get('name') for w in title.findall('widget')} != set(header_names):
            return
        shell = ET.SubElement(dialog, 'layout', {'class': 'QGridLayout', 'name': 'sync_device_shell', 'columnstretch': '0,1', 'rowstretch': '0,1'})
        for margin in ('leftMargin', 'rightMargin', 'topMargin', 'bottomMargin'):
            put(shell, margin, 0, 'number')
        put(shell, 'spacing', 0, 'number')
        for name, row, column, span in (('titleFrame', 0, 0, 2), ('f_buttonGroupFrame', 1, 0, 1), ('f_devParaStackedWidget', 1, 1, 1)):
            node = find(root, name)
            dialog.remove(node)
            ET.SubElement(shell, 'item', row=str(row), column=str(column), colspan=str(span)).append(node)
        set_minimum_size(group, 230, 0)
        put(group, 'maximumSize', '', 'size')
        size = group.find("property[@name='maximumSize']/size")
        ET.SubElement(size, 'width').text = '280'
        ET.SubElement(size, 'height').text = '16777215'
        header = ET.SubElement(title, 'layout', {'class': 'QHBoxLayout', 'name': 'sync_device_header', 'stretch': '0,1,0'})
        for name in header_names:
            node = find(title, name)
            title.remove(node)
            ET.SubElement(header, 'item').append(node)
        put(find(root, 'windowTitle'), 'wordWrap', 'true', 'bool')

    def readable_grid(self, layout):
        put(layout, 'horizontalSpacing', 8, 'number')
        put(layout, 'verticalSpacing', 8, 'number')
        put(layout, 'leftMargin', 6, 'number')
        put(layout, 'rightMargin', 6, 'number')
        put(layout, 'topMargin', 6, 'number')
        put(layout, 'bottomMargin', 6, 'number')

    def fit_standard_view(self, filename, canvas):
        info = {'mode': self.layout_mode, 'sources': []}
        if self.preserve_layout:
            self.image_layout = info
            return
        # 单次构建内按源路径缓存：多相机指向同一图库时只枚举/排序一次（C34）
        size_cache = {}
        for rec in canvas:
            if rec['factory'] != '虚拟相机设备':
                continue
            source_value = rec['attrs'].get('图像文件夹路径', '')
            if source_value not in size_cache:
                image = first_camera_image(source_value)
                size_cache[source_value] = (image, image_size(image) if image is not None else None)
            image, size = size_cache[source_value]
            if size is None or not size[0] or not size[1]:
                continue
            info['sources'].append({'component': rec['name'], 'source': source_value,
                                    'image': image.name, 'width': size[0], 'height': size[1]})
        if not info['sources']:
            info['reason'] = '未找到虚拟相机图像目录中的 BMP/PNG/JPG/JPEG'
            self.image_layout = info
            return
        first = info['sources'][0]
        aspect = first['width'] / float(first['height'])
        view = self.need(filename, 'f_viewframe')
        rect = view.find("property[@name='geometry']/rect")
        if rect is None:
            info['reason'] = 'f_viewframe 没有固定 geometry'
            self.image_layout = info
            return
        max_width = int(rect.findtext('width', '0'))
        max_height = int(rect.findtext('height', '0'))
        width, height = fit_aspect(max_width, max_height, aspect)
        rect.find('width').text = str(width)
        rect.find('height').text = str(height)
        info.update({'aspect': aspect, 'view_width': width, 'view_height': height})
        capacity = int(prop(view, 'statusTip', '1') or '1')
        side = {1: 1, 4: 2, 9: 3, 16: 4, 25: 5}.get(capacity, 1)
        grid = find(self.load(filename), 'auto_inspector_layout')
        if grid is not None:
            cell = min(width / float(side), height / float(side))
            spacing = max(4, min(12, round(cell * 0.035)))
            put(grid, 'horizontalSpacing', spacing, 'number')
            put(grid, 'verticalSpacing', spacing, 'number')
            info['grid_spacing'] = spacing
        self.image_layout = info

    def preserve_inspectors(self, filename, toolbar, inspectors):
        for index, rec in enumerate(inspectors):
            node = self.preserve_button(filename, toolbar, 'inspector', rec['name'], rec['name'], index)
            if node.get('name', '').startswith('auto_'):
                put(node, 'checkable', 'true', 'bool')
                put(node, 'statusTip', index)

    def prepare_tool_page(self, factory, instances):
        """Ensure the factory's .ui page exists in memory and fill generic pages.

        Shared by the preserve and standard tool branches: unsafe-name check,
        in-memory creation of a missing page, generic-page classification and
        generation of the attributes common to every instance of the factory.
        """
        page_name = factory + '.ui'
        if Path(page_name).name != page_name or any(c in factory for c in ('/', '\\', ':')):
            raise ValueError('工厂名不能用作文件名（含路径分隔符）：' + factory)
        if not (self.folder / page_name).exists():
            self.original[page_name] = None
            root = ET.Element('ui', version='4.0')
            ET.SubElement(root, 'class').text = 'AutoToolPage'
            root.append(widget('QWidget', 'auto_tool_page'))
            self.trees[page_name] = root
            self.desired.setdefault(page_name, set()).add('auto_tool_page')
        page_root = self.load(page_name)
        # Generic pages carry auto_ widgets; classify even without prior state.
        if any((n.get('name') or '').startswith('auto_') for n in page_root.iter('widget')):
            self.generic.add(page_name)
        if page_name in self.generic:
            page = page_root.find('widget')
            if page is None:
                raise ValueError(page_name + '：页面缺少根控件')
            self.desired.setdefault(page_name, set()).add(page.get('name'))
            common = {k: v for k, v in instances[0]['attrs'].items()
                      if all(k in other['attrs'] for other in instances)}
            # C 脚本在 main() 里注册的属性不在工程 XML 中，但运行时可以绑定；
            # 不合并进来，换了脚本之后通用页会一直停留在旧字段（B3）。
            for attr in sorted(self.runtime_attrs_of(instances)):
                common.setdefault(attr, '')
            self.fields(page_name, page, common, '', factory)
        return page_root

    def runtime_attrs_of(self, instances):
        """该工厂实例对应的运行时属性（C 脚本声明 / 原生页绑定，均不在 XML 里）。"""
        names = {i['name'] for i in instances}
        return {attr for comp, attr in self.runtime_outputs if comp in names}

    def preserve_tools(self, filename, toolbar, tools):
        for index, (factory, instances) in enumerate(tools.items()):
            self.prepare_tool_page(factory, instances)
            node = self.preserve_button(filename, toolbar, 'tool', factory, factory, index)
            if node.get('name', '').startswith('auto_'):
                put(node, 'toolTip', factory)
                put(node, 'checkable', 'true', 'bool')

    def preserve_summaries(self, filename, runinfo, summaries):
        for rec in summaries:
            name = rec['name']
            for index, attr in enumerate(('检测总数', '不合格数', '当前用时')):
                self.preserve_value(filename, runinfo, 'result', name + '.' + attr, attr, index)

    def preserve_devices(self, filename, stack, button_group, canvas):
        for index, rec in enumerate(canvas):
            name = rec['name']
            button = self.bound(button_group, name)
            old_page = prop(button, 'statusTip') if button is not None else ''
            button = self.preserve_button(filename, button_group, 'device_button', name, name, index)
            if button.get('name', '').startswith('auto_'):
                put(button, 'statusTip', uid('device_page', name))
                put(button, 'whatsThis', '')
            page = find(stack, old_page) if old_page else None
            if page is None:
                page = find(stack, uid('device_page', name))
            if page is None:
                page = self.upsert(filename, stack, uid('device_page', name))
                put(page, 'whatsThis', 'misc')
            if page.get('name', '').startswith('auto_'):
                self.mark(filename, page)
                self.fields(filename, page, rec['attrs'], name, rec.get('factory', ''))

    def retire_legacy(self):
        f = 'f_mainFrame.ui'
        root = self.load(f)
        for name in ('pushButton_11', 'framePlot_5', 'lcdNumber', 'lcdNumber_2', 'lcdNumber_3',
                     'label_9', 'label_10', 'label_11'):
            node = find(root, name)
            if node is not None:
                remove(root, node)
        # Remove the old summary form rows, retaining the current-recipe row.
        form = find(root, 'formLayout_2')
        if form is not None:
            for item in list(form.findall('item')):
                if int(item.get('row', '0')) > 0:
                    form.remove(item)
        for container in ('f_InpectorToolBar', 'f_ImgObjToolBar'):
            for n in list(self.need(f, container).iter('widget')):
                if (n.get('class') == 'QPushButton'
                        and not n.get('name', '').startswith(('f_', 'auto_'))):
                    remove(root, n)
        # Older vendor main frames do not contain the template-only branding
        # widgets; retain those layouts instead of making them mandatory.
        title_button = find(root, 'pushButton_2')
        if title_button is not None:
            put(title_button, 'text', 'MVP')
        title_label = find(root, 'label_13')
        if title_label is not None:
            put(title_label, 'text', '视觉检测')
            put(title_label, 'font', '', 'font')
            font = title_label.find("property[@name='font']/font")
            ET.SubElement(font, 'family').text = '微软雅黑'
            ET.SubElement(font, 'pointsize').text = '18'
        f = 'f_deviceParaDlg.ui'
        root = self.load(f)
        stack = self.need(f, 'f_devParaStackedWidget')
        for page in list(stack.findall('widget')):
            if not page.get('name', '').startswith('f_'):
                stack.remove(page)
        group = self.need(f, 'f_buttonGroupFrame')
        for node in list(group.findall('widget')):
            if not node.get('name', '').startswith('f_'):
                group.remove(node)
        put(stack, 'currentIndex', 0, 'number')
        f = 'f_StatRecordDlg.ui'
        root = self.load(f)
        group = self.need(f, 'f_buttonGroupFrame')
        for node in list(group.findall('widget')):
            if not node.get('name', '').startswith('f_'):
                group.remove(node)
        # A leftover demo binding on the login identity selector is unrelated to login.
        put(self.need('f_uiUserManagement.ui', 'f_LoginIdentity'), 'whatsThis', '')

    def enum_source(self, factory):
        """Authoritative option lists harvested from a factory's native page.

        The manual (3.3 注2) requires combo items to match the project's values;
        the only machine-readable source is the vendor page shipped for that
        factory, so options are never invented.  Pages this tool generated
        (auto_ widgets) are ignored to avoid feeding our own output back in.
        """
        if not factory:
            return {}
        if factory in self.enums:
            return self.enums[factory]
        options = {}
        name = factory + '.ui'
        page = self.folder / name
        if page.name == name and page.exists():
            try:
                root = ET.fromstring(page.read_bytes())
            except ET.ParseError:
                root = None
            if root is not None and not any((w.get('name') or '').startswith('auto_')
                                            for w in root.iter('widget')):
                for node in root.iter('widget'):
                    if node.get('class') != 'QComboBox':
                        continue
                    attr = prop(node, 'whatsThis')
                    items = [item for item in combo_items(node) if item]
                    if attr and items and attr not in options:
                        options[attr] = items
        self.enums[factory] = options
        return options

    def fields(self, filename, page, attrs, component='', factory=''):
        key = page.get('name')
        scroll = self.upsert(filename, self.layout(page, key + '_layout'), key + '_scroll', 'QScrollArea')
        put(scroll, 'widgetResizable', 'true', 'bool')
        body = self.upsert(filename, scroll, key + '_body')
        form = self.layout(body, key + '_form', 'QFormLayout')
        self.readable_layout(form)
        for attr, value in scalar_fields(attrs):
            rowkey = uid('field', key + '/' + attr)
            self.desired.setdefault(filename, set()).add(rowkey)
            label = self.upsert(filename, form, rowkey + '_label', 'QLabel', attr)
            set_font(label, 10)
            editable, boolean = editable_state(attr, value, self.whitelist, component, self.default_readonly)
            # A combo replaces the free-text box only when the customer may edit
            # the attribute and the vendor page supplies verified options.
            options = None if boolean or not editable else enum_options(
                self.enum_source(factory), attr, value)
            if boolean:
                desired_cls = 'QCheckBox'
            elif options:
                desired_cls = 'QComboBox'
                entry = (component or filename) + '.' + attr
                if entry not in self.enum_choices:
                    self.enum_choices.append(entry)
            else:
                desired_cls = 'QLineEdit'
            field = find(self.load(filename), rowkey)
            if field is not None and field.get('class') != desired_cls:
                # Editability rules changed; replace the widget keeping its form slot.
                parents = {c: p for p in self.load(filename).iter() for c in p}
                holder = parents.get(field)
                if holder is not None:
                    idx = list(holder).index(field)
                    holder.remove(field)
                    field = widget(desired_cls, rowkey)
                    holder.insert(idx, field)
                else:
                    field = None
            if field is None:
                field = self.upsert(filename, form, rowkey, desired_cls)
            put(field, 'whatsThis', (component + '.' if component else '') + attr)
            set_font(field, 10)
            set_minimum_size(field, 240 if not boolean else 220, 30)
            # Serialized XML contains neither full type nor write-permission metadata.
            # Generic pages expose safe scalars; native factory pages keep their controls.
            if boolean:
                put(field, 'enabled', 'true' if editable else 'false', 'bool')
                if not editable:
                    put(field, 'toolTip', '默认只读模式；加入可编辑参数.txt 白名单后可勾选。')
                # A checkbox takes no text input, so no touch-screen cursor.
                unset(field, 'cursor')
                unset(field, 'statusTip')
            elif desired_cls == 'QComboBox':
                # Items come from the vendor page, so customer input cannot
                # produce a value the platform would reject.
                set_combo(field, options, value)
                put(field, 'enabled', 'true', 'bool')
                unset(field, 'readOnly')
                # A combo opens its own popup; the keypad conventions do not apply.
                unset(field, 'cursor')
                unset(field, 'statusTip')
                put(field, 'toolTip', '工程参数：从下拉列表选择，取值与 MVPlatform 一致')
            else:
                # Vendor convention marks display-only fields with enabled=false
                # (e.g. 当前牌号); readOnly alone may not be honored by the platform.
                put(field, 'enabled', 'true' if editable else 'false', 'bool')
                put(field, 'readOnly', 'false' if editable else 'true', 'bool')
                put(field, 'toolTip', '工程参数，可修改并回写工程' if editable
                    else ('默认只读模式；加入可编辑参数.txt 白名单后可编辑。' if self.default_readonly
                          else '自动属性预览；完整编辑请使用平台原生属性页。'))
                # Touch screens follow the vendor convention (手册 3.3 注4):
                # PointingHand + empty statusTip pops the numeric keypad, while
                # PointingHand + statusTip=f_InputNameDlg.ui pops the name keyboard.
                if editable and self.touch_input:
                    put(field, 'cursor', 'PointingHandCursor', 'cursorShape')
                    if NUMERIC_RE.match(value.strip()):
                        unset(field, 'statusTip')
                    else:
                        put(field, 'statusTip', 'f_InputNameDlg.ui')
                else:
                    # Desktop default: type inline; clear a previous touch setting.
                    unset(field, 'cursor')
                    unset(field, 'statusTip')
            # Only new rows have colspan=2; turn their pair into one form row.
            li = next((i for i in form.findall('item') if label in list(i)), None)
            fi = next((i for i in form.findall('item') if field in list(i)), None)
            if li is not None and fi is not None and li.get('colspan') == '2':
                row = li.get('row')
                li.attrib = {'row': row, 'column': '0'}
                fi.attrib = {'row': row, 'column': '1'}

    def build(self, project):
        canvas, inspectors, summaries, tools, records = parse_project(project)
        if len(inspectors) > 25:
            raise ValueError('模板最多支持 25 个图像检测器窗口，当前工程超出')
        # 通用页的字段要合并 C 脚本声明，因此必须先发现运行时属性再生成页面。
        self.discover_runtime_outputs(tools, records)
        if self.layout_mode == 'standard' and (not self.previous or
                                               self.previous.get('layout_mode') == 'preserve'):
            self.retire_legacy()
        f = 'f_mainFrame.ui'
        if not self.preserve_layout and self.previous.get('schema_version', 0) < 1:
            holder = find(self.load(f), 'stackedWidget_2')
            if holder is not None:
                height = holder.find("property[@name='maximumSize']/size/height")
                if height is not None:
                    height.text = '16777215'
                put(holder, 'currentIndex', 0, 'number')
        toolbar = self.need(f, 'f_InpectorToolBar')
        if self.preserve_layout:
            self.preserve_inspectors(f, toolbar, inspectors)
        else:
            layout = self.layout(toolbar, 'auto_inspector_layout', 'QGridLayout')
            self.readable_grid(layout)
            # Standard mode uses a wrapping grid with readable touch targets.
            if self.previous.get('layout_mode') != 'standard':
                layout.set('class', 'QGridLayout')
                for item in list(layout.findall('item')):
                    if item.find('spacer') is not None:
                        layout.remove(item)
                size = toolbar.find("property[@name='maximumSize']/size/height")
                if size is not None:
                    size.text = '16777215'
            slots = set()
            for index, rec in enumerate(inspectors):
                name = rec['name']
                node = self.upsert(f, layout, uid('inspector', name), 'QPushButton', name)
                put(node, 'whatsThis', name)
                put(node, 'checkable', 'true', 'bool')
                set_font(node, 10)
                set_minimum_size(node, 130, 34)
                old = prop(node, 'statusTip')
                slot = int(old) if old.isdigit() and int(old) < 25 and int(old) not in slots else next(i for i in range(25) if i not in slots)
                slots.add(slot)
                put(node, 'statusTip', slot)
                item = next((i for i in layout.findall('item') if node in list(i)), None)
                if item is not None and item.get('colspan') == '2':
                    item.attrib = {'row': str(index // 4), 'column': str(index % 4)}
            capacity = next(n for n in (1, 4, 9, 16, 25) if n > max(slots, default=-1))
            put(self.need(f, 'f_viewframe'), 'statusTip', capacity)
        self.fit_standard_view(f, canvas)
        toolparent = self.need(f, 'f_ImgObjToolBar')
        if self.preserve_layout:
            self.preserve_tools(f, toolparent, tools)
        else:
            toollayout = self.layout(toolparent, 'auto_tool_layout', 'QGridLayout')
            self.readable_grid(toollayout)
            for index, (factory, instances) in enumerate(tools.items()):
                self.prepare_tool_page(factory, instances)
                button = self.upsert(f, toollayout, uid('tool', factory), 'QPushButton', factory)
                put(button, 'whatsThis', factory)
                put(button, 'toolTip', factory)
                put(button, 'checkable', 'true', 'bool')
                set_font(button, 10)
                set_minimum_size(button, 150, 34)
                item = next((i for i in toollayout.findall('item') if button in list(i)), None)
                if item is not None and item.get('colspan') == '2':
                    item.attrib = {'row': str(index), 'column': '0', 'colspan': '1'}
        runinfo = self.need(f, 'f_runInfoFrame')
        if self.preserve_layout:
            self.preserve_summaries(f, runinfo, summaries)
        else:
            runlayout = self.layout(runinfo, 'auto_run_layout')
            for rec in summaries:
                name = rec['name']
                card = self.upsert(f, runlayout, uid('summary', name), 'QGroupBox')
                if not prop(card, 'title'):
                    put(card, 'title', name)
                set_font(card, 10, bold=True)
                form = self.layout(card, uid('summary_form', name), 'QFormLayout')
                self.readable_layout(form)
                for label, attr in (('检测总数', '检测总数'), ('不合格数', '不合格数'), ('当前用时', '当前用时')):
                    key = uid('result', name + '/' + attr)
                    label_node = self.upsert(f, form, key + '_label', 'QLabel', label)
                    value_node = self.upsert(f, form, key, 'QLineEdit')
                    set_font(label_node, 10)
                    set_font(value_node, 10)
                    set_minimum_size(value_node, 160, 30)
                    put(value_node, 'whatsThis', name + '.' + attr)
                    put(value_node, 'readOnly', 'true', 'bool')
                    put(value_node, 'enabled', 'false', 'bool')
                    self.pair_row(form, label_node, value_node)
        self.discover_runtime_outputs(tools, records)
        enabled = list(self.outputs)
        enabled_keys = {comp + '.' + attr for comp, attr, _ in enabled}
        if self.show_all_outputs:
            for comp, attr in self.runtime_outputs:
                if comp + '.' + attr not in enabled_keys:
                    enabled.append((comp, attr, attr))
        if enabled:
            # Runtime outputs are not part of the project XML; customers list them
            # in 输出显示.txt and QApp resolves the bindings live via whatsThis.
            if self.preserve_layout:
                for index, (comp, attr, label) in enumerate(enabled):
                    binding = comp + '.' + attr
                    want = uid('output', comp + '/' + attr)
                    # Look up by the deterministic objectName first: a summary
                    # card may share the same whatsThis binding, and bound()
                    # would return that card instead of this output row.
                    val = find(self.load(f), want)
                    if val is not None:
                        self.mark(f, val)
                    else:
                        val = self.preserve_value(f, runinfo, 'output', binding, label, index)
                    if val.get('name') != want:
                        # Collision with a summary card: that card already shows
                        # the value, so leave it (caption included) untouched.
                        continue
                    put(val, 'whatsThis', binding)
                    put(val, 'toolTip', '运行输出，只读显示')
                    # A rename in 输出显示.txt must reach the visible caption:
                    # the label widget when the row came from a standard run,
                    # otherwise the value box's initial text.
                    caption = find(self.load(f), want + '_label')
                    put(caption if caption is not None else val, 'text', label)
            else:
                group = self.upsert(f, runlayout, uid('output_group', ''), 'QGroupBox')
                if not prop(group, 'title'):
                    put(group, 'title', '输出显示')
                set_font(group, 10, bold=True)
                outform = self.layout(group, uid('output_form', ''), 'QFormLayout')
                self.readable_layout(outform)
                for comp, attr, label in enabled:
                    key = uid('output', comp + '/' + attr)
                    label_node = self.upsert(f, outform, key + '_label', 'QLabel', label)
                    # The label text comes from 输出显示.txt; a later rename wins
                    # over whatever text the widget was first created with.
                    put(label_node, 'text', label)
                    val = self.upsert(f, outform, key, 'QLineEdit')
                    set_font(label_node, 10)
                    set_font(val, 10)
                    set_minimum_size(val, 160, 30)
                    put(val, 'whatsThis', comp + '.' + attr)
                    put(val, 'readOnly', 'true', 'bool')
                    put(val, 'enabled', 'false', 'bool')
                    put(val, 'toolTip', '运行输出，只读显示')
                    self.pair_row(outform, label_node, val)
        f = 'f_deviceParaDlg.ui'
        stack = self.need(f, 'f_devParaStackedWidget')
        button_group = self.need(f, 'f_buttonGroupFrame')
        if self.preserve_layout:
            self.preserve_devices(f, stack, button_group, canvas)
        else:
            buttons = self.layout(button_group, 'auto_device_buttons')
            put(buttons, 'spacing', 6, 'number')
            put(buttons, 'leftMargin', 6, 'number')
            put(buttons, 'rightMargin', 6, 'number')
            put(buttons, 'topMargin', 6, 'number')
            put(buttons, 'bottomMargin', 6, 'number')
            for rec in canvas:
                name = rec['name']
                page = self.upsert(f, stack, uid('device_page', name))
                put(page, 'whatsThis', 'misc')
                self.fields(f, page, rec['attrs'], name, rec.get('factory', ''))
                button = self.upsert(f, buttons, uid('device_button', name), 'QPushButton', name)
                put(button, 'toolTip', name)
                put(button, 'statusTip', page.get('name'))
                put(button, 'whatsThis', '')
                put(button, 'checkable', 'true', 'bool')
                set_font(button, 10)
                # Vendor device-dialog buttons carry this permission marker; keep it.
                put(button, 'styleSheet', '/*NormalAdministrator*/')
                set_minimum_size(button, 160, 36)
        f = 'f_StatRecordDlg.ui'
        record_group = self.need(f, 'f_buttonGroupFrame')
        if self.preserve_layout:
            for rec in summaries:
                for mode, label in (('run', '启停统计'), ('shift', '班次统计')):
                    button = self.preserve_button(f, record_group, 'record', rec['name'], rec['name'] + ' ' + label, mode, mode)
                    if button.get('name', '').startswith('auto_'):
                        put(button, 'statusTip', mode)
                        put(button, 'checkable', 'true', 'bool')
        else:
            buttons = self.layout(record_group, 'auto_record_buttons')
            put(buttons, 'spacing', 6, 'number')
            for rec in summaries:
                for mode, label in (('run', '启停统计'), ('shift', '班次统计')):
                    name = rec['name']
                    button = self.upsert(f, buttons, uid('record', name + '/' + mode), 'QPushButton', name + ' ' + label)
                    put(button, 'whatsThis', name)
                    put(button, 'statusTip', mode)
                    put(button, 'checkable', 'true', 'bool')
                    set_font(button, 10)
                    set_minimum_size(button, 150, 34)
        # Remove every auto_ widget not regenerated this run. This makes the
        # sweep independent of ui_sync_state.json, so a copied folder ports cleanly.
        for filename, root in self.trees.items():
            wanted = self.desired.get(filename, set())
            for node in list(root.iter('widget')):
                name = node.get('name') or ''
                if name.startswith('auto_') and name not in wanted:
                    remove(root, node)
        if not self.preserve_layout:
            # Vendor leftovers with no runtime handler; standard mode owns all
            # appearance/cleanup repair, preserve never touches the layout.
            main_frame = self.load('f_mainFrame.ui')
            for name in DEAD_BUTTONS:
                node = find(main_frame, name)
                if node is not None:
                    remove(main_frame, node)
            self.style_title()
        for root in self.trees.values():
            clean_refs(root)
        if not self.preserve_layout:
            # All layout repair (scroll, grid compaction, skins, device shell)
            # belongs to standard mode; preserve never rearranges anything.
            self.finish_layouts()
        self.refresh_whitelist_doc(canvas, tools)
        self.refresh_output_doc(records)
        self.model = self.binding_model(records, tools)
        self.check_whitelist_entries()
        return {'schema_version': 5, 'project': project.name, 'layout_mode': self.layout_mode,
                'image_layout': self.image_layout,
                'inspectors': [r['name'] for r in inspectors],
                'components': [r['name'] for r in canvas],
                'summaries': [r['name'] for r in summaries], 'tool_factories': list(tools),
                'generic_pages': sorted(self.generic),
                'enum_fields': list(self.enum_choices),
                'title': self.title or '视觉检测',
                'outputs': [c + '.' + a for c, a, _ in enabled],
                'runtime_outputs': [c + '.' + a for c, a in self.runtime_outputs],
                'managed': {f: sorted(names) for f, names in self.desired.items()},
                'note': 'Editable: booleans (checkbox), numeric values, path/name-suffixed '
                        'entries and 可编辑参数.txt whitelist items. Other generic fields are '
                        'read-only previews; native tool pages keep their own controls.'}

    def style_title(self):
        """Replace the vendor branding block with the configured title.

        The bkt.png artwork button is no longer added by default; the caption
        below it keeps the customer's own name, wraps inside the ~200 px run
        info panel, and shrinks its point size as the text grows.
        """
        frame = self.load('f_mainFrame.ui')
        icon = find(frame, 'pushButton_2')
        if icon is not None:
            remove(frame, icon)
        label = find(frame, 'label_13')
        if label is None:
            return
        text = self.title or prop(label, 'text') or '视觉检测'
        length = len(text)
        base = 18 if length <= 4 else 15 if length <= 7 else 13 if length <= 10 else 11
        points = base
        for candidate in (base, 13, 11, 10):
            if candidate <= base and wrap_title(text, candidate)[1] <= 3:
                points = candidate  # shrink until it fits three lines at most
                break
        wrapped, lines = wrap_title(text, points)
        put(label, 'text', wrapped)
        put(label, 'wordWrap', 'true', 'bool')
        put(label, 'alignment', 'Qt::AlignCenter', 'set')
        set_font(label, points)
        set_minimum_size(label, 0, 0)
        # Height follows the computed line count so nothing gets clipped.
        put(label, 'maximumSize', '', 'size')
        size = label.find("property[@name='maximumSize']/size")
        ET.SubElement(size, 'width').text = '16777215'
        # Measured 微软雅黑 line height is about 2.8 em at every size.
        ET.SubElement(size, 'height').text = str(int(lines * points * 2.8) + 4)
        bar = find(frame, 'verticalLayout_5')
        if bar is not None:
            # Without the icon the block no longer needs the 10 px gap.
            put(bar, 'spacing', 4, 'number')
            put(bar, 'bottomMargin', 14, 'number')

    def refresh_whitelist_doc(self, canvas, tools):
        """Regenerate 可编辑参数.txt: fixed header + user zone + auto inventory.

        The user zone (between WL_USER and WL_BEGIN) is preserved verbatim so
        hand-written whitelist entries and comments survive every sync.
        """
        wl_path = self.folder / WHITELIST
        try:
            text = wl_path.read_text(encoding='utf-8-sig') if wl_path.exists() else ''
        except (OSError, UnicodeDecodeError):
            return  # never clobber an unreadable user file
        before = text[:text.index(WL_BEGIN)] if WL_BEGIN in text else text
        if WL_USER in before:
            user_lines = before[before.index(WL_USER) + len(WL_USER):].splitlines()
        else:
            # Migrate pre-marker layouts: keep only active (uncommented) lines.
            user_lines = [l.rstrip() for l in before.splitlines()
                          if l.strip() and not l.strip().startswith('#')]
        while user_lines and not user_lines[0].strip():
            user_lines.pop(0)
        while user_lines and not user_lines[-1].strip():
            user_lines.pop()
        if self.title:
            # One canonical line; a --title override replaces whatever was there.
            user_lines = [line for line in user_lines
                          if not line.strip().startswith('界面标题')]
            user_lines.append('界面标题 ' + self.title)
        lines = [WL_HEADER, '', WL_USER] + user_lines + ['', WL_BEGIN]
        for rec in canvas:
            lines.append('# ▶ %s（设备参数页）' % rec['name'])
            for attr, value in scalar_fields(rec['attrs']):
                editable, _ = editable_state(attr, value, self.whitelist, rec['name'], self.default_readonly)
                mark = '默认可编辑' if editable else ('默认只读；写入用户白名单段后可编辑' if self.default_readonly
                                             else '默认只读；把属性名（或 组件名.属性名）写入用户白名单段后可编辑')
                v = value.strip()
                if len(v) > 32:
                    v = v[:32] + '…'
                lines.append('#   %-26s = %-32s 【%s】' % (attr, v, mark))
        for factory, instances in tools.items():
            if factory + '.ui' not in self.generic:
                continue  # native factory pages keep their own controls
            common = {k: v for k, v in instances[0]['attrs'].items()
                      if all(k in other['attrs'] for other in instances)}
            for attr in sorted(self.runtime_attrs_of(instances)):
                common.setdefault(attr, '')
            fields = scalar_fields(common)
            if not fields:
                continue
            lines.append('# ▶ %s（工具属性页，工程内 %d 个实例共用）' % (factory, len(instances)))
            for attr, value in fields:
                editable, _ = editable_state(attr, value, self.whitelist, '', self.default_readonly)
                mark = '默认可编辑' if editable else '默认只读；把属性名写入用户白名单段后可编辑'
                v = value.strip()
                if len(v) > 32:
                    v = v[:32] + '…'
                lines.append('#   %-26s = %-32s 【%s】' % (attr, v, mark))
        lines.append(WL_END)
        data = ('\n'.join(lines) + '\n').encode('utf-8')
        old = wl_path.read_bytes() if wl_path.exists() else None
        if old != data:
            self.pending_txt[WHITELIST] = data

    def discover_runtime_outputs(self, tools, records):
        """Runtime-only attributes: whatsThis bindings on native factory pages
        (config attrs are subtracted) and ADD_ATTR in C script sources."""
        found = []
        seen = set()

        shared_sources = {}
        descriptor_candidates = [
            PACKAGE_ROOT / 'Com_dll' / 'user_def_com.desc',
            self.folder.parent.parent.parent / 'Com_dll' / 'user_def_com.desc',
        ]
        for descriptor in descriptor_candidates:
            if not descriptor.exists():
                continue
            try:
                text = descriptor.read_text(encoding='utf-8-sig')
            except (OSError, UnicodeDecodeError):
                continue
            # user_def_com.desc contains legacy comments with ``--`` and is
            # therefore not always accepted by a strict XML parser.
            for match in re.finditer(
                    r'<([^!/?\s<>]+)\b[^>]*\bsourcefile="([^"]+)"', text):
                shared_sources[match.group(1)] = match.group(2).strip()
            if shared_sources:
                break

        def add(comp, attr):
            key = comp + '.' + attr
            if key not in seen:
                seen.add(key)
                found.append((comp, attr))

        for factory, instances in tools.items():
            page = self.folder / (factory + '.ui')
            if not page.exists():
                continue
            try:
                root = ET.fromstring(page.read_bytes())
            except ET.ParseError:
                continue
            if (factory + '.ui' in self.generic
                    or any((w.get('name') or '').startswith('auto_')
                           for w in root.iter('widget'))):
                continue        # 自动生成的通用页，字段由工程属性 + C 脚本声明决定
            for instance in instances:
                cfg = set(instance['attrs'])
                attrs = []
                for w in root.iter('widget'):
                    # QPushButton binds commands (添加模板/删除模板), not values.
                    if w.get('class') == 'QPushButton':
                        continue
                    wt = w.find("property[@name='whatsThis']/string")
                    name = (wt.text or '').strip() if wt is not None else ''
                    if (name and '@' not in name and '.' not in name
                            and name not in cfg and name not in attrs
                            and name not in SKIP):
                        attrs.append(name)
                for name in attrs:
                    add(instance['name'], name)
        for rec in records.values():
            source = rec['attrs'].get('组件源代码文件', '').strip()
            if not source:
                source = shared_sources.get(rec.get('factory', ''), '')
            if not source:
                continue
            source_path = Path(source)
            candidates = [self.folder.parent / source_path]
            if not source_path.is_absolute():
                package_root = PACKAGE_ROOT
                candidates.extend([
                    package_root / source_path,
                    package_root / 'Com_dll' / source_path,
                ])
            path = next((candidate for candidate in candidates if candidate.exists()), None)
            if path is None:
                continue
            try:
                text = path.read_bytes().decode('gbk', errors='replace')
            except OSError:
                continue
            cfg = set(rec['attrs'])
            for name in c_script_attributes(text):
                name = name.strip()
                if name and name not in cfg and '@' not in name:
                    add(rec['name'], name)
        self.runtime_outputs = found

    def binding_model(self, records, tools):
        """Names a UI binding may legally use, for the post-generation check.

        Three sources: attributes present in the project XML, runtime attributes
        discovered from native pages / C scripts, and the platform attributes
        that exist only while running (检测总数 etc.).
        """
        model = {
            'attrs': {name: set(rec['attrs']) for name, rec in records.items()},
            'factory': {name: rec.get('factory', '') for name, rec in records.items()},
            'runtime': {comp + '.' + attr for comp, attr in self.runtime_outputs},
            'factory_attrs': {},
            'factory_runtime': {},
            'generic': sorted(self.generic),
            'factories': set(tools),
        }
        for factory, instances in tools.items():
            allowed = set()
            for instance in instances:
                allowed |= set(instance['attrs'])
            model['factory_attrs'][factory] = allowed
        for comp, attr in self.runtime_outputs:
            factory = model['factory'].get(comp, '')
            if factory:
                model['factory_runtime'].setdefault(factory, set()).add(attr)
        return model

    def check_whitelist_entries(self):
        """A typo in 组件名.属性名 makes a whitelist entry silently useless."""
        attrs = getattr(self, 'model', {}).get('attrs', {})
        for entry in sorted(self.whitelist):
            if '.' not in entry:
                continue  # bare attribute names intentionally span all components
            comp, _, attr = entry.partition('.')
            if comp not in attrs:
                self.binding_warnings.append(
                    '可编辑参数.txt: 白名单条目 %s 的组件在工程中不存在' % entry)
            elif attr not in attrs[comp]:
                self.binding_warnings.append(
                    '可编辑参数.txt: 白名单条目 %s 的属性在工程中不存在' % entry)

    def refresh_output_doc(self, records):
        """Regenerate 输出显示.txt while preserving its user configuration zone."""
        path = self.folder / OUTPUTS
        try:
            text = path.read_text(encoding='utf-8-sig') if path.exists() else ''
        except (OSError, UnicodeDecodeError):
            return  # never clobber an unreadable user file
        if OUTPUT_USER in text:
            before = text.split(OUTPUT_BEGIN, 1)[0] if OUTPUT_BEGIN in text else text
            if OUTPUT_USER not in before:
                # The section markers were moved by hand; leave the file alone
                # rather than guessing where the user configuration ends.
                return
            user_lines = before.split(OUTPUT_USER, 1)[1].splitlines()
        else:
            # Migrate the original format: comments become the fixed header,
            # while active entries remain user configuration.
            user_lines = [line.rstrip() for line in text.splitlines()
                          if line.strip() and not line.strip().startswith('#')]
        while user_lines and not user_lines[0].strip():
            user_lines.pop(0)
        while user_lines and not user_lines[-1].strip():
            user_lines.pop()

        lines = [OUTPUT_HEADER.rstrip('\n'), '', OUTPUT_USER] + user_lines + ['', OUTPUT_BEGIN]
        for rec in records.values():
            fields = scalar_fields(rec['attrs'])
            if not fields:
                continue
            source = rec.get('factory') or '工程组件'
            lines.append('# ▶ %s（%s）' % (rec['name'], source))
            for attr, value in fields:
                v = value.strip()
                if len(v) > 48:
                    v = v[:48] + '…'
                lines.append('#   %-48s = %-48s' % (rec['name'] + '.' + attr, v))
        if self.runtime_outputs:
            lines.append('# ▶ 运行时输出属性（不在工程 XML 里；来自原生工具页绑定与 C 脚本 ADD_ATTR，仅运行时有值）')
            for comp, attr in self.runtime_outputs:
                lines.append('#   %s.%s' % (comp, attr))
        lines.append(OUTPUT_END)
        data = ('\n'.join(lines) + '\n').encode('utf-8')
        old = path.read_bytes() if path.exists() else None
        if old != data:
            self.pending_txt[OUTPUTS] = data

    def output(self):
        result = dict(getattr(self, 'pending_txt', {}))
        for filename, root in self.trees.items():
            # Do not rewrite files that are semantically unchanged.
            old = self.original.get(filename)
            if old is not None and semantic_bytes(ET.fromstring(old)) == semantic_bytes(root):
                continue
            indent_xml(root)
            data = b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding='utf-8') + b'\n'
            if old is not None and b'\r\n' in old:
                data = data.replace(b'\r\n', b'\n').replace(b'\n', b'\r\n')
            result[filename] = data
        return result


def validate(folder, pending, warnings=None, model=None):
    roots = {}
    files = {p.name for p in folder.glob('*.ui')} | {n for n in pending if n.endswith('.ui')}
    touched = set(pending)
    for name in sorted(files):
        root = ET.fromstring(pending[name] if name in pending else (folder / name).read_bytes())
        roots[name] = root
        names = [w.get('name') for w in root.iter('widget')]
        if len(set(names)) != len(names):
            raise ValueError(name + '：存在重复的控件 objectName')
        for node in root.iter():
            if node.tag in ('zorder', 'tabstop') and node.text not in names:
                raise ValueError(name + '：引用了不存在的控件 ' + str(node.text))
        for node in root.iter():
            refs = []
            if node.tag in ('normaloff', 'normalon', 'pixmap') and node.text:
                refs.append(node.text)
            if node.tag == 'string' and node.text:
                css = re.sub(r'/\*.*?\*/', '', node.text, flags=re.S)
                refs.extend(re.findall(r'url\([\s\"\']*([^\)\"\']+)', css))
            for ref in refs:
                if ref.startswith(':/'):
                    continue
                # Legacy projects can contain stale optional icon references in
                # untouched native pages. Only reject missing resources in UI
                # files that this synchronization is about to write.
                if name in touched and not (folder / ref.strip()).exists():
                    raise ValueError('%s：缺少被引用的图片 %s' % (name, ref))
    main = roots['f_mainFrame.ui']
    for button in find(main, 'f_ImgObjToolBar').iter('widget'):
        factory = prop(button, 'whatsThis')
        if (button.get('class') == 'QPushButton' and factory
                and button.get('name', '').startswith('auto_')
                and factory + '.ui' not in roots):
            raise ValueError('缺少工具属性页：' + factory + '.ui')
    device = roots['f_deviceParaDlg.ui']
    pages = {n.get('name') for n in find(device, 'f_devParaStackedWidget').findall('widget')}
    for button in find(device, 'f_buttonGroupFrame').iter('widget'):
        target = prop(button, 'statusTip')
        if target and target not in pages:
            raise ValueError('缺少设备参数页：' + target)
    contract_check(roots, warnings)
    check_bindings(roots, touched, model, warnings)
    return len(roots)


def check_bindings(roots, touched, model, warnings):
    """Cross-check every whatsThis binding in the files about to be written.

    A typo in 输出显示.txt or 可编辑参数.txt creates a control that is simply
    never refreshed — the platform raises no error — so each binding is resolved
    against the project XML, the discovered runtime attributes, and the
    platform-only attributes.  Results are warnings: an undecodable C-script
    macro could still legitimately supply a name we cannot see.
    """
    if not model or warnings is None:
        return
    attrs = model.get('attrs', {})
    factory_of = model.get('factory', {})
    runtime = model.get('runtime', set())
    generic = set(model.get('generic', []))
    factory_attrs = model.get('factory_attrs', {})
    factory_runtime = model.get('factory_runtime', {})
    reported = set()

    def report(filename, binding, reason):
        key = (filename, binding)
        if key in reported:
            return
        reported.add(key)
        warnings.append('%s: 绑定 %s %s（请检查 输出显示.txt / 可编辑参数.txt）'
                        % (filename, binding, reason))

    for filename in sorted(touched):
        if not filename.endswith('.ui'):
            continue
        root = roots.get(filename)
        if root is None:
            continue
        factory = filename[:-3]
        for node in root.iter('widget'):
            binding = prop(node, 'whatsThis')
            if not binding or binding == 'misc' or '@' in binding:
                continue
            if '.' in binding:
                comp, _, attr = binding.partition('.')
                if comp not in attrs:
                    report(filename, binding, '的组件在工程中不存在')
                elif (attr not in attrs[comp] and binding not in runtime
                      and attr not in PLATFORM_RUNTIME_ATTRS.get(factory_of.get(comp, ''), ())
                      and attr not in PLATFORM_RUNTIME_ATTRS.get(comp, ())):
                    report(filename, binding, '的属性在工程配置里不存在，运行时清单里也没有')
            elif filename in generic and (node.get('name') or '').startswith('auto_'):
                # Single-component page: the component is supplied at runtime.
                if (binding not in factory_attrs.get(factory, set())
                        and binding not in factory_runtime.get(factory, set())):
                    report(filename, binding, '的工厂属性不存在')


def check_ui_para_bindings(folder, pending, cfg_path, warnings):
    """f_uiParaDlg binds MVP_QApp.cfg keys; a stale key is a dead control.

    The shipped page still binds ShowProjectDialog, a key the current config no
    longer contains (改名 AotuLoadProject), so ticking that box does nothing.
    """
    name = 'f_uiParaDlg.ui'
    data = pending.get(name)
    if data is None:
        path = folder / name
        if not path.exists():
            return
        data = path.read_bytes()
    try:
        root = ET.fromstring(data)
        keys = set(re.findall(r'<([A-Za-z_]\w*)>', cfg_path.read_bytes().decode('gbk')))
    except (ET.ParseError, OSError, UnicodeDecodeError):
        return
    stale = []
    for node in root.iter('widget'):
        key = prop(node, 'whatsThis')
        if key and key not in keys and key not in stale:
            stale.append(key)
    if stale:
        warnings.append('f_uiParaDlg.ui: 绑定 %s 在 %s 中不存在，这些“界面参数”点了不会生效'
                        % ('、'.join(stale), cfg_path.name))


def contract_check(roots, warnings=None):
    """Verify the vendor UI contract from 《QT用户界面定制手册》.

    These are the rules a hand edit in Designer breaks silently: platform-owned
    f_ containers renamed away, a mixed page losing its misc marker, a generated
    single-component page claiming a component prefix, or a keyboard button whose
    objectName no longer starts with input_.  None of them produce a runtime
    error, so they are checked here.
    """
    required = {'f_mainFrame.ui': ('f_InpectorToolBar', 'f_ImgObjToolBar',
                                   'f_runInfoFrame', 'f_viewframe'),
                'f_deviceParaDlg.ui': ('f_devParaStackedWidget', 'f_buttonGroupFrame'),
                'f_StatRecordDlg.ui': ('f_buttonGroupFrame',)}
    for filename, wanted in required.items():
        root = roots.get(filename)
        if root is None:
            continue
        for name in wanted:
            if find(root, name) is None:
                raise ValueError('%s: 缺少平台保留控件 %s'
                                 '（f_ 开头不可改名或删除，手册 P10）' % (filename, name))
    main = roots.get('f_mainFrame.ui')
    if main is not None:
        marker = prop(find(main, 'f_runInfoFrame'), 'whatsThis')
        if marker != 'misc':
            raise ValueError('f_mainFrame.ui: f_runInfoFrame.whatsThis 必须是 misc'
                             '（混合属性页标记，手册 1.6）；当前为 "%s"' % marker)
    device = roots.get('f_deviceParaDlg.ui')
    if device is not None:
        for page in find(device, 'f_devParaStackedWidget').findall('widget'):
            name = page.get('name') or ''
            marker = prop(page, 'whatsThis')
            if name.startswith('auto_') and marker != 'misc':
                raise ValueError('f_deviceParaDlg.ui: 自动设备页 %s 的 whatsThis 必须是 misc'
                                 '（全路径绑定，手册 3.5/4.3）；当前为 "%s"' % (name, marker))
    for filename, root in roots.items():
        page = root.find('widget')
        if page is None or page.get('name') != 'auto_tool_page':
            continue
        marker = prop(page, 'whatsThis')
        if marker:
            raise ValueError('%s: 自动生成的单一组件属性页顶层 whatsThis 必须为空'
                             '（手册 1.6）；当前为 "%s"' % (filename, marker))
    if warnings is None:
        return
    keyboard = roots.get('f_InputNameDlg.ui')
    if keyboard is not None:
        system = {'exitButton', 'f_CapsLock', 'backspaceButton', 'clearButton', 'confirmButton'}
        bad = sorted(name for name in (w.get('name') or '' for w in keyboard.iter('widget')
                                      if w.get('class') == 'QPushButton')
                     if name and name not in system and not name.startswith('input_'))
        if bad:
            warnings.append('f_InputNameDlg.ui: 输入按钮 objectName 必须以 input_ 开头'
                            '（手册 3.7），当前异常按钮：%s' % '、'.join(bad[:6]))


BLOCKED_PROGRAMS = (b'mvplatform.exe', b'mvp_qapp.exe', b'designer.exe')


def list_processes():
    """Return the blocked programs currently running, as lowercase names."""
    if os.name == 'nt':
        command = ['tasklist', '/FO', 'CSV', '/NH']
    elif Path('/mnt/c/Windows/System32/tasklist.exe').exists():
        command = ['/mnt/c/Windows/System32/tasklist.exe', '/FO', 'CSV', '/NH']
    else:
        raise RuntimeError('无法检测 Windows 进程状态：请在 Windows 或带互操作的 WSL 下运行')
    result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
    if result.returncode:
        raise RuntimeError('无法读取 Windows 进程列表（tasklist 执行失败）')
    # Compare the CSV image-name column exactly; a substring test would also
    # block unrelated programs whose names merely end with a blocked one.
    found = []
    for line in result.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        # tasklist /FO CSV rows look like: "image.exe","1234",...
        image = line.split(b'"')[1] if line.startswith(b'"') else line.split(b',')[0]
        image = image.strip().lower()
        if image in BLOCKED_PROGRAMS and image.decode() not in found:
            found.append(image.decode())
    return found


def ensure_closed():
    running = list_processes()
    if running:
        raise RuntimeError('请先关闭 %s 再应用界面修改' % ', '.join(running))


def wait_until_closed():
    """Interactive checkpoint: the project must be saved and closed first.

    MVPlatform keeps the project in memory; writing the UI while it is still
    open (or before the latest save) makes the sync generate yesterday's saved
    state. Block here, asking the user to save and quit, and only proceed once
    every blocked program has really exited.
    """
    while True:
        running = list_processes()
        if not running:
            return
        color = console_color(sys.stdout)
        print(paint('正在运行：%s' % ', '.join(running), YELLOW, color))
        print(paint('请先在 MVPlatform 中保存工程（Ctrl+S），再关闭 MVPlatform / MVP_QApp / Designer。',
                    YELLOW, color))
        try:
            answer = input('完成后按回车继续（输入 q 放弃）: ').strip().lower()
        except EOFError:
            raise RuntimeError('请先关闭 %s 再应用界面修改' % ', '.join(running))
        if answer == 'q':
            raise RuntimeError('已放弃：请关闭 %s 后重新运行' % ', '.join(running))


def plan(folder, project, layout_mode='standard', title=None):
    """非写盘规划：ui plan 与 sync 的预览/应用共用同一份计划（C30）。"""
    folder = Path(folder)
    project = Path(project)
    snapshot = {p.name: p.read_bytes() for p in folder.iterdir() if p.is_file()}
    project_data = project.read_bytes()
    previous = json.loads(snapshot[STATE].decode('utf-8')) if STATE in snapshot else {}
    gen = Generator(folder, previous, layout_mode, title)
    report = gen.build(project)
    pending = gen.output()
    warnings = list(gen.binding_warnings)
    count = validate(folder, pending, warnings, gen.model)
    cfg = find_qapp_cfg(folder)
    if cfg is not None:
        check_ui_para_bindings(folder, pending, cfg, warnings)
    state_data = (json.dumps(report, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
    if snapshot.get(STATE) != state_data:
        pending[STATE] = state_data
    return {'gen': gen, 'report': report, 'pending': pending, 'warnings': warnings,
            'count': count, 'cfg': cfg, 'snapshot': snapshot, 'project_data': project_data}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', type=Path,
                        help='MVP 工程 XML；默认取 <ui 上级目录>/<工程名>.xml')
    parser.add_argument('--ui-dir', type=Path, default=None,
                        help='工程 ui 目录（必填；内置副本不再默认到脚本自身目录）')
    parser.add_argument('--layout-mode', choices=LAYOUT_MODES, default='standard',
                        help='standard 修复自动布局；preserve 完全不动排版')
    parser.add_argument('--apply', action='store_true',
                        help='备份并写入；不加时仅预览')
    parser.add_argument('--set-start-project', action='store_true',
                        help='同时把 MVP_QApp.cfg 指向本工程（AotuLoadProject=true）')
    parser.add_argument('--title', help='主界面标题文字，如 前规检测器（同时写入 可编辑参数.txt）')
    args = parser.parse_args()
    if args.ui_dir is None:
        parser.error('缺少 --ui-dir（内置副本不提供默认界面目录）')
    folder = args.ui_dir.resolve()
    project = (args.project or folder.parent.parent / (folder.parent.name + '.xml')).resolve()
    if not folder.is_dir():
        raise RuntimeError('找不到界面目录：%s' % folder)
    if not project.is_file():
        raise RuntimeError('找不到工程文件：%s（检查 --project 或工程名）' % project)
    snapshot = {p.name: p.read_bytes() for p in folder.iterdir() if p.is_file()}
    project_data = project.read_bytes()
    result = plan(folder, project, args.layout_mode, args.title)
    report = result['report']
    pending = result['pending']
    warnings = result['warnings']
    count = result['count']
    print(json.dumps({k: v for k, v in report.items() if k != 'managed'}, ensure_ascii=False, indent=2))
    out_color = console_color(sys.stdout)
    for warning in warnings:
        print(paint('WARN: ' + warning, YELLOW, out_color))
    print('校验通过：%d 个界面文件；本次变更：%s' % (count, ', '.join(pending) or '无'))
    cfg = None
    if args.set_start_project:
        cfg = result['cfg']
        if cfg is None:
            raise RuntimeError('未找到 %s（已从 %s 向上查找 4 层）' % (QAPP_CFG, folder))
        print('QApp 启动配置 %s：将 AotuLoadProject 设为 true，StartProject 设为 %s'
              % (cfg, project.name))
    if not args.apply:
        try:
            running = list_processes()
        except (OSError, RuntimeError, subprocess.SubprocessError):
            running = []  # preview stays usable where tasklist is unavailable
        if running:
            print(paint('NOTE: %s 正在运行；若编辑器里有未保存的改动，'
                        '预览依据的是磁盘上已保存的文件。' % ', '.join(running),
                        YELLOW, out_color))
        print('仅预览，未写入任何文件；加 --apply 才会写入。')
        return
    if not pending and cfg is None:
        write_sync_log(folder, project, args.layout_mode, [], len(warnings), None)
        print('已是最新，没有写入任何文件。')
        return
    wait_until_closed()
    ensure_closed()
    if snapshot != {p.name: p.read_bytes() for p in folder.iterdir() if p.is_file()} or project.read_bytes() != project_data:
        raise RuntimeError('生成期间工程或界面文件被改动，请重新运行')
    if pending:
        backup = folder.parent / ('ui_backup_' + datetime.now().strftime('%Y%m%d_%H%M%S_%f'))
        shutil.copytree(str(folder), str(backup))
        manifest = {n: hashlib.sha256(b).hexdigest() for n, b in snapshot.items()}
        (backup / 'backup_sha256.json').write_text(json.dumps(manifest, indent=2), encoding='utf-8')
        try:
            for name, data in pending.items():
                (folder / name).write_bytes(data)
                if (folder / name).read_bytes() != data:
                    raise RuntimeError('写入校验失败：' + name)
        except Exception:
            for name in pending:
                if name in snapshot:
                    (folder / name).write_bytes(snapshot[name])
                elif (folder / name).exists():
                    (folder / name).unlink()
            raise
        prune_backups(folder.parent)
        print('已应用。备份：' + str(backup))
    else:
        backup = None
    cfg_note = ''
    if cfg is not None:
        cfg_backup = set_start_project(cfg, project.name)
        cfg_note = 'QApp 启动工程=%s%s' % (project.name, '' if cfg_backup else '（已是该值）')
        print('QApp 配置：' + ('StartProject=%s，AotuLoadProject=true（备份 %s）'
                               % (project.name, cfg_backup.name if cfg_backup else '无')
                               if cfg_backup else
                               '已经是 %s，未改写' % project.name))
    write_sync_log(folder, project, args.layout_mode, sorted(pending), len(warnings),
                   backup, cfg_note)


SYNC_LOG = 'ui_sync.log'


def write_sync_log(folder, project, mode, changed, warning_count, backup, extra=''):
    """Append one audit line per applied sync, next to the ui folder.

    MVPlatform keeps the project in memory, so months later the only way to
    tell which saved XML a given interface came from is a record like this.
    Failures are ignored: an unwritable log must never break a sync.
    """
    try:
        saved = datetime.fromtimestamp(project.stat().st_mtime).strftime('%Y-%m-%d %H:%M')
        digest = hashlib.sha256(project.read_bytes()).hexdigest()[:12]
        line = '%s | %s | %s | 工程 %s（sha256 %s，保存于 %s） | 变更 %d 个%s | WARN %d | 备份 %s%s' % (
            datetime.now().strftime('%Y-%m-%d %H:%M:%S'), folder.name, mode,
            project.name, digest, saved, len(changed),
            ('：' + '、'.join(changed)) if changed else '（无）',
            warning_count, backup.name if backup else '无',
            (' | ' + extra) if extra else '')
        log = folder.parent / SYNC_LOG
        lines = log.read_text(encoding='utf-8').splitlines() if log.exists() else []
        log.write_text('\n'.join((lines + [line])[-200:]) + '\n', encoding='utf-8')
    except (OSError, UnicodeDecodeError):
        pass


def prune_backups(parent, keep=5):
    """After a successful apply keep only the newest ui_backup_* folders.

    Backup names start with a sortable timestamp, so a reversed name sort is
    chronological order; failures during pruning are ignored (a locked folder
    simply survives until the next run).
    """
    backups = sorted((p for p in parent.iterdir()
                      if p.is_dir() and p.name.startswith('ui_backup_')),
                     key=lambda p: p.name, reverse=True)
    for stale in backups[keep:]:
        shutil.rmtree(str(stale), ignore_errors=True)


QAPP_CFG = 'MVP_QApp.cfg'


def find_qapp_cfg(folder):
    """Locate MVP_QApp.cfg by walking up from the ui folder.

    A project ui folder sits at Project\\<name>\\ui, so the config normally
    lives three levels up; the search tolerates other layouts.
    """
    for parent in list(folder.parents)[:4]:
        candidate = parent / QAPP_CFG
        if candidate.exists():
            return candidate
    return None


def set_start_project(cfg_path, project_file):
    """Make MVP_QApp auto-load `project_file` at startup.

    Two keys in MVP_QApp.cfg govern this (手册 3.6 与当前版本配置注释):
    AotuLoadProject=false shows the project chooser at startup, and StartProject
    holds the default project.  A freshly generated project would otherwise open
    whatever project happened to be configured before.  Only these two nodes are
    rewritten; encoding, line endings and every other key are preserved.
    Returns the backup path, or None when the file already matched.
    """
    raw = cfg_path.read_bytes()
    try:
        text = raw.decode('gbk')
    except UnicodeDecodeError:
        raise RuntimeError('%s: 不是 GBK 编码，拒绝改写' % cfg_path)
    for tag in ('AotuLoadProject', 'StartProject'):
        if '<%s>' % tag not in text:
            raise RuntimeError('%s: 缺少 <%s> 节点，未修改' % (cfg_path, tag))
    updated = re.sub(r'<AotuLoadProject>.*?</AotuLoadProject>',
                     '<AotuLoadProject>true</AotuLoadProject>', text,
                     count=1, flags=re.S)
    updated = re.sub(r'<StartProject>.*?</StartProject>',
                     '<StartProject>%s</StartProject>' % html.escape(project_file),
                     updated, count=1, flags=re.S)
    if updated == text:
        return None
    backup = cfg_path.with_name(cfg_path.name + '.bak_'
                                + datetime.now().strftime('%Y%m%d_%H%M%S_%f'))
    backup.write_bytes(raw)
    data = updated.encode('gbk')
    cfg_path.write_bytes(data)
    if cfg_path.read_bytes() != data:
        cfg_path.write_bytes(raw)
        raise RuntimeError('写入校验失败：' + str(cfg_path))
    stale = sorted(cfg_path.parent.glob(cfg_path.name + '.bak_*'),
                   key=lambda p: p.name, reverse=True)
    for old in stale[5:]:
        try:
            old.unlink()
        except OSError:
            pass
    return backup


def describe_error(exc):
    """Translate an exception into an actionable Chinese sentence."""
    if isinstance(exc, FileNotFoundError):
        return '找不到文件或目录：%s' % (exc.filename or exc)
    if isinstance(exc, PermissionError):
        return ('没有权限读写：%s（请确认 MVPlatform / MVP_QApp / Designer 已关闭）'
                % (exc.filename or exc))
    if isinstance(exc, ET.ParseError):
        return '界面 XML 格式错误：%s' % exc
    if isinstance(exc, subprocess.SubprocessError):
        return '外部命令执行失败：%s' % exc
    if isinstance(exc, OSError):
        return '文件读写失败：%s' % exc
    return str(exc)


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError, RuntimeError, ET.ParseError, subprocess.SubprocessError) as exc:
        # System exceptions carry English (or localised) OS text; translate the
        # common ones so the console message stays actionable in Chinese.
        print(paint('ERROR: ' + describe_error(exc), RED, console_color(sys.stderr)),
              file=sys.stderr)
        sys.exit(1)
