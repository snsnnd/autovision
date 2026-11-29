# -*- coding: utf-8 -*-
"""MVP 工程（Project/*.xml）的只读盘点与受保护写入。

只读部分不碰磁盘；写入部分强制走 AGENTS.md §1.2 标准流程：
    持有进程检查 → 指纹备份 → 文本级修改（自动重算 VerifyFileLen）→ 写后复检
解析一律用 AgentToolkit/mvp_project_lib 的正则文本工具，禁止 XML 解析器整体解析
（工程是多根文档，且部分标签名不是合法 XML 名）。
"""
from __future__ import annotations

import hashlib
import re
import uuid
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


def validate_text(s: str, strict: bool = False) -> tuple[bool, list[str]]:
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
    structure_ok = True
    try:
        mvp.validate(s)
        msgs.append("OK   顶层组件名唯一")
    except (AssertionError, IndexError, AttributeError) as e:
        structure_ok = False
        ok = False
        msgs.append("FAIL %s" % e)
    # 宽松盘点保留历史工程诊断，严格验收拒绝实例编号重复。
    nums: dict[int, list[str]] = {}
    for n in re.findall(r'<Component name="([^"]+)"', s):
        m = re.match(r"^(.*)-(\d+)$", n)
        if m:
            nums.setdefault(int(m.group(2)), []).append(n)
    dups = {k: v for k, v in nums.items() if len(v) > 1}
    if dups:
        msgs.append(("FAIL " if strict else "WARN ") + "组件实例编号重复（平台可能整树加载失败）: "
                    + "; ".join("%d=%s" % (k, "/".join(sorted(set(v))))
                                for k, v in sorted(dups.items())))
        if strict:
            ok = False
    if strict and structure_ok:
        semantic = _registration_messages(s) + connection_messages(s)
        msgs.extend(semantic)
        ok = ok and not any(m.startswith("FAIL ") for m in semantic)
        msgs.append("NOTE 仅静态校验；真实槽位方向/类型、资源可加载性和 GUI 锚点需宿主验证")
    return ok, msgs


def validate_file(path: Path, strict: bool = False) -> tuple[bool, list[str]]:
    return validate_text(read_text(path), strict=strict)


def _own_text(blk: str) -> str:
    for _name, sub in child_blocks(blk):
        blk = blk.replace(sub, "", 1)
    return blk


def _items(value: str | None) -> list[str]:
    return [item.strip() for item in (value or "").split(";") if item.strip()]


