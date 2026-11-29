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
import sys
import time
from pathlib import Path

from . import attrops, editops, paths, procs, projectops as po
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


def comp_info(project: str, comp: str, runtime: bool = False,
              as_json: bool = False) -> int:
    path = paths.project_file(project)
    s = read_text(path)
    hit = [(t, d, n, a, b) for t, d, n, a, b in _tree(s) if n == comp]
    if not hit:
        raise SystemExit("组件不存在: %s（用 `mvpcli mvp comp list %s` 查看）" % (comp, path.name))
    top, depth, _n, a, b = hit[0]
    blk = s[a:b]
    canvas, tools = _canvas(s), _tool_refs(s)
    marks = []
    if comp in canvas:
        marks.append("画布组件")
    if comp in tools:
        marks.append("被检测器 %s 的“图像处理对象列表”引用" % tools[comp])
    own = blk
    kids = child_blocks(blk)
    for _kn, sub in kids:
        own = own.replace(sub, "", 1)
    if as_json:
        payload = {
            "project": path.stem,
            "component": comp,
            "depth": depth,
            "marks": marks,
            "attributes": {t: v for t, v in props_of(own)},
            "slots": [{"name": kn, "attributes": {t: v for t, v in props_of(sub)}}
                      for kn, sub in kids],
        }
        if runtime:
            base = attrops.discover(verbose=False)
            payload["runtime"] = {
                "source": "WebApi get-component-info",
                "base": base,
                "attributes": attrops.component_info_data(base, comp),
            }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    print("# %s / %s  层级=%d" % (path.name, comp, depth))
    if marks:
        print("  标记: %s" % "；".join(marks))
    print("  属性:")
    for t, v in props_of(own):
        src = _link_source(own, t)
        suffix = ("   ← 链接自 %s" % src) if src else ""
        print("    %-26s = %s%s" % (t, one_line(v), suffix))
    for kn, sub in kids:
        rows = list(props_of(sub))
        print("  └─ 槽位 %s（%d 个属性）" % (kn, len(rows)))
        for t, v in rows:
            print("       %-23s = %s" % (t, one_line(v)))
    return 0


def comp_get(project: str, key: str) -> int:
    return po.get_prop(project, key)


def comp_set(project: str, key: str, value: str, apply: bool) -> int:
    return po.set_prop(project, key, value, apply=apply)


def batch_ops(project: str, file: str, apply: bool, keep_going: bool,
              rollback: bool = False) -> int:
    """按 JSON 计划批量执行。

    每个 op 仍走各自的安全写入（持有检查 → 备份 → 长度重算 → 复检），
    所以**不是原子事务**：中途失败时前面的改动已落盘（都有备份可回滚）。
    """
    import json as _json
    plan = _json.loads(Path(file).read_text(encoding="utf-8-sig"))
    ops = plan.get("ops") if isinstance(plan, dict) else plan
    if not isinstance(ops, list) or not ops:
        raise SystemExit('计划文件必须是 JSON 数组，或 {"ops":[...]}')

    from . import paths as _paths
    from .projectops import read_text as _read
    xml = _paths.project_file(project)
    orig = _read(xml) if (apply and rollback) else None

    handlers = {
        "set": lambda o: comp_set(project, _need(o, "key"), str(o.get("value", "")), apply),
        "tool": lambda o: tool_set(project, _need(o, "key"), str(o.get("value", "")), apply),
        "link": lambda o: link_set(project, _need(o, "key"), _need(o, "source"), apply),
        "slot": lambda o: editops.slot_add(project, _need(o, "component"),
                                           o.get("from"), o.get("as"),
                                           keep_route=bool(o.get("keep_route")), apply=apply),
    }
    # 写前整体校验：结构或 op 名有问题就一条也不执行，避免“写到一半才发现”（C06）
    for i, op in enumerate(ops, 1):
        if not isinstance(op, dict):
            raise SystemExit("第 %d 条不是对象，整份计划未执行" % i)
        kind = str(op.get("op") or "set").lower()
        if kind not in handlers:
            raise SystemExit("第 %d 条 op 未知: %s（可用: %s），整份计划未执行"
                             % (i, kind, ", ".join(sorted(handlers))))

    failed, ok_idx = [], []
    for i, op in enumerate(ops, 1):
        kind = str(op.get("op") or "set").lower()
        print("\n--- [%d/%d] %s %s" % (i, len(ops), kind, op.get("key") or op.get("component") or ""))
        try:
            rc = handlers[kind](op)
        except SystemExit as e:
            print("FAIL %s" % e)
            rc = 4
        except Exception as e:      # NameError/TypeError 也不能逃出事务范围（C05/C06）
            print("FAIL %s: %s" % (type(e).__name__, e))
            rc = 4
        if rc:
            failed.append(i)
            if not keep_going:
                break

        else:
            ok_idx.append(i)

    device = [str(ops[i - 1].get("key") or "") for i in ok_idx if isinstance(ops[i - 1], dict)
              and DEVICE_KEY_RE.search(str(ops[i - 1].get("key") or ""))]
    if device:
        print("\nNOTE 本次涉及 %d 个设备/通讯参数（%s%s），"
              "需在平台里重连或重启采集后生效。"
              % (len(device), ", ".join(device[:3]), "…" if len(device) > 3 else ""))

    rolled = False
    if failed and orig is not None:
        from .projectops import protected_write
        rolled = protected_write(xml, orig,
                                 ["  回滚到批量执行前的内容（--rollback-on-error）"],
                                 True) == 0
        print("\n%s 回滚到批量执行前的内容" % ("OK" if rolled else "FAIL"))

    print("\n# 批量结果: %d 条，成功 %d，失败 %d%s"
          % (len(ops), len(ops) - len(failed), len(failed),
             "（预览，未写盘；加 --apply 执行）" if not apply
             else ("（已回滚）" if rolled else "")))
    if failed:
        print("  失败序号: %s" % ", ".join(map(str, failed)))
        return 4
    return 0


def _need(op: dict, key: str) -> str:
    if not op.get(key):
        raise SystemExit("缺少字段 %s" % key)
    return str(op[key])


# ---------------------------------------------------------------- 槽位连线自检
SLOT_TYPES = {"1": "图像", "2": "触发", "3": "整型", "4": "字符串", "6": "布尔", "10": "内存块"}
DEVICE_KEY_RE = re.compile(r"曝光|增益|帧率|超时|IP地址|端口|波特率|串口|通讯|触发模式|重连")


