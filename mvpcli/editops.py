# -*- coding: utf-8 -*-
"""结构编辑：组件 / 槽位 / 工具链的增删与移动（默认预览，--apply 才落盘）。

统一约束：
- 组件编号在工程内全局唯一，新增按“所有顶层组件数字后缀最大值 +1”分配；
- 新增一律复制现有实例/子块，不凭空构造默认属性；
- 所有写入走 projectops.protected_write（持有检查 → 备份 → 长度重算 → 复检）。
"""
from __future__ import annotations

import re

from . import attrops, paths, projectops

paths.add_toolkit_path()
import mvp_project_lib as mvp  # noqa: E402

_INST_RE = re.compile(r"^(.*)-(\d+)$")


def _names(s: str) -> list[str]:
    return [n for n, _b in mvp.components(s)]


def _blk(s: str, name: str) -> str:
    try:
        return mvp.block(s, name)
    except AssertionError:
        raise SystemExit("不存在顶层组件：%s（用 `mvpcli mvp comp list <工程>` 查看）" % name)


def _next_id(s: str) -> int:
    """最小空闲编号（而不是最大值+1）：编号保持可读，也不会因历史大号跳空。"""
    used = set(number_owners(s))
    n = 1
    while n in used:
        n += 1
    return n


def _num_of(name: str) -> int | None:
    m = _INST_RE.match(name)
    return int(m.group(2)) if m else None


def number_owners(s: str) -> dict[int, list[str]]:
    """全工程（含子槽位块）里每个实例编号被哪些组件占用。"""
    out: dict[int, list[str]] = {}
    for name in re.findall(r'<Component name="([^"]+)"', s):
        i = _num_of(name)
        if i is not None:
            out.setdefault(i, []).append(name)
    return out


def _check_number_free(s: str, new: str) -> None:
    """组件编号全工程唯一：撞号会让平台加载时整棵组件树失效。

    这是前置校验——必须在预览阶段就拒绝，而不是等平台起不来再回滚。
    """
    i = _num_of(new)
    if i is None:
        return
    others = [n for n in number_owners(s).get(i, []) if n != new]
    if not others:
        return
    raise SystemExit(
        "组件编号冲突：%s 的编号 %d 已被 %s 占用。\n"
        "  平台按全工程唯一编号登记实例，撞号会导致启动后组件树/画布为空。\n"
        "  请换一个编号；不写 --as 时自动取全工程最小空闲编号（当前为 %d）。"
        % (new, i, ", ".join(others), _next_id(s)))


def _get_list(s: str, owner: str, prop: str) -> list[str]:
    return [x for x in (mvp.get_prop(mvp.block(s, owner), prop) or "").split(";") if x]


def _set_list(s: str, owner: str, prop: str, items: list[str]) -> str:
    blk = mvp.block(s, owner)
    val = ";".join(items) + ";" if items else ""
    return s.replace(blk, mvp.set_prop(blk, prop, val), 1)


