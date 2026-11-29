# -*- coding: utf-8 -*-
"""PCP（PCPlatform 编辑器 + VirPCP 虚拟机）软件内部可操作对象。

board  PCP_BOARD.xml 板卡端口表（35 个端口 + 中文说明）
flash  VirPCP/flash*.pcp 虚拟机工程（只读核对，见 flashops）
desc   工程内的 PCP 接口描述（写入动作 IOAddress / 属性映射）—— 读 + 受保护改写
check  离线交叉校验：IOAddress 对着 flash 实例、板卡端口、MVP 工程组件
       提前发现运行时的 `PCP: 不能找到组件:X` / `读取IO地址错误`（手册 §排错）
sh     PCPlatform/pcp_sh 烧写脚本清单（需要 Quartus/Nios + USB-Blaster，不是日常操作）

**禁止修改 ConfigRule*.xml**（AGENTS §3），本模块只读它做字段语义参考。
"""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

from . import flashops, fsutil, paths, projectops as po

paths.add_toolkit_path()
import mvp_project_lib as mvp  # noqa: E402

BOARD_FILE = paths.VIRPCP_DIR / "PCP_BOARD.xml"
BOARD_SECTIONS = ("OutPutList", "InputPutList", "ColorLed", "Power")
SECTION_TITLE = {
    "OutPutList": "输出端口（输出端子/LED/预留）",
    "InputPutList": "输入端口（输入端子/拨码开关）",
    "ColorLed": "颜色指示灯",
    "Power": "电源指示",
}


def _read_board() -> tuple[str, str]:
    if not BOARD_FILE.exists():
        raise SystemExit("找不到板卡描述: %s" % BOARD_FILE)
    raw = BOARD_FILE.read_bytes()
    enc = "utf-16" if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff") else "utf-16-le"
    try:
        return raw.decode(enc), enc
    except UnicodeDecodeError:
        return raw.decode("utf-8", errors="replace"), "utf-8?"


def _board_ports(text: str) -> dict[str, dict]:
    """{端口名: {"section": 归属段, "desc": 说明文字}}"""
    out: dict[str, dict] = {}
    for sec in BOARD_SECTIONS:
        m = re.search(r"<%s>(.*?)</%s>" % (sec, sec), text, flags=re.S)
        if not m:
            continue
        body = m.group(1)
        hits = [(x.start(), x.group(1)) for x in re.finditer(r'port="([^"]+)"', body)]
        for i, (pos, name) in enumerate(hits):
            end = hits[i + 1][0] if i + 1 < len(hits) else len(body)
            seg = body[pos:end]
            mt = re.search(r'text="([^"]*)"', seg, flags=re.S)
            desc = " ".join((mt.group(1) if mt else "").split()) if mt else ""
            out[name] = {"section": sec, "desc": desc[:160]}
    return out


def board_list(as_json: bool = False) -> int:
    text, enc = _read_board()
    ports = _board_ports(text)
    if as_json:
        import json
        print(json.dumps(ports, ensure_ascii=False, indent=2))
        return 0
    print("# %s  (encoding=%s，端口 %d 个)" % (BOARD_FILE.name, enc, len(ports)))
    for sec in BOARD_SECTIONS:
        rows = [(n, d) for n, d in ports.items() if d["section"] == sec]
        if not rows:
            continue
        print("\n%s:" % SECTION_TITLE[sec])
        for n, d in rows:
            print("  %-12s %s" % (n, d["desc"] or "(无说明)"))
    print("\n用途: `mvpcli pcp check <工程>` 用这张表校验 flash 对象的“定义管脚”。")
    return 0


def board_info(name: str) -> int:
    text, _enc = _read_board()
    ports = _board_ports(text)
    if name not in ports:
        import difflib
        near = difflib.get_close_matches(name, ports, n=5, cutoff=0.4)
        raise SystemExit("板卡没有端口 %s%s" % (name, ("\n相近: " + ", ".join(near)) if near else ""))
    d = ports[name]
    print("端口: %s" % name)
    print("  分类: %s" % SECTION_TITLE[d["section"]])
    print("  说明: %s" % (d["desc"] or "(无)"))
    return 0