def link_check(project: str) -> int:
    """槽位连接线自检：两端组件是否存在、接收方对象登记是否有该槽位、类型码是否合法。

    说明：XML 里**没有**“槽位自身的声明类型”，只有连线上的 `槽位类型`，
    所以离线只能校验“连线与对象登记是否一致”，无法证明两端类型真的相等。
    """
    from .projectops import read_text
    paths.add_toolkit_path()
    import mvp_project_lib as mvp

    xml = paths.project_file(project)
    src = read_text(xml)
    comps = dict(mvp.components(src))

    def prop(block: str, name: str) -> str:
        m = re.search(r"<%s[^>]*>\s*<Val>(.*?)</Val>" % re.escape(name), block, flags=re.S)
        return (m.group(1).strip() if m else "")

    fails, warns = [], []
    lines = [n for n in comps if re.match(r"^槽位连接线-\d+$", n)]
    print("# 槽位连线自检: %s（%d 条连线）" % (xml.name, len(lines)))
    for n in sorted(lines, key=lambda x: int(x.rsplit("-", 1)[1])):
        blk = comps[n]
        send, recv, code = prop(blk, "发送槽位"), prop(blk, "接收槽位"), prop(blk, "槽位类型")
        issues = []
        for label, val in (("发送槽位", send), ("接收槽位", recv)):
            if not val:
                issues.append("FAIL %s 为空" % label)
            elif ":" not in val:
                issues.append("FAIL %s 格式不是 组件:槽位（%s）" % (label, val))
            else:
                comp, slot = val.split(":", 1)
                if comp not in comps:
                    issues.append("FAIL %s 指向不存在的组件 %s" % (label, comp))
                else:
                    kids = [n for n, _b in child_blocks(comps[comp])]
                    if kids and slot not in kids:
                        issues.append("FAIL %s 指向 %s 里不存在的槽位 %s（现有: %s）"
                                      % (label, comp, slot, ", ".join(kids)))
                    elif not kids:
                        issues.append("WARN %s 无法确认槽位 %s（%s 没有子槽位块）"
                                      % (label, slot, comp))
        if not code:
            issues.append("WARN 没有填 槽位类型")
        elif code not in SLOT_TYPES:
            issues.append("WARN 槽位类型 %s 不在 %s 之内" % (code, "/".join(SLOT_TYPES)))
        for it in issues:
            print("  %-22s %s" % (n, it))
        if any(i.startswith("FAIL") for i in issues):
            fails.append(n)
        elif issues:
            warns.append(n)

    # 对象登记层：分发/接收槽位组件用 接收槽位列表 记录下游，登记了不存在的组件就是断链
    for name, blk in comps.items():
        lst = prop(blk, "接收槽位列表")
        if not lst:
            continue
        for item in [x for x in re.split(r"[;\s]+", lst) if x and ":" in x]:
            target, slot = item.split(":", 1)
            if target not in comps:
                print("  FAIL %-22s 接收槽位列表 登记了不存在的组件 %s" % (name, target))
                fails.append(name)
                continue
            kids = [n for n, _b in child_blocks(comps[target])]
            if kids and slot not in kids:
                print("  FAIL %-22s 接收槽位列表 指向 %s 里不存在的槽位 %s"
                      % (name, target, slot))
                fails.append(name)

    # 结构一致性：检测结果综合-* 的“输入槽位个数”必须与实际接收槽位数量一致
    for name, blk in comps.items():
        if not name.startswith("检测结果综合"):
            continue
        cnt = prop(blk, "输入槽位个数")
        if not cnt.isdigit():
            continue
        slots = [n for n, _b in child_blocks(blk) if n.startswith("检测结果接收槽位")]
        if len(slots) != int(cnt):
            print("  WARN %-22s 输入槽位个数=%s，实际接收槽位 %d 个（%s）"
                  % (name, cnt, len(slots), ", ".join(slots) or "无"))
            warns.append(name)

    for message in po.connection_messages(src):
        print("  " + message)
        if message.startswith("FAIL"):
            fails.append(message)
        elif message.startswith("WARN"):
            warns.append(message)
    print("\n结论: %s（%d 项 FAIL，%d 项 WARN）"
          % ("有问题" if fails else "静态检查完成", len(fails), len(warns)))
    print("提示: 静态检查不能证明宿主槽位真实类型及画布锚点；WARN 项仍需核实。")
    return 4 if fails else 0


# ---------------------------------------------------------------- WebApi 服务
def _set_or_add(blk: str, prop: str, value: str) -> str:
    """把组件块里的属性写成 value；不存在则插到 <Component ...> 之后。"""
    pat = re.compile(r"<%s(?:\s[^>]*)?>\s*(?:<Val>(?:(?!</Val>)[\s\S])*?</Val>|<Val\s*/>)"
                     % re.escape(prop))
    m = pat.search(blk)
    if m:
        head = re.match(r"<%s(?:\s[^>]*)?>" % re.escape(prop), m.group(0)).group(0)
        return blk[:m.start()] + head + "<Val>%s</Val>" % value + blk[m.end():]
    head = re.match(r"<Component\b[^>]*>", blk)
    node = ('\n<%s type="1">\n<Val>%s</Val>\n<UILevel>0</UILevel>\n</%s>'
            % (prop, value, prop))
    return blk[:head.end()] + node + blk[head.end():]


def _webapi_target(s: str):
    """优先取实例块（WebApi服务-N），没有实例才退回工厂块。"""
    fallback = (None, -1, -1)
    for _top, depth, name, a, b in _tree(s):
        if depth != 0 or not name.startswith("WebApi服务"):
            continue
        if re.search(r"-\d+$", name):
            return name, a, b
        if fallback[0] is None:
            fallback = (name, a, b)
    return fallback


def webapi_set(project: str, on: bool, port: int | None, apply: bool) -> int:
    path = paths.project_file(project)
    s = read_text(path)
    name, a, b = _webapi_target(s)
    if name is None:
        print("工程 %s 里没有 WebApi服务-* 组件；先执行：" % path.name)
        print("  mvpcli mvp comp add %s WebApi服务 --from <样例实例>" % project)
        return 4
    blk = s[a:b]
    new = _set_or_add(blk, "启动服务", "true" if on else "false")
    lines = ["组件: %s" % name,
             "  启动服务 -> %s" % ("true" if on else "false")]
    if port:
        new = _set_or_add(new, "服务端口号", str(port))
        lines.append("  服务端口号 -> %d" % port)
    if new == blk:
        print("# %s / %s 无变化" % (path.name, name))
        return 0
    return po.protected_write(path, s[:a] + new + s[b:], lines, apply, baseline=s)


def autostart(project: str, port: int | None = None, off: bool = False,
              apply: bool = False) -> int:
    """一条命令完成：cfg 的 StartProject/AutoRun + 组件里的 启动服务。"""
    from . import cfgio

    path = paths.project_file(project)
    name, _a, _b = _webapi_target(read_text(path))
    if name is None and not off:
        print("工程 %s 里没有 WebApi服务-* 组件，先执行：" % path.name)
        print("  mvpcli mvp comp add %s WebApi服务 --from <样例实例>" % project)
        return 4

    pairs = ["StartProject=%s" % ("" if off else path.stem),
             "AutoRun=%s" % ("false" if off else "true")]
    rc = cfgio.set_values("mvp", pairs, apply=apply)
    if rc:
        return rc
    return webapi_set(project, not off, port, apply)


