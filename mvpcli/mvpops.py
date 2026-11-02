# -*- coding: utf-8 -*-
"""MVP（MVPlatform）软件内部可操作对象的实现。

全部为**文件级 + 协议级**能力，除 run_* 一组外不点任何窗口：
  comp   组件实例与属性（画布/工具链标记）
  tool   检测器工具链（属性“图像处理对象列表”挂载的工具及其参数）
  route  槽位连线（真实路由 = 发送槽的 接收槽位列表）
  link   属性链接 <LinkAttr>（某属性的值来自另一个属性）
  lib    已使用的库文件 / Com_dll 实际存在的库
  files  工程附属目录文件清单
  script C 脚本（组件源代码文件 + MVPScriptTest 离线跑）
  stat   统计与记录文件（数据保存 CSV / 登录记录 / 班次运行）
  run    必须点窗口的操作（协议 §10.1 实测过的几项，需管理员 UI 桥）
"""
from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path

from . import paths, projectops as po
from .projectops import child_blocks, one_line, props_of, protected_write, read_text

paths.add_toolkit_path()
import mvp_project_lib as mvp  # noqa: E402

# <Val> 的安全写法：非贪婪 + 前瞻，禁止跨越 </Val> 回溯。
# 直接用 <Val>.*?</Val> 再要求后面有 <LinkAttr> 时，引擎会把 .*? 扩到下一个
# </Val>，于是“属性值”吞掉中间整段节点（实测踩过）。
_VAL = r"<Val>(?:(?!</Val>)[\s\S])*?</Val>"
_LINK = r"<LinkAttr>(?:(?!</LinkAttr>)[\s\S])*?</LinkAttr>"


# ---------------------------------------------------------------- 组件实例
def _tree(s: str):
    """返回 [(顶层名, 层级, 本块名, start, end)]，层级 0 = 顶层组件。"""
    out, stack = [], []
    for m in re.finditer(r"<Component\b[^>]*>|</Component>", s):
        if m.group().startswith("</"):
            name, start = stack.pop()
            depth = len(stack)
            top = stack[0][0] if stack else name
            out.append((top, depth, name, start, m.end()))
        else:
            nm = re.search(r'name="([^"]+)"', m.group())
            stack.append((nm.group(1) if nm else "?", m.start()))
    return out


def _canvas(s: str) -> set[str]:
    val = mvp.get_prop(s, "工程界面的组件") or ""
    return {x for x in val.split(";") if x}


def _tool_refs(s: str) -> dict[str, str]:
    """工具名 -> 挂载它的检测器名（来自 属性“图像处理对象列表”）。"""
    ref = {}
    for owner, _d, _n, a, b in _tree(s):
        for prop, val in props_of(s[a:b]):
            if prop != "图像处理对象列表":
                continue
            for t in [x for x in val.split(";") if x]:
                ref[t] = owner
    return ref


def comp_list(project: str) -> int:
    path = paths.project_file(project)
    s = read_text(path)
    canvas, tools = _canvas(s), _tool_refs(s)
    lines = []
    for top, depth, name, a, b in _tree(s):
        if depth:
            continue
        flags = []
        if name in canvas:
            flags.append("画布")
        if name in tools:
            flags.append("工具←" + tools[name])
        if name.startswith("槽位连接线"):
            flags.append("连线")
        n = len(props_of(s[a:b]))
        lines.append("%-30s 属性%-4d %s" % (name, n, " ".join(flags)))
    print("# %s  顶层组件 %d 个（画布 %d，工具链 %d）"
          % (path.name, len(lines), len(canvas), len(tools)))
    print("\n".join(lines))
    return 0