def _registration_messages(s: str) -> list[str]:
    comps = dict(mvp.components(s))
    own = {name: _own_text(blk) for name, blk in comps.items()}
    msgs: list[str] = []
    factories = {name: _items(mvp.get_prop(blk, "创建的组件"))
                 for name, blk in own.items() if re.search(r"<创建的组件(?:\s|>)", blk)}
    registrations: dict[str, list[str]] = {}

    def refs(owner: str, prop: str, items: list[str]) -> None:
        seen = set()
        for name in items:
            if name in seen:
                msgs.append("FAIL %s.%s 重复引用 %s" % (owner, prop, name))
            seen.add(name)
            if name not in comps:
                msgs.append("FAIL %s.%s 引用不存在的组件 %s" % (owner, prop, name))
            elif name in factories or name == "组件管理器":
                msgs.append("FAIL %s.%s 引用了非实例 %s" % (owner, prop, name))

    if "组件管理器" not in comps:
        msgs.append("FAIL 缺少组件管理器")
    canvas = _items(mvp.get_prop(own.get("组件管理器", ""), "工程界面的组件"))
    refs("组件管理器", "工程界面的组件", canvas)
    for factory, made in factories.items():
        refs(factory, "创建的组件", made)
        for name in made:
            registrations.setdefault(name, []).append(factory)
    for name in comps:
        if name in factories or not re.search(r"-\d+$", name):
            continue
        owners = registrations.get(name, [])
        if len(owners) != 1:
            msgs.append("FAIL 实例 %s 必须恰好被一个工厂登记（当前: %s）"
                        % (name, ",".join(owners) or "未登记"))
    lines = {name for name in comps if re.fullmatch(r"槽位连接线-\d+", name)}
    lines.update(registrations_name for registrations_name, owners in registrations.items()
                 if "槽位连接线" in owners)
    for name, blk in own.items():
        tools = _items(mvp.get_prop(blk, "图像处理对象列表"))
        refs(name, "图像处理对象列表", tools)
        for tool in tools:
            if tool in canvas:
                msgs.append("FAIL 工具 %s 已挂载于 %s，不应登记到工程画布" % (tool, name))
        if name in canvas and name in lines:
            msgs.append("FAIL 连线 %s 不应登记到工程画布" % name)
        if name.startswith("检测结果综合-"):
            count = mvp.get_prop(blk, "输入槽位个数")
            if count is not None:
                kids = child_blocks(comps[name])
                actual = sum(n.startswith("检测结果接收槽位") for n, _sub in kids)
                if not count.isdigit() or not 1 <= int(count) <= 32:
                    msgs.append("FAIL %s.输入槽位个数 非法: %s" % (name, count))
                elif not kids:
                    msgs.append("WARN %s 未保存子槽位，输入槽位个数需运行时确认" % name)
                elif int(count) != actual:
                    msgs.append("FAIL %s.输入槽位个数=%s，实际接收槽位=%d" % (name, count, actual))
        scopes = [(name, blk)] + [(name + ":" + n, _own_text(sub))
                                 for n, sub in child_blocks(comps[name])]
        for scope, text in scopes:
            for source in re.findall(r"<LinkAttr>(.*?)</LinkAttr>", text, flags=re.S):
                source = source.strip()
                comp, dot, prop = source.partition(".")
                if not dot or not comp or not prop:
                    msgs.append("FAIL %s 的属性链接格式非法: %s" % (scope, source))
                elif comp not in comps:
                    msgs.append("FAIL %s 的属性链接源组件不存在: %s" % (scope, comp))
    if not msgs:
        msgs.append("OK   工厂登记、画布/工具引用及属性链接源静态检查通过")
    return msgs


def connection_messages(s: str) -> list[str]:
    try:
        mvp.validate(s)
    except (AssertionError, IndexError, AttributeError) as e:
        return ["FAIL 无法检查连接: %s" % e]
    comps = dict(mvp.components(s))
    slots = {name: dict(child_blocks(blk)) for name, blk in comps.items()}
    msgs: list[str] = []
    routes: set[tuple[str, str]] = set()
    lines: dict[tuple[str, str], str] = {}

    def endpoint(ref: str, owner: str) -> bool:
        if ref.count(":") != 1 or not all(ref.split(":")):
            msgs.append("FAIL %s 端点格式非法: %s" % (owner, ref))
            return False
        comp, slot = ref.split(":")
        if comp not in comps:
            msgs.append("FAIL %s 端点组件不存在: %s" % (owner, ref))
            return False
        if slots[comp] and slot not in slots[comp]:
            msgs.append("FAIL %s 端点槽位不存在: %s" % (owner, ref))
            return False
        if not slots[comp]:
            message = "WARN %s 未保存子槽位，槽位 %s 需运行时确认" % (comp, slot)
            if message not in msgs:
                msgs.append(message)
        return True

    for comp, children in slots.items():
        names = [name for name, _sub in child_blocks(comps[comp])]
        if len(names) != len(set(names)):
            msgs.append("FAIL %s 存在重名子槽位" % comp)
        for slot, blk in children.items():
            receivers = _items(mvp.get_prop(_own_text(blk), "接收槽位列表"))
            send = "%s:%s" % (comp, slot)
            for recv in receivers:
                edge = (send, recv)
                if edge in routes:
                    msgs.append("FAIL 重复路由: %s -> %s" % edge)
                routes.add(edge)
                endpoint(recv, send)
    line_names = {name for name in comps if re.fullmatch(r"槽位连接线-\d+", name)}
    line_names.update(_items(mvp.get_prop(_own_text(comps.get("槽位连接线", "")), "创建的组件")))
    for name in sorted(line_names):
        if name not in comps:
            msgs.append("FAIL 连线工厂登记的实例不存在: %s" % name)
            continue
        blk = _own_text(comps[name])
        send = (mvp.get_prop(blk, "发送槽位") or "").strip()
        recv = (mvp.get_prop(blk, "接收槽位") or "").strip()
        endpoint(send, name)
        endpoint(recv, name)
        code = mvp.get_prop(blk, "槽位类型")
        if code not in {"1", "2", "3", "4", "6", "10"}:
            msgs.append("FAIL %s 槽位类型非法: %s" % (name, code))
        edge = (send, recv)
        if edge in lines:
            msgs.append("FAIL 重复画布连线: %s / %s（%s -> %s）" % (lines[edge], name, send, recv))
        lines[edge] = name
        if edge not in routes:
            msgs.append("FAIL 画布连线 %s 没有对应真实路由: %s -> %s" % (name, send, recv))
    for edge in sorted(routes - lines.keys()):
        msgs.append("FAIL 真实路由缺少画布连线: %s -> %s" % edge)
    if not msgs:
        msgs.append("OK   真实路由与画布连线静态一致（%d 条边）" % len(routes))
    return msgs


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