def webapi_status(project: str) -> int:
    from . import attrops
    path = paths.project_file(project)
    s = read_text(path)
    name, a, b = _webapi_target(s)
    if name is None:
        print("%s 没有 WebApi服务 组件" % path.name)
        return 4
    blk = s[a:b]
    on = mvp.get_prop(blk, "启动服务")
    port = mvp.get_prop(blk, "服务端口号")
    print("工程     : %s" % path.name)
    print("组件     : %s" % name)
    print("启动服务 : %s" % (on or "(未写入)"))
    print("端口     : %s" % (port or "(未写入)"))
    info = None
    try:
        base = attrops.discover(verbose=False)
        _st, data, _ = attrops._post(
            base + "get-components-list",
            attrops.ROUTES["get-components-list"], 2.0)
        info = {"base": base, "components": len((data or {}).get("compNames") or [])}
    except (SystemExit, Exception):
        info = None
    if info:
        print("运行态   : 在线 %s（%d 个组件）"
              % (info.get("base"), info.get("components") or 0))
    else:
        print("运行态   : 未监听（MVP 未启动 / 服务未开）")
    return 0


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


def _fmt_region(shape: str, value: str) -> str:
    """把 区域位置 展开成人能读的几何：有向线段 → 起点/终点/线宽。"""
    v = one_line(value)
    pts = re.findall(r"\((-?\d+),(-?\d+)\)", v)
    rest = re.sub(r"\(-?\d+,-?\d+\)", "", v).strip(" ,")
    if "有向线段" in (shape or "") and len(pts) >= 2:
        return "%s   起点(%s,%s) 终点(%s,%s)%s" % (
            v, *pts[0], *pts[1], (" 线宽 %s" % rest) if rest else "")
    if pts:
        return "%s   左上(%s,%s)" % (v, *pts[0])
    return v


def tool_info(project: str, tool: str, runtime: bool = False) -> int:
    path = paths.project_file(project)
    s = read_text(path)
    refs = _tool_refs(s)
    blk = _find_block(s, tool)
    if blk is None:
        raise SystemExit("工程里没有工具实例: %s" % tool)
    meta: dict[str, dict] = {}
    if runtime:
        from . import attrops
        meta = attrops.attr_meta(None, tool)
    print("# %s / %s" % (path.name, tool))
    if runtime:
        print("  运行时: %d 个属性带回类型/范围（平台原样返回）" % len(meta))
    if tool in refs:
        print("  挂载于: %s（图像处理对象列表）" % refs[tool])
    else:
        print("  提示: 没有检测器引用它，可能未接入检测链")
    shape = mvp.get_prop(blk, "区域形状") or ""
    for t, v in props_of(blk):
        if t == "用户注释":
            continue
        m = meta.get(t) or {}
        extra = ""
        if m.get("type") not in (None, ""):
            extra += "  [%s]" % m["type"]
        if m.get("range") not in (None, ""):
            extra += "  range=%s" % m["range"]
        if t == "区域位置":
            print("    %-24s = %s%s" % (t, _fmt_region(shape, v), extra))
            continue
        print("    %-24s = %s%s" % (t, one_line(v), extra))
    print("  改参数: mvpcli mvp comp set %s \"%s.<属性名>\" <值> --apply" % (path.stem, tool))
    return 0


def tool_move(project: str, inspector: str, tool: str, pos: str, apply: bool) -> int:
    """调整工具在检测器 图像处理对象列表 里的顺序（pos: 1-based 序号 / up/down/first/last）。"""
    s = read_text(paths.project_file(project))
    blk = _find_block(s, inspector)
    if blk is None:
        raise SystemExit("工程里没有检测器: %s" % inspector)
    raw = mvp.get_prop(blk, "图像处理对象列表")
    if not raw:
        raise SystemExit("%s 没有 图像处理对象列表" % inspector)
    items = [x for x in raw.split(";") if x]
    if tool not in items:
        raise SystemExit("%s 不在 %s 的图像处理对象列表里（现有: %s）"
                         % (tool, inspector, ";".join(items)))
    i = items.index(tool)
    key = pos.strip().lower()
    if key in ("up", "down", "first", "last"):
        j = {"up": max(0, i - 1), "down": min(len(items) - 1, i + 1),
             "first": 0, "last": len(items) - 1}[key]
    elif key.isdigit() and 1 <= int(key) <= len(items):
        j = int(key) - 1
    else:
        raise SystemExit("位置应为 1..%d 的序号，或 up/down/first/last，收到: %s"
                         % (len(items), pos))
    if j == i:
        print("# %s 已在第 %d 位，无需调整" % (tool, i + 1))
        return 0
    items.insert(j, items.pop(i))
    print("# %s: 第 %d 位 -> 第 %d 位（列表共 %d 项）" % (tool, i + 1, j + 1, len(items)))
    return po.set_prop(project, "%s.图像处理对象列表" % inspector,
                       ";".join(items) + ";", apply=apply)


def tool_set(project: str, key: str, value: str, apply: bool,
             select: str | None = None, all_tools: bool = False) -> int:
    if select or all_tools:
        return _tool_set_many(project, key, value, select, all_tools, apply)
    tool, _, prop = key.partition(".")
    if not prop:
        raise SystemExit("格式应为 工具名.属性名，收到: %s" % key)
    s = read_text(paths.project_file(project))
    if _find_block(s, tool) is None:
        raise SystemExit("工程里没有工具实例: %s" % tool)
    if tool not in _tool_refs(s):
        print("注意: %s 当前没有被任何检测器引用（写入仍会执行）" % tool)
    return po.set_prop(project, key, value, apply=apply)


def _tool_set_many(project: str, prop: str, value: str, select: str | None,
                   all_tools: bool, apply: bool) -> int:
    """一次给多个工具改同一个参数（9 把刀各改一遍的替代）。

    只改文本一次、备份一次、落盘一次。没有该属性的工具**跳过并逐条列出**
    （同一条命令能一次推进），但一个能改的都没有时直接报错，不假装成功。
    """
    if "." in prop:
        raise SystemExit("批量模式只写属性名，不要组件前缀: %s（例: tool set 工程 "
                         "最小边缘强度 15 --all）" % prop)
    path = paths.project_file(project)
    s = read_text(path)
    mounted = list(dict.fromkeys(_tool_refs(s)))
    if not mounted:
        raise SystemExit("工程里没有工具挂在任何检测器的 图像处理对象列表 上")
    if select:
        try:
            pat = re.compile(select)
        except re.error as e:
            raise SystemExit("--select 正则不合法: %s（%s）" % (select, e))
        targets = [n for n in mounted if pat.search(n)]
        if not targets:
            raise SystemExit("--select %r 没有匹配到工具（现有 %d 个: %s）"
                             % (select, len(mounted), ", ".join(mounted[:10])))
    else:
        targets = mounted
    blank = [t for t in targets if not _find_block(s, t)]
    if blank:
        raise SystemExit("这些工具实例在工程里找不到对应组件块: %s" % ", ".join(blank))

    usable = [t for t in targets if mvp.get_prop(_find_block(s, t), prop) is not None]
    skipped = [t for t in targets if t not in usable]
    if not usable:
        lines = ["这些工具都没有属性 %s，整批未执行: %s" % (prop, ", ".join(skipped))]
        for t in skipped[:3]:
            props = [p for p, _v in props_of(_find_block(s, t))][:12]
            lines.append("  %s 现有属性: %s" % (t, ", ".join(props) or "(无)"))
        if len(skipped) > 3:
            lines.append("  ... 另有 %d 个同类工具（用 `tool info` 逐个看）" % (len(skipped) - 3))
        raise SystemExit("\n".join(lines))
    for t in skipped:
        have = [p for p, _v in props_of(_find_block(s, t))][:8]
        print("跳过 %s：没有属性 %s（现有: %s）" % (t, prop, ", ".join(have) or "(无)"))

    cur = s
    summary = ["批量改工具参数: %s = %s（目标 %d 个，跳过 %d 个）"
               % (prop, value, len(usable), len(skipped))]
    for t in usable:
        blk = _find_block(cur, t)
        old = mvp.get_prop(blk, prop)
        cur = cur.replace(blk, mvp.set_prop(blk, prop, value), 1)
        summary.append("  %s: %s -> %s" % (t, one_line(old), value))
    if cur == s:
        print("# 目标工具的值已经是 %s，无需写入" % value)
        return 0
    return po.protected_write(path, cur, summary, apply, baseline=s)