def comp_info(project: str, comp: str) -> int:
    path = paths.project_file(project)
    s = read_text(path)
    hit = [(t, d, n, a, b) for t, d, n, a, b in _tree(s) if n == comp]
    if not hit:
        raise SystemExit("组件不存在: %s（用 `mvpcli mvp comp list %s` 查看）" % (comp, path.name))
    top, depth, _n, a, b = hit[0]
    blk = s[a:b]
    canvas, tools = _canvas(s), _tool_refs(s)
    print("# %s / %s  层级=%d" % (path.name, comp, depth))
    marks = []
    if comp in canvas:
        marks.append("画布组件")
    if comp in tools:
        marks.append("被检测器 %s 的“图像处理对象列表”引用" % tools[comp])
    if marks:
        print("  标记: %s" % "；".join(marks))
    print("  属性:")
    own = blk
    kids = child_blocks(blk)
    for _kn, sub in kids:
        own = own.replace(sub, "", 1)
    for t, v in props_of(own):
        src = _link_source(own, t)
        suffix = ("   ← 链接自 %s" % src) if src else ""
        print("    %-26s = %s%s" % (t, one_line(v), suffix))
    for kn, sub in kids:
        rows = [(t, v) for t, v in props_of(sub) if t not in ("用户注释", "区域位置")]
        print("  └─ 槽位 %s（%d 个属性）" % (kn, len(rows)))
        for t, v in rows:
            print("       %-23s = %s" % (t, one_line(v)))
    return 0


def comp_get(project: str, key: str) -> int:
    return po.get_prop(project, key)


def comp_set(project: str, key: str, value: str, apply: bool) -> int:
    return po.set_prop(project, key, value, apply=apply)


# ---------------------------------------------------------------- 检测器工具链
def _tool_names(s: str) -> dict[str, str]:
    return _tool_refs(s)


def tool_list(project: str, inspector: str | None) -> int:
    path = paths.project_file(project)
    s = read_text(path)
    refs = _tool_refs(s)
    if not refs:
        print("%s 没有任何“图像处理对象列表”引用的工具" % path.name)
        return 0
    groups: dict[str, list[str]] = {}
    for tool, owner in refs.items():
        groups.setdefault(owner, []).append(tool)
    for owner in sorted(groups):
        if inspector and owner != inspector:
            continue
        print("%s  挂载 %d 个工具:" % (owner, len(groups[owner])))
        for t in groups[owner]:
            ok = any(n == t for n, _d, _x, _a, _b in _tree(s))
            blk = _find_block(s, t)
            key = ""
            if blk:
                for p in ("区域位置", "是否启用"):
                    v = mvp.get_prop(blk, p)
                    if v:
                        key += " %s=%s" % (p, one_line(v))
            print("   ├─ %-24s%s%s" % (t, key, "" if ok else "   (!工程里找不到该组件)"))
    if not inspector:
        print("\n详情: mvpcli mvp tool info <工程> <工具名>")
    return 0


def _find_block(s: str, name: str) -> str | None:
    for _t, _d, n, a, b in _tree(s):
        if n == name:
            return s[a:b]
    return None


def tool_info(project: str, tool: str) -> int:
    path = paths.project_file(project)
    s = read_text(path)
    refs = _tool_refs(s)
    blk = _find_block(s, tool)
    if blk is None:
        raise SystemExit("工程里没有工具实例: %s" % tool)
    print("# %s / %s" % (path.name, tool))
    if tool in refs:
        print("  挂载于: %s（图像处理对象列表）" % refs[tool])
    else:
        print("  提示: 没有检测器引用它，可能未接入检测链")
    for t, v in props_of(blk):
        if t in ("用户注释", "区域位置"):
            continue
        print("    %-24s = %s" % (t, one_line(v)))
    print("  改参数: mvpcli mvp comp set %s \"%s.<属性名>\" <值> --apply" % (path.stem, tool))
    return 0


def tool_set(project: str, key: str, value: str, apply: bool) -> int:
    tool, _, prop = key.partition(".")
    if not prop:
        raise SystemExit("格式应为 工具名.属性名，收到: %s" % key)
    s = read_text(paths.project_file(project))
    if _find_block(s, tool) is None:
        raise SystemExit("工程里没有工具实例: %s" % tool)
    if tool not in _tool_refs(s):
        print("注意: %s 当前没有被任何检测器引用（写入仍会执行）" % tool)
    return po.set_prop(project, key, value, apply=apply)


