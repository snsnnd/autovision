# -*- coding: utf-8 -*-
"""ui_client.py - send one command to mvp_ui_bridge.ps1 and print its reply.

The bridge (elevated PowerShell) watches ui_request.json / ui_reply.json in its
directory. This client writes a request with a fresh id, then polls the reply
until the matching id shows up.

Usage examples:
    python ui_client.py --op inspect --process MVPlatform
    python ui_client.py --op click --process VirQt --handle 17174770 --x 0.42 --y 0.19
    python ui_client.py --op click --process MVPlatform --handle 123456 --bm
    python ui_client.py --op text --process MVPlatform --handle 2428400 --control-id 1045 --text test.xml
    python ui_client.py --op command --process MVPlatform --command 57601
    python ui_client.py --op screenshot --process MVPlatform --filename shot.png
    python ui_client.py --op restore --process MVPlatform
    python ui_client.py --op close --process VirQt
    python ui_client.py --op exit
"""
import argparse
import json
import sys
import time
import uuid
from pathlib import Path


def send(directory, payload, timeout=20.0):
    d = Path(directory)
    req, rep = d / "ui_request.json", d / "ui_reply.json"
    payload = dict(payload)
    payload["id"] = uuid.uuid4().hex[:10]
    try:
        rep.unlink()
    except FileNotFoundError:
        pass
    req.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            data = json.loads(rep.read_text(encoding="utf-8-sig"))
            if data.get("id") == payload["id"]:
                return data
        except (FileNotFoundError, ValueError):
            pass
        time.sleep(0.1)
    raise TimeoutError("no reply for id=%s within %.0fs (bridge running?)" % (payload["id"], timeout))


def main():
    p = argparse.ArgumentParser(description="Send one command to the MVP UI bridge.")
    p.add_argument("--dir", default=str(Path(__file__).parent), help="bridge directory (default: this script's dir)")
    p.add_argument("--op", required=True,
                   choices=["inspect", "command", "text", "click", "screenshot", "restore", "close", "exit"])
    p.add_argument("--process", help="MVPlatform | PCPlatform | VirQt")
    p.add_argument("--handle", type=int, help="target window handle (defaults to process main window)")
    p.add_argument("--command", type=int, help="WM_COMMAND id for op=command")
    p.add_argument("--control-id", type=int, dest="controlId", help="dialog control id (text/click)")
    p.add_argument("--text", help="new text for op=text (WM_SETTEXT)")
    p.add_argument("--x", type=float, help="relative x 0..1 inside target for op=click")
    p.add_argument("--y", type=float, help="relative y 0..1 inside target for op=click")
    p.add_argument("--bm", action="store_true", help="op=click: send BM_CLICK instead of mouse events")
    p.add_argument("--real", action="store_true",
                   help="op=click: real cursor+mouse_event (MFC toolbars need this)")
    p.add_argument("--filename", help="output PNG name for op=screenshot (saved in bridge dir)")
    a = p.parse_args()
    payload = {k: v for k, v in vars(a).items() if k != "dir" and v is not None}
    payload["op"] = a.op
    result = send(a.dir, payload)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    sys.exit(0 if result.get("status") == "ok" else 2)


if __name__ == "__main__":
    main()