# ---------------------------------------------------------------- 槽位连线
def route_list(project: str) -> int:
    return po.routes(project)


def _add_route_prop(blk: str, endpoints: str) -> str:
    """在发送槽块里补一个 <接收槽位列表>（位置对齐平台的 用户注释/区域位置 之后）。"""
    nl = "\r\n" if "\r\n" in blk else "\n"
    node = ('<接收槽位列表 type="1">' + nl + '<Val>' + endpoints + '</Val>' + nl
            + '<UILevel>0</UILevel>' + nl + '</接收槽位列表>' + nl)
    for tag in ("区域位置", "用户注释"):
        m = re.search(r"<" + tag + r"(?:\s[^>]*)?>.*?</" + tag + r">\s*", blk, flags=re.S)
        if m:
            return blk[:m.end()] + node + blk[m.end():]
    m = re.search(r"<Component\b[^>]*>\s*", blk, flags=re.S)
    return blk[:m.end()] + node + blk[m.end():]


def _checked_line_points(value: str) -> str:
    if not re.fullmatch(r"\s*\d+\s*,(?:\s*\(-?\d+\s*,\s*-?\d+\)\s*,?)+\s*", value):
        raise SystemExit("连线坐标格式应为 n,(x1,y1),(x2,y2),…，收到: %s" % value)
    pts = [(int(x), int(y)) for x, y in re.findall(r"\((-?\d+)\s*,\s*(-?\d+)\)", value)]
    if len(pts) < 2 or int(value.split(",", 1)[0]) != len(pts):
        raise SystemExit("连线点数必须与坐标对数相同且至少为2")
    for a, b in zip(pts, pts[1:]):
        if a == b or (a[0] != b[0] and a[1] != b[1]):
            raise SystemExit("连线必须正交且不能包含零长度线段")
    if pts[-1][0] <= pts[0][0]:
        raise SystemExit("连线应从左向右；请先调整组件布局及槽口锚点")
    return str(len(pts)) + "," + "".join("(%d,%d)," % p for p in pts)


def _add_connection_line(s: str, send: str, recv: str, slot_type: str,
                         points: str | None, reference: str | None):
    comps = dict(mvp.components(s))
    existing = next((n for n, b in comps.items()
                     if re.fullmatch(r"槽位连接线-\d+", n)
                     and mvp.get_prop(b, "发送槽位") == send
                     and mvp.get_prop(b, "接收槽位") == recv), None)
    if existing:
        blk = comps[existing]
        if mvp.get_prop(blk, "槽位类型") != slot_type:
            raise SystemExit("已有连线 %s 类型为 %s，与 --type %s 不同，拒绝静默改型"
                             % (existing, mvp.get_prop(blk, "槽位类型"), slot_type))
        new_blk = mvp.set_prop(blk, "区域位置", points) if points else blk
        return s.replace(blk, new_blk, 1), existing
    if not points:
        raise SystemExit("新连线 %s → %s 需要 --points；请使用已核实的槽口锚点，"
                         "不从组件边框/中心猜坐标" % (send, recv))
    if "槽位连接线" not in comps:
        source = dict(mvp.components(reference or ""))
        if "槽位连接线" not in source:
            raise SystemExit("工程没有槽位连接线工厂；请加 --from-project <含该工厂的工程>")
        factory = mvp.set_prop(source["槽位连接线"], "创建的组件", "")
        s += ("\r\n" if "\r\n" in s else "\n") + factory
    name = "槽位连接线-%d" % editops._next_id(s)
    nl = "\r\n" if "\r\n" in s else "\n"
    s += nl + mvp.line_node(name, send, recv, slot_type, points).replace("\r\n", nl) + nl
    made = editops._get_list(s, "槽位连接线", "创建的组件")
    return editops._set_list(s, "槽位连接线", "创建的组件", made + [name]), name


def _remove_connection_lines(s: str, names: list[str]) -> str:
    for name in names:
        s = s.replace(mvp.block(s, name), "", 1)
    for owner, prop in (("槽位连接线", "创建的组件"), ("组件管理器", "工程界面的组件")):
        if owner not in dict(mvp.components(s)):
            continue
        items = editops._get_list(s, owner, prop)
        if any(n in items for n in names):
            s = editops._set_list(s, owner, prop, [n for n in items if n not in names])
    return s