# ---------------------------------------------------------------- 槽位连线
def route_list(project: str) -> int:
    return po.routes(project)


def route_set(project: str, key: str, endpoints: str, apply: bool) -> int:
    """key = 发送槽名（如 '图像发送槽'），endpoints = '接收组件:接收槽;' 形式。"""
    path = paths.project_file(project)
    s = read_text(path)
    if not endpoints.endswith(";"):
        endpoints += ";"
    blk = None
    for _t, _d, _n, a, b in _tree(s):
        for kn, kb in child_blocks(s[a:b]):
            if kn == key and mvp.get_prop(kb, "接收槽位列表") is not None:
                blk = kb
                break
        if blk:
            break
    if blk is None:
        raise SystemExit("找不到带 <接收槽位列表> 的发送槽: %s（用 `mvpcli mvp route list` 看）" % key)
    old = mvp.get_prop(blk, "接收槽位列表")
    if s.count(blk) != 1:
        raise SystemExit("发送槽文本在工程中不唯一，为安全拒绝改写（请手工处理）")
    new_blk = mvp.set_prop(blk, "接收槽位列表", endpoints)
    new_s = s.replace(blk, new_blk, 1)
    return protected_write(path, new_s,
                           ["  %s 接收槽位列表: %s  ->  %s" % (key, old, endpoints),
                            "  注意: 磁盘路由改了，还需确认对应的“槽位连接线”实例与绘图一致（AGENTS §5.1）"],
                           apply)


# ---------------------------------------------------------------- 属性链接
def _prop_node_pattern(prop: str) -> str:
    """完整的单个属性节点：<Prop> + <Val>… + 可选 <LinkAttr>…（都禁止跨节点回溯）。"""
    return (r"(?P<node><" + re.escape(prop) + r"(?:\s[^>]*)?>\s*" + _VAL + r")"
            r"(?P<link>\s*" + _LINK + r")?")


def _val_text(node_text: str) -> str:
    m = re.search(_VAL, node_text, flags=re.S)
    if not m:
        return ""
    return m.group(0)[len("<Val>"):-len("</Val>")]


def _link_source(blk: str, prop: str) -> str | None:
    m = re.search(_prop_node_pattern(prop), blk, flags=re.S)
    if not m or not m.group("link"):
        return None
    s = re.search(r"<LinkAttr>(.*?)</LinkAttr>", m.group("link"), flags=re.S)
    return s.group(1) if s else None


def link_list(project: str) -> int:
    path = paths.project_file(project)
    s = read_text(path)
    found = 0
    pat = (r"<(?P<prop>[^/>\s][^>\s]*)(?:\s[^>]*)?>\s*" + _VAL +
           r"\s*(?P<link>" + _LINK + r")")
    for top, depth, name, a, b in _tree(s):
        blk = s[a:b]
        own = blk
        for _kn, sub in child_blocks(blk):
            own = own.replace(sub, "", 1)
        for m in re.finditer(pat, own, flags=re.S):
            src = re.search(r"<LinkAttr>(.*?)</LinkAttr>", m.group("link"), flags=re.S).group(1)
            found += 1
            print("%-30s ← %-34s  当前值=%s"
                  % ("%s.%s" % (top if depth == 0 else name, m.group("prop")), src,
                     one_line(_val_text(m.group(0)))))
    if not found:
        print("%s 没有属性链接（<LinkAttr>）。" % path.name)
        print("说明: 属性链接表示该属性的值实时取自另一个属性；"
              "存在示例见 Project/MVPProject-4.xml、BackupProject 里的 class2.xml。")
    else:
        print("\n共 %d 条。改: mvpcli mvp link set ... | 清除: mvpcli mvp link clear ..." % found)
    return 0


