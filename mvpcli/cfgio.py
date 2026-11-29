# -*- coding: utf-8 -*-
"""三个软件配置文件的读写。

编码约定（AGENTS.md §2.3）：
  MVPlatform.cfg / MVP_Console.cfg / MVP_QApp.cfg / VirPCP/configs.xml 一律按原始字节
  探测编码（UTF-8 BOM / UTF-16 / GBK），写回时用同一编码，注释与换行原样保留。
写入前置条件：对应程序必须已关闭（程序退出时会用内存状态整体覆盖配置）。
"""
from __future__ import annotations

import re
import shutil
from datetime import datetime
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

from . import fsutil, paths, procs

# cfg 中最常被封装的开关（只读展示时给出语义说明）
TAG_HELP = {
    "StartProject": "启动时自动加载的工程（qapp 需带 .xml 后缀）",
    "AutoRun": "加载工程后是否自动进入运行状态 true/false",
    "AotuLoadProject": "qapp：false 时启动会弹工程选择框（true=按 StartProject 自动加载）",
    "AotuLoadSubPrj": "是否自动加载上次的子工程/牌号",
    "LastSubPrj": "上次加载的子工程名",
    "MVPServerIP": "连接的 MVP 地址，local 表示本机",
    "PythonSupport": "qapp：是否启用 PythonQt 脚本",
    "QMLSupport": "qapp：是否启用 QML 脚本",
    "ShowParaTuning": "qapp：历史图是否显示参数微调入口",
    "DelayLoadTimems": "延迟加载毫秒数",
    "EnableLoadFileVerify": "加载工程文件时是否校验",
    "EnableSaveFileVerify": "保存工程文件时是否校验",
    "EnableAutoRecovery": "是否启用崩溃自动恢复",
    "DumpMode": "崩溃转储模式",
}


def detect_encoding(raw: bytes) -> str:
    """探测编码；注意 VirPCP/configs.xml 声明 utf-16 但**无 BOM**，
    若只按“能否 utf-8 解码”判断会误判成 utf-8（内容全被 NUL 隔开）。"""
    if raw.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig"
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        return "utf-16"
    head = raw[:256]
    nul = head.count(b"\x00")
    if head and nul * 100 >= len(head) * 30:          # ≥30% 是 NUL => UTF-16 无 BOM
        return "utf-16-le" if head[1:2] == b"\x00" else "utf-16-be"
    try:
        raw.decode("utf-8")
        return "utf-8"
    except UnicodeDecodeError:
        return "gbk"


_DECL_RE = re.compile(r"encoding=['\"]([\w-]+)['\"]", re.I)


def declared_encoding(text: str) -> str | None:
    m = _DECL_RE.search(text[:200])
    return m.group(1).lower() if m else None


def read_text(path: Path) -> tuple[str, str]:
    raw = Path(path).read_bytes()
    enc = detect_encoding(raw)
    return raw.decode(enc, errors="replace"), enc


def backup(path: Path) -> Path:
    """写前备份到 VisionCLI/.backups/<时间戳>/，返回备份路径。"""
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    dest = paths.BACKUP_DIR / stamp
    dest.mkdir(parents=True, exist_ok=True)
    out = dest / Path(path).name
    n = 1
    while out.exists():
        out = dest / ("%s.bak%d" % (Path(path).name, n))
        n += 1
    shutil.copy2(path, out)
    return out


def _require_closed(key: str) -> None:
    procs_ = procs.running(key)
    if procs_:
        raise SystemExit(
            "ERROR: %s 正在运行（pid=%s），退出时会用内存状态覆盖配置文件。\n"
            "请先执行 `mvpcli %s stop` 或让程序正常退出，再改配置。"
            % (paths.spec(key)["label"], ",".join(str(p.pid) for p in procs_), key))


def get_tag(text: str, tag: str) -> str | None:
    m = re.search(r"<%s(?:\s[^>]*)?>\s*(?:<Val>)?(.*?)(?:</Val>)?\s*</%s>" % (re.escape(tag), re.escape(tag)),
                  text, flags=re.S)
    if m:
        return m.group(1).strip()
    m = re.search(r"<%s\b[^>]*?\b\w+=\"([^\"]*)\"[^>]*/>" % re.escape(tag), text, flags=re.S)
    return m.group(1) if m else None


def set_tag(text: str, tag: str, value: str) -> str:
    """原位更新 XML 文本节点/属性，并对用户值做 XML 转义。"""
    esc = re.escape(tag)
    text_value = xml_escape(str(value))
    attr_value = xml_escape(str(value), {"\"": "&quot;", "'": "&apos;"})
    open_ = r"(<%s\b(?:\s[^>]*)?(?<!/)>\s*)" % esc
    # 1) <tag ...><Val>值</Val>其余</tag>：只改 Val，保留包装与其余元数据
    new, n = re.subn(open_ + r"(?:<Val>.*?</Val>|<Val\s*/>)",
                     lambda m: m.group(1) + "<Val>" + text_value + "</Val>",
                     text, count=1, flags=re.S)
    if n == 1:
        return new
    # 2) <tag>值</tag>
    new, n = re.subn(open_ + r"(.*?)(\s*</%s>)" % esc,
                     lambda m: m.group(1) + text_value + m.group(3),
                     text, count=1, flags=re.S)
    if n == 1:
        return new
    # 3) <tag attr="值"/>
    pat2 = r"(<%s\b[^>]*?\b\w+=\")([^\"]*)(\"[^>]*/>)" % esc
    new, n = re.subn(pat2, lambda m: m.group(1) + attr_value + m.group(3), text, count=1, flags=re.S)
    if n != 1:
        raise SystemExit("配置项不存在: <%s>（文件里没有可匹配的节点）" % tag)
    return new


