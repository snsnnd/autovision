# -*- coding: utf-8 -*-
"""MVP 工程（Project/*.xml）的只读盘点与受保护写入。

只读部分不碰磁盘；写入部分强制走 AGENTS.md §1.2 标准流程：
    持有进程检查 → 指纹备份 → 文本级修改（自动重算 VerifyFileLen）→ 写后复检
解析一律用 AgentToolkit/mvp_project_lib 的正则文本工具，禁止 XML 解析器整体解析
（工程是多根文档，且部分标签名不是合法 XML 名）。
"""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

from . import paths

paths.add_toolkit_path()
import mvp_project_lib as mvp  # noqa: E402  (依赖上面的 sys.path 注入)
import project_guard as guard  # noqa: E402


def read_text(path: Path) -> str:
    with open(path, encoding="utf-8", newline="") as f:
        return f.read()


def verify_len_of(s: str) -> int:
    """VerifyFileLen 的定义 = 整个文件 s.encode('gbk') 的字节数。"""
    zeroed = re.sub(r"(<VerifyFileLen>)\d+(</VerifyFileLen>)",
                    lambda m: m.group(1) + "0" * 16 + m.group(2), s, count=1)
    return len(zeroed.encode("gbk"))


def validate_text(s: str) -> tuple[bool, list[str]]:
    msgs, ok = [], True
    m = re.search(r"<VerifyFileLen>(\d+)</VerifyFileLen>", s)
    if not m:
        ok = False
        msgs.append("FAIL 缺少 <VerifyFileLen>")
    else:
        stored, calc = int(m.group(1)), verify_len_of(s)
        if stored == calc:
            msgs.append("OK   VerifyFileLen=%d 与实际 GBK 字节数一致" % stored)
        else:
            ok = False
            msgs.append("FAIL VerifyFileLen 存档=%d 实际=%d（差 %+d）" % (stored, calc, calc - stored))
    opens, closes = len(re.findall(r"<Component[ >]", s)), s.count("</Component>")
    if opens == closes:
        msgs.append("OK   Component 标签配对 %d/%d" % (opens, closes))
    else:
        ok = False
        msgs.append("FAIL Component 标签不配对: 开 %d / 闭 %d" % (opens, closes))
    try:
        mvp.validate(s)
        msgs.append("OK   顶层组件名唯一")
    except AssertionError as e:
        ok = False
        msgs.append("FAIL %s" % e)
    return ok, msgs


def validate_file(path: Path) -> tuple[bool, list[str]]:
    return validate_text(read_text(path))


def summary(path: Path) -> dict:
    s = read_text(path)
    comps = mvp.components(s)
    libs = mvp.get_prop(s, "已使用的库文件")
    canvas = mvp.get_prop(s, "工程界面的组件")
    d = {
        "path": str(path),
        "size": path.stat().st_size,
        "mtime": datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
        "libraries": [x for x in (libs or "").split(";") if x],
        "top_level_components": len(comps),
        "canvas_components": [x for x in (canvas or "").split(";") if x],
        "slot_lines": len(re.findall(r"发送槽位", s)),
        "receive_routes": len(re.findall(r"接收槽位列表", s)),
        "attached_dir": str(path.with_suffix("")),
        "attached_dir_exists": path.with_suffix("").exists(),
    }
    ok, msgs = validate_text(s)
    d["valid"] = ok
    d["messages"] = msgs
    return d


def list_projects() -> list[dict]:
    out = []
    for p in sorted(paths.PROJECT_DIR.glob("*.xml")):
        s = read_text(p)
        m = re.search(r"<VerifyFileLen>(\d+)</VerifyFileLen>", s)
        stored = int(m.group(1)) if m else None
        calc = verify_len_of(s)
        out.append({
            "name": p.stem,
            "file": p.name,
            "size": p.stat().st_size,
            "mtime": datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M"),
            "verify_ok": stored == calc,
            "verify_stored": stored,
            "verify_calc": calc,
            "components": len(mvp.components(s)),
        })
    return out


def list_as_table(rows: list[dict]) -> None:
    from .cli import pad  # 局部导入，避免 cli <-> projectops 循环依赖

    print("%s %s %s %s %s" % (pad("工程", 16), pad("字节", 9), pad("最后修改", 16),
                              pad("校验", 7), pad("组件数", 5)))
    print("-" * 62)
    for r in rows:
        print("%s %s %s %s %s"
              % (pad(r["name"], 16), pad(r["size"], 9), pad(r["mtime"], 16),
                 pad("OK" if r["verify_ok"] else "FAIL", 7), r["components"]))


def holders() -> int:
    names = holder_names()
    if names:
        print("持有进程: %s" % ", ".join(sorted(set(names))))
        return 3
    print("持有进程: 无（可安全写工程）")
    return 0


def holder_names() -> list[str]:
    return guard.holder_names()


def _default_dest(tag: str) -> Path:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return paths.BACKUP_DIR / ("%s_%s" % (stamp, tag))


def _rel(p: Path) -> str:
    return p.relative_to(paths.ROOT).as_posix()


def backup(names: list[str], dest: Path | None) -> Path:
    files = [_rel(paths.project_file(n)) for n in names]
    d = dest or _default_dest("project_backup")
    guard.backup(paths.ROOT, files, d)
    print("清单: %s" % (Path(d) / "manifest.json"))
    return Path(d)


def verify(manifest: Path) -> int:
    try:
        guard.verify(paths.ROOT, str(manifest))
        return 0
    except SystemExit as e:
        print(e)
        return 4


