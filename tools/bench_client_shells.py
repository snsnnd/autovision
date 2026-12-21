"""Windows interactive desktop comparison. Requires psutil, Pillow and websocket-client.

Run from the repository root with no other windows covering the test client.
No real project, saved credentials or permanent WebView profile are needed.
"""
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import socket
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.request

import psutil
from PIL import ImageChops, ImageGrab
import websocket


APPS = {
    "qt": "dist/vision_client/vision-client.exe",
    "compat": "dist/compat/vision_client/vision-client.exe",
    "tauri": "dist/tauri/vision-bridge/vision-client.exe",
}
user = ctypes.windll.user32
user.SetProcessDPIAware()
clock = time.perf_counter


def get_window(pid):
    windows = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def visit(hwnd, _):
        owner = wintypes.DWORD()
        user.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and user.IsWindowVisible(hwnd) and user.GetWindowTextLengthW(hwnd):
            windows.append(hwnd)
        return True

    user.EnumWindows(visit, 0)
    return windows[0] if windows else None


def connect(port, proc):
    deadline = clock() + 25
    while clock() < deadline and proc.poll() is None:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=0.5) as response:
                pages = json.load(response)
            for page in pages:
                if page["type"] == "page" and page["url"].startswith("http://127.0.0.1:"):
                    return websocket.create_connection(page["webSocketDebuggerUrl"], timeout=20, suppress_origin=True)
        except (OSError, ValueError):
            pass
        time.sleep(0.03)
    raise RuntimeError(f"WebView not ready, exit code {proc.poll()}")


def js(ws, source):
    ws.send(json.dumps({"id": 1, "method": "Runtime.evaluate", "params": {
        "expression": source, "returnByValue": True, "awaitPromise": True,
    }}))
    while True:
        msg = json.loads(ws.recv())
        if msg.get("id") == 1:
            if "error" in msg or "exceptionDetails" in msg["result"]:
                raise RuntimeError(msg)
            return msg["result"]["result"].get("value")


def usage(pid):
    parent = psutil.Process(pid)
    cpu = private = 0
    for p in [parent, *parent.children(recursive=True)]:
        try:
            t = p.cpu_times()
            cpu += t.user + t.system
            private += p.memory_info().private
        except psutil.NoSuchProcess:
            continue
    return cpu, round(private / 1048576, 1)


SCROLL = """
new Promise(resolve => {
  const pane = document.querySelector('main .overflow-y-auto');
  const range = pane.scrollHeight - pane.clientHeight;
  const frames = [];
  let start, prev, changes = 0, old = -1;
  function frame(t) {
    if (prev != null) frames.push(t-prev); else start = t;
    prev = t;
    pane.scrollTop = range * (1-Math.cos((t-start)*Math.PI/950))/2;
    if (pane.scrollTop !== old) changes++;
    old = pane.scrollTop;
    if (t-start < 6000) requestAnimationFrame(frame);
    else resolve({frames, range, changes, width:innerWidth, height:innerHeight});
  }
  requestAnimationFrame(frame);
})
"""


def measure(name, tmp):
    root = Path(tmp).resolve()
    (root / "ipc_client.json").write_text('{"line_name":"BENCH-ONLY"}')
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = dict(os.environ, VISION_STATE_DIR=str(root), VISION_BIN_DIR=str(root),
               VISION_PROJECT_DIR=str(root), QTWEBENGINE_REMOTE_DEBUGGING=f"127.0.0.1:{port}",
               WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS=f"--remote-debugging-port={port}",
               WEBVIEW2_USER_DATA_FOLDER=str(root / "profile"))
    start = clock()
    proc = subprocess.Popen([str(Path(APPS[name]).resolve())], cwd=root, env=env)
    ws = hwnd = None
    try:
        ws = connect(port, proc)
        while not js(ws, "document.body?.innerText.includes('BENCH-ONLY')"):
            if clock() - start > 30:
                raise RuntimeError("Context missing")
            time.sleep(0.02)
        startup = round((clock() - start) * 1000)
        hwnd = get_window(proc.pid)
        if not hwnd:
            raise RuntimeError("Window not visible")
        user.SetWindowPos(hwnd, 0, 40, 40, 1500, 920, 0x40)
        time.sleep(1.5)
        before, idle = usage(proc.pid)
        t0 = clock()
        result = js(ws, SCROLL)
        duration = clock() - t0
        after, memory = usage(proc.pid)
        frames = result.pop("frames")
        if result["range"] < 20 or result["changes"] < 15:
            raise RuntimeError(f"Insufficient scroll distance: {result}")
        result.update(shell=name, startup_ms=startup, raf_fps=round(1000 / statistics.mean(frames), 1),
                      p95_ms=round(statistics.quantiles(frames, n=100)[94], 1),
                      over33ms=sum(t > 33.34 for t in frames),
                      cpu_core_pct=round(100 * (after - before) / duration, 1),
                      idle_private_mib=idle, end_private_mib=memory)

        # Separate pass: sampling the screen itself affects frame timings.
        # Click the already active dashboard, then move over the scrolling pane.
        js(ws, "document.querySelector('nav button').click();void 0")
        js(ws, "window.benchRun = " + SCROLL + "; void 0")
        blank = samples = unstable = transitions = broad_changes = 0
        reference = previous = None
        max_area = 0
        until = clock() + 5
        while clock() < until:
            ws.send(json.dumps({"id": 2, "method": "Input.dispatchMouseEvent", "params": {
                "type": "mouseMoved", "x": 370 + (samples * 13) % 500, "y": 300,
            }}))
            image = ImageGrab.grab(bbox=(80, 140, 1470, 900)).resize((160, 90)).convert("L")
            lo, hi = image.getextrema()
            blank += hi - lo < 12
            # Fixed sidebar patch, outside the scroll/hover area.
            patch = image.crop((0, 0, 32, 60))
            if reference is None:
                reference = previous = patch
            unstable += ImageChops.difference(patch, reference).getextrema()[1] > 30
            changed = sum(ImageChops.difference(patch, previous).histogram()[31:])
            area = changed / (patch.width * patch.height)
            transitions += changed > 0
            broad_changes += area > 0.1
            max_area = max(max_area, area)
            previous = patch
            samples += 1
        js(ws, "window.benchRun")
        result.update(blank=blank, sidebar_changes=unstable, samples=samples,
                      transitions=transitions, broad_changes=broad_changes,
                      max_changed_pct=round(max_area * 100, 2))
        return result
    finally:
        if ws:
            ws.close()
        if hwnd:
            user.PostMessageW(hwnd, 0x10, 0, 0)
        try:
            proc.wait(timeout=4)
        except subprocess.TimeoutExpired:
            proc.terminate()
            proc.wait(timeout=5)


if __name__ == "__main__":
    for shell in sys.argv[1:] or APPS:
        with tempfile.TemporaryDirectory(dir=".state", ignore_cleanup_errors=True) as folder:
            print(json.dumps(measure(shell, folder)), flush=True)