def _find_owner_block(s: str, comp: str, prop: str) -> tuple[str, str]:
    """返回 (组件名, 该属性节点所在的顶层块)，只支持顶层组件上的属性。"""
    for _t, _d, name, a, b in _tree(s):
        if name != comp:
            continue
        blk = s[a:b]
        if re.search(r"<" + re.escape(prop) + r"(?:\s[^>]*)?>\s*" + _VAL, blk, flags=re.S):
            return comp, blk
    raise SystemExit("找不到顶层组件 %s 上的属性 %s（"
                     "属性链接只支持改顶层组件，用 `mvpcli mvp link list` 看现状）" % (comp, prop))


def link_set(project: str, key: str, source: str, apply: bool) -> int:
    path = paths.project_file(project)
    s = read_text(path)
    comp, _, prop = key.partition(".")
    if not prop:
        raise SystemExit("格式应为 组件名.属性名，收到: %s" % key)
    comp, blk = _find_owner_block(s, comp, prop)
    m = re.search(_prop_node_pattern(prop), blk, flags=re.S)
    if not m:
        raise SystemExit("属性节点不存在: %s.%s" % (comp, prop))
    nl = "\r\n" if "\r\n" in m.group(0) else "\n"
    raw_old = (m.group("link") or "").strip()
    old = re.sub(r"</?LinkAttr>", "", raw_old) or "(无)"
    new_node = m.group("node") + nl + "<LinkAttr>%s</LinkAttr>" % source
    new_blk = blk[:m.start()] + new_node + blk[m.end():]
    new_s = s.replace(blk, new_blk, 1)
    return protected_write(path, new_s,
                           ["  %s.%s  LinkAttr: %s  ->  %s" % (comp, prop, old, source),
                            "  说明: 该属性的值将实时取自 %s（<Val> 仅作初值）" % source], apply)


def link_clear(project: str, key: str, apply: bool) -> int:
    path = paths.project_file(project)
    s = read_text(path)
    comp, _, prop = key.partition(".")
    if not prop:
        raise SystemExit("格式应为 组件名.属性名，收到: %s" % key)
    comp, blk = _find_owner_block(s, comp, prop)
    pat = (r"(<" + re.escape(prop) + r"(?:\s[^>]*)?>\s*" + _VAL + r")\s*" + _LINK)
    m = re.search(pat, blk, flags=re.S)
    if not m:
        raise SystemExit("%s.%s 上没有 <LinkAttr>" % (comp, prop))
    new_blk = blk[:m.start()] + m.group(1) + blk[m.end():]
    new_s = s.replace(blk, new_blk, 1)
    return protected_write(path, new_s,
                           ["  %s.%s  删除链接，值固定为当前 <Val>: %s"
                            % (comp, prop, one_line(_val_text(m.group(1))))], apply)


# ---------------------------------------------------------------- 库 / 附属文件
def lib_list(project: str) -> int:
    path = paths.project_file(project)
    s = read_text(path)
    used = [x for x in (mvp.get_prop(s, "已使用的库文件") or "").split(";") if x]
    dlls = sorted(p.name for p in (paths.BIN / "Com_dll").glob("*.dll")) \
        if (paths.BIN / "Com_dll").exists() else []
    print("# %s 已使用的库文件: %s" % (path.name, ", ".join(used) or "(空)"))
    print("  %-24s %s" % ("库", "Com_dll 中的 DLL"))
    print("  " + "-" * 56)
    for name in used:
        cand = [d for d in dlls if d.lower().startswith(name.lower() + ".")]
        print("  %-24s %s" % (name, cand[0] if cand else "!! 未找到对应 DLL"))
    print("\nCom_dll 下共 %d 个组件库 DLL（工程未使用，可在 MVP 组件库面板中加入）:" % len(dlls))
    print("  " + ", ".join(dlls))
    return 0


