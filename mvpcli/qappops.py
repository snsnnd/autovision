# -*- coding: utf-8 -*-
"""QApp 侧的可编程接口封装。

QAppSimulator.exe 是**纯命令行进程**（无窗口），通过 stdin/stdout 一行一条 JSON
与外部 Python 交换命令；协议与命令表见 QAppScriptTest/QAppSimulator_测试规则.md §3，
Python helper 是 pyLib/QAppSimulator.py 的 QAppSim。

本模块不模拟点击任何窗口——所有 QApp 相关功能都走该协议。
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from pathlib import Path

from . import paths


def _sim():
    sys.path.insert(0, str(paths.PYLIB))
    from QAppSimulator import QAppSim, QAppSimError  # noqa: F401  (pyLib 自带 helper)
    exe = paths.require_exe("sim")
    return QAppSim(str(exe), str(paths.PYLIB)), QAppSimError


def run_op(op: str, args) -> int:
    sim, QAppSimError = _sim()
    try:
        data = _dispatch(sim, QAppSimError, op, args)
    except QAppSimError as e:
        print("QAppSimulator 返回错误: %s" % e)
        return 5
    finally:
        _close(sim)
    if data is not None:
        print(_fmt(data))
    return 0


def _close(sim) -> None:
    """模拟器正常退出比 helper 的 5 秒等待慢；超时要逐级收掉，否则留下孤儿进程。"""
    try:
        sim._send(cmd="quit")
    except Exception:
        pass
    proc = getattr(sim, "_proc", None)
    if proc is None or proc.poll() is not None:
        return
    for action in ("wait15", "terminate", "kill"):
        try:
            if action == "wait15":
                proc.wait(timeout=15)
            elif action == "terminate":
                proc.terminate()
                proc.wait(timeout=5)
            else:
                proc.kill()
                proc.wait(timeout=5)
            return
        except Exception:
            continue


def _fmt(data) -> str:
    if isinstance(data, (dict, list)):
        return json.dumps(data, ensure_ascii=False, indent=2)
    return str(data)


def _dispatch(sim, err_cls, op: str, args) -> object:
    if op == "run-script":
        return sim.run_script(str(Path(args.script).resolve()), str(Path(args.project).resolve()) if args.project else "")
    if op == "trigger":
        return sim.trigger(args.signal, inspector=args.inspector or "",
                           msg_level=args.msg_level, content=args.content or "")
    if op == "send-msg":
        return sim.send_message(args.sender, args.msg_id, args.data or "")
    if op == "get-attr":
        return sim.get_attr(args.key)
    if op == "set-attr":
        return sim.set_attr(args.key, args.value)
    if op == "widget":
        return sim.get_widget(args.name)
    if op == "table":
        return sim.get_table(args.name)
    if op == "pyvar":
        return sim.get_py_var(args.name)
    if op == "human-verify":
        return sim.human_verify(args.question, args.timeout)
    if op == "quit":
        return sim._send(cmd="quit")
    if op == "batch":
        # 逃生舱：JSON 数组，元素形如 {"cmd":"getAttr","key":"..."}，原样下发协议
        cmds = json.loads(Path(args.file).read_text(encoding="utf-8"))
        if not isinstance(cmds, list):
            raise SystemExit("batch 文件必须是 JSON 数组")
        return [sim._send(**c) for c in cmds]
    raise SystemExit("未实现的 sim 操作: %s" % op)


def _sim_pids() -> set[int]:
    import psutil
    out = set()
    for p in psutil.process_iter(["pid", "name"]):
        try:
            if (p.info.get("name") or "").lower().rsplit(".", 1)[0] == "qappsimulator":
                out.add(p.pid)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return out


def query_api(class_name: str | None, dir_only: bool) -> int:
    """封装 QAppScriptTest/query_mvp_api.py：查询模拟器注册的 PythonQt/MVP 类。"""
    script = paths.QAPP_TEST / "query_mvp_api.py"
    if not script.exists():
        raise SystemExit("找不到 %s" % script)
    cmd = [sys.executable, str(script)]
    if class_name:
        cmd.append(class_name)
    if dir_only:
        cmd.append("--dir")
    print("$ %s" % " ".join(cmd))
    before = _sim_pids()
    rc = subprocess.run(cmd, cwd=str(paths.QAPP_TEST)).returncode
    # 该脚本按 5 秒等待模拟器退出，超时会留下还活着的进程：多等一会仍没退就收掉
    time.sleep(2.0)
    leftover = [p for p in _sim_pids() if p not in before]
    if leftover:
        import psutil
        for pid in leftover:
            try:
                psutil.Process(pid).terminate()
            except psutil.Error:
                pass
        print("已回收本次遗留的 QAppSimulator pid=%s" % leftover)
    if rc != 0:
        print("提示: query_mvp_api.py 退出时只等模拟器 5 秒，模拟器退出更慢就会抛 "
              "TimeoutExpired 并以非零码结束（上游脚本问题，非查询失败）。")
    return rc


def show_api_doc() -> int:
    doc = paths.QAPP_TEST / "QAppSimulator_测试规则.md"
    if not doc.exists():
        raise SystemExit("找不到 %s" % doc)
    text = doc.read_text(encoding="utf-8", errors="replace")
    start = text.find("### 3.2 支持的命令")
    end = text.find("## 4.")
    if start < 0 or end < 0:
        print(text)
        return 0
    print(text[start:end].rstrip())
    return 0


# ---------------------------------------------------------------- 界面文件 ui/
def _ui_dir(project: str) -> Path:
    d = paths.project_file(project).with_suffix("")
    ui = d / "ui"
    if not ui.is_dir():
        raise SystemExit("工程 %s 没有 ui 目录（%s）。\n"
                         "可用 `mvpcli qapp ui sync %s` 按 UITemplate 生成，"
                         "或先在 MVP 里建工程。" % (d.name, ui, d.name))
    return ui


def _parse_ui(p: Path) -> dict:
    text = p.read_text(encoding="utf-8", errors="replace")
    widgets = re.findall(r'<widget class="([^"]+)" name="([^"]+)"', text)
    whats = re.findall(r'<property name="whatsThis">\s*<string>([^<]*)</string>', text, flags=re.S)
    return {"file": p, "widgets": widgets, "whats": [w.strip() for w in whats]}


def ui_list(project: str) -> int:
    ui = _ui_dir(project)
    files = sorted(ui.glob("*.ui"))
    if not files:
        raise SystemExit("%s 下没有 .ui 文件" % ui)
    print("# %s  （%d 个 .ui）" % (ui, len(files)))
    from .cli import pad
    print("%s %s %s %s" % (pad("文件", 34), pad("控件", 6), pad("绑定", 6), "根控件类"))
    print("-" * 70)
    for f in files:
        d = _parse_ui(f)
        cls = d["widgets"][0][0] if d["widgets"] else "-"
        print("%s %s %s %s" % (pad(f.name, 34), pad(len(d["widgets"]), 6),
                               pad(len(d["whats"]), 6), cls))
    print("\n详情: mvpcli qapp ui widgets <工程> <文件名>")
    return 0


def ui_widgets(project: str, file: str) -> int:
    ui = _ui_dir(project)
    p = ui / (file if file.endswith(".ui") else file + ".ui")
    if not p.exists():
        raise SystemExit("找不到 %s（用 `mvpcli qapp ui list %s` 看）" % (p, project))
    d = _parse_ui(p)
    print("# %s  控件 %d，whatsThis 绑定 %d" % (p.name, len(d["widgets"]), len(d["whats"])))
    print("  控件:")
    for cls, name in d["widgets"]:
        print("    %-22s %s" % (cls, name))
    print("  whatsThis 绑定（QApp 用它把控件映射到属性/文案）:")
    for w in d["whats"]:
        print("    %s" % w)
    return 0


def ui_check(project: str) -> int:
    """离线交叉检查：工具页 .ui 是否齐全、objectName 是否重复、main.py 引用的 ui 是否存在。"""
    from .projectops import read_text as _read_proj

    ui = _ui_dir(project)
    xml = paths.project_file(project)
    src = _read_proj(xml)
    bad = 0

    names = [n for n, _b in _top_components(xml)]
    m = re.search(r"<工程界面的组件[^>]*>\s*<Val>(.*?)</Val>", src, flags=re.S)
    canvas = {x for x in (m.group(1).split(";") if m else []) if x}
    tools = _tool_refs(src)

    print("# 界面完整性检查: %s" % xml.name)
    seen: set[str] = set()
    for n in names:
        # 只看真正的实例（名字带 -N）；工厂块是“零件清单”，不需要界面页
        im = re.match(r"^(.+)-\d+$", n)
        if not im:
            continue
        base = im.group(1)
        if not any(k in base for k in ("工具", "检测器", "对象", "测量")):
            continue
        if base in seen:
            continue
        seen.add(base)
        used = n in canvas or n in tools
        want = ui / (base + ".ui")
        if want.exists():
            print("  OK   工具页 %s.ui  ← %s%s" % (base, n, "（画布）" if n in canvas else ""))
        elif used:
            print("  FAIL 缺工具页: %s.ui   （%s 打开该页会缺页）" % (base, n))
            bad += 1
        else:
            print("  -    %s 无 %s.ui（该实例未在画布/工具链中使用）" % (n, base))

    # 2) objectName 重复
    for f in sorted(ui.glob("*.ui")):
        d = _parse_ui(f)
        seen_n: dict[str, int] = {}
        for _cls, nm in d["widgets"]:
            seen_n[nm] = seen_n.get(nm, 0) + 1
        dup = [k for k, v in seen_n.items() if v > 1]
        if dup:
            print("  FAIL %s 内 objectName 重复: %s" % (f.name, ", ".join(dup)))
            bad += 1

    # 3) main.py 引用的 .ui 是否都在
    main = xml.with_suffix("") / "main.py"
    if main.exists():
        text = main.read_text(encoding="utf-8", errors="replace")
        for ref in sorted(set(re.findall(r'["\']([\w一-鿿 .\-]+\.ui)["\']', text))):
            if not (ui / ref).exists():
                print("  FAIL main.py 引用的 %s 在 ui/ 下不存在" % ref)
                bad += 1
        print("  main.py: %s (%d 行)" % (main.name, len(text.splitlines())))
    else:
        print("  注意 该工程没有 main.py（QApp 将只加载自动生成的基础界面）")

    print("\n结论: %s（%d 个问题）" % ("通过" if not bad else "有问题", bad))
    return 4 if bad else 0


def _top_components(xml: Path):
    from .projectops import read_text
    paths.add_toolkit_path()
    import mvp_project_lib as mvp
    return mvp.components(read_text(xml))


def _tool_refs(src: str) -> dict[str, str]:
    """{工具实例: 挂载它的检测器}，来自属性“图像处理对象列表”。"""
    paths.add_toolkit_path()
    import mvp_project_lib as mvp
    refs: dict[str, str] = {}
    for name, blk in mvp.components(src):
        m = re.search(r"<图像处理对象列表[^>]*>\s*<Val>(.*?)</Val>", blk, flags=re.S)
        if not m:
            continue
        for t in [x for x in m.group(1).split(";") if x]:
            refs[t] = name
    return refs


# ---------------------------------------------------------------- UITemplate 同步
def ui_sync(project: str, layout: str, apply: bool) -> int:
    """封装 UITemplate/sync_mvp_ui.py（等价 `UITemplate/同步界面.cmd`）。

    前置：MVPlatform / MVP_QApp / Qt Designer 必须已退出（脚本自己也会校验进程状态）。
    默认只预览，--apply 才备份并写入生成的界面。
    """
    tool = paths.BIN / "UITemplate" / "sync_mvp_ui.py"
    if not tool.exists():
        raise SystemExit("找不到 %s" % tool)
    ui = _ui_dir(project)
    _assert_designers_closed()

    cmd = [sys.executable, str(tool), "--ui-dir", str(ui), "--layout-mode", layout]
    if apply:
        cmd.append("--apply")
    print("$ %s" % " ".join(cmd))
    print("模式: %s；%s" % (layout,
                           "将备份并写入 ui/" if apply else "仅预览，不写盘"))
    return subprocess.run(cmd, cwd=str(paths.BIN)).returncode


def _assert_designers_closed() -> None:
    import psutil
    targets = {"designer": "Qt Designer", "designer.exe": "Qt Designer"}
    hits = []
    for p in psutil.process_iter(["name"]):
        n = (p.info.get("name") or "").lower()
        if n in targets:
            hits.append(targets[n])
    if hits:
        raise SystemExit("ERROR: %s 正在运行，先关闭再同步界面。" % ", ".join(sorted(set(hits))))


# ---------------------------------------------------------------- 脚本 main.py
def script_list(project: str) -> int:
    d = paths.project_file(project).with_suffix("")
    if not d.exists():
        print("%s 没有附属目录" % d.name)
        return 0
    pys = sorted(d.glob("*.py")) + sorted(d.glob("**/*.py"))
    seen, uniq = set(), []
    for p in pys:
        if p not in seen:
            seen.add(p)
            uniq.append(p)
    print("# %s 的 Python 脚本（QApp 用 PythonQt 跑，Python 3.5 语义）" % d.name)
    if not uniq:
        print("  （无）")
        return 0
    for p in uniq:
        txt = p.read_text(encoding="utf-8", errors="replace")
        print("  %-40s %6d 字节  %3d 行" % (p.relative_to(d).as_posix(), p.stat().st_size,
                                            len(txt.splitlines())))
    return 0


def script_check(project: str, compile_only: bool = False) -> int:
    """main.py 语法编译检查（不执行，不启动 QApp）。"""
    d = paths.project_file(project).with_suffix("")
    main = d / "main.py"
    if not main.exists():
        print("没有 main.py（%s）" % main)
        return 0
    # utf-8-sig：脚本常带 BOM，按普通 utf-8 读会让 compile() 报 U+FEFF
    src = main.read_bytes().decode("utf-8-sig", errors="replace")
    try:
        compile(src, str(main), "exec")
    except SyntaxError as e:
        print("FAIL main.py 第 %d 行语法错误: %s" % (e.lineno or 0, e.msg))
        print("     按 QApp 编程规则，脚本要兼容内嵌 Python 3.5。")
        return 4
    print("OK   main.py 语法可编译（%d 行）" % len(src.splitlines()))
    if compile_only:
        return 0
    # 常见绑定对象缺失：脚本里 getWidget/getTableData 的对象名必须在某个 .ui 里
    ui = d / "ui"
    have: set[str] = set()
    if ui.is_dir():
        for f in ui.glob("*.ui"):
            have |= {n for _c, n in _parse_ui(f)["widgets"]}
    used = set(re.findall(r"(?:getWidget|findWidget|getTableData|findChild)\s*\(\s*[\"']([^\"']+)[\"']", src))
    missing = sorted(x for x in used if have and x not in have)
    if missing:
        print("FAIL 脚本引用但所有 .ui 中都没有的 objectName: %s" % ", ".join(missing))
        return 4
    if used:
        print("OK   脚本引用的 %d 个 objectName 都能在 .ui 中找到" % len(used))
    return 0


# ---------------------------------------------------------------- pyLib
def pylib_list() -> int:
    if not paths.PYLIB.is_dir():
        raise SystemExit("找不到 pyLib: %s" % paths.PYLIB)
    print("# %s（界面脚本可直接 import 的模块）" % paths.PYLIB)
    for p in sorted(paths.PYLIB.glob("*.py")):
        src = p.read_text(encoding="utf-8", errors="replace")
        tops = re.findall(r"^(?:def|class)\s+(\w+)", src, flags=re.M)
        print("  %-24s %6d 字节  %s" % (p.name, p.stat().st_size,
                                        (", ".join(tops[:6]) + ("..." if len(tops) > 6 else ""))
                                        if tops else ""))
    print("\n协议 helper: QAppSimulator.py → QAppSim（`mvpcli qapp sim` 就是它的封装）")
    print("查询类/方法:  mvpcli qapp api <类名> | mvpcli qapp api --dir")
    return 0