# ---------------------------------------------------------------- 组件
def _plan_add(s: str, typ: str, as_name: str | None, src: str | None,
              canvas: bool = True, from_text: str | None = None) -> tuple[str, str, list[str]]:
    names = _names(s)
    steps: list[str] = []
    if from_text is not None:
        src_names = _names(from_text)
        if typ not in src_names:
            raise SystemExit("源工程里没有类型 %s 的工厂块" % typ)
        if src:
            if src not in src_names:
                raise SystemExit("源工程里不存在组件: %s" % src)
            m = _INST_RE.match(src)
            if m and m.group(1) != typ:
                raise SystemExit("--from 的 %s 不是 %s 的实例" % (src, typ))
        else:
            cands = [n for n in src_names
                     if _INST_RE.match(n) and _INST_RE.match(n).group(1) == typ]
            if not cands:
                raise SystemExit("源工程里没有 %s 的实例，用 --from 指定" % typ)
            src = cands[0]
    else:
        if typ not in names:
            raise SystemExit("工程里没有类型 %s 的工厂块。先用 `mvpcli mvp cat show %s` 确认类型名"
                             % (typ, typ))
        if not src:
            cands = [n for n in names if _INST_RE.match(n) and _INST_RE.match(n).group(1) == typ]
            if len(cands) != 1:
                raise SystemExit("请用 --from 指定要复制的实例（候选：%s）"
                                 % (", ".join(cands) if cands else "无，该类型还没在工程里配置过"))
            src = cands[0]

    if typ not in names:
        # 目标工程还没有该类型的工厂块：从源工程整体带过来（只带工厂，不带其已有实例）
        fab = _blk(from_text, typ)
        s = s.rstrip("\n") + "\n" + fab + "\n"
        # 工厂块里的 创建的组件 属于源工程的实例，必须清空后按目标工程重新登记
        s = _set_list(s, typ, "创建的组件", [])
        names.append(typ)
        steps.append("从源工程复制工厂块 %s（创建的组件已清空）" % typ)

    new = as_name or "%s-%d" % (typ, _next_id(s))
    if new in names:
        raise SystemExit("组件名已存在：%s" % new)
    _check_number_free(s, new)

    blk = _blk(from_text if from_text is not None else s, src)
    new_blk = blk.replace('<Component name="%s"' % src, '<Component name="%s"' % new, 1)

    if typ.startswith("WebApi服务") and "<启动服务" not in new_blk:
        head = re.match(r"<Component\b[^>]*>", new_blk)
        new_blk = (new_blk[:head.end()]
                   + '\n<启动服务 type="1">\n<Val>true</Val>\n<UILevel>0</UILevel>\n</启动服务>'
                   + new_blk[head.end():])
        steps.append("启动服务 = true（加载即自启）")
    # 初始化完成后再插入，保证写进工程的就是最终块（C26）
    s2 = s.rstrip("\n") + "\n" + new_blk + "\n"
    if canvas:
        s2 = _set_list(s2, "组件管理器", "工程界面的组件",
                       _get_list(s2, "组件管理器", "工程界面的组件") + [new])
        steps.append("工程界面的组件 += %s" % new)
    s2 = _set_list(s2, typ, "创建的组件", _get_list(s2, typ, "创建的组件") + [new])
    steps.append("%s.创建的组件 += %s" % (typ, new))
    if from_text is not None:
        libs_src = _get_list(from_text, "组件管理器", "已使用的库文件")
        libs_dst = _get_list(s2, "组件管理器", "已使用的库文件")
        add = [x for x in libs_src if x not in libs_dst]
        if add:
            s2 = _set_list(s2, "组件管理器", "已使用的库文件", libs_dst + add)
            steps.append("已使用的库文件 += %s" % ";".join(add))
    steps.append("插入组件块：%d 字节" % len(new_blk))
    summary = ["新增组件: %s（类型 %s，复制自 %s%s）"
               % (new, typ, src, "（外部工程）" if from_text is not None else "")]
    summary += ["  %d) %s" % (i, t) for i, t in enumerate(steps, 1)]
    return s2, new, summary


def _tool_types(s: str) -> set[str]:
    """被任何检测器 图像处理对象列表 引用的实例，其类型就是“工具类型”。"""
    out: set[str] = set()
    for owner in _names(s):
        try:
            blk = _blk(s, owner)
        except SystemExit:
            continue
        val = mvp.get_prop(blk, "图像处理对象列表") or ""
        for t in (x for x in val.split(";") if x):
            m = _INST_RE.match(t)
            if m:
                out.add(m.group(1))
    return out


