# -*- coding: utf-8 -*-
"""原子落盘：先写同目录临时文件，再 os.replace 覆盖目标。

直接 `path.write_bytes()` 在写到一半时被中断（断电、被杀进程、磁盘满）会留下
被截断的文件；工程 XML / cfg / 脚本被截断后既打不开也难恢复。统一走这里，
目标文件要么是旧内容，要么是完整的新内容。
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path


def write_bytes(path, data: bytes) -> None:
    path = Path(path)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp",
                               dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_text(path, text: str, encoding: str = "utf-8") -> None:
    """按给定编码原样写入（text 里的 CRLF 不会被转换）。"""
    write_bytes(path, text.encode(encoding))
