# -*- coding: utf-8 -*-
"""PCP 侧的磁盘对象：VirPCP/flash*.pcp（虚拟机工程）与工程内的 PCP 接口描述文件。

编码：
  flash*.pcp      = GBK
  PCP平台接口组件-*.xml = UTF-8

纪律（AGENTS.md §6）：flash 文件历史上出现过 NUL 与尾部残留，**只核对、不自动截断**；
本模块全部为只读操作，不写 flash。
"""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

from . import paths


def flash_dir_files() -> list[Path]:
    return sorted(paths.VIRPCP_DIR.glob("flash*.pcp"))


def _load(n: str) -> tuple[Path, bytes, str]:
    p = paths.VIRPCP_DIR / ("flash%s.pcp" % n) if n.isdigit() else Path(n)
    if not p.exists():
        raise SystemExit("flash 文件不存在: %s" % p)
    raw = p.read_bytes()
    return p, raw, raw.decode("gbk", errors="replace")


def object_names(text: str) -> list[str]:
    """flash 里 type="2" 的节点即对象实例（虚拟机加载的元件）。"""
    return re.findall(r"<([^<>/\s][^<>/]*?)\s+type=\"2\">", text)


def obj_block(text: str, name: str) -> str | None:
    m = re.search(r"(<" + re.escape(name) + r"\s+type=\"2\">.*?</" + re.escape(name) + r">)",
                  text, flags=re.S)
    return m.group(1) if m else None


def list_flash(as_json: bool = False) -> int:
    from .cli import pad

    rows = []
    for p in flash_dir_files():
        raw = p.read_bytes()
        text = raw.decode("gbk", errors="replace")
        rows.append({
            "file": p.name,
            "size": len(raw),
            "mtime": datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M"),
            "objects": len(object_names(text)),
            "nul_bytes": raw.count(b"\x00"),
            "ok": text.rstrip("\x00 \t\r\n").endswith("</root>"),
        })
    if as_json:
        import json
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    print("%s %s %s %s %s  %s" % (pad("flash", 12), pad("字节", 8), pad("最后修改", 16),
                                  pad("对象", 4), pad("NUL", 5), "结构"))
    print("-" * 64)
    for r in rows:
        print("%s %s %s %s %s  %s"
              % (pad(r["file"], 12), pad(r["size"], 8), pad(r["mtime"], 16),
                 pad(r["objects"], 4), pad(r["nul_bytes"], 5),
                 "OK" if r["ok"] else "尾部残留!"))
    print("\n说明: NUL 属原软件格式（只核对不截断）；结构列非 OK 才需要人工处理（AGENTS.md §6）。")
    return 0


def show_flash(n: str, obj: str | None, as_json: bool = False) -> int:
    p, raw, text = _load(n)
    if obj:
        blk = obj_block(text, obj)
        if blk is None:
            raise SystemExit("flash 里没有对象: %s\n可用 `mvpcli pcp flash-objects %s` 列出" % (obj, n))
        print(blk)
        return 0
    if as_json:
        import json
        print(json.dumps({"file": p.name, "objects": object_names(text)}, ensure_ascii=False, indent=2))
        return 0
    print("# %s  (%d 字节, GBK)" % (p, len(raw)))
    print(text)
    return 0


def validate_flash(n: str) -> int:
    p, raw, text = _load(n)
    msgs, ok = [], True
    stripped = text.rstrip("\x00 \t\r\n")
    if stripped.endswith("</root>"):
        msgs.append("OK   以 </root> 收尾")
    else:
        ok = False
        msgs.append("FAIL 尾部残留: ...%r" % text[-40:])
    nul = raw.count(b"\x00")
    if nul:
        msgs.append("注意 含 %d 个 NUL 字节（原软件格式如此，只核对不截断）" % nul)
    else:
        msgs.append("OK   无 NUL 字节")
    tail = text.find("</root>")
    if tail >= 0 and text[tail + len("</root>"):].strip("\x00 \t\r\n"):
        msgs.append("注意 </root> 之后还有 %d 字节，需人工核对原软件格式"
                    % len(text[tail + len("</root>"):]))
    objs = object_names(text)
    msgs.append("对象 %d 个: %s" % (len(objs), ", ".join(objs)))
    print("# %s" % p)
    for m in msgs:
        print("  " + m)
    return 0 if ok else 4


def list_desc(project: str) -> int:
    """列出工程的 PCP 接口描述（写入动作 IOAddress / 属性映射）。"""
    xml = paths.project_file(project)
    desc = xml.with_suffix("").joinpath("PCP平台接口组件-5.xml")
    if not desc.exists():
        cands = sorted(xml.with_suffix("").glob("PCP平台接口组件-*.xml")) if xml.with_suffix("").exists() else []
        if not cands:
            raise SystemExit("工程 %s 没有 PCP 接口描述文件（应在 Project/%s/ 下）" % (xml.name, xml.stem))
        desc = cands[0]
    text = desc.read_text(encoding="utf-8", errors="replace")

    print("# %s" % desc)
    # 写入动作：输入槽位 -> 写入动作 IOAddress / AttrName
    actions = re.findall(
        r"<写入[^>\s]*\s+IOAddress=\"([^\"]*)\"\s+AttrName=\"([^\"]*)\"", text)
    slots = re.findall(r"<([^</>\s][^<>/]*?)\s+type=\"2\">", text)
    print("输入槽位/写入动作 (IOAddress=PCP组件名.属性名，AttrName=MVP 属性引用或常量):")
    if actions:
        for io, attr in actions:
            print("  IOAddress=%-40s AttrName=%s" % (io or "<空>", attr or "<空>"))
    else:
        print("  （无）")
    print("可写槽位: %s" % (", ".join(s for s in slots if s not in ("输入槽位",)) or "（无）"))

    print("属性映射:")
    m = re.search(r"<属性映射>(.*?)</属性映射>|<属性映射/>", text, flags=re.S)
    body = (m.group(1) or "") if m else ""
    found = False
    for node in re.finditer(r"<([^</>\s][^<>/]*?)\s+([^>]*)/>", body):
        name, attrs = node.group(1), node.group(2)
        io = re.search(r'IOAddress="([^"]*)"', attrs)
        ro = re.search(r'ReadOnly="(\d+)"', attrs)
        if io is None:
            continue
        found = True
        print("  %-26s IOAddress=%-38s ReadOnly=%s"
              % (name, io.group(1) or "<空>", ro.group(1) if ro else "-"))
    if not found:
        print("  （无）")
    return 0
