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

from . import fsutil, paths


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


# ---------------------------------------------------------------- 常驻模拟器会话
def _jobs_dir() -> Path:
    d = paths.SESSIONS_DIR
    d.mkdir(parents=True, exist_ok=True)
    return d


def _sim_state(sid: str) -> Path:
    return _jobs_dir() / ("sim-%s.json" % sid)


def _read_state(sid: str) -> dict:
    p = _sim_state(sid)
    if not p.exists():
        raise SystemExit("没有会话 %s（先 `mvpcli qapp sim session start`）" % sid)
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except ValueError:
        raise SystemExit("会话状态文件损坏: %s" % p)


def _rpc(port: int, cmd: dict, timeout: float = 60.0) -> dict:
    import socket
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as s:
        s.sendall((json.dumps(cmd, ensure_ascii=False) + "\n").encode("utf-8"))
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    text = buf.decode("utf-8", errors="replace").strip()
    if not text:
        return {"status": "error", "message": "会话无响应"}
    try:
        return json.loads(text)
    except ValueError:
        return {"status": "error", "message": "会话返回非 JSON: %s" % text[:200]}


def _pid_alive(pid: int) -> bool:
    try:
        import psutil
        return psutil.Process(pid).is_running()
    except Exception:
        return False


def sim_session_start(sid: str, idle: int) -> int:
    import os as _os
    state = _sim_state(sid)
    if state.exists():
        try:
            st = json.loads(state.read_text(encoding="utf-8"))
        except ValueError:
            st = {}
        if _pid_alive(int(st.get("pid") or 0)):
            raise SystemExit("会话 %s 已在运行（pid=%s port=%s）" % (sid, st.get("pid"), st.get("port")))
        state.unlink()
    exe = paths.require_exe("sim")
    root = Path(__file__).resolve().parent.parent
    env = dict(_os.environ)
    env["PYTHONPATH"] = str(root) + (_os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    logp = state.with_suffix(".log")
    with open(str(logp), "wb") as log:
        subprocess.Popen([sys.executable, "-m", "mvpcli.simbroker",
                          "--exe", str(exe), "--pylib", str(paths.PYLIB),
                          "--state", str(state), "--idle", str(idle)],
                         cwd=str(root), env=env, stdin=subprocess.DEVNULL,
                         stdout=log, stderr=log, creationflags=0x00000008 | 0x00000200)
    deadline = time.time() + 20
    while time.time() < deadline:
        if state.exists():
            try:
                st = json.loads(state.read_text(encoding="utf-8"))
                if _rpc(int(st["port"]), {"op": "ping"}, timeout=2).get("status") == "ok":
                    print("会话 %s 已启动: pid=%s port=%s" % (sid, st["pid"], st["port"]))
                    print("下一步: mvpcli qapp sim session exec '{\"cmd\":\"getWidget\",\"name\":\"f_labelInfo\"}'")
                    return 0
            except Exception:
                pass
        time.sleep(0.4)
    raise SystemExit("会话启动超时（日志: %s）" % logp)


def _load_cmd(spec: str):
    raw = spec
    if not spec.lstrip().startswith(("{", "[")):
        p = Path(spec)
        if not p.is_file():
            raise SystemExit("需要 JSON 文本或 .json 文件: %s" % spec)
        raw = p.read_text(encoding="utf-8-sig")
    try:
        return json.loads(raw)
    except ValueError as e:
        raise SystemExit("JSON 解析失败: %s" % e)


def sim_session_exec(sid: str, spec: str) -> int:
    st = _read_state(sid)
    cmds = _load_cmd(spec)
    cmds = cmds if isinstance(cmds, list) else [cmds]
    ok = True
    for c in cmds:
        if not isinstance(c, dict):
            raise SystemExit("命令必须是对象，收到: %r" % (c,))
        resp = _rpc(int(st["port"]), c)
        if resp.get("status") == "ok":
            print(_fmt(resp.get("data")))
        else:
            ok = False
            print("错误: %s" % resp.get("message"))
    return 0 if ok else 5


def sim_session_status(sid: str, as_json: bool) -> int:
    p = _sim_state(sid)
    if not p.exists():
        if as_json:
            print(json.dumps({"id": sid, "alive": False}, ensure_ascii=False))
        else:
            print("会话 %s: 未运行" % sid)
        return 1
    st = json.loads(p.read_text(encoding="utf-8"))
    alive = _pid_alive(int(st.get("pid") or 0))
    ping = None
    if alive:
        try:
            ping = _rpc(int(st["port"]), {"op": "ping"}, timeout=3).get("status")
        except Exception as e:
            ping = "error: %s" % e
    if as_json:
        print(json.dumps(dict(st, id=sid, alive=alive, ping=ping), ensure_ascii=False, indent=2))
    else:
        print("会话 %s: %s" % (sid, "运行中" if alive else "已退出（状态文件残留）"))
        if alive:
            print("  pid=%s  模拟器 pid=%s  port=%s  ping=%s"
                  % (st.get("pid"), st.get("sim_pid"), st.get("port"), ping))
    return 0 if alive else 1


def sim_session_stop(sid: str) -> int:
    p = _sim_state(sid)
    if not p.exists():
        print("会话 %s 未运行" % sid)
        return 0
    st = json.loads(p.read_text(encoding="utf-8"))
    try:
        _rpc(int(st["port"]), {"op": "quit"}, timeout=5)
        print("已通知会话 %s 退出" % sid)
    except Exception:
        print("会话无响应，强制结束 pid=%s" % st.get("pid"))
        try:
            import psutil
            psutil.Process(int(st["pid"])).terminate()
        except Exception:
            pass
    for _ in range(30):
        if not p.exists():
            break
        time.sleep(0.3)
    if p.exists():
        p.unlink()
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
    # 与编辑侧共用顺序无关的解析，避免 native 属性顺序把控件漏掉（C24）
    widgets = [(s["class"], s["name"]) for s in _widget_spans(text)]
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


def _canvas_shape(block: str) -> str:
    """从 <区域位置> 判断是矩形组件还是连线：2 个点=矩形，>2 个点=折线（连线类）。"""
    m = re.search(r"<区域位置[^>]*>\s*<Val>(.*?)</Val>", block, flags=re.S)
    if not m:
        return ""
    pts = re.findall(r"\(\s*-?\d+\s*,\s*-?\d+\s*\)", m.group(1))
    if len(pts) == 2:
        return "rect"
    return "line" if len(pts) > 2 else ""


def ui_check(project: str, as_json: bool = False) -> int:
    """离线交叉检查：工具页 .ui 是否齐全、objectName 是否重复、main.py 引用的 ui 是否存在。"""
    from .projectops import read_text as _read_proj

    ui = _ui_dir(project)
    xml = paths.project_file(project)
    if not xml.is_file():
        raise SystemExit("找不到工程文件 %s（用 `mvpcli project list` 看现有工程）" % xml)
    src = _read_proj(xml)
    findings: list[dict] = []

    def add(level: str, message: str, **extra) -> None:
        findings.append(dict(level=level, message=message, **extra))

    comps = _top_components(xml)
    m = re.search(r"<工程界面的组件[^>]*>\s*<Val>(.*?)</Val>", src, flags=re.S)
    canvas = {x for x in (m.group(1).split(";") if m else []) if x}
    tools = _tool_refs(src)

    # 判定依据是“是否真的被使用 + 是不是矩形可视组件”，不再靠组件名里的关键字猜
    seen: set[str] = set()
    for n, blk in comps:
        # 只看真正的实例（名字带 -N）；工厂块是“零件清单”，不需要界面页
        im = re.match(r"^(.+)-\d+$", n)
        if not im:
            continue
        base = im.group(1)
        if base in seen:
            continue
        seen.add(base)
        used = n in canvas or n in tools
        want = ui / (base + ".ui")
        if want.exists():
            add("OK", "工具页 %s.ui ← %s%s" % (base, n, "（画布）" if n in canvas else ""),
                kind="page", name=n)
        elif not used:
            add("INFO", "%s 无 %s.ui（该实例未在画布/工具链中使用）" % (n, base),
                kind="page", name=n)
        elif _canvas_shape(blk) != "rect" and n not in tools:
            add("INFO", "%s 是连线/非矩形组件，不要求工具页" % n, kind="page", name=n)
        elif n in tools:
            add("FAIL", "缺工具页: %s.ui（%s 的工具参数页，打开该页会缺页）" % (base, n),
                kind="page", name=n)
        else:
            add("WARN", "%s 无自定义页 %s.ui（平台会显示自动生成的属性页）" % (n, base),
                kind="page", name=n)

    # 2) objectName 重复：Qt 允许不同父容器同名；只有脚本无作用域引用时才升级为失败
    main = xml.with_suffix("") / "main.py"
    script_text = main.read_text(encoding="utf-8", errors="replace") if main.exists() else ""
    for f in sorted(ui.glob("*.ui")):
        d = _parse_ui(f)
        seen_n: dict[str, int] = {}
        for _cls, nm in d["widgets"]:
            seen_n[nm] = seen_n.get(nm, 0) + 1
        dup = [k for k, v in seen_n.items() if v > 1]
        if dup:
            ambiguous = [nm for nm in dup if re.search(
                r'(?:getWidget|findWidget|findChild)\s*\(\s*(["\'])%s\1' % re.escape(nm),
                script_text)]
            if ambiguous:
                add("FAIL", "%s 内 objectName 重复且脚本无作用域引用: %s（findWidget 可能命中错误控件）"
                    % (f.name, ", ".join(ambiguous)), kind="dup", file=f.name)
            else:
                add("WARN", "%s 内 objectName 重复: %s（不同父容器下合法；findWidget 只命中先找到的那个）"
                    % (f.name, ", ".join(dup)), kind="dup", file=f.name)

    # 3) main.py 引用的 .ui 是否都在
    if main.exists():
        for ref in sorted(set(re.findall(r'["\']([\w一-鿿 .\-]+\.ui)["\']', script_text))):
            if not (ui / ref).exists():
                add("FAIL", "main.py 引用的 %s 在 ui/ 下不存在" % ref, kind="loadui", name=ref)
        add("INFO", "main.py: %s (%d 行)" % (main.name, len(script_text.splitlines())), kind="script")
    else:
        add("INFO", "该工程没有 main.py（QApp 将只加载自动生成的基础界面）", kind="script")

    fails = [f for f in findings if f["level"] == "FAIL"]
    if as_json:
        print(json.dumps({"project": xml.name, "ok": not fails, "fail": len(fails),
                          "warn": sum(1 for f in findings if f["level"] == "WARN"),
                          "findings": findings}, ensure_ascii=False, indent=2))
        return 4 if fails else 0
    print("# 界面完整性检查: %s" % xml.name)
    for f in findings:
        print("  %-4s %s" % (f["level"], f["message"]))
    print("\n结论: %s（%d 个问题）" % ("通过" if not fails else "有问题", len(fails)))
    return 4 if fails else 0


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
def _decode_out(b: bytes) -> str:
    """子进程输出可能是 GBK（Windows 控制台）也可能是 UTF-8，按替换率取像样的那个。"""
    if not b:
        return ""
    gbk = b.decode("gbk", errors="replace")
    utf = b.decode("utf-8", errors="replace")
    return gbk if gbk.count("\ufffd") <= utf.count("\ufffd") else utf


def _extract_json(text: str):
    """从工具输出里抠出第一段 JSON（sync_mvp_ui.py 会打印一份 report）。"""
    i = text.find("{")
    while i >= 0:
        try:
            obj, _end = json.JSONDecoder().raw_decode(text[i:])
            return obj
        except ValueError:
            i = text.find("{", i + 1)
    return None


def ui_sync(project: str, layout: str, apply: bool, as_json: bool = False) -> int:
    """封装 UITemplate/sync_mvp_ui.py（等价 `UITemplate/同步界面.cmd`）。

    前置：MVPlatform / MVP_QApp / Qt Designer 必须已退出（脚本自己也会校验进程状态）。
    默认只预览，--apply 才备份并写入生成的界面。
    `--json` 时直接取脚本自己打印的 report（它本来就输出 JSON），agent 不用解析中文。
    """
    tool = paths.UITEMPLATE / "sync_mvp_ui.py"
    if not tool.exists():
        raise SystemExit("找不到 %s" % tool)
    ui = _ui_dir(project)
    _assert_designers_closed()

    cmd = [sys.executable, str(tool), "--ui-dir", str(ui), "--layout-mode", layout]
    if apply:
        cmd.append("--apply")
    if not as_json:
        print("$ %s" % " ".join(cmd))
        print("模式: %s；%s" % (layout, "将备份并写入 ui/" if apply else "仅预览，不写盘"))
        if layout == "standard":
            print("WARN standard 会重排控件位置。已交付/客户工程的复刻请用 --layout preserve。")
    proc = subprocess.run(cmd, cwd=str(paths.BIN), capture_output=True)
    text = _decode_out(proc.stdout) + _decode_out(proc.stderr)
    if as_json:
        print(json.dumps({"ok": proc.returncode == 0, "rc": proc.returncode,
                          "mode": layout, "apply": apply,
                          "report": _extract_json(text),
                          "tail": text.strip().splitlines()[-15:]},
                         ensure_ascii=False, indent=2))
    else:
        print(text.rstrip())
    return proc.returncode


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


def ui_plan(project: str, layout: str) -> int:
    """直接调用 UITemplate 的 Generator 做**非写盘**预览，输出结构化 JSON。

    与 `ui sync`（subprocess 跑完整流程，含备份/写盘/留痕）互补：
    这里只回答“按当前工程 XML 会生成什么、会改哪些文件、有哪些告警”。
    """
    import importlib.util

    tool = paths.UITEMPLATE / "sync_mvp_ui.py"
    if not tool.exists():
        raise SystemExit("找不到 %s" % tool)
    spec = importlib.util.spec_from_file_location("_uitemplate_sync", tool)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    ui = _ui_dir(project)
    xml = paths.project_file(project)
    try:
        result = mod.plan(ui, xml, layout)
    except Exception as e:  # 契约不通过等情况：如实返回，不伪装成功
        print(json.dumps({"ok": False, "project": str(xml), "error": str(e)},
                         ensure_ascii=False, indent=2))
        return 5
    print(json.dumps({
        "ok": True,
        "project": str(xml),
        "ui_dir": str(ui),
        "layout": layout,
        "validated_files": result["count"],
        "changed_files": sorted(result["pending"]),
        "warnings": result["warnings"],
        "report": {k: v for k, v in result["report"].items() if k != "managed"},
    }, ensure_ascii=False, indent=2))
    return 0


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


def script_check(project: str, compile_only: bool = False, as_json: bool = False) -> int:
    """main.py 语法编译检查（不执行，不启动 QApp）。"""
    d = paths.project_file(project).with_suffix("")
    main = d / "main.py"
    findings: list[dict] = []

    def add(level: str, message: str, **extra) -> None:
        findings.append(dict(level=level, message=message, **extra))

    rc = 0
    if not main.exists():
        add("INFO", "没有 main.py（%s）" % main)
        src = ""
    else:
        # utf-8-sig：脚本常带 BOM，按普通 utf-8 读会让 compile() 报 U+FEFF
        src = main.read_bytes().decode("utf-8-sig", errors="replace")
        try:
            compile(src, str(main), "exec")
            _reject_python36_plus(src, main)
            add("OK", "main.py 语法可编译（%d 行，符合 Python 3.5 目标语法）"
                % len(src.splitlines()))
        except SyntaxError as e:
            add("FAIL", "main.py 第 %d 行语法错误: %s" % (e.lineno or 0, e.msg), kind="syntax")
            add("INFO", "按 QApp 编程规则，脚本要兼容内嵌 Python 3.5")
            rc = 4
        except _Py35Error as e:
            add("FAIL", "main.py %s" % e, kind="syntax")
            add("INFO", "按 QApp 编程规则，脚本要兼容内嵌 Python 3.5")
            rc = 4

    if main.exists() and rc == 0 and not compile_only:
        # 常见绑定对象缺失：脚本里 getWidget/findWidget 的对象名必须在某个 .ui 里
        ui = d / "ui"
        have: set[str] = set()
        if ui.is_dir():
            for f in ui.glob("*.ui"):
                have |= {n for _c, n in _parse_ui(f)["widgets"]}
        used, prefixes = set(), set()
        for m in re.finditer(r'(?:getWidget|findWidget|getTableData|findChild)\s*\(\s*(["\'])([^"\']+)\1\s*(\+)?',
                             src):
            (prefixes if m.group(3) else used).add(m.group(2))
        missing = sorted(x for x in used if have and x not in have)
        bad_prefix = sorted(p for p in prefixes if have and not any(n.startswith(p) for n in have))
        if missing:
            add("FAIL", "脚本引用但所有 .ui 中都没有的 objectName: %s" % ", ".join(missing),
                kind="widget", names=missing)
            rc = 4
        if bad_prefix:
            add("FAIL", "脚本用拼接名引用，但没有任何控件以该前缀开头: %s" % ", ".join(bad_prefix),
                kind="prefix", names=bad_prefix)
            rc = 4
        if rc == 0 and (used or prefixes):
            add("OK", "脚本引用的 %d 个 objectName（另 %d 个拼接前缀）都能在 .ui 中找到"
                % (len(used), len(prefixes)))

    fails = [f for f in findings if f["level"] == "FAIL"]
    if as_json:
        print(json.dumps({"project": project, "ok": not fails, "fail": len(fails),
                          "findings": findings}, ensure_ascii=False, indent=2))
        return rc
    for f in findings:
        print("%-4s %s" % (f["level"], f["message"]))
    return rc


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


# ---------------------------------------------------------------- 工程复刻（克隆模板）
_CLONE_JUNK_DIRS = {"__pycache__", "backupproject", ".backups"}
_CLONE_JUNK_SUFFIX = (".pyc", ".pyo", ".rar")


def _looks_junk(rel: Path, drop_backups: bool = False) -> bool:
    """缓存/备份/中间产物：克隆时不复制（任一层目录名命中即算）。

    `backup_*` / `ui_backup_*` 里的前者可能是业务文件（不同团队命名习惯不同），
    默认**保留**并提示；确认是垃圾时用 `--drop-backups` 才跳过。
    """
    parts = [x.lower() for x in rel.parts]
    for part in parts:
        if part in _CLONE_JUNK_DIRS:
            return True
        if part.startswith("ui_backup_"):
            return True
        if drop_backups and part.startswith("backup_"):
            return True
    name = parts[-1]
    if name.endswith(_CLONE_JUNK_SUFFIX):
        return True
    if ".bak" in name or ".corrupt" in name:
        return True
    return name == "ui_sync.log"


def _human_bytes(n: int) -> str:
    x = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if x < 1024 or unit == "GB":
            return ("%d %s" % (x, unit)) if unit == "B" else ("%.1f %s" % (x, unit))
        x /= 1024.0
    return "%d B" % n


def _resolve_project_src(arg: str) -> Path:
    """接受本地工程名、Project\\x.xml、或任意已存在的工程目录/XML（外部客户包）。"""
    p = Path(arg)
    try:
        exists = p.exists()
    except OSError:
        exists = False
    if exists:
        if p.is_dir():
            cand = p.parent / (p.name + ".xml")
            if cand.is_file():
                return cand
            raise SystemExit("目录 %s 旁边没有同名工程 XML（期望 %s）" % (p, cand))
        if p.is_file() and p.suffix.lower() == ".xml":
            return p
    return paths.project_file(arg)


def _missing_libs(xml: Path) -> list[str]:
    """工程 <已使用的库文件> 里、本机 Com_dll 缺失的 DLL（克隆后跑不起来的主因）。

    属性值两种写法都有：`BasePackage;PowerCV;` 和 `BasePackage.dll;`，统一按文件名干比较。
    """
    from .projectops import read_text
    paths.add_toolkit_path()
    import mvp_project_lib as mvp
    libs = [x for x in (mvp.get_prop(read_text(xml), "已使用的库文件") or "").split(";") if x]
    have = {f.stem.lower() for f in (paths.BIN / "Com_dll").glob("*.dll")}
    return [x for x in libs if Path(x).stem.lower() not in have]


def clone(new: str, src_arg: str, apply: bool, keep_junk: bool, set_start: bool,
          drop_backups: bool = False) -> int:
    """把一个已有工程（本地或外部客户包）整份复刻成新工程。

    只复制运行需要的文件：主 XML + 附属目录（main.py、ui/、*.c、*.sub、牌号子目录…），
    剔除 __pycache__ / *.pyc / *.bak_* / *.corrupt* / ui_backup_* 等缓存与备份。
    默认只预览；--apply 才写盘，写后自动做工程校验 + 界面/脚本自检。
    """
    import shutil

    src = _resolve_project_src(src_arg)
    stem = Path(new).stem
    if not stem:
        raise SystemExit("新工程名不能为空")
    dst = paths.PROJECT_DIR / (stem + ".xml")
    if dst.exists():
        raise SystemExit("目标工程已存在: %s" % dst)
    if src.resolve() == dst.resolve():
        raise SystemExit("源与目标相同")
    src_dir = src.with_suffix("")
    dst_dir = dst.with_suffix("")

    keep, drop = [], []
    if src_dir.is_dir():
        for f in sorted(src_dir.rglob("*")):
            if not f.is_file():
                continue
            rel = f.relative_to(src_dir)
            (drop if (_looks_junk(rel, drop_backups) and not keep_junk) else keep).append(f)

    def _rel_of(f: Path) -> str:
        try:
            return f.relative_to(src_dir).as_posix()
        except ValueError:
            return f.name

    keep_bytes = src.stat().st_size + sum(f.stat().st_size for f in keep)
    print("# 复刻工程 %s  ←  %s" % (dst.name, src))
    print("  主 XML    : %s（%s）" % (src.name, _human_bytes(src.stat().st_size)))
    print("  附属目录  : %s（%d 个文件，%s）" % (
        src_dir.name if src_dir.is_dir() else "无", len(keep),
        _human_bytes(sum(f.stat().st_size for f in keep))))
    print("  合计写入  : %d 个文件，%s" % (1 + len(keep), _human_bytes(keep_bytes)))
    keep_backups = [f for f in keep if any(p.lower().startswith("backup_") for p in f.relative_to(src_dir).parts)] \
        if src_dir.is_dir() else []
    if keep_backups:
        print("  保留      : %d 个 backup_* 文件（默认不当作垃圾；确认无用可加 --drop-backups）"
              % len(keep_backups))
    if drop:
        print("  跳过      : %d 个缓存/备份，%s" % (
            len(drop), _human_bytes(sum(f.stat().st_size for f in drop))))
        for f in drop[:8]:
            print("              - %s" % _rel_of(f))
        if len(drop) > 8:
            print("              ... 另有 %d 个" % (len(drop) - 8))
    subs = sorted(src_dir.glob("*.sub")) if src_dir.is_dir() else []
    if subs:
        print("  牌号 .sub : %s" % ", ".join(p.name for p in subs))
    miss = _missing_libs(src)
    if miss:
        print("  缺依赖库  : %s" % ", ".join(miss))
        print("              本机 Com_dll 里没有；运行前从模板包的 Com_dll 复制过来")
    else:
        print("  依赖库    : 本机 Com_dll 齐全")

    from . import projectops
    src_ok, src_msgs = projectops.validate_file(src)
    print("  工程校验  : %s" % ("通过" if src_ok else "不通过"))
    if not src_ok:
        for m in src_msgs:
            if m.startswith("FAIL"):
                print("              " + m)
        print("              模板本身有问题，克隆会原样带过来（可先 `mvpcli project save <模板>` 修）")

    hits = []
    for f in [src] + keep:
        if f.suffix.lower() not in (".xml", ".py", ".ui", ".sub", ".c", ".txt"):
            continue
        try:
            t = f.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        n = t.count(src.stem)
        if n:
            hits.append((_rel_of(f), n))
    if hits:
        print("  提醒      : %d 个文件里出现模板名“%s”，克隆后按需手工改：" % (len(hits), src.stem))
        for name, n in hits[:8]:
            print("              - %s ×%d" % (name, n))

    if not apply:
        print("\n预览未执行。确认后加 --apply（写后自动跑工程校验 + ui/script 自检）")
        return 0

    shutil.copy2(src, dst)
    if src_dir.is_dir():
        dst_dir.mkdir(parents=True, exist_ok=True)
        for f in keep:
            out = dst_dir / f.relative_to(src_dir)
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, out)

    ok, msgs = projectops.validate_file(dst)
    print("OK 已创建: %s%s" % (dst, " + %s/" % dst_dir.name if dst_dir.is_dir() else ""))
    for m in msgs:
        print("  " + m)

    if (dst_dir / "ui").is_dir():
        print()
        ui_check(stem)
    if (dst_dir / "main.py").exists():
        print()
        script_check(stem)

    if set_start:
        from . import cfgio
        print()
        cfgio.set_values("qapp", ["StartProject=%s.xml" % stem, "AotuLoadProject=true"],
                         apply=True)
    print("\n启动: mvpcli qapp start --project %s" % stem)
    if not (ok and src_ok):
        print("注意: 新工程校验未通过（模板本身的问题，已原样复制）")
        return 4
    return 0


