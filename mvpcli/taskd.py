# -*- coding: utf-8 -*-
"""计划任务的实际执行体：读取受校验的 job.json，跑一条 mvpcli 命令，写回结果。

由 MVPCLI_Bridge 任务以最高权限启动，不做任何交互。任务请求不能提供 cwd，
worker 也不能通过环境变量再次触发提权网关。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

CLI_DIR = Path(__file__).resolve().parents[1]
try:
    from . import paths as _paths
    from .taskgate import PROTOCOL_VERSION, WORKER_ENV, validate_argv
except ImportError:      # 计划任务以脚本方式直接运行，没有包上下文（C04）
    sys.path.insert(0, str(CLI_DIR))
    from mvpcli import paths as _paths
    from mvpcli.taskgate import PROTOCOL_VERSION, WORKER_ENV, validate_argv

JOB_DIR = _paths.GATE_DIR


def _write_result(out: Path, err: Path, code: Path, done: Path,
                  request_id: str, stdout: bytes, stderr: bytes, returncode: int) -> None:
    out.write_bytes(stdout)
    err.write_bytes(stderr)
    code.write_text(str(returncode), encoding="ascii")
    done.write_text(request_id, encoding="utf-8")


def main() -> int:
    job = JOB_DIR / "job.json"
    if not job.exists():
        return 2
    out, err, code = JOB_DIR / "out.bin", JOB_DIR / "err.bin", JOB_DIR / "code.txt"
    done = JOB_DIR / "done"
    for p in (out, err, code, done):
        p.unlink(missing_ok=True)

    request_id = ""
    try:
        req = json.loads(job.read_text(encoding="utf-8"))
        request_id = req.get("request_id", "") if isinstance(req, dict) else ""
        if (not isinstance(req, dict) or req.get("version") != PROTOCOL_VERSION
                or not isinstance(request_id, str) or not request_id):
            raise ValueError("提权任务协议版本或 request_id 无效")
        argv = validate_argv(req.get("argv"))
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as e:
        _write_result(out, err, code, done, request_id,
                      b"", ("拒绝执行提权任务: %s\n" % e).encode("utf-8"), 2)
        return 0

    env = dict(os.environ)
    env["PYTHONPATH"] = str(CLI_DIR)
    env[WORKER_ENV] = "1"
    # cwd 固定到当前 checkout；请求中的 cwd 字段即使存在也完全忽略。
    r = subprocess.run([sys.executable, "-m", "mvpcli"] + argv,
                       cwd=str(CLI_DIR), env=env, capture_output=True)
    _write_result(out, err, code, done, request_id,
                  r.stdout, r.stderr, r.returncode)
    return 0


if __name__ == "__main__":
    sys.exit(main())