# ---------------------------------------------------------------- flash 读取
def _load_flash(n: str | None) -> tuple[str, dict[str, dict]]:
    """返回 (flash 文件名, {对象名: {属性名: 值}})"""
    files = flashops.flash_dir_files()
    if not files:
        raise SystemExit("没有 flash 文件: %s" % paths.VIRPCP_DIR)
    if n is None:
        p = files[0]
    else:
        p = paths.VIRPCP_DIR / ("flash%s.pcp" % n)
        if not p.exists():
            raise SystemExit("flash 不存在: %s" % p)
    text = p.read_bytes().decode("gbk", errors="replace")
    objs: dict[str, dict] = {}
    for m in re.finditer(r"<([^<>/\s][^<>/]*?)\s+type=\"2\">(.*?)</\1>", text, flags=re.S):
        name, body = m.group(1), m.group(2)
        props = {a: b for a, b in
                 re.findall(r"<([^/>\s][^>\s]*)(?:\s[^>]*)?>\s*<Val>(.*?)</Val>", body, flags=re.S)}
        objs[name] = props
    if not objs:
        raise SystemExit("flash %s 解析不到任何对象" % p.name)
    return p.name, objs


def _all_flashes(exclude: str | None = None) -> dict[str, dict[str, dict]]:
    """{flash 文件名: {对象名: {属性: 值}}}，用于“换个 flash 也许有”提示。"""
    out = {}
    for p in flashops.flash_dir_files():
        if exclude and p.name == exclude:
            continue
        text = p.read_bytes().decode("gbk", errors="replace")
        objs = {}
        for m in re.finditer(r"<([^<>/\s][^<>/]*?)\s+type=\"2\">(.*?)</\1>", text, flags=re.S):
            objs[m.group(1)] = {a: b for a, b in
                                re.findall(r"<([^/>\s][^>\s]*)(?:\s[^>]*)?>\s*<Val>(.*?)</Val>",
                                           m.group(2), flags=re.S)}
        out[p.name] = objs
    return out


# ---------------------------------------------------------------- 描述文件写入
def _write_desc(path: Path, new_text: str, summary: list[str], apply: bool) -> int:
    rc = po.holders()
    if rc:
        raise SystemExit(rc)
    print("# 目标: %s" % path)
    for line in summary:
        print(line)
    if not apply:
        print("\n预览未写盘。确认后加 --apply（会先指纹备份到 %s）" % paths.BACKUP_DIR)
        return 0
    d = po._default_dest(path.stem)          # noqa: SLF001  与工程共用同一套备份目录规则
    import project_guard as guard
    guard.backup(paths.ROOT, [po._rel(path)], d)   # noqa: SLF001
    old_raw = path.read_bytes()
    fsutil.write_bytes(path, new_text.encode("utf-8"))
    if path.read_bytes().decode("utf-8", errors="replace") != new_text:
        fsutil.write_bytes(path, old_raw)
        raise SystemExit("写回校验失败，已还原原文件")
    print("OK 已写入；备份: %s" % d)
    print("提示: PCP 组件描述文件改动需**重开工程**才生效（AGENTS §6）。")
    return 0


def _desc_path(project: str) -> Path:
    xml = paths.project_file(project)
    d = xml.with_suffix("")
    direct = d / "PCP平台接口组件-5.xml"
    if direct.exists():
        return direct
    cands = sorted(d.glob("PCP平台接口组件-*.xml")) if d.exists() else []
    if not cands:
        raise SystemExit("工程 %s 没有 PCP 接口描述文件（应在 %s/ 下）" % (xml.name, d.name))
    return cands[0]


def desc_list(project: str) -> int:
    return flashops.list_desc(project)