def holder_names() -> list[str]:    return guard.holder_names()


def _default_dest(tag: str) -> Path:
    """唯一备份目录：时间戳只用于定位，排他创建 + 随机后缀保证同秒不覆盖（C-备份）。"""
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe = re.sub(r"[^0-9A-Za-z_.-]+", "_", tag).strip("_") or "backup"
    for _ in range(8):
        d = paths.BACKUP_DIR / ("%s_%s_%s" % (stamp, safe, uuid.uuid4().hex[:6]))
        try:
            d.mkdir(parents=True, exist_ok=False)
        except FileExistsError:
            continue
        return d
    raise SystemExit("无法创建唯一备份目录: %s" % paths.BACKUP_DIR)


def backup_dir(tag: str) -> Path:
    """公开入口：自定义备份目录时统一走这里，保证同秒内也不会复用/覆盖。"""
    return _default_dest(tag)


def _rel(p: Path) -> str:
    return p.relative_to(paths.ROOT).as_posix()


def _backup_single(path: Path, dest: Path) -> tuple[dict, str]:
    """备份单个工程文件，并兼容 Project/ 之外的绝对路径。

    工程读取接口允许绝对路径；不能等到 `_rel()` 抛 ValueError 才失败，
    否则用户会在已经完成持有者检查后得到一个不安全且不明确的错误。
    外部文件以其父目录为备份根，manifest 的键仍是文件名，后续指纹
    复核使用同一键；备份目录仍受 VisionCLI/.backups 保护。
    """
    path = Path(path)
    try:
        rel = _rel(path)
        root = paths.ROOT
    except ValueError:
        root = path.parent
        rel = path.name
        print("# 工程位于 VisionCLI 根目录之外，按外部单文件策略备份: %s" % path)
    return guard.backup(root, [rel], dest), rel


def backup(names: list[str], dest: Path | None) -> Path:
    resolved = [paths.project_file(n) for n in names]
    outside = []
    for path in resolved:
        try:
            _rel(path)
        except ValueError:
            outside.append(path)
    if outside:
        if len(resolved) != 1:
            raise SystemExit("工程备份暂不支持把工程根内文件与外部绝对路径混合备份；请分开执行")
        d = dest or _default_dest(resolved[0].stem)
        _backup_single(resolved[0], d)
        print("清单: %s" % (Path(d) / "manifest.json"))
        return Path(d)
    files = [_rel(path) for path in resolved]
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
    """key 形如 '组件实例名.属性名' 或 '组件.槽位.子属性'。"""
    path = paths.project_file(project)
    parts = key.split(".")
    if len(parts) < 2 or not parts[0] or not parts[1]:
        raise SystemExit("格式应为 组件名.属性名[.子属性]，收到: %s" % key)
    comp, prop, sub = parts[0], parts[1], ".".join(parts[2:])
    s = read_text(path)
    try:
        blk = mvp.block(s, comp)
    except AssertionError:
        raise SystemExit("顶层组件不存在: %s（可用 `mvpcli project comps %s` 列出）" % (comp, path.name))
    if sub:
        try:
            blk = mvp.child_block(blk, prop)
        except AssertionError:
            raise SystemExit("组件 %s 下没有槽位/子组件: %s" % (comp, prop))
        prop = sub
    val = mvp.get_prop(blk, prop)
    if val is None:
        raise SystemExit("属性不存在: %s" % key)
    print(val)
    return 0