def route_set(project: str, key: str, endpoints: str | None, apply: bool,
              create: bool = False, line: bool = False, slot_type: str = "1",
              clear: bool = False, line_points: list[str] | None = None,
              from_project: str | None = None) -> int:
    """key = 发送槽名，或 '组件:发送槽' 精确定位；endpoints = '接收组件:接收槽;' 形式。

    没有 <接收槽位列表> 的发送槽（如“检测结果发送槽”）只有加 --create 才补建该属性。
    数据路由以这个属性为准；画布上的“槽位连接线”只是绘制/登记，不补画不影响运行时
    路由（AGENTS §2.2、§6）。--clear 清空该槽位的全部接收端。
    """
    if clear:
        if endpoints:
            raise SystemExit("--clear 与接收端参数不能同时给")
        endpoints = ""
    if endpoints is None:
        raise SystemExit("缺少接收端列表；清空路由请用 --clear")
    eps = [x.strip() for x in endpoints.split(";") if x.strip()]
    if len(eps) != len(set(eps)):
        raise SystemExit("接收端重复，拒绝建立重复路由")
    for ep in eps:
        if ep.count(":") != 1 or not all(ep.split(":")):
            raise SystemExit("接收端格式应为 组件:槽位，收到: %s" % ep)
    if (line_points is not None or from_project) and not line:
        raise SystemExit("--points / --from-project 需要与 --line 一起使用")
    if line and slot_type not in SLOT_TYPES:
        raise SystemExit("--type 必须是 %s 之一" % "/".join(SLOT_TYPES))
    if line_points is not None and len(line_points) != len(eps):
        raise SystemExit("--points 必须按接收端顺序逐条提供（%d 个接收端）" % len(eps))
    points = [_checked_line_points(v) for v in line_points] if line_points is not None else None
    path = paths.project_file(project)
    s = read_text(path)
    reference = read_text(paths.project_file(from_project)) if from_project else None
    endpoints = ";".join(eps) + (";" if eps else "")
    # 接收端必须真实存在，避免 --create 把拼错的槽位名写进路由
    for ep in [x.strip() for x in endpoints.split(";") if x.strip()]:
        if ":" not in ep:
            raise SystemExit("接收端格式应为 组件:槽位，收到: %s" % ep)
        target, target_slot = ep.split(":", 1)
        tb = dict(mvp.components(s)).get(target)
        if tb is None:
            raise SystemExit("接收端顶层组件不存在: %s" % target)
        kids = [n for n, _b in child_blocks(tb)]
        if kids and target_slot not in kids:
            raise SystemExit("%s 里没有槽位 %s（现有: %s）"
                             % (target, target_slot, ", ".join(kids)))
        if not kids:
            print("提示: %s 在 XML 里没有子槽位块，无法校验槽位 %s 是否存在"
                  % (target, target_slot))
    comp_name, _, slot_name = key.partition(":")
    blk = None
    parent = None
    send_ref = key
    if slot_name:
        try:
            parent = mvp.block(s, comp_name)
        except AssertionError:
            raise SystemExit("顶层组件不存在: %s" % comp_name)
        try:
            blk = mvp.child_block(parent, slot_name)
        except AssertionError:
            raise SystemExit("组件 %s 下没有槽位: %s" % (comp_name, slot_name))
    else:
        owners = []
        for top, _d, _n, a, b in _tree(s):
            for kn, kb in child_blocks(s[a:b]):
                if kn == key:
                    owners.append((top, kb))
        if not owners:
            raise SystemExit("找不到发送槽: %s（用 `mvpcli mvp route list` 看现有路由）" % key)
        if len(owners) > 1:
            raise SystemExit("槽位名 %s 出现在多个组件中，请写成 组件:槽位，例如: %s:%s"
                             % (key, owners[0][0], key))
        blk = owners[0][1]
        send_ref = "%s:%s" % (owners[0][0], key)
        if s.count(blk) != 1:
            raise SystemExit("发送槽文本在工程中不唯一，为安全拒绝改写（请用 组件:槽位 精确定位）")

    old = mvp.get_prop(blk, "接收槽位列表")
    if old is None and not create:
        raise SystemExit("发送槽 %s 没有 <接收槽位列表>；新建路由请加 --create"
                         "（只补数据路由，画布连线需在平台里补画）" % key)
    new_blk = (mvp.set_prop(blk, "接收槽位列表", endpoints) if old is not None
               else _add_route_prop(blk, endpoints))
    if parent is not None:
        # 同名发送槽在多个组件里内容可能完全一致，必须回到父组件内替换
        if s.count(parent) != 1:
            raise SystemExit("组件 %s 的文本在工程中不唯一，为安全拒绝改写" % comp_name)
        new_parent = parent.replace(blk, new_blk, 1)
        new_s = s.replace(parent, new_parent, 1)
    else:
        new_s = s.replace(blk, new_blk, 1)
    summary = ["  %s 接收槽位列表: %s  ->  %s" % (key, "(无)" if old is None else old, endpoints)]
    removed, seen = [], set()
    for name, lb in mvp.components(new_s):
        if not re.fullmatch(r"槽位连接线-\d+", name) or mvp.get_prop(lb, "发送槽位") != send_ref:
            continue
        recv = mvp.get_prop(lb, "接收槽位")
        if recv not in eps or recv in seen:
            removed.append(name)
        seen.add(recv)
    if removed:
        new_s = _remove_connection_lines(new_s, removed)
        summary.append("  同步移除旧线及登记: %s" % ", ".join(removed))
    if line:
        for i, recv in enumerate(eps):
            new_s, lname = _add_connection_line(new_s, send_ref, recv, slot_type,
                                                points[i] if points is not None else None, reference)
            summary.append("  连线: %s → %s (%s)" % (send_ref, recv, lname))
        summary.append("  坐标仅做静态检查；重开工程后仍需目视确认每个端点贴合真实槽口")
    elif eps:
        summary.append("  未补缺失画布线；使用 --line --points 可同步全部接收端，"
                       "严格校验会报告缺线")
    if new_s == s:
        print("路由与连线未变化，无需写盘")
        return 0
    return protected_write(path, new_s, summary, apply, baseline=s)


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
                            "  说明: 该属性的值将实时取自 %s（<Val> 仅作初值）" % source], apply,
                           baseline=s)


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
                            % (comp, prop, one_line(_val_text(m.group(1))))], apply,
                           baseline=s)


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


def _align_console_cp():
    """把控制台代码页临时对齐到 ANSI 代码页（返回旧值，无法调整时返回 None）。"""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        acp = k32.GetACP()
        old = k32.GetConsoleCP()
        if old and old != acp and k32.SetConsoleCP(acp):
            return old
    except Exception:  # noqa: BLE001
        pass
    return None


def _restore_console_cp(old) -> None:
    if old is None:
        return
    try:
        import ctypes
        ctypes.windll.kernel32.SetConsoleCP(old)
    except Exception:  # noqa: BLE001
        pass


def _script_attr_pairs(project: str, script: Path) -> tuple[list[str], str]:
    """从工程里取脚本组件 + 其 工具列表 内工具的标量属性，转成 --attr 需要的 key=value。"""
    s = read_text(paths.project_file(project))
    owner = None
    for name, blk in mvp.components(s):
        src = (mvp.get_prop(blk, "组件源代码文件") or "").strip()
        if src and Path(src).name == script.name:
            owner = (name, blk)
            break
    if owner is None:
        raise SystemExit("工程 %s 里没有组件的 组件源代码文件 指向 %s" % (project, script.name))
    name, blk = owner
    pairs: dict[str, str] = {}

    def collect(prefix: str, block: str) -> None:
        for t, v in props_of(block):
            if t in ("用户注释", "区域位置", "组件源代码文件"):
                continue
            pairs["%s.%s" % (prefix, t)] = one_line(v)

    collect(name, blk)
    for tool in [x for x in (mvp.get_prop(blk, "工具列表") or "").split(";") if x]:
        tb = _find_block(s, tool)
        if tb:
            collect(tool, tb)
    return ["%s=%s" % (k, v) for k, v in pairs.items()], name