# ---------------------------------------------------------------- .ui 文本级编辑
_PROP_RE = re.compile(r'<property name="([^"]*)"\s*>(.*?)</property>', re.S)
# widget 开标签可能带额外属性（如 native="true"），也可能自闭合（空容器）
_WIDGET_TAG = re.compile(r'<widget\b([^>]*?)(/?)>|</widget>')
_ATTR_CLASS = re.compile(r'\bclass="([^"]*)"')
_ATTR_NAME = re.compile(r'\bname="([^"]*)"')


def _read_ui(p: Path) -> tuple[str, bool, str]:
    raw = p.read_bytes()
    bom = raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8-sig" if bom else "utf-8", errors="replace")
    return text, bom, ("\r\n" if "\r\n" in text else "\n")


def _write_ui(p: Path, text: str, bom: bool) -> None:
    fsutil.write_bytes(p, (b"\xef\xbb\xbf" if bom else b"") + text.encode("utf-8"))


def _widget_spans(text: str) -> list[dict]:
    """按出现顺序给出每个 <widget> 的区间、类名、objectName、层级。

    兼容 Designer 的三种写法：`<widget class= name=>`、带额外属性
    （`native="true"` 等）、自闭合空容器 `<widget ... />`。
    """
    spans, stack = [], []
    for m in _WIDGET_TAG.finditer(text):
        if m.group(0).startswith("</"):
            if stack:
                start, cls, name, depth = stack.pop()
                spans.append({"start": start, "end": m.end(), "class": cls,
                              "name": name, "depth": depth})
            continue
        attrs = m.group(1) or ""
        cm, nm = _ATTR_CLASS.search(attrs), _ATTR_NAME.search(attrs)
        if not (cm and nm):
            continue
        if m.group(2) == "/":
            spans.append({"start": m.start(), "end": m.end(), "class": cm.group(1),
                          "name": nm.group(1), "depth": len(stack), "self_closing": True})
        else:
            stack.append((m.start(), cm.group(1), nm.group(1), len(stack)))
    return sorted(spans, key=lambda s: s["start"])


