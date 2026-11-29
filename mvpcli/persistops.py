# -*- coding: utf-8 -*-
"""运行时改参的落盘闭环。

痛点：平台在跑时工程 XML 被持有，`comp set --apply` 一律失败；运行时
`attr set` 能改但只在内存里。过去只能“停平台 → 手抄数值 → batch 重放”，
一个参数调整要启停两次。

这里的做法：
  1. `mvpcli mvp attr set ... --persist` 在运行时写入成功后，把
     “组件.属性=值” 记录到 .jobs/pending/<工程>.json（同属性后写覆盖先写）；
  2. `mvpcli mvp stop` 正常退出后自动把记录重放进工程 XML（一次备份、一次落盘）；
  3. 也可手动 `mvp attr plan show / apply / clear / export` 管理。

只记录**确实写成功并读回一致**的值（由 attrops.set_attrs 保证），
不做任何数值推断。
"""
from __future__ import annotations

import contextlib
import datetime
import json
import os
import re
from pathlib import Path

from . import fsutil, paths, projectops


def _stem(project: str) -> str:
    name = (project or "").strip()
    if name.lower().endswith(".xml"):
        name = name[:-4]
    return name


def pending_path(project: str) -> Path:
    safe = re.sub(r"[^0-9A-Za-z_.\u4e00-\u9fff-]+", "_", _stem(project) or "unknown")
    return paths.JOBS_DIR / "pending" / (safe + ".json")


def _lock_path(project: str) -> Path:
    return pending_path(project).with_suffix(".lock")


@contextlib.contextmanager
def _plan_lock(project: str):
    """串行化同一工程计划的读改写，避免多 Agent 丢更新。"""
    lock = _lock_path(project)
    lock.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock, "a+b")
    try:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            fh.write(b"0")
            fh.flush()
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally:
        fh.close()


def _load(project: str) -> dict:
    p = pending_path(project)
    if not p.exists():
        return {"project": _stem(project), "pairs": [], "updated": None}
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        corrupt = p.with_name(p.name + ".corrupt." + stamp)
        try:
            p.replace(corrupt)
        except OSError:
            corrupt = p
        raise SystemExit("待回写计划损坏，已隔离: %s（%s）" % (corrupt, exc))
    if not isinstance(d, dict) or not isinstance(d.get("pairs"), list):
        raise SystemExit("待回写计划格式错误: %s（请检查或删除该计划）" % p)
    return d


def _save(project: str, pairs: list[str]) -> Path:
    p = pending_path(project)
    p.parent.mkdir(parents=True, exist_ok=True)
    fsutil.write_text(p, json.dumps({
        "project": _stem(project),
        "updated": datetime.datetime.now().isoformat(timespec="seconds"),
        "pairs": pairs,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    return p


def has_pending(project: str) -> bool:
    with _plan_lock(project):
        return bool(_load(project).get("pairs"))


def record(project: str, pairs: list[str]) -> Path:
    """记录运行时写入（按属性去重，后写覆盖先写）。"""
    with _plan_lock(project):
        merged: dict[str, str] = {}
        for p in list(_load(project).get("pairs") or []) + list(pairs):
            key, sep, val = p.partition("=")
            if sep:
                merged[key] = val
        return _save(project, ["%s=%s" % (k, v) for k, v in merged.items()])


def show(project: str | None = None) -> int:
    if not project:
        d = paths.JOBS_DIR / "pending"
        rows = sorted(d.glob("*.json")) if d.is_dir() else []
        if not rows:
            print("没有待回写的运行时参数")
            return 0
        print("%-24s %-6s %s" % ("工程", "条数", "最后记录"))
        for p in rows:
            with _plan_lock(p.stem):
                info = _load(p.stem)
            print("%-24s %-6d %s" % (p.stem, len(info.get("pairs") or []),
                                     info.get("updated") or "-"))
        return 0
    with _plan_lock(project):
        info = _load(project)
    pairs = info.get("pairs") or []
    print("# 工程 %s：待回写 %d 条（记录于 %s）"
          % (_stem(project), len(pairs), info.get("updated") or "-"))
    for p in pairs:
        print("  " + p)
    if pairs:
        print("\n回写: mvpcli mvp attr plan apply --project %s --apply" % _stem(project))
    return 0


def apply_pending(project: str, apply: bool = True) -> int:
    """把记录的值写进工程 XML；失败项保留在计划里，成功项移除。"""
    # 读取、持有者检查、工程写入和清理必须在同一把锁内完成；否则两个
    # apply 进程可能同时读取同一批 pair，后一个进程会重复回写或误删新记录。
    with _plan_lock(project):
        pairs = _load(project).get("pairs") or []
        if not pairs:
            print("没有待回写的运行时参数（%s）" % _stem(project))
            return 0
        holders = projectops.holder_names()
        if holders:
            raise SystemExit("工程仍被 %s 持有：先停平台再回写（或直接 `mvp stop`，它会自动回写）"
                             % ", ".join(sorted(set(holders))))
        print("# 回写运行时参数到工程 %s：%d 条" % (_stem(project), len(pairs)))
        for p in pairs:
            print("  " + p)
        key_vals = []
        for p in pairs:
            key, sep, val = p.partition("=")
            if not sep:
                raise SystemExit("待回写记录格式错误: %s" % p)
            key_vals.append((key, val))
        rc = projectops.set_many(_stem(project), key_vals, apply=apply)
        if rc:
            return rc
        if apply:
            pending_path(project).unlink(missing_ok=True)
            print("OK 已回写并清空该工程的待回写计划")
        else:
            print("\n预览未写盘。确认后加 --apply")
        return 0


def clear(project: str) -> int:
    with _plan_lock(project):
        p = pending_path(project)
        if not p.exists():
            print("没有待回写的运行时参数（%s）" % _stem(project))
            return 0
        p.unlink()
    print("OK 已清空 %s 的待回写计划" % _stem(project))
    return 0


def export(project: str, dest: str) -> int:
    """导出成 `mvpcli mvp batch` 可直接吃的计划文件。"""
    with _plan_lock(project):
        pairs = _load(project).get("pairs") or []
        if not pairs:
            print("没有待回写的运行时参数（%s）" % _stem(project))
            return 0
        ops = []
        for p in pairs:
            key, sep, val = p.partition("=")
            if sep:
                ops.append({"op": "set", "key": key, "value": val})
        path = Path(dest).resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(ops, ensure_ascii=False, indent=2), encoding="utf-8")
        print("OK 已导出 %d 条到 %s" % (len(ops), path))
        print("重放: mvpcli mvp batch %s %s --apply" % (_stem(project), path))
        return 0