def get_prop(project: str, key: str) -> int:
    """key 形如 '组件实例名.属性名'（属性名里不含点时可用 --prop 分开传）。"""
    path = paths.project_file(project)
    comp, _, prop = key.partition(".")
    if not prop:
        raise SystemExit("格式应为 组件名.属性名，收到: %s" % key)
    s = read_text(path)
    try:
        blk = mvp.block(s, comp)
    except AssertionError:
        raise SystemExit("顶层组件不存在: %s（可用 `mvpcli project comps %s` 列出）" % (comp, path.name))
    val = mvp.get_prop(blk, prop)
    if val is None:
        raise SystemExit("属性不存在: %s.%s" % (comp, prop))
    print(val)
    return 0


def set_prop(project: str, key: str, value: str, apply: bool = False, dry_dest: Path | None = None) -> int:
    path = paths.project_file(project)
    comp, _, prop = key.partition(".")
    if not prop:
        raise SystemExit("格式应为 组件名.属性名，收到: %s" % key)
    s = read_text(path)
    try:
        blk = mvp.block(s, comp)
    except AssertionError:
        raise SystemExit("顶层组件不存在: %s（可用 `mvpcli mvp comp list %s` 列出）" % (comp, path.name))
    old = mvp.get_prop(blk, prop)
    if old is None:
        raise SystemExit("属性不存在: %s.%s" % (comp, prop))
    new_s = s.replace(blk, mvp.set_prop(blk, prop, value), 1)
    return protected_write(path, new_s, ["  %s.%s : %s  ->  %s" % (comp, prop, old, value)], apply)


def protected_write(path: Path, new_s: str, summary: list[str], apply: bool) -> int:
    """AGENTS.md §1.2 标准流程：持有进程检查 → 指纹备份 → 文本级写入 → 写后复检。

    所有落盘类命令（改属性 / 改连线 / 改属性链接 / 改 PCP 描述）统一走这里。
    new_s 必须是已经重算好 VerifyFileLen 的完整工程文本。
    """
    path = Path(path)
    rc = holders()
    if rc:
        raise SystemExit(rc)
    new_s = mvp.recalc_verify_len(new_s)   # 兜底再算一次，防止调用方漏算

    print("# 目标: %s" % path)
    for line in summary:
        print(line)
    if not apply:
        print("\n预览未写盘。确认后加 --apply（会先指纹备份到 %s）" % paths.BACKUP_DIR)
        return 0

    d = _default_dest(path.stem)
    guard.backup(paths.ROOT, [_rel(path)], d)
    mvp.write_project(path, new_s)
    ok, msgs = validate_file(path)
    for m in msgs:
        print("  " + m)
    if not ok:
        raise SystemExit("写后校验未通过，请用备份还原: %s" % d)
    print("OK 已写入；备份清单: %s" % (Path(d) / "manifest.json"))
    print("提示: 需重启 MVPlatform 才会重新加载该工程。")
    return 0


def comps(project: str) -> int:
    path = paths.project_file(project)
    s = read_text(path)
    for name, blk in mvp.components(s):
        plist = [(t, v) for t, v in props_of(blk)]
        print("%s   (%d 个属性)" % (name, len(plist)))
    return 0


def child_blocks(blk: str) -> list[tuple[str, str]]:
    """组件块内的直接子 Component（槽位等），返回 [(子名, 子块)]。"""
    out, stack = [], []
    for m in re.finditer(r"<Component\b[^>]*>|</Component>", blk):
        if m.group().startswith("</"):
            start = stack.pop()
            if stack:  # 父块仍在栈里 => 这是子块
                sub = blk[start:m.end()]
                nm = re.search(r'name="([^"]+)"', sub)
                if nm:
                    out.append((nm.group(1), sub))
        else:
            stack.append(m.start())
    return out


def props_of(text: str) -> list[tuple[str, str]]:
    return [(t, v) for t, v in
            re.findall(r"<([^/>\s][^>\s]*)(?:\s[^>]*)?>\s*<Val>(.*?)</Val>", text, flags=re.S)
            if t != "VerifyFileLen"]


def props(project: str, comp: str) -> int:
    path = paths.project_file(project)
    s = read_text(path)
    try:
        blk = mvp.block(s, comp)
    except AssertionError:
        raise SystemExit("顶层组件不存在: %s" % comp)
    children = child_blocks(blk)
    own = blk
    for _n, sub in children:
        own = own.replace(sub, "", 1)

    print("%s 的属性:" % comp)
    for t, v in props_of(own):
        if t in ("用户注释", "区域位置"):
            continue
        print("  %-28s = %s" % (t, one_line(v)))
    for n, sub in children:
        rows = [(t, v) for t, v in props_of(sub) if t not in ("用户注释", "区域位置")]
        if not rows:
            continue
        print("  └─ 子块 %s:" % n)
        for t, v in rows:
            print("       %-25s = %s" % (t, one_line(v)))
    return 0


def one_line(v: str) -> str:
    return v.replace("\r\n", " ").replace("\n", " ")[:200]


def routes(project: str) -> int:
    """列出所有发送槽的真实路由（数据路由以接收槽位列表为准）。"""
    path = paths.project_file(project)
    s = read_text(path)
    found = False
    for name, blk in mvp.components(s):
        for child_name, child in child_blocks(blk):
            val = mvp.get_prop(child, "接收槽位列表")
            if val is not None:
                found = True
                print("%-30s -> %s" % ("%s / %s" % (name, child_name), val or "(空)"))
    if not found:
        print("未发现任何带 <接收槽位列表> 的发送槽。")
    return 0