def _block_props(block: str) -> list[tuple[str, str]]:
    """控件块内的**直接**属性（排除子控件里的同名属性）。"""
    kids = [s for s in _widget_spans(block) if s["start"] > 0]
    out = []
    for m in _PROP_RE.finditer(block):
        if any(k["start"] <= m.start() < k["end"] for k in kids):
            continue
        out.append((m.group(1), m.group(0)))
    return out


def _prop_value(pxml: str) -> str:
    m = re.search(r"<string(?:\s[^>]*)?>(.*?)</string>", pxml, re.S)
    if m:
        return re.sub(r"\s*\r?\n\s*", " ", m.group(1)).strip()
    for tag in ("bool", "number", "enum", "cstring"):
        m = re.search(r"<%s>(.*?)</%s>" % (tag, tag), pxml, re.S)
        if m:
            return m.group(1).strip()
    m = re.search(r"<rect>(.*?)</rect>", pxml, re.S)
    if m:
        vals = dict(re.findall(r"<(x|y|width|height)>([^<]*)</\1>", m.group(1)))
        if len(vals) == 4:
            return "(%s,%s %sx%s)" % (vals["x"], vals["y"], vals["width"], vals["height"])
    m = re.search(r"<size>(.*?)</size>", pxml, re.S)
    if m:
        vals = dict(re.findall(r"<(width|height)>([^<]*)</\1>", m.group(1)))
        if vals:
            return "%sx%s" % (vals.get("width", "?"), vals.get("height", "?"))
    if "<font>" in pxml:
        fam = re.search(r"<family>(.*?)</family>", pxml, re.S)
        pt = re.search(r"<pointsize>(.*?)</pointsize>", pxml, re.S)
        return "%s %spt" % (fam.group(1).strip() if fam else "-",
                            pt.group(1).strip() if pt else "-")
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", pxml)).strip()[:40]


def _xml_esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _prop_xml(name: str, value: str, kind: str, indent: str, nl: str,
              notr: bool = False) -> str:
    attr = ' notr="true"' if notr else ""
    if kind == "string":
        body = "<string%s>%s</string>" % (attr, _xml_esc(str(value)))
    elif kind == "bool":
        on = str(value).strip().lower() in ("1", "true", "yes", "on")
        body = "<bool>%s</bool>" % ("true" if on else "false")
    elif kind == "number":
        body = "<number>%s</number>" % str(value).strip()
    elif kind == "enum":
        body = "<enum>%s</enum>" % str(value).strip()
    elif kind == "rect":
        parts = [x.strip() for x in str(value).split(",")]
        if len(parts) != 4:
            raise SystemExit("geometry 需要 X,Y,W,H 四个数字，收到: %s" % value)
        body = ("<rect><x>%s</x><y>%s</y><width>%s</width><height>%s</height></rect>"
                % tuple(parts))
    else:
        raise SystemExit("不支持的属性类型: %s（可选 string/bool/number/enum/rect）" % kind)
    return "%s<property name=\"%s\">%s%s %s%s%s</property>" % (
        indent, name, nl, indent, body, nl, indent)


def _set_prop_in_block(block: str, name: str, value: str, kind: str, nl: str,
                       base_indent: str = "") -> str:
    # 自闭合空容器（<widget ... />）必须先展开成成对标签，否则属性会写到元素外面
    head = re.match(r"<widget\b[^>]*?/>", block)
    if head:
        opened = head.group(0)[:-2].rstrip() + ">"
        return (opened + nl + _prop_xml(name, value, kind, base_indent + " ", nl)
                + nl + base_indent + "</widget>" + block[head.end():])
    kids = [s for s in _widget_spans(block) if s["start"] > 0]
    for m in _PROP_RE.finditer(block):
        if m.group(1) != name:
            continue
        if any(k["start"] <= m.start() < k["end"] for k in kids):
            continue
        line_start = block.rfind("\n", 0, m.start()) + 1
        indent = block[line_start:m.start()]
        # 从行首替换：block[:m.start()] 已包含缩进，直接拼接会导致缩进逐次累加
        return (block[:line_start]
                + _prop_xml(name, value, kind, indent, nl, 'notr="true"' in m.group(0))
                + block[m.end():])
    first = re.search(r"(?m)^([ \t]*)<property ", block)
    indent = first.group(1) if first else (base_indent + " ")
    head_end = block.index(">") + 1
    return block[:head_end] + nl + _prop_xml(name, value, kind, indent, nl) + block[head_end:]


def _validate_ui_xml(text: str, label: str) -> None:
    import xml.etree.ElementTree as ET
    try:
        ET.fromstring(text.encode("utf-8"))
    except ET.ParseError as e:
        raise SystemExit("改完 XML 不合法（未写盘）: %s  @ %s" % (e, label))


def _assert_closed() -> None:
    from . import projectops
    names = projectops.holder_names()
    if names:
        raise SystemExit("有平台进程在运行（%s），先关闭再写入" % ", ".join(sorted(set(names))))


def _backup_ui(p: Path) -> None:
    paths.add_toolkit_path()
    import project_guard as guard
    from .projectops import backup_dir
    rel = str(p.resolve().relative_to(paths.ROOT))
    guard.backup(paths.ROOT, [rel], backup_dir(p.stem))