def script_test(script: str, attrs: list[str], timeout: float,
                project: str | None = None) -> int:
    """MVPScriptTest.exe 是离线宿主：libtcc JIT + Mock，不启动 GUI。

    局限（TccTest 自动测试规则）：Mock 不代表生产 ABI、数据所有权与通讯。
    --project 会把工程的脚本组件属性与其 工具列表 内工具属性作为 --attr 预置，
    解决“Mock 默认工具列表与工程不一致”的问题（G5）；显式 --attr 优先。
    """
    exe = paths.BIN / "MVPScriptTest.exe"
    if not exe.exists():
        raise SystemExit("找不到 %s" % exe)
    p = Path(script)
    if not p.exists():
        p = paths.BIN / script
    if not p.exists():
        raise SystemExit("脚本不存在: %s" % script)
    merged: dict[str, str] = {}
    if project:
        pairs, owner = _script_attr_pairs(project, p)
        for item in pairs:
            k, _, v = item.partition("=")
            merged[k] = v
        print("# 已从工程 %s 加载 %d 个属性（组件 %s）" % (project, len(merged), owner))
        raw = p.read_bytes()
        text = ""
        for enc in ("gbk", "utf-8-sig", "utf-8"):
            try:
                text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        if re.search(r'SET_ATTR_VAL\(\s*"工具列表"', text):
            print("# 注意: 脚本 main() 里有 SET_ATTR_VAL(\"工具列表\", ...)，会覆盖工程值；"
                  "Mock 仍按脚本默认列表运行。请把脚本默认列表与工程对齐，"
                  "或用 --attr 预置对应工具的 边距。")
    for a in attrs:
        k, _, v = a.partition("=")
        merged[k] = v
    attr_args = ["%s=%s" % (k, v) for k, v in merged.items()]
    if sum(len(x) + 8 for x in attr_args) > 30000:
        raise SystemExit("--project 加载的属性过多（约 %d 字节），请减少 工具列表 项或改用 --attr"
                         % sum(len(x) + 8 for x in attr_args))
    cmd = [str(exe), str(Path(script) if Path(script).exists() else p)]
    for a in attr_args:
        cmd += ["--attr", a]
    print("$ (cwd=%s) %s" % (paths.BIN, " ".join(cmd)))
    # MVPScriptTest 用 GetConsoleCP() 解释 argv，但 CRT 实际按 ANSI 代码页（GetACP）
    # 转换参数；终端设成 UTF-8(65001) 时中文属性会被转成 '?'（B2）。运行时属性
    # 必须在宿主里生效，这里把控制台代码页临时对齐到 ACP，跑完立即还原。
    restore_cp = _align_console_cp()
    try:
        r = subprocess.run(cmd, cwd=str(paths.BIN), timeout=timeout)
    except subprocess.TimeoutExpired:
        print("超时（%.0fs），脚本可能在等待输入" % timeout)
        return 124
    finally:
        _restore_console_cp(restore_cp)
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
    """登录框发 WM_COMMAND 1（确定）。管理员进程内直接发，不走 UI 桥。"""
    from . import elevate
    if elevate.is_admin():
        h = _wait_window("mvp", "登录", 5)
        if not h:
            print("没找到标题含“登录”的窗口（可能已经登录）。")
            return 3
        print("发送 IDOK 给登录框 handle=%d ..." % h)
        procs.send_command(h, procs.IDOK)
        return 0
    from . import uiops
    print("发送 IDOK 给登录框...")
    return uiops.client(["--op", "command", "--process", "MVPlatform", "--command", "1"])


def _dialog_project_text(path: Path) -> str:
    """返回 MVP 文件对话框应填写的值：工程目录内用文件名，外部工程用绝对路径。"""
    try:
        if path.resolve().parent == paths.PROJECT_DIR.resolve():
            return path.name
    except OSError:
        pass
    return str(path)


def run_open(project: str, handle: int | None, title: str) -> int:
    """打开工程：ID_FILE_OPEN(57601) → 对话框 Edit 1045 填文件名 → IDOK(1)。"""
    from . import uiops
    path = paths.project_file(project)
    dialog_text = _dialog_project_text(path)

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
    print("步骤3: 对话框 handle=%d，Edit(1045) 填 %s" % (handle, dialog_text))
    rc = uiops.client(["--op", "text", "--process", "MVPlatform",
                       "--handle", str(handle), "--control-id", "1045", "--text", dialog_text])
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
    """工具栏“启动”：优先按按钮文字自动定位，失败才退回相对坐标。

    实测：DLL/组件是在点“启动”时才加载并实例化的，所以这个按钮是运行闭环的关键。
    """
    return _toolbar_click("启动", x, y)


def run_stop(x: float | None, y: float | None) -> int:
    return _toolbar_click("停止", x, y)


def _wait_window(key: str, needle: str, timeout: float) -> int | None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        h = procs.find_window(key, needle)
        if h:
            return h
        time.sleep(0.4)
    return None


