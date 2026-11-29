# -*- coding: utf-8 -*-
"""环境自检：把“起不来/看不到/不生效”的常见原因一次查清。

只读为主；--fix 仅处理可安全自动修复的项（建日志目录、补缺失的启动器）。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from . import attrops, paths, procs

_LAUNCHER_TEXT = (
    "@echo off\r\n"
    "rem 由 mvpcli doctor --fix 生成：直接启动同目录下的 MVPlatform\r\n"
    'cd /d "%~dp0"\r\n'
    'start "" "MVPlatform.exe" %*\r\n'
)


def _row(level: str, item: str, detail: str, rows: list) -> None:
    rows.append({"level": level, "item": item, "detail": detail})


def _writable(d: Path) -> bool:
    try:
        t = d / (".wtest_%d" % os.getpid())
        t.write_text("x", encoding="ascii")
        t.unlink()
        return True
    except OSError:
        return False


def _fix_launcher(launcher: Path, rows: list) -> None:
    try:
        launcher.write_text(_LAUNCHER_TEXT, encoding="ascii", newline="")
        _row("WARN", "启动器", "已生成 %s（doctor --fix）" % launcher.name, rows)
    except OSError as e:
        _row("FAIL", "启动器", "生成失败: %s" % e, rows)


def run(as_json: bool = False, fix: bool = False) -> int:
    rows: list[dict] = []

    # 目录
    if not paths.BIN.is_dir():
        _row("FAIL", "运行目录", "不存在: %s" % paths.BIN, rows)
    else:
        _row("OK", "运行目录", str(paths.BIN), rows)
    if not paths.PROJECT_DIR.is_dir():
        _row("FAIL", "工程目录", "不存在: %s" % paths.PROJECT_DIR, rows)
    else:
        n = len(list(paths.PROJECT_DIR.glob("*.xml")))
        _row("OK", "工程目录", "%s（%d 个工程）" % (paths.PROJECT_DIR, n), rows)
    if paths.LOG_DIR.is_dir():
        if _writable(paths.LOG_DIR):
            _row("OK", "日志目录", "%s（可写）" % paths.LOG_DIR, rows)
        else:
            _row("FAIL", "日志目录", "不可写: %s（权限或占用）" % paths.LOG_DIR, rows)
    elif fix:
        try:
            paths.LOG_DIR.mkdir(parents=True, exist_ok=True)
            _row("WARN", "日志目录", "已创建 %s（doctor --fix）" % paths.LOG_DIR, rows)
        except OSError as e:
            _row("FAIL", "日志目录", "创建失败: %s" % e, rows)
    else:
        _row("FAIL", "日志目录", "不存在: %s" % paths.LOG_DIR, rows)

    # 可执行文件
    for key, required in (("mvp", True), ("console", False), ("qapp", False)):
        try:
            exe = paths.resolve_exe(key)
        except SystemExit:
            _row("FAIL" if required else "WARN", "%s exe" % key,
                 "未找到（%s）" % paths.spec(key)["exe"], rows)
            continue
        if not exe.exists():
            _row("FAIL" if required else "WARN", "%s exe" % key, "不存在: %s" % exe, rows)
        else:
            kb = exe.stat().st_size // 1024
            _row("OK", "%s exe" % key, "%s（%d KB）" % (exe.name, kb), rows)

    # 启动器：缺失已不致命（procs.start 会直接起 exe），但补上更稳
    launcher = paths.spec("mvp").get("launcher")
    if launcher:
        if Path(launcher).exists():
            _row("OK", "启动器", str(launcher), rows)
        elif fix:
            _fix_launcher(Path(launcher), rows)
        else:
            _row("WARN", "启动器", "缺失: %s（会直接启动 MVPlatform.exe；可 doctor --fix 生成）"
                 % Path(launcher).name, rows)

    # 最高权限网关：只读检查，不在 --fix 中自动安装（安装会改变系统计划任务）。
    try:
        from . import taskgate
        if taskgate.exists():
            _row("OK", "提权网关", "%s 已安装（窗口命令可免 UAC）" % taskgate.TASK_NAME, rows)
        else:
            _row("WARN", "提权网关", "%s 未安装；窗口命令会请求 UAC；安装需显式执行 task-install --apply"
                 % taskgate.TASK_NAME, rows)
    except Exception as exc:
        _row("WARN", "提权网关", "状态不可读: %s" % exc, rows)

    # 配置文件
    for key in ("mvp", "console", "qapp"):
        cfg = paths.spec(key).get("cfg")
        if not cfg:
            continue
        if Path(cfg).exists():
            _row("OK", "cfg", "%s: %s" % (key, Path(cfg).name), rows)
        else:
            _row("WARN", "cfg", "%s 缺少 %s" % (key, Path(cfg).name), rows)

    # 关键 DLL（随安装包放在 Com_dll/，缺了平台会启动即失败或崩溃）
    for dll in ("BasePackage.dll", "PowerCV.dll", "MVP_BaseLib.dll"):
        cand = [paths.BIN / dll, paths.BIN / "Com_dll" / dll]
        hit = next((p for p in cand if p.exists()), None)
        if hit:
            _row("OK", "DLL", "%s" % hit.relative_to(paths.BIN), rows)
        else:
            _row("FAIL", "DLL", "缺少 %s（查过 %s 与 Com_dll/）" % (dll, paths.BIN), rows)

    # 运行态 / 崩溃框 / WebApi
    running = {k: procs.running(k) for k in ("mvp", "pcp", "qapp")}
    for k, ps in running.items():
        _row("OK" if ps else "INFO", "%s 进程" % k,
             ("运行中 pid=" + ",".join(str(p.pid) for p in ps)) if ps else "未运行", rows)
    dialogs = procs.crash_dialogs(running["mvp"])
    if dialogs:
        _row("FAIL", "崩溃提示", "; ".join(dialogs), rows)
    elif running["mvp"]:
        _row("OK", "崩溃提示", "无", rows)

    if running["mvp"]:
        try:
            base = attrops.discover(timeout=0.6, verbose=False)
            st, data, _ = attrops._post(base + "get-components-list",
                                        attrops.ROUTES["get-components-list"], 1.5)
            n = len((data or {}).get("compNames") or [])
            _row("OK" if st == 200 else "WARN", "WebApi",
                 "%s（%d 个组件）" % (base, n), rows)
        except (SystemExit, Exception) as e:
            _row("WARN", "WebApi", "未启用或无法连接（%s）" % e, rows)
    else:
        _row("INFO", "WebApi", "MVP 未运行，跳过", rows)

    holders = sorted({p.name() for ps in running.values() for p in ps})
    _row("INFO", "工程持有进程", ", ".join(holders) if holders else "无（可安全写工程）", rows)

    bad = [r for r in rows if r["level"] == "FAIL"]
    if as_json:
        print(json.dumps({"ok": not bad, "checks": rows}, ensure_ascii=False, indent=2))
    else:
        for r in rows:
            print("%-4s %-14s %s" % (r["level"], r["item"], r["detail"]))
        print("-" * 60)
        print("结论: %s（FAIL %d 项）" % ("通过" if not bad else "需要处理", len(bad)))
    return 1 if bad else 0