def _ui_name(value: str, label: str = "UI 文件") -> str:
    """限制 UI 文件只能是工程 ui/ 下的单层文件名。"""
    raw = str(value or "").strip()
    if not raw:
        raise SystemExit("%s 不能为空" % label)
    # Windows Path 会识别盘符/UNC；显式拒绝反斜杠也覆盖跨平台测试环境。
    candidate = Path(raw)
    if candidate.is_absolute() or raw.startswith(("/", "\\")) or ":" in raw \
            or "\\" in raw or candidate.name != raw or raw in (".", ".."):
        raise SystemExit("%s 必须是 ui/ 下的单层文件名，禁止绝对路径和 ..: %s" %
                         (label, raw))
    return raw if raw.lower().endswith(".ui") else raw + ".ui"


def _ui_file(project: str, file: str) -> Path:
    ui = _ui_dir(project).resolve()
    name = _ui_name(file)
    p = (ui / name).resolve()
    if p.parent != ui:
        raise SystemExit("UI 文件必须位于工程 ui/ 目录内: %s" % file)
    if not p.exists():
        raise SystemExit("找不到 %s（用 `mvpcli qapp ui list %s` 看）" % (p, project))
    return p


def _ui_new_file(project: str, file: str) -> Path:
    ui = _ui_dir(project).resolve()
    name = _ui_name(file, "目标 UI 文件")
    p = (ui / name).resolve()
    if p.parent != ui:
        raise SystemExit("目标 UI 文件必须位于工程 ui/ 目录内: %s" % file)
    return p


def _is_generated_ui(name: str) -> bool:
    """UITemplate 托管的页面/控件：手改会在下次 ui sync 时被覆盖。"""
    return name.startswith("auto_")


def _item_spans(text: str) -> list[tuple[int, int]]:
    spans, stack = [], []
    for m in re.finditer(r"<item(?:\s[^>]*)?>|</item>", text):
        if m.group(0).startswith("</"):
            if stack:
                spans.append((stack.pop(), m.end()))
        else:
            stack.append(m.start())
    return spans


_TEXT_CLASSES = {
    "QLabel", "QPushButton", "QCheckBox", "QRadioButton", "QToolButton", "QGroupBox",
    "QLineEdit", "QTextEdit", "QPlainTextEdit", "QCommandLinkButton",
}
_PROP_KINDS = ("string", "bool", "number", "enum", "rect")


def _elem_span(text: str, tag: str, name: str):
    """找 <tag ... name="name">…</tag>，返回 (start, end, inner_end, close_start)。"""
    for m in re.finditer(r"<%s\b([^>]*?)(/?)>" % tag, text):
        if not re.search(r'\bname="%s"' % re.escape(name), m.group(1)):
            continue
        if m.group(2):
            return m.start(), m.end(), m.end(), m.end()
        depth, pat = 1, re.compile(r"<(/?)%s\b[^>]*?(/?)>" % tag)
        for mm in pat.finditer(text, m.end()):
            if mm.group(1):
                depth -= 1
                if depth == 0:
                    return m.start(), mm.end(), m.end(), mm.start()
            elif not mm.group(2):
                depth += 1
        return None
    return None


def _auto_widget_name(text: str, cls: str) -> str:
    base = cls[1:] if cls.startswith("Q") and len(cls) > 1 else cls
    base = base[:1].lower() + base[1:]
    used = {s["name"] for s in _widget_spans(text)}
    i = 1
    while "%s_%d" % (base, i) in used:
        i += 1
    return "%s_%d" % (base, i)


def _auto_geometry(text: str, ps: dict) -> str:
    """绝对布局下，放到容器内已有子控件的最下方（不越出容器）。"""
    block = text[ps["start"]:ps["end"]]
    own = dict(_block_props(block)).get("geometry", "")
    m = re.search(r"<height>(-?\d+)</height>", own)
    ph = int(m.group(1)) if m else 600
    bottom, left = 10, 10
    for s in _widget_spans(block):
        if s["depth"] == 0:
            continue
        g = dict(_block_props(block[s["start"]:s["end"]])).get("geometry")
        if not g:
            continue
        v = dict(re.findall(r"<(x|y|width|height)>(-?\d+)</\1>", g))
        if len(v) == 4:
            bottom = max(bottom, int(v["y"]) + int(v["height"]) + 8)
            left = min(left, int(v["x"]))
    y = min(bottom, max(0, ph - 32))
    return "%d,%d,120,28" % (max(0, left), y)


def ui_add_widget(project: str, file: str, cls: str, name: str | None, parent: str | None,
                  layout: str | None, text_val: str | None, whats_this: str | None,
                  geometry: str | None, row: int | None, col: int | None,
                  props: list[str] | None, apply: bool) -> int:
    """在指定容器/布局里新增一个控件。默认预览；--apply 才备份并写入。"""
    p = _ui_file(project, file)
    text, bom, nl = _read_ui(p)
    spans = _widget_spans(text)
    if not spans:
        raise SystemExit("%s 里没有控件" % p.name)
    root = spans[0]
    parent = parent or root["name"]
    ps = next((s for s in spans if s["name"] == parent), None)
    if not ps:
        raise SystemExit("%s 里没有容器 %s（用 `mvpcli qapp ui show %s %s` 看控件树）"
                         % (p.name, parent, project, p.name))
    name = name or _auto_widget_name(text, cls)
    if any(s["name"] == name for s in spans):
        raise SystemExit("控件名 %s 已存在" % name)
    if text_val and cls not in _TEXT_CLASSES:
        raise SystemExit("%s 没有 text 属性（可改用 --prop）" % cls)

    # 找容器内的直属 layout：被其它子控件包住的布局不算
    direct = []
    inner = text[ps["start"]:ps["end"]]
    for m in re.finditer(r'<layout class="([^"]+)" name="([^"]+)"', inner):
        lname, lcls = m.group(2), m.group(1)
        sp = _elem_span(text, "layout", lname)
        if not sp:
            continue
        if any(ps["start"] < k["start"] < sp[0] and sp[1] <= k["end"]
               for k in spans if k is not ps):
            continue
        direct.append((lname, lcls, sp))

    if layout and not any(d[0] == layout for d in direct):
        raise SystemExit("%s 下没有直属布局 %s（现有: %s）"
                         % (parent, layout, ", ".join(d[0] for d in direct) or "无"))

    use = next(d for d in direct if d[0] == layout) if layout else (direct[0] if len(direct) == 1 else None)
    if not layout and len(direct) > 1:
        raise SystemExit("%s 下有多个布局（%s），请用 --layout 指定"
                         % (parent, ", ".join(d[0] for d in direct)))
    if use:
        lname, lcls, lsp = use
        close = lsp[3]
        ind = text[text.rfind("\n", 0, close) + 1:close]
        if not ind.strip():
            ind = " " * 4
        if geometry:
            print("  注意: 布局内的控件由布局管理位置，--geometry 被忽略")
            geometry = None
        if lcls == "QGridLayout":
            cells = [tuple(map(int, x)) for x in
                     re.findall(r'<item row="(\d+)" column="(\d+)"', text[lsp[0]:lsp[1]])]
            r = row if row is not None else (max(c[0] for c in cells) + 1 if cells else 0)
            c = col if col is not None else 0
            item_attr = ' row="%d" column="%d"' % (r, c)
            where = "布局 %s(%s) 第 %d 行第 %d 列" % (lname, lcls, r, c)
        else:
            item_attr, where = "", "布局 %s(%s) 末尾" % (lname, lcls)
        pos = text.rfind("\n", 0, close) + 1
    else:
        w = _elem_span(text, "widget", parent)
        if not w:
            raise SystemExit("定位不到 %s 的结束标签" % parent)
        geometry = geometry or _auto_geometry(text, ps)
        first = re.search(r"(?m)^([ \t]*)<widget ", text[ps["start"]:ps["end"]])
        ind = first.group(1) if first else text[text.rfind("\n", 0, w[3]) + 1:w[3]] + " "
        pos = text.rfind("\n", 0, w[3]) + 1
        where = "容器 %s（绝对坐标）" % parent

    chunks = []
    if geometry:
        chunks.append(_prop_xml("geometry", geometry, "rect", ind + "  ", nl))
    if text_val is not None:
        chunks.append(_prop_xml("text", text_val, "string", ind + "  ", nl))
    if whats_this:
        chunks.append(_prop_xml("whatsThis", whats_this, "string", ind + "  ", nl))
    for item in props or []:
        k, _, v = item.partition("=")
        kind = "string"
        tail = v.rpartition(":")
        if tail[1] and tail[2] in _PROP_KINDS:
            v, kind = tail[0], tail[2]
        chunks.append(_prop_xml(k.strip(), v, kind, ind + "  ", nl))

    if use:
        lines = ['%s<item%s>' % (ind, item_attr),
                 '%s <widget class="%s" name="%s">' % (ind, cls, name)]
        lines += chunks
        lines += ['%s </widget>' % ind, '%s</item>' % ind]
        snippet = nl.join(lines) + nl
    else:
        lines = ['%s<widget class="%s" name="%s">' % (ind, cls, name)] + chunks + ['%s</widget>' % ind]
        snippet = nl.join(lines) + nl

    new = text[:pos] + snippet + text[pos:]
    print("# %s  新增 %s %s" % (p, cls, name))
    print("  插入位置: %s" % where)
    if text_val is not None:
        print("  text: %s" % text_val)
    if whats_this:
        print("  whatsThis: %s" % whats_this)
    if _is_generated_ui(name) or _is_generated_ui(p.name):
        print("  WARN 该页面由 UITemplate 生成，下次 `qapp ui sync` 会覆盖这次新增")
    if len(_widget_spans(new)) != len(spans) + 1:
        raise SystemExit("插入后控件数不对（%d → %d），未写盘"
                         % (len(spans), len(_widget_spans(new))))
    _validate_ui_xml(new, p.name)
    print("  插入片段:")
    for line in snippet.rstrip().splitlines():
        print("    " + line)
    if not apply:
        print("\n预览未写盘。确认后加 --apply（写前备份到 %s）" % paths.BACKUP_DIR)
        return 0
    _assert_closed()
    _backup_ui(p)
    _write_ui(p, new, bom)
    print("OK 已写入 %s（控件 %d → %d）" % (p, len(spans), len(_widget_spans(new))))
    return 0