def _wait_open_dialog(timeout: float) -> int | None:
    """找**可见**的“打开工程”对话框（class #32770）。

    注意：进程里可能已存在一个**隐藏**的 CFileDialog 模板窗，必须排除，
    否则会把文件名填到隐藏控件上，提交时平台报“工程文件为空”。
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        for p in procs.running("mvp"):
            for h, _t, cls in procs.top_windows(p.pid):
                if cls != "#32770" or not procs.is_window_visible(h):
                    continue
                return h
        time.sleep(0.4)
    return None


def _title_matches_project(title: str, path: Path) -> bool:
    if " - " not in title:
        return False
    name = title.split(" - ", 1)[1].strip()
    return name.casefold() in {path.name.casefold(), path.stem.casefold()}


def start_project(project: str, run: bool, extra_args: list[str] | None = None,
                  dry_run: bool = False) -> int:
    """实测正确的 MVP 启动流程（StartProject 自动加载会把工程开两遍并停在空壳）：
    清空 StartProject → 启动 → 登录确定 → 文件→打开 工程 → 可选点“启动”。
    """
    from . import cfgio

    if dry_run:
        print("DRY-RUN: 清空 StartProject → 启动 → 登录确定 → 文件→打开 %s → %s"
              % (project, "点工具栏启动" if run else "不运行"))
        return 0
    if procs.running("mvp"):
        print("MVP 已在运行：先 `mvpcli mvp stop`，再走这条启动流程。")
        return 3
    path = paths.project_file(project)
    print("提示: 为走正确的“打开”流程，会先把 MVPlatform.cfg 的 StartProject 清空"
          "（cfg 写入前会备份到 VisionCLI\\.backups）；这是全局配置，会同时影响手工启动。")
    cfgio.set_values("mvp", ["StartProject="], apply=True)

    rc = procs.start("mvp", extra_args or [])
    if rc:
        return rc

    login = _wait_window("mvp", "登录", 25)
    if login:
        print("确认登录框（WM_COMMAND 1）...")
        procs.send_command(login, procs.IDOK)
    main = _wait_window("mvp", "MVPlatform", 25)
    if not main:
        print("没等到 MVPlatform 主窗口。")
        return 5
    time.sleep(1.5)     # 等主框架初始化完，太早发 ID_FILE_OPEN 会只建出隐藏对话框

    rc = open_project(project, submit=True)
    if rc:
        return rc

    deadline = time.time() + 40
    while time.time() < deadline:
        for p in procs.running("mvp"):
            if any(_title_matches_project(t, path) for t in procs.titles_of(p.pid)):
                print("工程已打开: %s" % path.name)
                moved = procs.bring_on_screen("mvp")
                if moved and moved.get("moved"):
                    print("  平台窗口原在屏幕外/最小化，已挪回屏幕内: %s" % (moved["to"],))
                if not run:
                    print("  提示: 相机采集要 `mvp attr set <相机组件>.启停开关=true`，"
                          "否则不会出图（日志也不会报错）。")
                    return 0
                rc = _ensure_project_running(path)
                if rc == 0:
                    _auto_start_cameras()
                    print("采集帧数仅表示相机送图，不代表检测结果已验证。")
                return rc
        time.sleep(0.5)
    print("40 秒内窗口标题里没有出现 %s，工程可能没打开。" % path.stem)
    return 5


def _ensure_project_running(path: Path) -> int:
    from . import attrops

    try:
        base = attrops.discover(verbose=False)
    except SystemExit as e:
        print("WebApi 不可用，改用工具栏启动并检查本次运行日志: %s" % e)
        return run_start(None, None)

    deadline = time.monotonic() + 8.0
    requested = False
    state = None
    try:
        while time.monotonic() < deadline:
            _st, data, _ = attrops._post(
                base + "get-attributes",
                {"attrNames": ["组件管理器.当前工程名称", "组件管理器.工作状态"]}, 3.0)
            values = data.get("attrVals") if isinstance(data, dict) else None
            if not isinstance(values, list) or len(values) != 2:
                print("WebApi 未返回完整工程身份和工作状态，未确认运行。")
                return 5
            name, state = values
            if not isinstance(name, str) or name.casefold() not in {
                    path.name.casefold(), path.stem.casefold()}:
                print("WebApi 当前工程 %r 与目标 %r 不符，未写入启停开关。" % (name, path.name))
                return 5
            if state == "正在运行":
                print("工程运行已确认：组件管理器.工作状态=正在运行。")
                return 0
            if state == "空闲状态" and not requested:
                rc = attrops.set_attrs(base, ["组件管理器.启停开关=true"])
                if rc:
                    return rc
                requested = True
            time.sleep(0.2)
    except SystemExit as e:
        print("工程运行状态确认失败: %s" % e)
        return 5
    print("8 秒内未确认工程进入运行态（工作状态=%r），不按加载日志判定成功。" % state)
    return 5


def _auto_start_cameras() -> int:
    """把工程里的相机拉起来（启停开关=true），并回报帧数是否在增长。

    实测坑：不设 启停开关 时相机永远不送图，检测器不处理、snap 取图必空，
    而且日志里没有任何报错，只能靠人去猜。
    """
    from . import attrops
    try:
        base = attrops.discover(verbose=False)
        _st, data, _ = attrops._post(base + "get-components-list",
                                     attrops.ROUTES["get-components-list"], 3.0)
    except SystemExit as e:
        print("  相机自启跳过：%s" % e)
        return 0
    cams = [n for n in (data or {}).get("compNames") or [] if "相机" in n]
    if not cams:
        return 0
    started = []
    for cam in cams:
        try:
            attrops.set_attrs(base, ["%s.启停开关=true" % cam])
            started.append(cam)
        except SystemExit as e:
            print("  相机 %s 启停开关设置失败：%s" % (cam, e))
    if not started:
        return 0
    print("已拉起相机: %s" % ", ".join(started))
    before = _frame_counts(base, started)
    time.sleep(2.0)
    after = _frame_counts(base, started)
    for cam in started:
        b, a = before.get(cam), after.get(cam)
        if b is None or a is None:
            continue
        print("  %s 发送帧数: %s -> %s %s" % (cam, b, a, "（在增长）" if a != b else "（未增长）"))
    return 0


def _frame_counts(base: str, cams: list[str]) -> dict:
    from . import attrops
    keys = ["%s.发送帧数" % c for c in cams]
    try:
        _st, data, _ = attrops._post(base + "get-attributes",
                                     dict(attrops.ROUTES["get-attributes"], attrNames=keys), 3.0)
    except SystemExit:
        return {}
    vals = (data or {}).get("attrVals") or []
    return {c: (vals[i] if i < len(vals) else None) for i, c in enumerate(cams)}


_LOAD_MARKERS = ("成功加载动态链接库", "constructor done", "SetOnline called",
                 "启动web服务成功")
# 点工具栏“启动”后平台打的是 OnStartWorking（实测 10-22-38 一行）；
# 加载工程的标记在打开工程时就已经出现过，不能拿来判定这次点击是否生效。
_RUN_MARKERS = ("OnStartWorking", "OnStartWork", "开始运行", "启动运行")


def _new_log_text(since: int) -> str:
    p = paths.LOG_DIR / (time.strftime("%Y%m%d") + ".log")
    try:
        raw = p.read_bytes()
    except OSError:
        return ""
    return raw[max(0, since):].decode("gbk", errors="replace")


def _wait_run_markers(since: int, timeout: float = 8.0,
                      markers: tuple[str, ...] = _LOAD_MARKERS) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        text = _new_log_text(since)
        if any(m in text for m in markers):
            return True
        time.sleep(0.4)
    return False


def _toolbar_click(label: str, x: float | None = None, y: float | None = None) -> int:
    from . import elevate, procs, stateops, uiops

    hwnd = procs.main_window("mvp")
    if hwnd is None:
        print("没有找到 MVPlatform 主窗口：先 `mvpcli mvp start` 启动平台并打开工程。")
        return 5

    admin = elevate.is_admin()
    rect = procs.window_rect(hwnd)
    if procs.is_iconic(hwnd) or procs.is_offscreen(rect):
        if admin:
            print("平台窗口最小化/在屏幕外 %s，直接恢复并挪回屏幕内 ..." % (rect,))
            procs.bring_on_screen("mvp")
        else:
            print("平台窗口最小化/在屏幕外，先经管理员 UI 桥恢复 ...")
            if uiops.ensure_bridge():
                uiops.client(["--op", "restore", "--process", "MVPlatform"])
            procs.bring_on_screen("mvp")   # SW_RESTORE 不改坐标，必须再改一次位置
        time.sleep(1.0)
        hwnd = procs.main_window("mvp")
        if hwnd is None or procs.is_iconic(hwnd) or procs.is_offscreen(procs.window_rect(hwnd)):
            print("窗口仍未回到屏幕内（可能被放在隐藏桌面上）。"
                  "请改用 `mvpcli --elevate mvp start` 启动平台。")
            return 5

    # 无组件的工程启动后日志不会出现加载标记，跳过效果校验
    skip_verify = False
    proj = stateops._project_name()
    if proj:
        try:
            s = read_text(paths.project_file(proj))
            skip_verify = len(mvp.components(s)) <= 1
        except SystemExit:
            pass

    print("点击工具栏“%s” ..." % label)
    tool = next((h for h, text, cls, _r in procs.child_windows(hwnd)
                 if text == "Standard" and "ToolBar" in cls), None)
    before = procs.log_size()
    if admin:
        # 管理员进程直接发真实鼠标输入：MFC 工具栏不认 PostMessage 的按下/抬起
        names = {"启动": ("启动", "开始", "运行"), "停止": ("停止", "暂停", "结束")}.get(
            label, (label,))
        btn = procs.find_toolbar_button(tool, names) if tool else None
        if btn is not None and not btn.get("enabled"):
            print("工具栏按钮『%s』当前是灰色不可用（工程可能还没加载完）。" % btn.get("text"))
            return 5
        if btn is not None and x is None:
            cx = (btn["rect"][0] + btn["rect"][2]) // 2
            cy = (btn["rect"][1] + btn["rect"][3]) // 2
            print("  按文字定位到按钮『%s』id=%d，客户区 (%d,%d)"
                  % (btn.get("text"), btn.get("id"), cx, cy))
            pos = procs.real_click_px(tool, cx, cy)
        elif x is None and tool is not None and label == "启动":
            # CMFCToolBar 不支持 TB_GETBUTTON，只能从截图里找绿色三角
            img = procs.grab_window(hwnd)
            pt = None
            if img:
                tl, tt, tr, tb = procs.window_rect(tool)
                pt = procs.find_green_click(img, (tl - img["left"], tt - img["top"],
                                                  tr - img["left"], tb - img["top"]))
            if pt:
                sx, sy = img["left"] + pt[0], img["top"] + pt[1]
                print("  按截图像素定位到绿色“启动”按钮，屏幕坐标 (%d,%d)" % (sx, sy))
                pos = procs.real_click_screen(sx, sy, hwnd)
            else:
                print("  截图里没找到绿色“启动”按钮，回退相对坐标。")
                pos = procs.real_click(tool, 0.680, 0.52)
        else:
            rx = 0.680 if x is None else x
            ry = 0.52 if y is None else y
            print("  没按文字定位到按钮，回退相对坐标 (%.3f, %.3f)" % (rx, ry))
            pos = procs.real_click(tool or hwnd, rx, ry)
        if pos is None:
            print("真实点击失败（拿不到窗口客户区）。")
            return 5
        print("  真实点击 toolbar=%s 屏幕坐标 (%d,%d)" % (tool or "-", pos[0], pos[1]))
        rc = 0
    else:
        if not uiops.ensure_bridge():
            print("点击界面需要管理员权限；UI 桥也没能启动（UAC 被取消？）。")
            return 5
        out = uiops.client_capture(["--op", "inspect", "--process", "MVPlatform"])
        handle = _find_node_handle(out, "Standard") if out else None
        args = ["--op", "click", "--process", "MVPlatform",
                "--x", str(0.680 if x is None else x), "--y", str(0.52 if y is None else y),
                "--real"]
        if handle is not None:
            args += ["--handle", str(handle)]
        rc = uiops.client(args)
    if rc == 0 and label == "启动" and not skip_verify:
        if _wait_run_markers(before, 8.0, _RUN_MARKERS):
            print("启动已确认：日志出现 OnStartWorking（平台已进入运行态）。")
        else:
            print("点击已发送，但 8 秒内日志没有出现 OnStartWorking —— 平台很可能仍停在编辑态。")
            print("  常见原因：窗口最小化/在屏幕外、登录框未确认、工具栏按钮位置与坐标不符。")
            print("  排查：mvpcli window inspect --process MVPlatform / mvpcli mvp state")
            return 5
    elif rc == 0 and label == "启动":
        print("该工程没有组件，启动效果无法从日志确认（已跳过校验）。")
    return rc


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


def open_project(project: str, submit: bool = True) -> int:
    """打开工程（管理员进程内直接发消息，不依赖 UI 桥）。

    ID_FILE_OPEN(57601) → 等可见对话框 → 填文件名 → 点“确定”。
    ``submit=False`` 只把对话框打开并列控件，用于核对界面。
    """
    from . import elevate

    if not elevate.is_admin():
        print("打开工程要在管理员进程里发消息（UIPI 限制）；请用 `mvpcli --elevate ...`。")
        return 5
    path = paths.project_file(project)
    main = _wait_window("mvp", "MVPlatform", 5)
    if not main:
        login = _wait_window("mvp", "登录", 3)
        if login:
            print("先确认登录框（WM_COMMAND 1）...")
            procs.send_command(login, procs.IDOK)
            main = _wait_window("mvp", "MVPlatform", 15)
    if not main:
        print("MVPlatform 主窗口不存在。")
        return 5
    time.sleep(1.0)
    print("发送 ID_FILE_OPEN(57601) 给 handle=%d ..." % main)
    procs.send_command(main, procs.ID_FILE_OPEN)
    dlg = _wait_open_dialog(12)
    if not dlg:
        print("没等到可见的“打开”对话框。")
        return 5
    kids = procs.child_windows(dlg)
    print("对话框 handle=%d，%d 个直接子控件：" % (dlg, len(kids)))
    for ch, text, cls, _r in kids:
        print("  %-10d id=%-5d %-12s %r vis=%s"
              % (ch, procs.ctrl_id(ch), cls, text, procs.is_window_visible(ch)))
    edit = next((h for h, _t, cls, _r in kids
                 if cls == "Edit" and procs.is_window_visible(h)), None)
    lb = next((h for h, _t, cls, _r in kids if cls == "ListBox"), None)
    names = procs.listbox_items(lb) if lb else []
    if names and not any(n.strip() for n in names):
        names = []      # 自绘列表读不到文字，改走逐个试选
    if names:
        print("工程列表(%d): %s" % (len(names), ", ".join(names[:12])))
    if not submit:
        print("（--no-submit：已停在对话框，未提交）")
        return 0
    if edit is None:
        print("找不到文件名编辑框，未提交打开请求。")
        return 5
    dialog_text = _dialog_project_text(path)
    if not procs.set_window_text(edit, dialog_text):
        print("写入文件名失败，未提交打开请求。")
        return 5
    got = procs.get_window_text(edit).strip()
    print("文件名读回: %r" % got)
    if got.casefold() != dialog_text.casefold():
        print("文件名读回与目标不一致，未提交；不猜列表顺序或追加字符。")
        return 5
    ok = next((h for h, t, cls, _r in kids
               if cls == "Button" and procs.is_window_visible(h)
               and ("确" in t or "打开" in t)), None)
    if not ok:
        print("找不到“确定/打开”按钮。")
        return 5
    print("提交：点“确定” ...")
    procs.click_button(ok)
    # 平台若拒绝（“工程文件为空”等），把提示框关掉并直接报错
    deadline = time.time() + 8
    while time.time() < deadline:
        for p in procs.running("mvp"):
            for h, _t, cls in procs.top_windows(p.pid):
                if cls != "#32770" or not procs.is_window_visible(h):
                    continue
                kids2 = procs.child_windows(h)
                msg = " ".join(k[1] for k in kids2 if k[2] == "Static")
                if "为空" in msg or "无法打开" in msg or "不存在" in msg:
                    print("平台拒绝打开: %s" % msg.strip())
                    btn = next((k[0] for k in kids2 if k[2] == "Button"), None)
                    if btn:
                        procs.click_button(btn)
                    return 5
        time.sleep(0.3)
    print("已提交，等待平台加载工程 ...")
    return 0


def run_close() -> int:
    from . import uiops
    print("发送 WM_CLOSE；若弹保存提示，外部改过工程请选“否”。")
    return uiops.client(["--op", "close", "--process", "MVPlatform"])