def files_list(project: str) -> int:
    path = paths.project_file(project)
    d = path.with_suffix("")
    print("# %s" % path)
    print("  主工程文件: %s (%d 字节)" % (path.name, path.stat().st_size))
    if not d.exists():
        print("  附属目录: %s  (不存在 —— 该工程没有附属文件)" % d.name)
        return 0
    exts: dict[str, int] = {}
    files = []
    for p in sorted(d.rglob("*")):
        if p.is_file():
            files.append(p)
            exts[p.suffix.lower() or "(无后缀)"] = exts.get(p.suffix.lower() or "(无后缀)", 0) + 1
    print("  附属目录: %s  （%d 个文件）" % (d.name, len(files)))
    for name, note in (("main.py", "QApp 入口脚本"), ("ui", "QApp 界面目录")):
        if (d / name).exists():
            print("    %-16s %s" % (name, note))
    for p in files:
        if p.suffix.lower() in (".c", ".pcp", ".db", ".mem", ".qml"):
            print("    %-40s %8d  %s" % (p.relative_to(d).as_posix(), p.stat().st_size, "脚本/资源"))
    print("  按类型: " + ", ".join("%s×%d" % (k, v) for k, v in
                                   sorted(exts.items(), key=lambda x: -x[1])[:10]))
    return 0


# ---------------------------------------------------------------- C 脚本
def script_list(project: str) -> int:
    path = paths.project_file(project)
    s = read_text(path)
    refs = []
    for top, depth, name, a, b in _tree(s):
        for t, v in props_of(s[a:b]):
            if t == "组件源代码文件" and v:
                refs.append((top if depth == 0 else name, v))
    if not refs:
        print("%s 没有引用任何 C 脚本（属性“组件源代码文件”为空）" % path.name)
        return 0
    print("# %s 的 C 脚本引用:" % path.name)
    for owner, v in refs:
        p = _resolve_script(path, v)
        if p:
            print("  %-24s -> %-40s 存在 %d 字节" % (owner, v, p.stat().st_size))
        else:
            print("  %-24s -> %-40s !! 找不到（已搜 工程目录 / bin_win64 / Com_dll）"
                  % (owner, v))
    print("\n离线跑: mvpcli mvp script test <文件路径> [--attr 组件.属性=值]")
    return 0


def _resolve_script(project_path: Path, value: str) -> Path | None:
    for c in (project_path.with_suffix("").joinpath(value), paths.BIN / value,
              paths.BIN / "Com_dll" / value, Path(value)):
        if c.exists():
            return c
    # 按文件名在工程目录与 Com_dll 里再找一次（工程附属目录被移动过的情况）
    name = Path(value).name
    for base in (project_path.with_suffix(""), paths.BIN / "Com_dll", paths.PROJECT_DIR):
        if not base.exists():
            continue
        for hit in base.rglob(name):
            if hit.is_file():
                return hit
    return None


def script_show(project: str, owner: str, tail: int) -> int:
    path = paths.project_file(project)
    s = read_text(path)
    val = None
    for top, depth, name, a, b in _tree(s):
        if (top if depth == 0 else name) == owner or name == owner:
            for t, v in props_of(s[a:b]):
                if t == "组件源代码文件" and v:
                    val = v
            if val:
                break
    if not val:
        raise SystemExit("%s 上没有“组件源代码文件”属性（用 `mvpcli mvp script list` 看）" % owner)
    p = _resolve_script(path, val)
    if p is None:
        raise SystemExit("找不到脚本文件: %s" % val)
    text = p.read_bytes().decode("gbk", errors="replace")
    lines = text.splitlines()
    print("# %s  (%d 行, %s)" % (p, len(lines), "GBK"))
    body = lines[-tail:] if tail else lines
    if tail:
        print("（只显示最后 %d 行）" % tail)
    print("\n".join(body))
    return 0