def _ensure_list_prop(blk: str, prop: str) -> str:
    """组件块里没有 图像处理对象列表 时补建（否则没法挂工具）。"""
    if "<%s" % prop in blk:
        return blk
    nl = "\r\n" if "\r\n" in blk else "\n"
    node = ('<%s type="1">%s<Val></Val>%s<UILevel>0</UILevel>%s</%s>%s'
            % (prop, nl, nl, nl, prop, nl))
    for tag in ("区域位置", "用户注释"):
        m = re.search(r"<" + tag + r"(?:\s[^>]*)?>.*?</" + tag + r">\s*", blk, flags=re.S)
        if m:
            return blk[:m.end()] + node + blk[m.end():]
    head = re.match(r"<Component\b[^>]*>\s*", blk, flags=re.S)
    return blk[:head.end()] + node + blk[head.end():]


def _runtime_preflight(typ: str, template_block: str) -> dict:
    """用当前宿主实例的 schema 检查待复制模板，不修改工程或运行时属性。"""
    base, names = attrops.component_names_data(None)
    candidates = []
    for name in names:
        m = _INST_RE.match(name)
        if (m and m.group(1) == typ) or name == typ:
            candidates.append(name)
    if not candidates:
        raise SystemExit(
            "运行时预检无法确认组件类型 %s：当前 WebApi 没有同类型实例。\n"
            "  先在当前版本工程中保留一个 %s 实例，或不使用 --runtime-check。"
            % (typ, typ))
    instance = sorted(candidates)[0]
    runtime = attrops.component_info_data(base, instance)
    local = {
        key for key, _value in projectops.props_of(template_block)
        if key not in ("创建的组件", "UILevel")
    }
    remote = set(runtime)
    missing = sorted(local - remote)
    extra = sorted(remote - local)
    if missing:
        raise SystemExit(
            "运行时预检失败：模板 %s 的属性当前宿主不存在：%s\n"
            "  参考实例: %s；请改用当前版本模板或不使用 --runtime-check。"
            % (typ, ", ".join(missing), instance))
    return {
        "base": base,
        "instance": instance,
        "template_attributes": sorted(local),
        "runtime_attributes": sorted(remote),
        "runtime_only": extra,
    }


def comp_add(project: str, typ: str, as_name: str | None = None,
             src: str | None = None, apply: bool = False,
             from_project: str | None = None, canvas: bool | None = None,
             runtime_check: bool = False, auto_tools: bool = False) -> int:
    path = paths.project_file(project)
    s = projectops.read_text(path)
    from_text = None
    if from_project:
        from_text = projectops.read_text(paths.project_file(from_project))
    if canvas is None:
        # 工具实例不属于“工程界面的组件”（实测：手工登记进画布后还得再摘掉）
        canvas = typ not in _tool_types(from_text if from_text is not None else s)
    s2, _new, summary = _plan_add(s, typ, as_name, src, canvas=canvas, from_text=from_text)

    if auto_tools:
        # 外部模板里的检测器可能引用源工程工具实例。直接复制检测器只会
        # 原样保留这些名字，导致目标工程出现悬空工具引用；这里在同一次
        # 受保护写入前复制缺失工具，并把检测器列表改成目标工程中的新名字。
        template_tools = _get_list(s2, _new, "图像处理对象列表")
        base = from_text if from_text is not None else s
        base_names = set(_names(base))
        mapped_tools = []
        for source_tool in template_tools:
            match = _INST_RE.match(source_tool)
            if not match or source_tool not in base_names:
                raise SystemExit(
                    "组件 %s 的工具依赖 %s 无法从源工程解析；请改用显式 tool add"
                    % (_new, source_tool))
            if source_tool in _names(s2):
                mapped_tools.append(source_tool)
                continue
            tool_type = match.group(1)
            if tool_type not in base_names:
                raise SystemExit(
                    "组件 %s 依赖工具类型 %s，但源工程没有对应工厂块"
                    % (_new, tool_type))
            s2, copied, tool_summary = _plan_add(
                s2, tool_type, None, source_tool, canvas=False, from_text=from_text)
            mapped_tools.append(copied)
            summary.append("  自动复制工具依赖: %s -> %s" % (source_tool, copied))
            summary.extend("    " + line for line in tool_summary)
        s2 = _set_list(s2, _new, "图像处理对象列表", mapped_tools)
        if template_tools != mapped_tools:
            summary.append("  %s.图像处理对象列表 已重写为 %s" %
                           (_new, ";".join(mapped_tools) + (";" if mapped_tools else "")))

    if runtime_check:
        check = _runtime_preflight(typ, mvp.block(s2, _new))
        summary.append("  运行时预检通过: %s（%d 个属性，当前实例 %s）" %
                       (check["base"], len(check["runtime_attributes"]), check["instance"]))
        if check["runtime_only"]:
            summary.append("  当前版本新增属性（模板未设置，将使用平台默认值）: %s" %
                           ", ".join(check["runtime_only"]))
    if not canvas:
        summary.append("  未登记到 工程界面的组件（工具/服务类不占画布）")
    tools = mvp.get_prop(mvp.block(s2, _new), "图像处理对象列表") or ""
    if tools and not auto_tools:
        summary.append("  注意) 图像处理对象列表=%s 仍指向原实例的工具，需要按需改挂" % tools)
    return projectops.protected_write(path, s2, summary, apply, baseline=s)