def desc_set(project: str, slot: str | None, mapping: str | None,
             io: str | None, attr: str | None, apply: bool) -> int:
    """改一个写入动作或属性映射的 IOAddress / AttrName。

    slot    = 输入槽位名（定位其下的 写入动作），如 闪烁
    mapping = 属性映射节点名，如 PCP继电器状态
    二者只给一个。
    """
    if bool(slot) == bool(mapping):
        raise SystemExit("要给 slot（写入动作）或 mapping（属性映射）其中一个，不能同给/同不给")
    if not io and not attr:
        raise SystemExit("至少要给 --io 或 --attr")
    path = _desc_path(project)
    text = path.read_text(encoding="utf-8", errors="replace")
    old_text = text
    changes = []

    if slot:
        pat = r"(<%s\s+type=\"2\">)(.*?)(</%s>)" % (re.escape(slot), re.escape(slot))
        m = re.search(pat, text, flags=re.S)
        if not m:
            raise SystemExit("描述文件里没有输入槽位: %s" % slot)
        body = m.group(2)
        am = re.search(r"(<\S*\s+IOAddress=\")([^\"]*)(\")", body)
        if not am:
            raise SystemExit("槽位 %s 下没有写入动作" % slot)
        if io is not None:
            changes.append("  槽位 %s 写入动作 IOAddress: %s  ->  %s" % (slot, am.group(2), io))
            body = body[:am.start(2)] + io + body[am.end(2):]
        if attr is not None:
            am2 = re.search(r"(AttrName=\")([^\"]*)(\")", body)
            if not am2:
                raise SystemExit("槽位 %s 的写入动作没有 AttrName 属性" % slot)
            changes.append("  槽位 %s 写入动作 AttrName: %s  ->  %s"
                           % (slot, am2.group(2), attr))
            body = body[:am2.start(2)] + attr + body[am2.end(2):]
        text = text[:m.start(2)] + body + text[m.end(2):]
    else:
        pat = r"(<%s\b[^>]*?\bIOAddress=\")([^\"]*)(\")" % re.escape(mapping)
        m = re.search(pat, text)
        if not m:
            raise SystemExit("属性映射里没有节点: %s（用 `mvpcli pcp desc list` 看）" % mapping)
        if io is None:
            raise SystemExit("属性映射只能改 --io（IOAddress）")
        changes.append("  属性映射 %s IOAddress: %s  ->  %s" % (mapping, m.group(2), io))
        text = text[:m.start(2)] + io + text[m.end(2):]

    if text == old_text:
        print("值没有变化，不写盘。")
        return 0
    changes.append("  注意: IOAddress 必须与 flash 实例名/属性名逐字一致；改完跑 `mvpcli pcp check %s`"
                   % Path(project).stem)
    return _write_desc(path, text, changes, apply)