def script_test(script: str, attrs: list[str], timeout: float) -> int:
    """MVPScriptTest.exe 是离线宿主：libtcc JIT + Mock，不启动 GUI。

    局限（TccTest 自动测试规则）：Mock 不代表生产 ABI、数据所有权与通讯。
    """
    exe = paths.BIN / "MVPScriptTest.exe"
    if not exe.exists():
        raise SystemExit("找不到 %s" % exe)
    p = Path(script)
    if not p.exists():
        p = paths.BIN / script
    if not p.exists():
        raise SystemExit("脚本不存在: %s" % script)
    cmd = [str(exe), str(Path(script) if Path(script).exists() else p)]
    for a in attrs:
        cmd += ["--attr", a]
    print("$ (cwd=%s) %s" % (paths.BIN, " ".join(cmd)))
    try:
        r = subprocess.run(cmd, cwd=str(paths.BIN), timeout=timeout)
    except subprocess.TimeoutExpired:
        print("超时（%.0fs），脚本可能在等待输入" % timeout)
        return 124
    print("退出码 %d。Mock 断言通过 ≠ 生产 ABI/所有权/通讯通过，"
          "还需按接口协议做真实宿主验证。" % r.returncode)
    return r.returncode


# ---------------------------------------------------------------- 统计与记录
def stat_list() -> int:
    log = paths.LOG_DIR
    if not log.exists():
        raise SystemExit("没有日志目录: %s" % log)
    groups = {"检测数据/数据保存": [], "用户登录": [], "班次运行": [], "其它": []}
    for p in sorted(log.iterdir()):
        if not p.is_file() or p.suffix.lower() == ".log":
            continue
        n = p.name
        if n.startswith("数据保存组件") or n.endswith(".csv") and n[:8].isdigit():
            key = "用户登录" if _is_login_csv(p) else "检测数据/数据保存"
        elif n.endswith((".shift", ".run")):
            key = "班次运行"
        else:
            key = "其它"
        groups[key].append(p)
    for key, items in groups.items():
        if not items:
            continue
        print("%s:" % key)
        for p in items:
            print("  %-40s %8d  %s" % (p.name, p.stat().st_size,
                                       _mtime(p)))
    print("\n查看: mvpcli mvp stat show <文件名> [-n 50]")
    return 0


def _mtime(p: Path) -> str:
    from datetime import datetime
    return datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M")


def _is_login_csv(p: Path) -> bool:
    try:
        head = p.read_bytes()[:400].decode("gbk", errors="replace")
    except OSError:
        return False
    return "CUserManagementUi" in head or "登录" in head


def stat_show(name: str, tail: int, grep: str | None) -> int:
    p = paths.LOG_DIR / name
    if not p.exists():
        cands = [x.name for x in paths.LOG_DIR.glob("*" + name + "*")]
        raise SystemExit("记录文件不存在: %s%s" % (p, ("\n候选: " + ", ".join(cands)) if cands else ""))
    text = p.read_bytes().decode("gbk", errors="replace")
    lines = text.splitlines()
    if grep:
        rx = re.compile(grep, re.I)
        lines = [l for l in lines if rx.search(l)]
    if tail and len(lines) > tail:
        lines = lines[-tail:]
    print("# %s  共 %d 行%s" % (p.name, len(lines), "（已过滤/截断）" if tail or grep else ""))
    print("\n".join(lines))
    return 0


# ---------------------------------------------------------------- 必须点窗口
def run_login() -> int:
    """MVPlatform 启动后第一个窗口是登录框，WM_COMMAND 1 = 确定（协议 §10.1 实测）。"""
    from . import uiops
    print("发送 IDOK 给登录框...")
    return uiops.client(["--op", "command", "--process", "MVPlatform", "--command", "1"])