def _plan_del(s: str, name: str) -> tuple[str, int, list[str], list[str]]:
    names = _names(s)
    if name not in names:
        raise SystemExit("不存在顶层组件：%s" % name)
    if name == "组件管理器":
        raise SystemExit("组件管理器是工程根，不能删除")

    blk = _blk(s, name)
    m = _INST_RE.match(name)
    typ = m.group(1) if m else None

    s2 = s.replace("\n" + blk, "", 1) if ("\n" + blk) in s else s.replace(blk, "", 1)
    s2 = _set_list(s2, "组件管理器", "工程界面的组件",
                   [x for x in _get_list(s2, "组件管理器", "工程界面的组件") if x != name])
    if typ and typ in _names(s2):
        s2 = _set_list(s2, typ, "创建的组件",
                       [x for x in _get_list(s2, typ, "创建的组件") if x != name])

    dangling = s2.count(name)
    details = _ref_details(s2, name) if dangling else []
    summary = ["删除组件: %s（%d 字节）" % (name, len(blk)),
               "  1) 工程界面的组件 -= %s" % name]
    if typ and typ in _names(s2):
        summary.append("  2) %s.创建的组件 -= %s" % (typ, name))
    summary.append("  3) 移除组件块")
    if dangling:
        summary.append("  警告) 工程里仍有 %d 处引用该名字，删除后悬空:" % dangling)
        summary += ["    - " + d for d in details[:20]]
        if not details:
            summary.append("    - （无法归类，可能出现在未识别的属性里）")
    return s2, dangling, summary, details


def _ref_details(s: str, name: str) -> list[str]:
    """按 路由 / 画布连线 / 列表属性 / 工厂登记 分类列出悬空引用。"""
    out: list[str] = []
    for comp, blk in mvp.components(s):
        for m in re.finditer(r"<接收槽位列表[^>]*>\s*<Val>([^<]*)</Val>", blk):
            hits = [x for x in m.group(1).split(";") if x.strip().startswith(name + ":")]
            for h in hits:
                out.append("路由: %s 的接收槽位列表含 %s" % (comp, h))
        if re.match(r"^槽位连接线-\d+$", comp):
            for prop in ("发送槽位", "接收槽位"):
                v = mvp.get_prop(blk, prop) or ""
                if v.startswith(name + ":"):
                    out.append("画布: %s.%s = %s" % (comp, prop, v))
        for prop in ("工具列表", "图像处理对象列表"):
            val = mvp.get_prop(blk, prop) or ""
            if name in [x for x in val.split(";") if x]:
                out.append("列表: %s.%s 含 %s" % (comp, prop, name))
        if comp == "组件管理器":
            val = mvp.get_prop(blk, "工程界面的组件") or ""
            if name in [x for x in val.split(";") if x]:
                out.append("界面: 组件管理器.工程界面的组件 含 %s" % name)
        else:
            val = mvp.get_prop(blk, "创建的组件") or ""
            if name in [x for x in val.split(";") if x]:
                out.append("登记: %s.创建的组件 含 %s" % (comp, name))
    return out