def _transform(s: str, key: str, value: str) -> tuple[str, str, str]:
    """把 key 的新值写进工程文本，返回 (新文本, 用于打印的标签, 旧值)。

    支持两级 key：'组件.属性' 或 '组件.槽位.子属性'。
    """
    parts = key.split(".")
    if len(parts) < 2 or not parts[0] or not parts[1]:
        raise SystemExit("格式应为 组件名.属性名[.子属性]，收到: %s" % key)
    comp, prop, sub = parts[0], parts[1], ".".join(parts[2:])
    try:
        blk = mvp.block(s, comp)
    except AssertionError:
        raise SystemExit("顶层组件不存在: %s（可用 `mvpcli mvp comp list <工程>` 列出）" % comp)
    label = key
    if sub:
        try:
            slot_blk = mvp.child_block(blk, prop)
        except AssertionError:
            raise SystemExit("组件 %s 下没有槽位/子组件: %s（用 `mvpcli mvp comp info <工程> %s` 看结构）"
                             % (comp, prop, comp))
        old = mvp.get_prop(slot_blk, sub)
        if old is None:
            raise SystemExit("槽位属性不存在: %s（新建路由请用 `mvpcli mvp route set ... --create`）"
                             % label)
        if blk.count(slot_blk) != 1:
            raise SystemExit("槽位块在组件 %s 中不唯一，为安全拒绝改写" % comp)
        new_blk = blk.replace(slot_blk, mvp.set_prop(slot_blk, sub, value), 1)
    else:
        old = mvp.get_prop(blk, prop)
        if old is None:
            raise SystemExit("属性不存在: %s.%s" % (comp, prop))
        new_blk = mvp.set_prop(blk, prop, value)
    return s.replace(blk, new_blk, 1), label, old


def set_prop(project: str, key: str, value: str, apply: bool = False, dry_dest: Path | None = None) -> int:
    path = paths.project_file(project)
    s = read_text(path)
    new_s, label, old = _transform(s, key, value)
    return protected_write(path, new_s, ["  %s : %s  ->  %s" % (label, old, value)],
                           apply, baseline=s)


def set_many(project: str, pairs: list[tuple[str, str]], apply: bool = False) -> int:
    """一次事务式写多个属性：全部改在内存里完成，只备份/落盘一次。

    任何一条 key 不合法都整体中止（预览阶段就拒绝），避免“写了一半”。
    """
    path = paths.project_file(project)
    s = read_text(path)
    cur, summary = s, []
    for key, value in pairs:
        cur, label, old = _transform(cur, key, value)
        summary.append("  %s : %s  ->  %s" % (label, old, value))
    if cur == s:
        print("# 目标值与现有值一致，无需写入")
        return 0
    return protected_write(path, cur, summary, apply, baseline=s)


def protected_write(path: Path, new_s: str, summary: list[str], apply: bool,
                    baseline: str | None = None) -> int:
    """AGENTS.md §1.2 标准流程：持有进程检查 → 指纹备份 → 文本级写入 → 写后复检。

    所有落盘类命令（改属性 / 改连线 / 改属性链接 / 改 PCP 描述）统一走这里。
    new_s 必须是已经重算好 VerifyFileLen 的完整工程文本。
    baseline 是调用方读取时的原文；给出时落盘前复核磁盘内容仍是它，防止
    “读取后/备份后被别的编辑器改掉、又被旧内容覆盖”（C02）。
    """
    path = Path(path)
    rc = holders()
    if rc and apply:
        raise SystemExit(rc)
    if rc:
        print("# 提示: 有进程正在使用该工程，预览可用，写入前请先关闭")
    new_s = mvp.recalc_verify_len(new_s)   # 兜底再算一次，防止调用方漏算

    print("# 目标: %s" % path)
    for line in summary:
        print(line)
    if not apply:
        print("\n预览未写盘。确认后加 --apply（会先指纹备份到 %s）" % paths.BACKUP_DIR)
        return 0

    expected = None
    if baseline is not None:
        if read_text(path) != baseline:
            raise SystemExit("工程在读取后被其它程序修改，已中止写入（请重新读取后再改）")
        # 记录调用方读取时的内容指纹；备份内容必须与它一致，才能堵住
        # “读取后 → 备份前”这段漂移窗口（C02）
        expected = hashlib.sha256(baseline.encode("utf-8")).hexdigest()

    d = _default_dest(path.stem)
    manifest, backup_key = _backup_single(path, d)
    want = manifest.get(backup_key)
    if want is not None:
        if expected is not None and want.get("sha256") != expected:
            raise SystemExit("读取基线后工程被外部修改（备份内容已不同），已中止写入；备份在 %s" % d)
        if guard.fingerprint(path) != want:
            raise SystemExit("检测到备份后文件被外部修改，已中止写入；备份在 %s" % d)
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


