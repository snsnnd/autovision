"""Example drop-in plugin for vision_cli / AutoVision Edge.

A Python plugin action receives ``(ctx, params)`` and returns a JSON-ready
dict.  Supported result keys:

* ``data``: payload shown by CLI/Edge
* ``text``: one-line human summary
* ``ok`` / ``error`` / ``returncode`` / ``phase``: optional failure protocol
* ``write_state``: one of unchanged / verified / rejected / mismatch / unknown
  (required in practice for mutating actions that want to claim a stronger
  state than the default ``unknown``)
"""

from __future__ import annotations

import getpass
import os
import platform
import socket
import sys
import time


def system_info(ctx, params):
    detail = bool(params.get("detail", False))
    data = {
        "hostname": socket.gethostname(),
        "platform": platform.platform(),
        "system": platform.system(),
        "user": getpass.getuser(),
        "is_admin": bool(ctx.is_admin),
        "state_dir": ctx.state_dir,
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    if detail:
        data.update({
            "python": sys.version.split()[0],
            "cwd": os.getcwd(),
            "machine": platform.machine(),
            "processor": platform.processor(),
            "plugin_dir": ctx.plugin_dir,
        })
    return {
        "data": data,
        "text": f"{data['hostname']} ({data['system']}) user={data['user']} admin={data['is_admin']}",
    }


def echo(ctx, params):
    text = str(params.get("text", ""))
    repeat = int(params.get("repeat", 1))
    lines = [text] * repeat
    return {
        "data": {"text": text, "repeat": repeat, "lines": lines},
        "text": "\n".join(lines),
    }