def run_open(project: str, handle: int | None, title: str) -> int:
    """打开工程：ID_FILE_OPEN(57601) → 对话框 Edit 1045 填文件名 → IDOK(1)。"""
    from . import uiops
    name = Path(project).name
    if not name.endswith(".xml"):
        name += ".xml"
    if not paths.PROJECT_DIR.joinpath(name).exists():
        raise SystemExit("工程不存在: %s" % paths.PROJECT_DIR / name)

    print("步骤1: 发送 ID_FILE_OPEN(57601) 给 MVPlatform 主窗口")
    rc = uiops.client(["--op", "command", "--process", "MVPlatform", "--command", "57601"])
    if rc:
        return rc
    time.sleep(1.0)

    if handle is None:
        print("步骤2: inspect 找文件对话框（标题含“%s”）" % title)
        out = uiops.client_capture(["--op", "inspect", "--process", "MVPlatform"])
        if not out:
            raise SystemExit("拿不到 inspect 输出，请改用 --handle 显式指定对话框句柄")
        handle = _find_window_handle(out, title)
        if handle is None:
            raise SystemExit("没找到标题含“%s”的对话框窗口。"
                             "可先跑 `mvpcli ui ops --op inspect --process MVPlatform` 看列表，"
                             "再用 --handle 指定。" % title)
    print("步骤3: 对话框 handle=%d，Edit(1045) 填 %s" % (handle, name))
    rc = uiops.client(["--op", "text", "--process", "MVPlatform",
                       "--handle", str(handle), "--control-id", "1045", "--text", name])
    if rc:
        return rc
    print("步骤4: 发送 IDOK(1) 关闭对话框")
    rc = uiops.client(["--op", "command", "--process", "MVPlatform",
                       "--handle", str(handle), "--command", "1"])
    if rc == 0:
        print("完成。外部修改过的工程若弹保存提示，请选“否”（AGENTS §3）。")
    return rc


def _find_window_handle(raw: str, title: str) -> int | None:
    """从 ui_client inspect 的 JSON 回包里找标题匹配的顶层窗口 handle。"""
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    best = None
    stack = [data]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            h = node.get("handle") or node.get("Handle")
            t = str(node.get("title") or node.get("name") or node.get("Name") or "")
            if h is not None and title and title in t:
                best = int(h)
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return best


def run_start(x: float | None, y: float | None) -> int:
    """工具栏“启动”：相对坐标点击（协议 §10.1 对 test 工程实测 0.657,0.5）。

    坐标按窗口比例，换工程/版本必须先 `mvpcli window screenshot` 核对再覆盖 --x/--y。
    """
    from . import uiops
    return _toolbar_click("启动", 0.657 if x is None else x, 0.5 if y is None else y)


def run_stop(x: float | None, y: float | None) -> int:
    from . import uiops
    return _toolbar_click("停止", 0.732 if x is None else x, 0.5 if y is None else y)


def _toolbar_click(label: str, x: float, y: float) -> int:
    from . import uiops
    print("点击工具栏“%s”(相对 %.3f, %.3f)。坐标来自 test 工程实测，"
          "换工程/版本请先 `mvpcli window screenshot` 核对。" % (label, x, y))
    out = uiops.client_capture(["--op", "inspect", "--process", "MVPlatform"])
    handle = None
    if out:
        handle = _find_node_handle(out, "Standard")
    args = ["--op", "click", "--process", "MVPlatform", "--x", str(x), "--y", str(y)]
    if handle is not None:
        args += ["--handle", str(handle)]
        print("  定位到工具栏 handle=%d" % handle)
    else:
        print("  未在 inspect 里找到 text='Standard' 的工具栏，改为对主窗口点击")
    return uiops.client(args)


def _find_node_handle(raw: str, text: str) -> int | None:
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    stack, hit = [data], None
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            t = str(node.get("text") or "")
            h = node.get("handle") or node.get("Handle")
            if h is not None and t.strip() == text:
                hit = int(h)
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return hit


def run_close() -> int:
    from . import uiops
    print("发送 WM_CLOSE；若弹保存提示，外部改过工程请选“否”。")
    return uiops.client(["--op", "close", "--process", "MVPlatform"])