def ui_del_widget(project: str, file: str, widget: str, apply: bool) -> int:
    """删除一个控件（连同包住它的 <item>），并清理 tabstop 引用。"""
    p = _ui_file(project, file)
    text, bom, nl = _read_ui(p)
    hits = [s for s in _widget_spans(text) if s["name"] == widget]
    if not hits:
        raise SystemExit("%s 里没有控件 %s（用 `mvpcli qapp ui show %s %s` 看控件树）"
                         % (p.name, widget, project, p.name))
    s = hits[0]
    if s["depth"] == 0:
        raise SystemExit("不能删除根控件 %s" % widget)
    block = text[s["start"]:s["end"]]
    props = dict(_block_props(block))
    print("# %s  删除 %s (%s)" % (p, widget, s["class"]))
    if "whatsThis" in props:
        print("  原绑定: %s" % _prop_value(props["whatsThis"]))
    if "text" in props and _prop_value(props["text"]):
        print("  原文本: %s" % _prop_value(props["text"]))
    if _is_generated_ui(widget) or _is_generated_ui(p.name):
        print("  WARN 该控件/页面由 UITemplate 生成，下次 `qapp ui sync` 会重新加回来")

    a, b, where = s["start"], s["end"], "控件块"
    for ia, ib in _item_spans(text):
        if ia <= a and b <= ib:
            # 只有 item 的**第一个**子控件就是目标时才连 item 一起删；
            # 否则会连带删掉祖先面板和它的兄弟控件（C03）。
            head = re.search(r"<widget\b", text[ia:ib])
            if head and ia + head.start() == a:
                a, b, where = ia, ib, "控件块 + 外层 <item>"
            break
    line_start = text.rfind("\n", 0, a) + 1
    cut_start = line_start if text[line_start:a].strip() == "" else a
    cut_end = b
    if text.startswith("\r\n", b):
        cut_end += 2
    elif text.startswith("\n", b):
        cut_end += 1
    new = text[:cut_start] + text[cut_end:]
    new = re.sub(r"\s*<tabstop>%s</tabstop>" % re.escape(widget), "", new)
    # 删完只剩空 <item> 时一并去掉，避免留下空布局项
    new = re.sub(r"[ \t]*<item(?:\s[^>]*)?>\s*</item>\s*", "", new)
    print("  移除: %s（%d 字节）" % (where, cut_end - cut_start))
    if new == text:
        raise SystemExit("没有变化，放弃写入")
    _validate_ui_xml(new, p.name)
    if not apply:
        print("\n预览未写盘。确认后加 --apply（写前备份到 %s）" % paths.BACKUP_DIR)
        return 0
    _assert_closed()
    _backup_ui(p)
    _write_ui(p, new, bom)
    print("OK 已写入 %s（剩余控件 %d 个）" % (p, len(_widget_spans(new))))
    print("提示: 若 main.py 里 findWidget(\"%s\") 还在用，记得一并删掉。" % widget)
    return 0


def ui_show(project: str, file: str, widget: str | None = None) -> int:
    """打印 .ui 的控件树；给出 widget 时打印它的全部直接属性与子控件。"""
    p = _ui_file(project, file)
    text, _bom, _nl = _read_ui(p)
    spans = _widget_spans(text)
    if widget:
        hits = [s for s in spans if s["name"] == widget]
        if not hits:
            raise SystemExit("%s 里没有控件 %s（用 `mvpcli qapp ui show %s %s` 看控件树）"
                             % (p.name, widget, project, p.name))
        s = hits[0]
        block = text[s["start"]:s["end"]]
        print("# %s  %s  (%s，深度 %d)" % (p.name, widget, s["class"], s["depth"]))
        for n, x in _block_props(block):
            print("  %-20s = %s" % (n, _prop_value(x)))
        kids = [k for k in _widget_spans(block) if k["start"] > 0]
        if kids:
            print("  子控件:")
            for k in kids:
                print("    " + "  " * (k["depth"] - 1) + "%s %s" % (k["class"], k["name"]))
        return 0
    print("# %s  %d 个控件" % (p.name, len(spans)))
    for s in spans:
        props = dict(_block_props(text[s["start"]:s["end"]]))
        extra = []
        if "text" in props:
            t = _prop_value(props["text"])
            if t:
                extra.append('text="%s"' % t)
        if "whatsThis" in props:
            w = _prop_value(props["whatsThis"])
            if w:
                extra.append('whatsThis="%s"' % w)
        print("  " * s["depth"] + "%s %s%s"
              % (s["class"], s["name"], ("   " + "  ".join(extra)) if extra else ""))
    return 0


_BATCH_FIELDS = {
    "text": ("text", "string"),
    "toolTip": ("toolTip", "string"), "tooltip": ("toolTip", "string"),
    "whatsThis": ("whatsThis", "string"), "whats_this": ("whatsThis", "string"),
    "geometry": ("geometry", "rect"),
    "visible": ("visible", "bool"), "enabled": ("enabled", "bool"),
    "styleSheet": ("styleSheet", "string"), "style_sheet": ("styleSheet", "string"),
}


def _load_batch(spec: str) -> list:
    raw = spec
    if not spec.lstrip().startswith("["):
        f = Path(spec)
        if not f.is_file():
            raise SystemExit("--batch 需要 JSON 数组，或一个存在的 .json 文件: %s" % spec)
        raw = f.read_text(encoding="utf-8-sig")
    try:
        ops = json.loads(raw)
    except ValueError as e:
        raise SystemExit("batch JSON 解析失败: %s" % e)
    if not isinstance(ops, list) or not ops:
        raise SystemExit("batch 必须是非空 JSON 数组")
    return ops


def _op_changes(op: dict, idx: int) -> tuple[str, list[tuple[str, str, str]]]:
    if not isinstance(op, dict):
        raise SystemExit("batch[%d] 不是对象" % idx)
    widget = op.get("widget") or op.get("name")
    if not widget:
        raise SystemExit("batch[%d] 缺少 widget" % idx)
    changes: list[tuple[str, str, str]] = []
    for k, v in op.items():
        if k in ("widget", "name", "props"):
            continue
        if k not in _BATCH_FIELDS:
            raise SystemExit("batch[%d] 不认识的字段 %s（可用: text/toolTip/whatsThis/geometry/"
                             "visible/enabled/styleSheet/props）" % (idx, k))
        pname, kind = _BATCH_FIELDS[k]
        if isinstance(v, bool):
            v = "true" if v else "false"
        changes.append((pname, str(v), kind))
    for pk, pv in (op.get("props") or {}).items():
        kind = "string"
        head, sep, tail = str(pv).rpartition(":")
        if sep and tail in _PROP_KINDS:
            pv, kind = head, tail
        changes.append((pk, str(pv), kind))
    if not changes:
        raise SystemExit("batch[%d] 没有要改的属性" % idx)
    return str(widget), changes


def _edit_one(text: str, widget: str, changes, nl: str, page: str) -> tuple[str, list[dict]]:
    report = []
    for name, value, kind in changes:
        hits = [s for s in _widget_spans(text) if s["name"] == widget]
        if not hits:
            raise SystemExit("%s 里没有控件 %s（整批未写盘）" % (page, widget))
        s = hits[0]
        base = text[text.rfind("\n", 0, s["start"]) + 1:s["start"]]
        block = text[s["start"]:s["end"]]
        old = next((_prop_value(x) for n, x in _block_props(block) if n == name), None)
        new_block = _set_prop_in_block(block, name, value, kind, nl, base)
        if new_block == block:
            report.append({"name": name, "from": old, "to": old, "changed": False})
            continue
        text = text[:s["start"]] + new_block + text[s["end"]:]
        report.append({"name": name, "from": old, "to": value, "changed": True})
    return text, report


def ui_batch_edit(project: str, file: str, spec: str, apply: bool, as_json: bool) -> int:
    """一批控件一起改：JSON 数组，元素 {widget, text?, whatsThis?, geometry?, visible?, props?}。"""
    p = _ui_file(project, file)
    text, bom, nl = _read_ui(p)
    before = text
    plans = [_op_changes(op, i) for i, op in enumerate(_load_batch(spec))]
    generated = [w for w, _ in plans if _is_generated_ui(w)]
    out, n_changed = [], 0
    for widget, changes in plans:
        text, rep = _edit_one(text, widget, changes, nl, p.name)
        n_changed += sum(1 for r in rep if r["changed"])
        out.append({"widget": widget, "changes": rep})

    if not as_json:
        print("# %s  批量编辑 %d 个控件" % (p, len(plans)))
        if _is_generated_ui(p.name):
            print("  WARN 该页面由 UITemplate 生成，下次 `qapp ui sync` 会覆盖")
        elif generated:
            # 与单项编辑共用控件归属检查：auto_* 控件同样会被 sync 覆盖（C31）
            print("  WARN 控件 %s 由 UITemplate 生成，下次 `qapp ui sync` 会覆盖"
                  % ", ".join(generated))
        for item in out:
            print("  %s" % item["widget"])
            changed = [c for c in item["changes"] if c["changed"]]
            if not changed:
                print("    （无改动）")
            for c in changed:
                print("    %s: %s -> %s" % (c["name"],
                                           "(新增)" if c["from"] is None else c["from"],
                                           c["to"]))

    payload = {"file": str(p), "changed": n_changed, "ops": out,
               "generated_widgets": generated}
    if text == before:
        if as_json:
            print(json.dumps(dict(payload, written=False, note="无改动"), ensure_ascii=False, indent=2))
        else:
            print("无改动。")
        return 0
    _validate_ui_xml(text, p.name)
    if not apply:
        if as_json:
            print(json.dumps(dict(payload, written=False), ensure_ascii=False, indent=2))
        else:
            print("\n共 %d 处改动。预览未写盘，确认后加 --apply（写前备份到 %s）"
                  % (n_changed, paths.BACKUP_DIR))
        return 0
    _assert_closed()
    _backup_ui(p)
    _write_ui(p, text, bom)
    if as_json:
        print(json.dumps(dict(payload, written=True), ensure_ascii=False, indent=2))
    else:
        print("OK 已写入 %s（%d 处改动）" % (p, n_changed))
    return 0


def ui_edit(project: str, file: str, widget: str | None,
            changes: list[tuple[str, str, str]], apply: bool,
            batch: str | None = None, as_json: bool = False) -> int:
    """改某个控件的属性（text/whatsThis/geometry/visible/enabled/styleSheet…）。

    changes = [(属性名, 值, 类型)]，类型 ∈ string/bool/number/enum/rect。
    默认只预览；--apply 才备份并写盘，写前做 XML 合法性校验。
    """
    if batch:
        return ui_batch_edit(project, file, batch, apply, as_json)
    if not widget:
        raise SystemExit("要么给控件名，要么用 --batch")
    p = _ui_file(project, file)
    text, bom, nl = _read_ui(p)
    before = text
    print("# %s  控件 %s" % (p, widget))
    if _is_generated_ui(widget) or _is_generated_ui(p.name):
        print("  WARN 该控件/页面由 UITemplate 生成，下次 `qapp ui sync` 会覆盖这次修改")
    for name, value, kind in changes:
        hits = [s for s in _widget_spans(text) if s["name"] == widget]
        if not hits:
            raise SystemExit("找不到控件 %s（用 `mvpcli qapp ui show %s %s` 看控件树）"
                             % (widget, project, p.name))
        if len(hits) > 1:
            print("  注意: objectName %s 重复 %d 次，只改第一处" % (widget, len(hits)))
        s = hits[0]
        base = text[text.rfind("\n", 0, s["start"]) + 1:s["start"]]
        block = text[s["start"]:s["end"]]
        old = next((_prop_value(x) for n, x in _block_props(block) if n == name), None)
        new_block = _set_prop_in_block(block, name, value, kind, nl, base)
        if new_block == block:
            print("  %s: 已是目标值（%s）" % (name, old))
            continue
        text = text[:s["start"]] + new_block + text[s["end"]:]
        print("  %s: %s -> %s" % (name, "(新增)" if old is None else old, value))
    if text == before:
        print("无改动。")
        return 0
    _validate_ui_xml(text, p.name)
    if not apply:
        print("\n预览未写盘。确认后加 --apply（写前备份到 %s）" % paths.BACKUP_DIR)
        return 0
    _assert_closed()
    _backup_ui(p)
    _write_ui(p, text, bom)
    print("OK 已写入 %s" % p)
    return 0