def comp_del(project: str, name: str, apply: bool = False, force: bool = False) -> int:
    path = paths.project_file(project)
    s = projectops.read_text(path)
    s2, dangling, summary, details = _plan_del(s, name)
    if dangling and apply and not force:
        raise SystemExit("有 %d 处引用未清理：\n%s\n确认要删请加 --force（建议先备份）"
                         % (dangling, "\n".join("  - " + d for d in details) or "  - （未归类）"))
    return projectops.protected_write(path, s2, summary, apply, baseline=s)


def comp_move(project: str, comp: str, x: int | None = None, y: int | None = None,
              w: int | None = None, h: int | None = None, rect: str | None = None,
              apply: bool = False) -> int:
    path = paths.project_file(project)
    s = projectops.read_text(path)
    blk = _blk(s, comp)
    cur = mvp.get_prop(blk, "区域位置") or "(0,0),(0,0)"
    if rect:
        new = rect
    else:
        nums = [int(v) for v in re.findall(r"-?\d+", cur)][:4] or [0, 0, 0, 0]
        for i, v in ((0, x), (1, y), (2, w), (3, h)):
            if v is not None:
                nums[i % 4] = v
        new = "(%d,%d),(%d,%d)" % tuple(nums)
    if new == cur:
        print("# 区域位置未变化: %s" % cur)
        return 0
    s2 = s.replace(blk, mvp.set_prop(blk, "区域位置", new), 1)
    return projectops.protected_write(path, s2, ["移动组件: %s" % comp,
                                                 "  区域位置: %s -> %s" % (cur, new)], apply,
                                      baseline=s)


# ---------------------------------------------------------------- 槽位
def _slots(s: str, comp: str) -> list[tuple[str, str]]:
    return projectops.child_blocks(_blk(s, comp))


def slot_list(project: str, comp: str) -> int:
    s = projectops.read_text(paths.project_file(project))
    slots = _slots(s, comp)
    if not slots:
        print("%s 没有子槽位" % comp)
        return 0
    for n, sub in slots:
        route = mvp.get_prop(sub, "接收槽位列表")
        dims = "%sx%s" % (mvp.get_prop(sub, "图像宽度") or "-", mvp.get_prop(sub, "图像高度") or "-")
        print("%-20s %-10s %s" % (n, dims if dims != "-x-" else "-", route if route is not None else ""))
    return 0


def slot_add(project: str, comp: str, src_slot: str | None = None, as_name: str | None = None,
             keep_route: bool = False, apply: bool = False) -> int:
    path = paths.project_file(project)
    s = projectops.read_text(path)
    blk = _blk(s, comp)
    slots = _slots(s, comp)
    if not slots:
        raise SystemExit("%s 没有可复制的子槽位" % comp)
    if not src_slot:
        if len(slots) != 1:
            raise SystemExit("请用 --from 指定要复制的槽位（候选：%s）"
                             % ", ".join(n for n, _ in slots))
        src_slot = slots[0][0]

    found = [sub for n, sub in slots if n == src_slot]
    if not found:
        raise SystemExit("%s 下没有槽位 %s（候选：%s）"
                         % (comp, src_slot, ", ".join(n for n, _ in slots)))
    sub = found[0]

    i = 2
    while as_name is None:
        cand = "%s%d" % (src_slot, i)
        if all(n != cand for n, _ in slots):
            as_name = cand
            break
        i += 1
    if any(n == as_name for n, _ in slots):
        raise SystemExit("槽位名已存在：%s" % as_name)

    sub_new = sub.replace('<Component name="%s"' % src_slot, '<Component name="%s"' % as_name, 1)
    if not keep_route and mvp.get_prop(sub_new, "接收槽位列表") is not None:
        sub_new = mvp.set_prop(sub_new, "接收槽位列表", "")

    pos = blk.find(sub)
    new_blk = blk[:pos + len(sub)] + "\n" + sub_new + blk[pos + len(sub):]
    s2 = s.replace(blk, new_blk, 1)

    summary = ["新增槽位: %s.%s（复制自 %s）" % (comp, as_name, src_slot),
               "  插入子块：%d 字节" % len(sub_new)]
    if not keep_route:
        summary.append("  已清空 接收槽位列表（避免复制出重复路由）")
    return projectops.protected_write(path, s2, summary, apply, baseline=s)