# ---------------------------------------------------------------- 工程文件操作
def save_project(project: str, apply: bool = False) -> int:
    """修复性保存：重算 VerifyFileLen。长度本来就对时什么也不做。"""
    path = paths.project_file(project)
    s = read_text(path)
    stored = int((re.search(r"<VerifyFileLen>(\d+)</VerifyFileLen>", s) or ["0", "0"])[1])
    calc = len(s.encode("gbk"))
    if stored == calc:
        print("# %s 长度正确（%09d），无需修复" % (path.name, calc))
        return 0
    return protected_write(path, s, ["重算 VerifyFileLen: %09d -> %09d" % (stored, calc)],
                           apply, baseline=s)


# ---------------------------------------------------------------- 从零新建
_BLANK_MGR = (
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


def blank_text() -> str:
    """最小可校验工程：只有组件管理器，界面组件列表为空。"""
    return mvp.recalc_verify_len(
        "<VerifyFileLen>" + "0" * 16 + "</VerifyFileLen>\r\n" + _BLANK_MGR)


def _webapi_template() -> tuple[Path, str] | None:
    """找一个带 WebApi服务 工厂块 + 实例的现有工程做模板（优先 webapi.xml）。"""
    cands = sorted(paths.PROJECT_DIR.glob("*.xml"))
    order = ([p for p in cands if p.stem.lower() == "webapi"]
             + [p for p in cands if p.stem.lower() != "webapi"])
    for p in order:
        try:
            s = read_text(p)
        except (OSError, UnicodeDecodeError):
            continue
        if '<Component name="WebApi服务"' not in s:
            continue
        if not re.search(r'<Component name="WebApi服务-\d+"', s):
            continue
        return p, s
    return None


def create_blank(name: str, apply: bool = False, webapi: bool = True) -> int:
    """从零建最小工程；默认附带 WebApi服务（否则 snap/attr 全部不可用）。"""
    dst = paths.PROJECT_DIR / (Path(name).stem + ".xml")
    if dst.exists():
        raise SystemExit("目标已存在: %s" % dst)
    text = blank_text()
    summary = ["最小骨架：仅组件管理器，无画布组件、无附带目录"]
    tpl = None
    if webapi:
        tpl = _webapi_template()
        if tpl is None:
            webapi = False
            summary.append("注意) 现有工程里找不到 WebApi服务 的工厂块，未能附带；"
                           "可用 `project new --from <含 WebApi 的工程>` 复制整份模板")
    if webapi:
        from . import editops       # 延迟导入：editops 在模块级反向依赖本模块
        text, _inst, steps = editops._plan_add(text, "WebApi服务", None, None,
                                               canvas=False, from_text=tpl[1])
        summary.append("附带 WebApi服务（复制自模板 %s，启动服务=true）" % tpl[0].name)
        summary += ["  " + s for s in steps]
        text = mvp.recalc_verify_len(text)     # 追加块后长度字段必须重算

    ok, msgs = validate_text(text)
    print("# 从零新建工程: %s" % dst.name)
    for line in summary:
        print("  " + line)
    print("  校验: %s" % ("通过" if ok else "未通过"))
    for m in msgs:
        print("  " + m)
    if not ok:
        raise SystemExit("骨架自检未通过，已中止")
    if not apply:
        print("\n预览未执行。确认后加 --apply。")
        return 0
    mvp.write_project(dst, text)
    ok, msgs = validate_file(dst)
    for m in msgs:
        print("  " + m)
    if not ok:
        raise SystemExit("新工程写后校验失败: %s" % dst)
    print("OK 已创建: %s" % dst)
    if tpl is None:
        print("提示: 这是最小骨架，未在平台上打开验证；组件需用 `mvp comp add` 添加"
              "（干净工程里没有实例时，先用 --from 指定同类实例或从模板复制）。")
    else:
        print("提示: 空工程无相机/检测器，先 `mvp comp add --from-project <工程> <类型>` "
              "补齐实例；平台加载即会启动 WebApi（端口见 WebApi服务 属性）。")
    return 0


def rename_project(old: str, new: str, apply: bool = False) -> int:
    src = paths.project_file(old)
    stem = new[:-4] if new.lower().endswith(".xml") else new
    dst = src.with_name(stem + ".xml")
    if dst.exists():
        raise SystemExit("目标已存在: %s" % dst.name)
    dsrc = src.with_suffix("")
    ddst = dst.with_suffix("")
    print("# 工程改名: %s -> %s" % (src.name, dst.name))
    if dsrc.is_dir():
        print("  附属目录: %s -> %s" % (dsrc.name, ddst.name))
        if ddst.exists():
            raise SystemExit("目标附属目录已存在: %s（先处理冲突再改名）" % ddst.name)
    print("  提示: 若 MVP.cfg / MVP_QApp.cfg 的启动工程指向旧名，需要同步修改")
    if not apply:
        print("\n预览未执行。确认后加 --apply")
        return 0
    if holders():
        raise SystemExit(3)
    try:
        _rel(src)
    except ValueError:
        raise SystemExit("工程改名的绝对路径必须位于 VisionCLI 根目录内（外部工程请先复制到 Project/）")
    d = _default_dest(src.stem)
    # 工程备份必须包含附属目录，改名失败或误操作时才能完整恢复。
    targets = [_rel(src)]
    if dsrc.is_dir():
        targets += [_rel(p) for p in sorted(dsrc.rglob("*")) if p.is_file()]
    guard.backup(paths.ROOT, targets, d)
    src.rename(dst)
    if dsrc.is_dir():
        try:
            dsrc.rename(ddst)
        except OSError as e:      # 附属目录失败则回滚主文件，避免只改一半
            dst.rename(src)
            raise SystemExit("附属目录改名失败，已回滚主文件: %s" % e)
    print("OK 已改名；备份 %d 个文件，清单: %s" %
          (len(targets), Path(d) / "manifest.json"))
    return 0


def delete_project(project: str, apply: bool = False, force: bool = False) -> int:
    path = paths.project_file(project)
    if not path.exists():
        raise SystemExit("工程不存在: %s" % project)
    d = path.with_suffix("")
    print("# 删除工程: %s" % path.name)
    if d.is_dir():
        print("  同时删除附属目录: %s" % d.name)
    if not apply:
        print("\n预览未执行。确认后加 --apply（会先备份）")
        return 0
    if holders():
        raise SystemExit(3)
    if not force:
        raise SystemExit("删除不可逆，确认请加 --force")
    try:
        _rel(path)
    except ValueError:
        raise SystemExit("工程删除的绝对路径必须位于 VisionCLI 根目录内（外部工程请先复制到 Project/）")
    dest = _default_dest(path.stem)
    # 主 XML 与附属目录里的资源（脚本/UI/模型/描述）一起备份，否则删了无法恢复（C01）
    targets = [_rel(path)]
    if d.is_dir():
        targets += [_rel(p) for p in sorted(d.rglob("*")) if p.is_file()]
    guard.backup(paths.ROOT, targets, dest)
    path.unlink()
    if d.is_dir():
        import shutil
        shutil.rmtree(d)
    print("OK 已删除（备份 %d 个文件）；备份在 %s" % (len(targets), dest))
    return 0


def child_blocks(blk: str) -> list[tuple[str, str]]:
    """组件块内的直接子 Component（槽位等），返回 [(子名, 子块)]。"""
    out, stack = [], []
    for m in re.finditer(r"<Component\b[^>]*>|</Component>", blk):
        if m.group().startswith("</"):
            start = stack.pop()
            if len(stack) == 1:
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