def ui_copy(project: str, src_file: str, dst_file: str, cls: str | None = None,
            title: str | None = None, apply: bool = False) -> int:
    """把一个 .ui 复制成新页面（复刻页面），可选改 <class> 与 windowTitle。"""
    src = _ui_file(project, src_file)
    dst = _ui_new_file(project, dst_file)
    if dst.exists():
        raise SystemExit("目标已存在: %s" % dst)
    text, bom, nl = _read_ui(src)
    if cls:
        text = re.sub(r"<class>.*?</class>", "<class>%s</class>" % cls, text, count=1)
    if title is not None:
        roots = _widget_spans(text)
        if not roots:
            raise SystemExit("%s 里没有 <widget> 根节点" % src.name)
        root = roots[0]
        block = text[root["start"]:root["end"]]
        text = (text[:root["start"]]
                + _set_prop_in_block(block, "windowTitle", title, "string", nl)
                + text[root["end"]:])
    _validate_ui_xml(text, dst.name)
    print("# 复制页面 %s -> %s（%s）" % (src.name, dst.name, _human_bytes(len(text.encode("utf-8")))))
    if cls:
        print("  class -> %s" % cls)
    if title is not None:
        print("  windowTitle -> %s" % title)
    print("  提醒: 新页 objectName 与原页相同；同一父窗口里 findWidget 会先命中先加载的那份。")
    if not apply:
        print("\n预览未写盘。确认后加 --apply")
        return 0
    _assert_closed()
    _write_ui(dst, text, bom)
    print("OK 已创建 %s" % dst)
    return 0


# ---------------------------------------------------------------- main.py 编辑
def _main_py(project: str) -> Path:
    d = paths.project_file(project).with_suffix("")
    p = d / "main.py"
    if not p.exists():
        raise SystemExit("工程没有 main.py: %s" % p)
    return p


def _read_py(p: Path, strict: bool = False) -> tuple[str, bool, str]:
    raw = p.read_bytes()
    bom = raw.startswith(b"\xef\xbb\xbf")
    if strict:
        try:
            text = raw.decode("utf-8-sig" if bom else "utf-8")
        except UnicodeDecodeError:
            raise SystemExit("%s 不是 UTF-8（可能是 GBK 的老工程），为避免写坏编码，"
                             "此命令暂不支持改写。" % p.name)
    else:
        text = raw.decode("utf-8-sig" if bom else "utf-8", errors="replace")
    return text, bom, ("\r\n" if "\r\n" in text else "\n")


class _Py35Error(Exception):
    """目标 Python 3.5 无法解析的语法。"""


def _reject_python36_plus(text: str, p: Path) -> None:
    """QApp 目标解释器是 Python 3.5；外部 compile() 会放过 3.6+ 语法。"""
    import ast
    import io
    import tokenize

    tree = ast.parse(text, str(p))
    match_type = getattr(ast, "Match", ())
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            raise _Py35Error("不支持 f-string（第 %d 行）" % getattr(node, "lineno", 0))
        if isinstance(node, ast.AnnAssign):
            raise _Py35Error("不支持变量注解（第 %d 行）" % getattr(node, "lineno", 0))
        if isinstance(node, getattr(ast, "NamedExpr", ())):
            raise _Py35Error("不支持海象运算符 :=（第 %d 行）" % getattr(node, "lineno", 0))
        if (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and getattr(node.args, "posonlyargs", None)):
            raise _Py35Error("不支持仅位置参数 /（第 %d 行）" % getattr(node, "lineno", 0))
        if match_type and isinstance(node, match_type):
            raise _Py35Error("不支持 match/case（第 %d 行）" % getattr(node, "lineno", 0))
    for tok in tokenize.generate_tokens(io.StringIO(text).readline):
        if tok.type == tokenize.NUMBER and "_" in tok.string:
            raise _Py35Error("不支持数字下划线分隔（第 %d 行）" % tok.start[0])


def _write_py(p: Path, new_text: str, bom: bool, apply: bool, what: str) -> int:
    try:
        compile(new_text, str(p), "exec")
    except SyntaxError as e:
        raise SystemExit("改完编译不过（第 %d 行: %s），未写盘" % (e.lineno or 0, e.msg))
    try:
        _reject_python36_plus(new_text, p)
    except _Py35Error as e:
        raise SystemExit("QApp 目标 Python 3.5 %s，未写盘" % e)
    if not apply:
        print("\n预览未写盘。确认后加 --apply（写前备份到 %s）" % paths.BACKUP_DIR)
        return 0
    _assert_closed()
    paths.add_toolkit_path()
    import project_guard as guard
    from .projectops import backup_dir
    rel = str(p.resolve().relative_to(paths.ROOT))
    guard.backup(paths.ROOT, [rel], backup_dir(p.parent.name))
    fsutil.write_bytes(p, (b"\xef\xbb\xbf" if bom else b"") + new_text.encode("utf-8"))
    print("OK 已写入 %s（%s）" % (p.name, what))
    print("提示: 重启 QApp 才会重新编译；main.pyc 是旧缓存，平台按 mtime 自动失效。")
    return 0


def script_set_var(project: str, var: str, value: str, apply: bool) -> int:
    """改 main.py 里模块级字符串常量，如 cameraComName = u"通用相机组件-3"。"""
    p = _main_py(project)
    text, bom, _nl = _read_py(p, strict=True)
    # 只认顶格（模块级）赋值，且允许行末 CR，避免误改函数局部变量或漏掉 CRLF 行
    pat = re.compile(r'(?m)^(%s[ \t]*=[ \t]*)([uU]?)(["\'])(.*)\3[ \t]*(\r?)$'
                     % re.escape(var))
    matches = list(pat.finditer(text))
    if not matches:
        raise SystemExit("main.py 里没有模块级字符串赋值: %s = \"...\"（可用 `qapp script list` 查看）"
                         % var)
    if len(matches) > 1:
        raise SystemExit("main.py 里有多处模块级赋值: %s（共 %d 处），无法确定目标"
                         % (var, len(matches)))
    m = matches[0]
    quote = m.group(3)
    esc = value.replace("\\", "\\\\").replace(quote, "\\" + quote)
    new_line = m.group(1) + m.group(2) + quote + esc + quote + m.group(5)
    print("# %s" % p)
    print("  - %s" % m.group(0).strip())
    print("  + %s" % new_line.strip())
    return _write_py(p, text[:m.start()] + new_line + text[m.end():], bom, apply,
                     "改常量 %s" % var)


def script_append(project: str, code: str, apply: bool) -> int:
    """向 main.py 末尾追加代码（写前整文件编译检查）。"""
    p = _main_py(project)
    text, bom, nl = _read_py(p, strict=True)
    body = code.replace("\r\n", "\n").replace("\r", "\n").replace("\n", nl)
    if not text.endswith(("\n", "\r")):
        text += nl
    text += nl + body
    if not text.endswith(nl):
        text += nl
    lines = body.splitlines()
    print("# %s  追加 %d 行" % (p, len(lines)))
    for line in lines[:20]:
        print("  + %s" % line)
    if len(lines) > 20:
        print("  ...")
    return _write_py(p, text, bom, apply, "追加代码")


# ---------------------------------------------------------------- 两个工程差异
def _py_consts(text: str) -> dict[str, str]:
    """main.py 顶格的简单赋值（跳过函数体内、跳过括号/列表/字典表达式）。"""
    out = {}
    for ln in text.splitlines():
        if not ln or ln[0] in " \t#":
            continue
        m = re.match(r"^([A-Za-z_]\w*)\s*=\s*(.+?)\s*(?:#.*)?$", ln)
        if not m:
            continue
        val = m.group(2).strip()
        if val.startswith(("(", "[", "{")):
            continue
        out[m.group(1)] = val
    return out


def _index_project(arg: str) -> dict:
    """把一个工程抽成可比较的索引：组件 / 界面控件与绑定 / main.py 常量与函数。"""
    from .projectops import read_text
    paths.add_toolkit_path()
    import mvp_project_lib as mvp

    xml = _resolve_project_src(arg)
    d = xml.with_suffix("")
    src = read_text(xml)
    idx = {
        "name": xml.stem,
        "xml": xml,
        "comps": [n for n, _b in mvp.components(src)],
        "libs": [x for x in (mvp.get_prop(src, "已使用的库文件") or "").split(";") if x],
        "canvas": [x for x in (mvp.get_prop(src, "工程界面的组件") or "").split(";") if x],
        "ui": {},
        "py": {},
    }
    ui_dir = d / "ui"
    if ui_dir.is_dir():
        for f in sorted(ui_dir.glob("*.ui")):
            t, _b, _n = _read_ui(f)
            names = {}
            for sp in _widget_spans(t):
                if not sp["name"]:          # Designer 偶尔会留 name="" 的控件
                    continue
                props = dict(_block_props(t[sp["start"]:sp["end"]]))
                names[sp["name"]] = _prop_value(props["whatsThis"]) if "whatsThis" in props else ""
            idx["ui"][f.name] = names
    main = d / "main.py"
    if main.exists():
        pt, _b, _n = _read_py(main)
        idx["py"] = {"lines": len(pt.splitlines()),
                     "funcs": re.findall(r"(?m)^def\s+(\w+)", pt),
                     "const": _py_consts(pt)}
    return idx


def _delta(a, b) -> tuple[list[str], list[str]]:
    sa, sb = set(a), set(b)
    return sorted(sb - sa), sorted(sa - sb)          # (仅 B 有, 仅 A 有)

def _print_delta(title: str, add: list[str], sub: list[str], limit: int = 12) -> None:
    if not add and not sub:
        return
    counts = []
    if add:
        counts.append("+%d" % len(add))
    if sub:
        counts.append("-%d" % len(sub))
    print("  %s：%s" % (title, " ".join(counts)))
    for label, items in (("仅 B", add), ("仅 A", sub)):
        if not items:
            continue
        print("    %s: %s%s" % (label, ", ".join(items[:limit]),
                                "" if len(items) <= limit else " …（共 %d）" % len(items)))