def dump(text: str) -> list[dict]:
    """抽出所有标签及值，供 `cfg show` 输出（含自闭合标签的属性）。"""
    out = []
    for m in re.finditer(r"<(\w[\w.-]*)>([^<>]*)</\1>", text):
        tag, val = m.group(1), m.group(2).strip()
        if tag.startswith("?") or tag in ("MainConfig", "MVPPlatform", "FunPre", "PCP_EXE"):
            continue
        out.append({"tag": tag, "value": val, "note": TAG_HELP.get(tag, "")})
    seen = {i["tag"] for i in out}
    for m in re.finditer(r"<(\w[\w.-]*)(\s[^>]*?)?/>", text):
        tag, attrs = m.group(1), (m.group(2) or "").strip()
        if tag in seen:
            continue
        seen.add(tag)
        out.append({"tag": tag, "value": attrs, "note": TAG_HELP.get(tag, "")})
    return out


def show(key: str) -> int:
    spec = paths.spec(key)
    cfg = spec.get("cfg")
    if not cfg:
        raise SystemExit("%s 没有可读取的配置文件" % spec["label"])
    if not Path(cfg).exists():
        raise SystemExit("配置文件不存在: %s" % cfg)
    text, enc = read_text(Path(cfg))
    print("# %s  (%s, encoding=%s)" % (cfg.name, spec["label"], enc))
    decl = declared_encoding(text)
    if decl and not _same_enc(decl, enc):
        print("  ! 文件头声明 encoding=%s，实际按 %s 解码（两者不一致，用外部编辑器改写时注意）"
              % (decl, enc))
    items = dump(text)
    if not items:
        print(text.strip() or "(空文件)")
        return 0
    for item in items:
        note = ("   # " + item["note"]) if item["note"] else ""
        print("  %-24s = %s%s" % (item["tag"], item["value"], note))
    print("\n修改: mvpcli cfg set %s TAG=VALUE ..." % key)
    return 0


def _same_enc(decl: str, actual: str) -> bool:
    norm = {"utf8": "utf-8", "utf-16": "utf-16", "utf-16le": "utf-16-le",
            "utf-16be": "utf-16-be", "gb2312": "gbk", "gbk": "gbk", "ascii": "utf-8"}
    a = norm.get(decl.replace("_", "-").lower(), decl.lower())
    b = norm.get(actual.lower(), actual.lower())
    return a == b or a.startswith(b) or b.startswith(a)


def set_values(key: str, pairs: list[str], apply: bool = False) -> int:
    spec = paths.spec(key)
    cfg = spec.get("cfg")
    if not cfg:
        raise SystemExit("%s 没有配置文件" % spec["label"])
    cfg = Path(cfg)
    if not cfg.exists():
        raise SystemExit("配置文件不存在: %s" % cfg)

    raw = cfg.read_bytes()
    enc = detect_encoding(raw)
    try:
        text = raw.decode(enc)            # 严格解码：解不了就拒绝写，不能静默替换字节
    except UnicodeDecodeError:
        raise SystemExit("配置文件含无法按 %s 解码的字节（%s）。为避免改写后静默损坏，"
                         "已中止；请先用外部编辑器另存为 UTF-8 再改。" % (enc, cfg))
    pending = []
    for pair in pairs:
        if "=" not in pair:
            raise SystemExit("参数格式应为 TAG=VALUE，收到: %s" % pair)
        tag, value = pair.split("=", 1)
        old = get_tag(text, tag)
        if old is None:
            raise SystemExit("配置项不存在: <%s>（先用 `mvpcli cfg show %s` 看可改项）" % (tag, key))
        pending.append((tag, old, value))
        text = set_tag(text, tag, value)

    print("# 待写入 %s (encoding=%s)" % (cfg, enc))
    for tag, old, value in pending:
        print("  <%s>  %s  ->  %s" % (tag, old, value))

    if not apply:
        print("\n以上为预览，未写盘。确认无误后加 --apply 执行（会先自动备份）。")
        return 0

    _require_closed(key)      # 只有真正写盘才要求程序已退出（C21）
    bak = backup(cfg)
    fsutil.write_bytes(cfg, text.encode(enc))
    if read_text(cfg)[0] != text:
        fsutil.write_bytes(cfg, Path(bak).read_bytes())
        raise SystemExit("写回校验失败，已从备份还原: %s" % bak)
    print("OK 已写入；备份: %s" % bak)
    print("提示: 修改需重启对应程序才生效。")
    return 0
