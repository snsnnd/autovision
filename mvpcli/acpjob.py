"""ACP 长任务（job）状态存储。

训练这类任务无法同步等待，状态落盘在 VisionCLI/.jobs/acp/<id>.json，
CLI 与桥脚本都只读写这些文件，不依赖进程间通讯。
"""
from __future__ import annotations

import json
import time
import uuid
from pathlib import Path

from . import fsutil, paths

JOBS_DIR = paths.ACP_JOBS_DIR


def _ensure() -> None:
    JOBS_DIR.mkdir(parents=True, exist_ok=True)


def new_id(kind: str) -> str:
    """同秒同类也要唯一：时间戳只能定位，唯一性由随机后缀保证（C10）。"""
    return "%s-%s-%s" % (kind[:1], time.strftime("%Y%m%d-%H%M%S"), uuid.uuid4().hex[:6])


def path_of(job_id: str) -> Path:
    return JOBS_DIR / ("%s.json" % job_id)


def meta_path(job_id: str) -> Path:
    """启动元数据单独存放：父进程独占 pid/log，桥整份覆盖 job.json 也不会丢（C-ACP）。"""
    return JOBS_DIR / ("%s.meta" % job_id)


def set_meta(job_id: str, **fields) -> None:
    _ensure()
    p = meta_path(job_id)
    meta = {}
    if p.exists():
        try:
            meta = json.loads(p.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            meta = {}
    meta.update(fields)
    fsutil.write_text(p, json.dumps(meta, ensure_ascii=False, indent=2), "utf-8")


def stop_flag(job_id: str) -> Path:
    return JOBS_DIR / ("%s.stop" % job_id)


def create(kind: str, **meta) -> dict:
    _ensure()
    for _ in range(8):
        job = {"id": new_id(kind), "kind": kind, "state": "pending",
               "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
               "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
               "progress": None, "result": None, "error": None}
        job.update(meta)
        try:
            # 'x' = 排他创建：同名记录已存在时绝不覆盖，只换一个 ID 重试
            with open(path_of(job["id"]), "x", encoding="utf-8") as f:
                f.write(json.dumps(job, ensure_ascii=False, indent=2))
        except FileExistsError:
            continue
        return job
    raise SystemExit("无法分配唯一作业 ID（连续 8 次冲突），请检查 %s" % JOBS_DIR)


def save(job: dict) -> None:
    _ensure()
    job["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    fsutil.write_text(path_of(job["id"]),
                      json.dumps(job, ensure_ascii=False, indent=2), "utf-8")


def load(job_id: str) -> dict | None:
    p = path_of(job_id)
    if not p.exists():
        return None
    try:
        job = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    mp = meta_path(job_id)
    if mp.exists():
        try:
            job.update(json.loads(mp.read_text(encoding="utf-8")))
        except json.JSONDecodeError:
            pass
    return job


def latest(kind: str | None = None) -> dict | None:
    if not JOBS_DIR.exists():
        return None
    files = sorted(JOBS_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime)
    for p in reversed(files):
        job = load(p.stem)
        if job and (kind is None or job.get("kind") == kind):
            return job
    return None


def all_jobs() -> list[dict]:
    if not JOBS_DIR.exists():
        return []
    out = []
    for p in sorted(JOBS_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime):
        job = load(p.stem)
        if job:
            out.append(job)
    return out


def patch(job_id: str, **fields) -> dict | None:
    job = load(job_id)
    if job is None:
        return None
    job.update(fields)
    save(job)
    return job