def diff_projects(a: str, b: str, only: str | None, as_json: bool) -> int:
    """对比两个 QApp 工程（A=基线/模板，B=目标），只读。

    回答“复刻要改哪些”：工程 XML 组件/画布/库、ui 文件与控件/绑定、main.py 常量与函数。
    """
    ia, ib = _index_project(a), _index_project(b)
    out: dict = {"a": str(ia["xml"]), "b": str(ib["xml"])}

    if only in (None, "project"):
        add, sub = _delta(ia["comps"], ib["comps"])
        cadd, csub = _delta(ia["canvas"], ib["canvas"])
        ladd, lsub = _delta(ia["libs"], ib["libs"])
        out["project"] = {"components": {"only_b": add, "only_a": sub},
                          "canvas": {"only_b": cadd, "only_a": csub},
                          "libs": {"only_b": ladd, "only_a": lsub}}

    if only in (None, "ui"):
        fadd, fsub = _delta(list(ia["ui"]), list(ib["ui"]))
        files = {}
        for name in sorted(set(ia["ui"]) & set(ib["ui"])):
            wa, wb = ia["ui"][name], ib["ui"][name]
            wadd, wsub = _delta(list(wa), list(wb))
            binds = {k: [wa[k], wb[k]] for k in sorted(set(wa) & set(wb))
                     if wa[k] and wb[k] and wa[k] != wb[k]}
            if wadd or wsub or binds:
                files[name] = {"widgets_only_b": wadd, "widgets_only_a": wsub,
                               "bindings_changed": binds}
        out["ui"] = {"files_only_b": fadd, "files_only_a": fsub, "files": files}

    if only in (None, "script"):
        pa, pb = ia["py"], ib["py"]
        if pa or pb:
            fadd, fsub = _delta(pa.get("funcs", []), pb.get("funcs", []))
            ca, cb = pa.get("const", {}), pb.get("const", {})
            changed = {k: [ca.get(k, ""), cb.get(k, "")] for k in sorted(set(ca) | set(cb))
                       if ca.get(k) != cb.get(k)}
            out["script"] = {"lines": [pa.get("lines", 0), pb.get("lines", 0)],
                             "funcs_only_b": fadd, "funcs_only_a": fsub,
                             "const_changed": changed}
        else:
            out["script"] = {"note": "至少一侧没有 main.py"}

    if as_json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    print("# 工程差异   A(基线)=%s   B(目标)=%s" % (ia["name"], ib["name"]))
    if only in (None, "project"):
        print("\n## 工程 XML")
        print("  组件: A %d / B %d" % (len(ia["comps"]), len(ib["comps"])))
        _print_delta("组件", out["project"]["components"]["only_b"],
                     out["project"]["components"]["only_a"])
        _print_delta("画布组件", out["project"]["canvas"]["only_b"],
                     out["project"]["canvas"]["only_a"])
        _print_delta("依赖库", out["project"]["libs"]["only_b"],
                     out["project"]["libs"]["only_a"])

    if only in (None, "ui"):
        print("\n## 界面 ui/")
        print("  文件: A %d / B %d" % (len(ia["ui"]), len(ib["ui"])))
        _print_delta("页面文件", out["ui"]["files_only_b"], out["ui"]["files_only_a"])
        files = out["ui"]["files"]
        if not files:
            print("  共有页面里的控件与绑定: 一致")
        for name, d in files.items():
            print("  %s:" % name)
            _print_delta("控件", d["widgets_only_b"], d["widgets_only_a"], limit=8)
            if d["bindings_changed"]:
                print("    绑定不同：%d 处" % len(d["bindings_changed"]))
                for k, (va, vb) in list(d["bindings_changed"].items())[:6]:
                    print("      %-24s A=%s  B=%s" % (k, va, vb))
                if len(d["bindings_changed"]) > 6:
                    print("      …（共 %d 处）" % len(d["bindings_changed"]))

    if only in (None, "script"):
        print("\n## 脚本 main.py")
        s = out["script"]
        if "note" in s:
            print("  " + s["note"])
        else:
            print("  行数: A %d / B %d" % tuple(s["lines"]))
            _print_delta("函数", s["funcs_only_b"], s["funcs_only_a"])
            if s["const_changed"]:
                print("  常量不同：%d 处" % len(s["const_changed"]))
                for k, (va, vb) in s["const_changed"].items():
                    print("    %-20s A=%s  B=%s" % (k, va or "(无)", vb or "(无)"))
            else:
                print("  顶层常量: 一致")

    if not any(out.get(k) for k in ("project", "ui", "script")):
        print("\n（无可比较内容）")
    return 0


# ---------------------------------------------------------------- MVP ↔ QApp 交叉校验
def _child_tags(block: str) -> set[str]:
    """组件块里的**直接**子节点名（即属性名）；更深层的 <Val>/槽位属性不计（C25）。"""
    tags, depth = set(), 0
    for m in re.finditer(r"<(/?)([^\s/>]+)([^>]*?)(/?)>", block):
        closing, name, _attrs, selfclose = m.groups()
        if closing:
            depth -= 1
            continue
        if depth == 1:
            tags.add(name)
        if not selfclose:
            depth += 1
    return tags


def _factory_of(name: str) -> str:
    m = re.match(r"^(.+)-\d+$", name)
    return m.group(1) if m else name


_UIT_MODULE: list = []


def _uit_module():
    """加载 UITemplate/sync_mvp_ui.py（平台属性清单与 C 脚本属性解析的唯一来源）。"""
    if _UIT_MODULE:
        return _UIT_MODULE[0]
    import importlib.util
    tool = paths.UITEMPLATE / "sync_mvp_ui.py"
    mod = None
    if tool.exists():
        try:
            spec = importlib.util.spec_from_file_location("_uit_runtime_attrs", tool)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
        except Exception:
            mod = None
    _UIT_MODULE.append(mod)
    return mod


def _platform_runtime_attrs() -> dict:
    """平台运行时才有的属性（如 检测结果综合.检测总数），从 UITemplate 取同一份清单。"""
    mod = _uit_module()
    return dict(getattr(mod, "PLATFORM_RUNTIME_ATTRS", {})) if mod else {}


def _script_runtime_attrs(blocks: dict[str, str], project_dir: Path) -> dict[str, set[str]]:
    """C 脚本在 main() 里 AddAttribute 的属性：只存在于脚本源，不在工程 XML 里。"""
    mod = _uit_module()
    parse = getattr(mod, "c_script_attributes", None) if mod else None
    if parse is None:
        return {}
    paths.add_toolkit_path()
    import mvp_project_lib as mvp

    out: dict[str, set[str]] = {}
    for name, blk in blocks.items():
        source = (mvp.get_prop(blk, "组件源代码文件") or "").strip()
        if not source:
            continue
        path = project_dir / source
        if not path.exists():
            continue
        out[name] = set(parse(path.read_bytes().decode("gbk", errors="replace")))
    return out


