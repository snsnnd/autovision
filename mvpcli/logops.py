# -*- coding: utf-8 -*-
"""MVP 运行日志读取。

log/*.log 是 GBK 编码（AGENTS.md §2.3），必须按 GBK 解码后再按控制台编码输出，
直接按 UTF-8 读会全是乱码。默认日志文件名形如 20261022.log。
"""
from __future__ import annotations

import re
from datetime import date, datetime
from pathlib import Path

from . import paths

# 常见故障关键词（`--errors` 使用，可用 --grep 覆盖）
ERROR_RE = re.compile(
    r"错误|失败|出错|异常|不能找到|无法|拒绝|致命|超时|error|fail|exception|cannot|denied",
    re.I)


def log_files() -> list[Path]:
    if not paths.LOG_DIR.exists():
        return []
    return sorted(paths.LOG_DIR.glob("*.log"))


def _decode(raw: bytes) -> str:
    return raw.decode("gbk", errors="replace")


def pick(date_str: str | None) -> Path:
    files = log_files()
    if not files:
        raise SystemExit("没有日志文件: %s" % paths.LOG_DIR)
    if not date_str:
        wanted = date.today().strftime("%Y%m%d")
        for f in files:
            if wanted in f.stem:
                return f
        print("今天(%s)还没有日志，改用最新: %s" % (wanted, files[-1].name))
        return files[-1]
    d = datetime.strptime(date_str, "%Y-%m-%d").strftime("%Y%m%d") if "-" in date_str else date_str
    for f in files:
        if d in f.stem:
            return f
    raise SystemExit("找不到 %s 的日志（可用 `mvpcli log list` 查看）" % date_str)


def list_logs() -> int:
    from .cli import pad

    files = log_files()
    if not files:
        print("没有日志文件: %s" % paths.LOG_DIR)
        return 1
    print("%s %s  %s" % (pad("文件", 22), pad("字节", 10), "最后修改"))
    print("-" * 56)
    for f in files:
        print("%s %s  %s" % (pad(f.name, 22), pad(f.stat().st_size, 10),
                             datetime.fromtimestamp(f.stat().st_mtime).strftime("%Y-%m-%d %H:%M")))
    return 0


def show(date_str: str | None, tail: int, grep: str | None, errors: bool,
         pcp: bool, path: str | None, out: str | None, with_lineno: bool) -> int:
    f = Path(path) if path else pick(date_str)
    if not f.exists():
        raise SystemExit("日志不存在: %s" % f)
    # 保留原始行号，过滤后再 tail 也能定位到原文件位置
    lines = list(enumerate(_decode(f.read_bytes()).splitlines(), 1))

    if pcp:
        lines = [(n, l) for n, l in lines if "PCP:" in l]
    if grep:
        pat = re.compile(grep, re.I)
        lines = [(n, l) for n, l in lines if pat.search(l)]
    elif errors:
        lines = [(n, l) for n, l in lines if ERROR_RE.search(l)]
    if tail and len(lines) > tail:
        lines = lines[-tail:]

    print("# %s  命中 %d 行" % (f, len(lines)))
    body = "\n".join(("%6d  %s" % n_l) if with_lineno else n_l[1] for n_l in lines)
    if out:
        Path(out).write_text(body + "\n", encoding="utf-8")
        print("已写出: %s (UTF-8)" % out)
    else:
        print(body)
    return 0