def slot_del(project: str, comp: str, slot: str, apply: bool = False,
             force: bool = False) -> int:
    path = paths.project_file(project)
    s = projectops.read_text(path)
    blk = _blk(s, comp)
    hit = [sub for n, sub in _slots(s, comp) if n == slot]
    if not hit:
        raise SystemExit("%s 下没有槽位 %s" % (comp, slot))
    sub = hit[0]
    new_blk = blk.replace("\n" + sub, "", 1) if ("\n" + sub) in blk else blk.replace(sub, "", 1)
    s2 = s.replace(blk, new_blk, 1)
    dangling = s2.count(":" + slot + ";")
    summary = ["删除槽位: %s.%s（%d 字节）" % (comp, slot, len(sub))]
    if dangling:
        summary.append("  警告) 仍有 %d 条路由指向该槽位，删除后悬空" % dangling)
    if dangling and apply and not force:
        raise SystemExit("有 %d 条路由指向该槽位，确认请加 --force" % dangling)
    return projectops.protected_write(path, s2, summary, apply, baseline=s)


# ---------------------------------------------------------------- 工具链
def tool_add(project: str, detector: str, typ: str, as_name: str | None = None,
             src: str | None = None, apply: bool = False,
             from_project: str | None = None) -> int:
    path = paths.project_file(project)
    s = projectops.read_text(path)
    orig = s        # 下面会就地补建列表属性，写前指纹必须用原始内容
    from_text = None
    if from_project:
        from_text = projectops.read_text(paths.project_file(from_project))
    base = from_text if from_text is not None else s
    if typ not in _names(base):
        raise SystemExit("工程里没有 %s 的工厂块。用 --from-project <源工程> 从有该工具的工程带过来"
                         % typ)
    if "<图像处理对象列表" not in _blk(s, detector):
        fixed = _ensure_list_prop(_blk(s, detector), "图像处理对象列表")
        s = s.replace(_blk(s, detector), fixed, 1)
        print("提示: %s 原本没有 图像处理对象列表，已补建空列表" % detector)

    s2, new, summary = _plan_add(s, typ, as_name, src, canvas=False, from_text=from_text)
    s2 = _set_list(s2, detector, "图像处理对象列表",
                   _get_list(s2, detector, "图像处理对象列表") + [new])
    summary.append("  4) %s.图像处理对象列表 += %s" % (detector, new))
    return projectops.protected_write(path, s2, summary, apply, baseline=orig)


def tool_del(project: str, detector: str, tool: str, purge: bool = False,
             apply: bool = False, force: bool = False) -> int:
    path = paths.project_file(project)
    s = projectops.read_text(path)
    cur = _get_list(s, detector, "图像处理对象列表")
    if tool not in cur:
        raise SystemExit("%s 的图像处理对象列表里没有 %s（现有：%s）"
                         % (detector, tool, ", ".join(cur) or "空"))
    s2 = _set_list(s, detector, "图像处理对象列表", [x for x in cur if x != tool])
    summary = ["从 %s 摘除工具: %s" % (detector, tool)]
    dangling = 0
    if purge and tool in _names(s2):
        s2, dangling, dsum, _det = _plan_del(s2, tool)
        summary += dsum
        if dangling and apply and not force:
            raise SystemExit("工具仍被 %d 处引用，确认请加 --force" % dangling)
    return projectops.protected_write(path, s2, summary, apply, baseline=s)
