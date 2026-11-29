# -*- coding: utf-8 -*-
"""给 agent 用的全局状态汇总：进程 / 当前工程 / WebApi / 最近错误。

原则：拿不到的字段一律返回 null，不猜测、不编造。
"""
from __future__ import annotations

import ctypes
import datetime
import json
import re
from ctypes import wintypes
from pathlib import Path

from . import attrops, paths, procs

_user32 = ctypes.windll.user32


def _titles_of(pid: int) -> list[str]:
    return procs.titles_of(pid)


def _project_name() -> str | None:
    for key in ("mvp", "qapp"):
        for p in procs.running(key):
            for t in _titles_of(p.pid):
                for sep in (" - ", " -", "－"):
                    if sep not in t:
                        continue
                    name = t.rsplit(sep, 1)[-1].strip()
                    if not name:
                        continue
                    if name.lower().endswith(".xml"):
                        if (paths.PROJECT_DIR / name).is_file():
                            return name
                        continue
                    if (paths.PROJECT_DIR / (name + ".xml")).exists():
                        return name
    return None


def _last_error() -> dict | None:
    day = datetime.datetime.now().strftime("%Y%m%d")
    p = paths.LOG_DIR / ("%s.log" % day)
    if not p.exists():
        return None
    try:
        raw = p.read_bytes()
    except OSError:
        return None
    lines = raw.decode("gbk", errors="replace").splitlines()[-400:]
    pat = re.compile(r"^!\s+([0-9\-]+)\s+(.*)$")
    for line in reversed(lines):
        m = pat.match(line.strip())
        if m:
            return {"time": m.group(1), "text": m.group(2).strip()}
    return None


def collect() -> dict:
    apps = {k: procs.status(k) for k in ("mvp", "pcp", "qapp")}
    proj_name = _project_name()
    proj = None
    if proj_name:
        fname = proj_name if proj_name.lower().endswith(".xml") else proj_name + ".xml"
        f = paths.PROJECT_DIR / fname
        proj = {"name": Path(fname).stem, "path": str(f), "exists": f.exists()}

    mvp_procs = procs.running("mvp")
    titles: list[str] = []
    dialogs: list[str] = []
    for p in mvp_procs:
        try:
            titles += procs.titles_of(p.pid)
        except Exception:
            continue
    dialogs = procs.crash_dialogs(mvp_procs)
    if dialogs:
        phase = "crashed"
    elif not mvp_procs:
        phase = "stopped"
    elif proj_name:
        phase = "loaded"
    elif titles:
        phase = "running"
    else:
        phase = "no_window"

    web = {"online": False, "base": None, "port": None, "components": None}
    if apps["mvp"]["running"]:
        try:
            base = attrops.discover(timeout=0.6, verbose=False)
            st, data, _ = attrops._post(base + "get-components-list",
                                        attrops.ROUTES["get-components-list"], 1.5)
            names = (data or {}).get("compNames") or []
            web = {"online": True, "base": base,
                   "port": int(base.split(":")[2].split("/")[0]),
                   "components": len(names)}
        except (SystemExit, Exception):
            pass

    return {
        "timestamp": datetime.datetime.now().isoformat(timespec="seconds"),
        "apps": apps,
        "project": proj,
        "phase": phase,
        "window_titles": titles,
        "crash_dialogs": dialogs,
        "webapi": web,
        "holders": _holder_names(),
        "last_error": _last_error(),
    }