def link_project(project: str, as_json: bool) -> int:
    """离线交叉校验：界面绑定 / 脚本引用 / 启动链路，是否与 MVP 工程对得上。

    不需要启动任何程序；只读工程 XML、ui/*.ui、main.py 与 MVP_QApp.cfg。
    """
    from . import cfgio
    from .projectops import read_text
    paths.add_toolkit_path()
    import mvp_project_lib as mvp

    xml = _resolve_project_src(project)
    d = xml.with_suffix("")
    src = read_text(xml)
    comps, tags, blocks = set(), {}, {}
    for name, blk in mvp.components(src):
        comps.add(name)
        tags[name] = _child_tags(blk)
        blocks[name] = blk

    # 工厂页校验：工程里保存的工厂块只是“零件清单”，实例上可能还有基类属性；
    # 只看工厂块会把 区域形状/是否启用 这类通用属性全部误报（B1）
    factory_attrs = {}
    instance_attrs: dict[str, set[str]] = {}
    instance_names: dict[str, list[str]] = {}
    for n in comps:
        m = re.match(r"^(.+)-\d+$", n)
        if m:
            instance_attrs.setdefault(m.group(1), set()).update(tags[n])
            instance_names.setdefault(m.group(1), []).append(n)
        else:
            factory_attrs[n] = tags[n]
    known_factories = set(factory_attrs) | set(instance_attrs)
    script_attrs = _script_runtime_attrs(blocks, d)
    platform = _platform_runtime_attrs()

    cfg_path = paths.spec("qapp")["cfg"]
    cfg_text = ""
    cfg_keys: set[str] = set()
    if cfg_path and Path(cfg_path).exists():
        cfg_text, _enc = cfgio.read_text(Path(cfg_path))
        cfg_keys = set(re.findall(r"<([A-Za-z_]\w*)>", cfg_text))

    ui_dir = d / "ui"
    ui_files = sorted(ui_dir.glob("*.ui")) if ui_dir.is_dir() else []
    issues: list[dict] = []
    obj_names: set[str] = set()
    bind_total = bind_ok = 0
    for f in ui_files:
        text, _b, _n = _read_ui(f)
        for sp in _widget_spans(text):
            if sp["name"]:
                obj_names.add(sp["name"])
            props = dict(_block_props(text[sp["start"]:sp["end"]]))
            if "whatsThis" not in props:
                continue
            key = _prop_value(props["whatsThis"]).strip()
            # 这些不是属性绑定：空 / misc 页面标记 / link@ 关联
            if not key or key == "misc" or "@" in key:
                continue
            if f.name == "f_uiParaDlg.ui":
                # 这一页绑的是 MVP_QApp.cfg 的键，不是工程属性
                bind_total += 1
                if key in cfg_keys:
                    bind_ok += 1
                else:
                    issues.append({"kind": "cfgkey", "level": "WARN", "ui": f.name,
                                   "widget": sp["name"], "key": key,
                                   "message": "MVP_QApp.cfg 里没有这个键，勾选后不生效"})
                continue
            if "." in key:
                comp, attr = key.split(".", 1)
                bind_total += 1
                if comp not in comps:
                    issues.append({"kind": "binding", "level": "FAIL", "ui": f.name,
                                   "widget": sp["name"], "key": key,
                                   "message": "组件不存在: %s" % comp})
                elif (attr in tags.get(comp, set())
                      or attr in platform.get(comp, ())
                      or attr in platform.get(_factory_of(comp), ())
                      or attr in script_attrs.get(comp, ())):
                    bind_ok += 1
                else:
                    # 属性可能由 C 脚本 / 平台运行时提供，不判死
                    issues.append({"kind": "binding", "level": "WARN", "ui": f.name,
                                   "widget": sp["name"], "key": key,
                                   "message": "%s 里没有属性 %s（可能是运行时属性）" % (comp, attr)})
            elif f.stem in known_factories and sp["name"].startswith("auto_"):
                # 单组件工厂页：组件运行时注入，属性可能来自工厂块，也可能只在实例上
                bind_total += 1
                if (key in factory_attrs.get(f.stem, ())
                        or key in instance_attrs.get(f.stem, ())
                        or key in platform.get(f.stem, ())
                        or any(key in script_attrs.get(i, ())
                               for i in instance_names.get(f.stem, []))):
                    bind_ok += 1
                else:
                    issues.append({"kind": "binding", "level": "WARN", "ui": f.name,
                                   "widget": sp["name"], "key": key,
                                   "message": "工厂 %s 及其实例都没有属性 %s（可能是运行时属性）"
                                              % (f.stem, key)})
            # 其余裸名是页面局部参数（设备页/配置向导），运行时由所在页决定，静态跳过

    main = d / "main.py"
    n_find = n_load = n_attr = 0
    if main.exists():
        pt, _b, _n = _read_py(main)
        for m in re.finditer(r'(?:getWidget|findWidget|getTableData|findChild)\s*\(\s*(["\'])([^"\']+)\1\s*(\+)?',
                             pt):
            if m.group(3):                     # 拼接名，静态无法判定
                continue
            n_find += 1
            if m.group(2) not in obj_names:
                issues.append({"kind": "widget", "level": "FAIL", "name": m.group(2),
                               "message": "所有 .ui 里都没有这个 objectName"})
        for m in re.finditer(r'LoadUi\s*\(\s*(["\'])([^"\']+\.ui)\1', pt):
            n_load += 1
            if not (ui_dir / m.group(2)).exists():
                issues.append({"kind": "loadui", "level": "FAIL", "name": m.group(2),
                               "message": "ui/ 下不存在该文件"})
        for m in re.finditer(r'(?:get|set)MVPAttrVal\s*\(\s*(["\'])([^"\']+)\1', pt):
            n_attr += 1
            key = m.group(2)
            if "." not in key:
                issues.append({"kind": "attr", "level": "FAIL", "key": key,
                               "message": "缺少「.属性名」"})
                continue
            comp, attr = key.split(".", 1)
            if comp not in comps:
                issues.append({"kind": "attr", "level": "FAIL", "key": key,
                               "message": "组件不存在: %s" % comp})
            elif (attr not in tags.get(comp, set()) and attr not in platform.get(comp, ())
                  and attr not in platform.get(_factory_of(comp), ())):
                issues.append({"kind": "attr", "level": "WARN", "key": key,
                               "message": "%s 里没有属性 %s（可能是运行时属性）" % (comp, attr)})

    cfg_info: dict = {}
    if cfg_text:
        start = cfgio.get_tag(cfg_text, "StartProject") or ""
        auto = (cfgio.get_tag(cfg_text, "AotuLoadProject") or "").strip().lower()
        pys = (cfgio.get_tag(cfg_text, "PythonSupport") or "").strip().lower()
        cfg_info = {"StartProject": start, "AotuLoadProject": auto, "PythonSupport": pys}
        # 只有当 cfg 指向的正是被校验工程时，“启动链路”才是它的责任；
        # 否则降级为提醒，否则拿外部工程对标时会被无关配置淹没。
        same = start == xml.name
        lvl = "FAIL" if same else "WARN"
        if not start:
            issues.append({"kind": "cfg", "level": lvl,
                           "message": "StartProject 为空，QApp 启动不会装载工程"})
        elif not (paths.PROJECT_DIR / start).exists():
            issues.append({"kind": "cfg", "level": lvl,
                           "message": "StartProject=%s 指向的文件不存在" % start})
        elif not same:
            issues.append({"kind": "cfg", "level": "WARN",
                           "message": "当前 cfg 启动的是 %s，不是 %s（要以它启动: qapp cfg set StartProject=%s）"
                                      % (start, xml.name, xml.name)})
        if auto != "true":
            issues.append({"kind": "cfg", "level": lvl,
                           "message": "AotuLoadProject=%s，StartProject 不会生效" % (auto or "空")})
        if pys != "true":
            issues.append({"kind": "cfg", "level": lvl,
                           "message": "PythonSupport=%s，main.py 不会执行" % (pys or "空")})

    fails = [x for x in issues if x["level"] == "FAIL"]
    warns = [x for x in issues if x["level"] == "WARN"]
    if as_json:
        print(json.dumps({
            "project": str(xml), "ok": not fails,
            "counts": {"ui_files": len(ui_files), "bindings": bind_total,
                       "bindings_ok": bind_ok, "find_widget": n_find,
                       "load_ui": n_load, "attr_refs": n_attr,
                       "fail": len(fails), "warn": len(warns)},
            "config": cfg_info, "issues": issues,
        }, ensure_ascii=False, indent=2))
        return 4 if fails else 0

    print("# MVP ↔ QApp 交叉校验: %s" % xml.name)
    print("[界面] %d 个 .ui，%d 处 whatsThis 绑定（已跳过 misc / link@ / 页面局部参数）"
          % (len(ui_files), bind_total))
    if ui_files:
        ui_fails = [x for x in fails if x["kind"] == "binding"]
        ui_warns = [x for x in warns if x["kind"] in ("binding", "cfgkey")]
        if not ui_fails and not ui_warns:
            print("  OK   %d 处绑定都能在工程里找到对应组件与属性" % bind_ok)
        for x in ui_fails:
            print("  FAIL %s:%s  whatsThis=%s  → %s"
                  % (x["ui"], x["widget"], x["key"], x["message"]))
        for x in ui_warns:
            print("  WARN %s:%s  whatsThis=%s  → %s"
                  % (x["ui"], x["widget"], x["key"], x["message"]))

    print("[脚本] main.py")
    if not main.exists():
        print("  -    没有 main.py（只加载自动生成界面）")
    else:
        script_bad = [x for x in issues if x["kind"] in ("widget", "loadui", "attr")]
        if not script_bad:
            print("  OK   findWidget %d / LoadUi %d / 属性读写 %d 处引用都成立"
                  % (n_find, n_load, n_attr))
        for x in script_bad:
            tag = "FAIL" if x["level"] == "FAIL" else "WARN"
            if x["kind"] == "widget":
                print("  %s findWidget(\"%s\")  %s" % (tag, x["name"], x["message"]))
            elif x["kind"] == "loadui":
                print("  %s LoadUi(\"%s\")  %s" % (tag, x["name"], x["message"]))
            else:
                print("  %s 属性引用 %s  → %s" % (tag, x["key"], x["message"]))

    print("[启动] MVP_QApp.cfg")
    for x in fails:
        if x["kind"] == "cfg":
            print("  FAIL " + x["message"])
    for x in warns:
        if x["kind"] == "cfg":
            print("  WARN " + x["message"])
    if not any(x["kind"] == "cfg" and x["level"] == "FAIL" for x in issues) and cfg_info:
        print("  OK   StartProject=%s  AotuLoadProject=%s  PythonSupport=%s"
              % (cfg_info["StartProject"], cfg_info["AotuLoadProject"] or "空",
                 cfg_info["PythonSupport"] or "空"))

    print("\n结论: %s（%d 个问题，%d 条提醒）"
          % ("通过" if not fails else "有问题", len(fails), len(warns)))
    return 4 if fails else 0


# ---------------------------------------------------------------- 日志
def _qapp_csv_files() -> list[Path]:
    """只认 log/<YYYYMMDD>.csv；同目录里还有“数据保存组件-xx_日期.csv”，不是操作日志。"""
    if not paths.LOG_DIR.is_dir():
        return []
    return sorted(p for p in paths.LOG_DIR.glob("*.csv") if re.match(r"^\d{8}$", p.stem))


def _pick_dated(files: list[Path], date_str: str | None, kind: str,
                as_json: bool = False) -> Path:
    if not files:
        raise SystemExit("没有 %s 日志: %s" % (kind, paths.LOG_DIR))
    if not date_str:
        want = time.strftime("%Y%m%d")
        for f in files:
            if f.stem == want:
                return f
        message = "今天(%s)没有%s日志，改用最新: %s" % (want, kind, files[-1].name)
        print(message, file=sys.stderr if as_json else sys.stdout)
        return files[-1]
    d = date_str.replace("-", "")
    for f in files:
        if f.stem == d:
            return f
    raise SystemExit("找不到 %s 的%s日志（最近可用: %s）"
                     % (date_str, kind, ", ".join(f.stem for f in files[-6:])))


def log_csv(date_str: str | None, module: str | None, user: str | None,
            grep: str | None, tail: int, as_json: bool) -> int:
    """QApp 操作日志：log/<YYYYMMDD>.csv，GBK，tab 分隔（时间/模块/用户/内容）。"""
    f = _pick_dated(_qapp_csv_files(), date_str, "QApp 操作", as_json=as_json)
    rows = []
    for line in f.read_bytes().decode("gbk", errors="replace").splitlines():
        if not line.strip():
            continue
        cells = [c.strip() for c in line.split("\t")]
        if len(cells) < 2:
            continue
        rows.append({"time": cells[0],
                     "module": cells[1],
                     "user": cells[2] if len(cells) > 2 else "",
                     "content": "\t".join(cells[3:]) if len(cells) > 3 else ""})
    total = len(rows)
    sel = rows
    if module:
        sel = [r for r in sel if module.lower() in r["module"].lower()]
    if user:
        sel = [r for r in sel if user in r["user"]]
    if grep:
        pat = re.compile(grep, re.I)
        sel = [r for r in sel
               if pat.search(r["content"]) or pat.search(r["module"]) or pat.search(r["user"])]
    if tail and len(sel) > tail:
        sel = sel[-tail:]
    if as_json:
        print(json.dumps({"file": str(f), "total": total, "matched": len(sel), "rows": sel},
                         ensure_ascii=False, indent=2))
        return 0
    print("# %s  共 %d 行，命中 %d 行" % (f, total, len(sel)))
    for r in sel:
        print("%s  %-24s %-6s %s" % (r["time"], r["module"], r["user"], r["content"]))
    return 0


def log_tail(date_str: str | None, lines: int, grep: str | None) -> int:
    """平台日志 log/<YYYYMMDD>.log 的末尾若干行（复用公共 logops）。"""
    from . import logops
    return logops.show(date_str, lines, grep, False, False, None, None, False)


# ---------------------------------------------------------------- 一条命令走完
def bootstrap(new: str, src_arg: str, apply: bool, do_sync: bool, layout: str,
              set_start: bool, keep_junk: bool) -> int:
    """复刻模板 →（可选）重建界面 → 界面自检 → 脚本自检 → 交叉校验。"""
    if not apply:
        print("## 1/4 复刻（预览，不写盘）")
        clone(new, src_arg, apply=False, keep_junk=keep_junk, set_start=set_start)
        print("\n以上为预览。确认后加 --apply：会真正复制工程，并继续跑自检。")
        return 0

    steps: list[tuple[str, int]] = []
    print("## 1/4 复刻")
    rc = clone(new, src_arg, apply=True, keep_junk=keep_junk, set_start=set_start)
    steps.append(("复刻", rc))
    if rc != 0:
        print("\n复刻失败，停止。")
        return rc

    if do_sync:
        print("\n## 复刻后重建界面（UITemplate）")
        steps.append(("界面生成", ui_sync(new, layout, apply=True)))

    print("\n## 2/4 界面自检")
    steps.append(("界面自检", ui_check(new)))
    print("\n## 3/4 脚本自检")
    steps.append(("脚本自检", script_check(new)))
    print("\n## 4/4 交叉校验")
    steps.append(("交叉校验", link_project(new, False)))

    bad = [n for n, r in steps if r != 0]
    print("\n# 汇总: %s" % new)
    for name, r in steps:
        print("  %-8s %s" % (name, "通过" if r == 0 else "有问题（退出码 %d）" % r))
    if bad:
        print("\n需要处理: %s" % "、".join(bad))
        return 4
    print("\n可以试用: mvpcli qapp start --project %s --autorun" % new)
    return 0
