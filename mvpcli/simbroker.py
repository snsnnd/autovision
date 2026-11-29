# -*- coding: utf-8 -*-
"""常驻 QAppSimulator 的中转进程（由 `mvpcli qapp sim session start` 拉起）。

CLI 每次只做一次本机 TCP 短连接：发一行 JSON、收一行 JSON，
因此多次 `exec` 共用同一个模拟器进程，不必每次冷启动（5–15 秒）。
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import socket
import subprocess
import threading
import time
from pathlib import Path

REQUEST_TIMEOUT = 30.0       # 客户端必须在这段时间内发完一行 JSON
RESPONSE_TIMEOUT = 600.0     # 模拟器单次响应期限；超时即结束会话，避免永久阻塞


def _reply(conn, obj) -> None:
    conn.sendall((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))


def _pump_stdout(stream, lines: "queue.Queue") -> None:
    """把模拟器 stdout 逐行搬进队列，主线程用带超时的 get 读取。"""
    while True:
        line = stream.readline()
        lines.put(line)
        if not line:
            return


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--exe", required=True)
    ap.add_argument("--pylib", default="", help="pyLib 目录，作为模拟器的第 2 个参数")
    ap.add_argument("--state", required=True)
    ap.add_argument("--idle", type=int, default=1800)
    a = ap.parse_args()

    state = Path(a.state)
    state.parent.mkdir(parents=True, exist_ok=True)
    err = open(str(state.with_suffix(".stderr.log")), "wb")
    cmd = [a.exe] + ([a.pylib] if a.pylib else [])
    # cwd 必须是 bin_win64：模拟器按相对路径找 cfg/Com_dll，目录不对会拿不到真 MVP
    proc = subprocess.Popen(cmd, cwd=str(Path(a.exe).parent),
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err)
    out_lines: queue.Queue = queue.Queue()
    threading.Thread(target=_pump_stdout, args=(proc.stdout, out_lines), daemon=True).start()

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    srv.settimeout(5.0)

    tmp = state.with_suffix(".tmp")
    tmp.write_text(json.dumps({"pid": os.getpid(), "sim_pid": proc.pid,
                               "port": srv.getsockname()[1], "started": time.time()},
                              ensure_ascii=False), encoding="utf-8")
    tmp.replace(state)

    last = time.time()
    try:
        while proc.poll() is None:
            if time.time() - last > a.idle:
                break
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            with conn:
                conn.settimeout(REQUEST_TIMEOUT)
                buf = b""
                try:
                    while b"\n" not in buf:
                        chunk = conn.recv(65536)
                        if not chunk:
                            break
                        buf += chunk
                except socket.timeout:
                    _reply(conn, {"status": "error",
                                  "message": "请求超时（%.0f 秒内未收到完整一行 JSON）"
                                             % REQUEST_TIMEOUT})
                    continue
                if not buf:
                    continue
                try:
                    cmd = json.loads(buf.decode("utf-8").strip())
                except ValueError as e:
                    _reply(conn, {"status": "error", "message": "请求不是合法 JSON: %s" % e})
                    continue
                if cmd.get("op") == "ping":
                    _reply(conn, {"status": "ok", "data": "pong"})
                    last = time.time()
                    continue
                if cmd.get("cmd") == "quit" or cmd.get("op") == "quit":
                    proc.stdin.write(b'{"cmd":"quit"}\n')
                    proc.stdin.flush()
                    _reply(conn, {"status": "ok", "data": "bye"})
                    break
                proc.stdin.write((json.dumps(cmd, ensure_ascii=False) + "\n").encode("utf-8"))
                proc.stdin.flush()
                try:
                    line = out_lines.get(timeout=RESPONSE_TIMEOUT)
                except queue.Empty:
                    _reply(conn, {"status": "error",
                                  "message": "模拟器 %.0f 秒内无响应" % RESPONSE_TIMEOUT})
                    break
                last = time.time()
                if not line:
                    _reply(conn, {"status": "error", "message": "模拟器进程已退出"})
                    break
                conn.sendall(line if line.endswith(b"\n") else line + b"\n")
    finally:
        try:
            state.unlink()
        except OSError:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        err.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