def host_verify(project: str | None = None, require_components: bool = True,
                as_json: bool = False) -> int:
    """只读确认真实 MVPlatform 宿主、工程身份、WebApi 和组件树。"""
    checks: list[dict] = []

    def add(name: str, ok: bool, detail: str, required: bool = True) -> None:
        checks.append({"name": name, "ok": bool(ok), "required": required,
                       "detail": detail})

    running = procs.running("mvp")
    add("process", bool(running),
        "MVPlatform pid=%s" % ",".join(str(p.pid) for p in running) if running
        else "MVPlatform 未运行")

    expected = None
    if project:
        try:
            expected = paths.project_file(project).stem.casefold()
            add("target_project", True, "目标工程=%s" % expected)
        except SystemExit as exc:
            add("target_project", False, str(exc))
    else:
        add("target_project", True, "未指定目标工程，按宿主当前身份检查", required=False)

    base = None
    attrs = {}
    components = []
    if running:
        try:
            base = attrops.discover(timeout=1.0, verbose=False)
            status, data, _ = attrops._post(
                base + "get-attributes",
                dict(attrops.ROUTES["get-attributes"], attrNames=[
                    "组件管理器.当前工程名称", "组件管理器.工作状态"]), 2.0)
            values = data.get("attrVals") if isinstance(data, dict) else None
            if status == 200 and isinstance(values, list) and len(values) == 2:
                attrs = {"project": values[0], "state": values[1]}
                actual = Path(str(values[0])).stem.casefold()
                identity_ok = expected is None or actual == expected
                add("project_identity", identity_ok,
                    "宿主工程=%s，工作状态=%s" % (values[0], values[1]))
            else:
                add("project_identity", False, "WebApi 未返回完整工程身份/工作状态")
            status, data, _ = attrops._post(
                base + "get-components-list", attrops.ROUTES["get-components-list"], 2.0)
            components = (data or {}).get("compNames") if isinstance(data, dict) else None
            components = components if isinstance(components, list) else []
            add("webapi", status == 200, "%s" % base)
            add("component_tree", bool(components), "组件数=%d" % len(components),
                required=require_components)
        except (SystemExit, OSError, ValueError, TypeError) as exc:
            add("webapi", False, "WebApi 检查失败: %s" % exc)
            add("component_tree", False, "未能读取组件树", required=require_components)
    else:
        add("webapi", False, "宿主未运行")
        add("component_tree", False, "宿主未运行", required=require_components)

    passed = all(row["ok"] for row in checks if row["required"])
    result = {"ok": passed, "returncode": 0 if passed else 1,
              "project": attrs.get("project"), "state": attrs.get("state"),
              "components": components, "checks": checks}
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print("宿主验收: %s" % ("通过" if passed else "失败"))
        for row in checks:
            print("  %s %s: %s" % ("OK" if row["ok"] else "FAIL",
                                    row["name"], row["detail"]))
    return result["returncode"]


    from . import projectops
    return sorted(set(projectops.holder_names()))


def state(as_json: bool = False) -> int:
    d = collect()
    if as_json:
        print(json.dumps(d, ensure_ascii=False, indent=2))
        return 0

    m = d["apps"]["mvp"]
    print("MVP      : %s" % (("运行中 pid=" + ",".join(map(str, m["pids"]))) if m["running"] else "未运行"))
    print("工程     : %s" % (d["project"]["name"] if d["project"] else "未知"))
    print("阶段     : %s" % d["phase"])
    if d["crash_dialogs"]:
        print("崩溃提示 : %s" % "; ".join(d["crash_dialogs"]))
    elif d["window_titles"]:
        print("窗口     : %s" % "; ".join(d["window_titles"][:3]))
    w = d["webapi"]
    if w["online"]:
        print("WebApi   : %s（%s 个组件）" % (w["base"], w["components"]))
    else:
        print("WebApi   : 未启用")
    print("其他进程 : PCPlatform=%s  QApp=%s"
          % ("运行中" if d["apps"]["pcp"]["running"] else "未运行",
             "运行中" if d["apps"]["qapp"]["running"] else "未运行"))
    print("工程持有 : %s" % (", ".join(d["holders"]) if d["holders"] else "无"))
    e = d["last_error"]
    print("最近错误 : %s" % ("%s %s" % (e["time"], e["text"]) if e else "无"))
    return 0