# ---------------------------------------------------------------- 离线校验
def check(project: str, flash_no: str | None) -> int:
    """把 PCP 描述文件里的每个 IOAddress 拿去对 flash / 板卡 / MVP 工程交叉验证。"""
    import difflib

    xml = paths.project_file(project)
    desc = _desc_path(project)
    dtext = desc.read_text(encoding="utf-8", errors="replace")
    fname, objs = _load_flash(flash_no)
    ports = _board_ports(_read_board()[0])
    proj_names = [n for n, _b in mvp.components(read_text_proj(xml))]

    items = []   # (来源, IOAddress, AttrName)
    for m in re.finditer(r"<(\S*写入\S*)\s+IOAddress=\"([^\"]*)\"\s+AttrName=\"([^\"]*)\"", dtext):
        items.append(("写入动作 %s" % m.group(1), m.group(2), m.group(3)))
    m = re.search(r"<属性映射>(.*?)</属性映射>|<属性映射/>", dtext, flags=re.S)
    body = (m.group(1) or "") if m else ""
    for node in re.finditer(r"<([^</>\s][^<>/]*?)\s+([^>]*)/>", body):
        io = re.search(r'IOAddress="([^"]*)"', node.group(2))
        if io:
            items.append(("属性映射 %s" % node.group(1), io.group(1), ""))

    if not items:
        raise SystemExit("%s 里没有任何 IOAddress，无可校验内容" % desc.name)

    print("# 离线校验 %s  ← flash=%s, 板卡=%s, 工程=%s"
          % (desc.name, fname, BOARD_FILE.name, xml.name))
    other = None
    bad = 0
    for src, io, attr in items:
        problems = []
        if not io:
            problems.append("IOAddress 为空（运行时不会写任何地址）")
        elif "." not in io:
            problems.append("格式不是 <组件名.属性名>: %r" % io)
        else:
            obj, prop = io.split(".", 1)
            if obj not in objs:
                if other is None:
                    other = _all_flashes(exclude=fname)
                hit = [k for k, v in other.items() if obj in v]
                near = difflib.get_close_matches(obj, list(objs), n=3, cutoff=0.4)
                msg = "flash 里没有对象 %r → 运行时报 “不能找到组件:%s”" % (obj, obj)
                if hit:
                    msg += ("。但 %s 中有该对象 → 用 `--flash %s` 复查，或确认虚拟机加载的是哪一页"
                            % (", ".join(hit), hit[0].replace("flash", "").replace(".pcp", "")))
                elif near:
                    msg += "（相近: %s）" % ", ".join(near)
                problems.append(msg)
            else:
                if prop not in objs[obj]:
                    near = difflib.get_close_matches(prop, list(objs[obj]), n=3, cutoff=0.4)
                    problems.append("对象 %r 没有属性 %r → “读取IO地址错误”%s"
                                    % (obj, prop, ("（相近: %s）" % ", ".join(near)) if near else ""))
                pin = objs[obj].get("定义管脚")
                if pin is not None and pin not in ports:
                    problems.append("“定义管脚=%s” 不在板卡端口表（%d 个端口）中" % (pin, len(ports)))
        if attr and "." in attr:
            comp = attr.split(".", 1)[0]
            if comp not in proj_names:
                near = difflib.get_close_matches(comp, proj_names, n=3, cutoff=0.4)
                problems.append("AttrName 引用的 MVP 组件 %r 在工程里不存在%s"
                                % (comp, ("（相近: %s）" % ", ".join(near)) if near else ""))
        mark = "FAIL" if problems else "OK  "
        print("  %s  %-28s IOAddress=%-34s AttrName=%s" % (mark, src, io or "<空>", attr or "-"))
        for p in problems:
            print("        └─ %s" % p)
            bad += 1
    print("\n共 %d 项，%d 个问题。" % (len(items), bad))
    if bad:
        print("修法: mvpcli pcp desc set <工程> --slot <槽位> --io <对象.属性>  （需 MVP 关闭，会自动备份）")
    return 4 if bad else 0


def read_text_proj(p: Path) -> str:
    return po.read_text(p)


# ---------------------------------------------------------------- 烧写脚本
def sh_list() -> int:
    d = paths.PCP_EDITOR_DIR / "pcp_sh"
    if not d.exists():
        raise SystemExit("找不到 %s" % d)
    notes = {
        "UART0.sh": "串口方式连接 0 号口的烧写/连接脚本",
        "UART1.sh": "串口方式连接 1 号口",
        "USB0.sh": "USB 方式连接 0 号口",
        "USB1.sh": "USB 方式连接 1 号口",
        "pcp_bash0.sh": "FPGA/NIOS 烧写：sof2flash + elf2flash + nios2-flash-programmer",
        "pcp_bash1.sh": "同上，1 号口",
        "下载文件.bat": "Windows 下载入口",
        "收集文件.bat": "收集板上文件到本地 src/",
        "设置USB通信方式.bat": "切换到 USB 通信",
        "设置串口通信方式.bat": "切换到串口通信",
    }
    print("# %s（只读列出，执行需 Quartus/Nios 环境 + USB-Blaster + 匹配固件）" % d)
    for p in sorted(d.iterdir()):
        if not p.is_file():
            continue
        first = ""
        try:
            first = p.read_bytes().decode("gbk", errors="replace").splitlines()[0][:50]
        except Exception:
            pass
        print("  %-24s %6d  %s" % (p.name, p.stat().st_size, notes.get(p.name, first)))
    print("\n注意: 这些不是 Linux 日常启动脚本，属于硬件烧写流程（AGENTS 目录地图）。")
    return 0
