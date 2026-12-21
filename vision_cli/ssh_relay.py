"""Outbound SSH-over-WebSocket relay used by `vcli hub ssh` and Hub Runner."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import ssl
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class RelayUnavailable(RuntimeError):
    """The relay endpoint or matching runner tunnel is not available."""

    def __init__(self, message: str, *, status: int | None = None, body: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.body = body


def ws_url(server_url: str, path: str, query: dict[str, Any] | None = None) -> str:
    parsed = urllib.parse.urlsplit(str(server_url).strip())
    scheme = "wss" if parsed.scheme == "https" else "ws"
    base_path = parsed.path.rstrip("/")
    target = f"{base_path}/{path.lstrip('/')}"
    url = urllib.parse.urlunsplit((scheme, parsed.netloc, target, "", ""))
    if query:
        url += "?" + urllib.parse.urlencode({k: str(v) for k, v in query.items() if v not in (None, "")})
    return url


class _WSClient:
    def __init__(self, sock: socket.socket, initial: bytes = b"") -> None:
        self.sock = sock
        self.buf = initial
        self.lock = threading.Lock()
        self.closed = False

    def _read_exact(self, n: int) -> bytes:
        while len(self.buf) < n:
            chunk = self.sock.recv(max(4096, n - len(self.buf)))
            if not chunk:
                raise ConnectionError("relay websocket closed")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        with self.lock:
            if self.closed:
                raise ConnectionError("relay websocket closed")
            mask = os.urandom(4)
            header = bytearray([0x80 | opcode])
            length = len(payload)
            if length < 126:
                header.append(0x80 | length)
            elif length < 65536:
                header.append(0x80 | 126)
                header += struct.pack("!H", length)
            else:
                header.append(0x80 | 127)
                header += struct.pack("!Q", length)
            header += mask
            masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            self.sock.sendall(bytes(header) + masked)

    def recv_text(self) -> str | None:
        fragmented = bytearray()
        while True:
            b1, b2 = self._read_exact(2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8))[0]
            if length > 8 * 1024 * 1024:
                raise ConnectionError("relay websocket frame too large")
            mask = self._read_exact(4) if masked else b""
            payload = self._read_exact(length)
            if masked:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 0x8:
                self.closed = True
                return None
            if opcode == 0x9:
                try:
                    self._send_frame(0xA, payload)
                except Exception:
                    pass
                continue
            if opcode == 0xA:
                continue
            if opcode in (0x1, 0x2):
                fragmented = bytearray(payload)
                if fin:
                    return bytes(fragmented).decode("utf-8", "replace")
                continue
            if opcode == 0x0 and fragmented is not None:
                fragmented.extend(payload)
                if fin:
                    return bytes(fragmented).decode("utf-8", "replace")

    def send_json(self, obj: dict[str, Any]) -> None:
        self._send_frame(0x1, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def send_ping(self) -> None:
        self._send_frame(0x9, b"vcli-ping")

    def set_timeout(self, timeout: float | None) -> None:
        try:
            self.sock.settimeout(timeout)
        except OSError:
            pass

    def recv_json(self) -> dict[str, Any] | None:
        text = self.recv_text()
        if text is None:
            return None
        try:
            value = json.loads(text)
        except ValueError:
            return {"type": "error", "message": "relay sent invalid JSON"}
        return value if isinstance(value, dict) else None

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            self._send_frame(0x8, b"")
        except Exception:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


def connect_ws(url: str, headers: dict[str, str] | None = None, *, timeout: float = 10.0) -> _WSClient:
    parsed = urllib.parse.urlsplit(url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "wss" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    raw = socket.create_connection((host, port), timeout=timeout)
    if parsed.scheme == "wss":
        raw = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    host_header = host if parsed.port is None else f"{host}:{port}"
    lines = [
        f"GET {path} HTTP/1.1",
        f"Host: {host_header}",
        "Upgrade: websocket",
        "Connection: Upgrade",
        f"Sec-WebSocket-Key: {key}",
        "Sec-WebSocket-Version: 13",
    ]
    for name, value in (headers or {}).items():
        lines.append(f"{name}: {value}")
    raw.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("utf-8"))
    data = b""
    raw.settimeout(timeout)
    while b"\r\n\r\n" not in data and len(data) < 65536:
        chunk = raw.recv(4096)
        if not chunk:
            break
        data += chunk
    head, _, rest = data.partition(b"\r\n\r\n")
    status_line = head.split(b"\r\n", 1)[0].decode("latin1", "replace")
    parts = status_line.split(" ", 2)
    status = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
    if status != 101:
        body = rest
        try:
            length = int(next((ln.split(":", 1)[1] for ln in head.decode("latin1", "replace").split("\r\n")
                               if ln.lower().startswith("content-length:")), "0"))
            while len(body) < length:
                chunk = raw.recv(4096)
                if not chunk:
                    break
                body += chunk
        except Exception:
            pass
        raw.close()
        text = body.decode("utf-8", "replace")[:500]
        raise RelayUnavailable(f"Hub 中继不可用 (HTTP {status})", status=status, body=text)
    expected = base64.b64encode(hashlib.sha1((key + WS_GUID).encode("ascii")).digest()).decode("ascii")
    response_headers = {}
    for line in head.decode("latin1", "replace").split("\r\n")[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            response_headers[k.strip().lower()] = v.strip()
    if response_headers.get("sec-websocket-accept") != expected:
        raw.close()
        raise RelayUnavailable("Hub 中继 WebSocket 握手校验失败")
    raw.settimeout(None)
    return _WSClient(raw, rest)


def relay_status(server_url: str, token: str, environment_id: str, *, timeout: float = 5.0) -> dict[str, Any]:
    url = str(server_url).rstrip("/") + "/relay/status?" + urllib.parse.urlencode(
        {"environment_id": environment_id}
    )
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            data = json.loads(body)
        except ValueError:
            data = {}
        if exc.code in (404, 409, 503):
            return {"available": False, "status": exc.code, **data}
        raise RelayUnavailable(f"Hub 中继状态查询失败 (HTTP {exc.code})", status=exc.code, body=body) from exc
    except (OSError, ValueError) as exc:
        return {"available": False, "message": f"Hub 中继未就绪: {exc}"}
    if not isinstance(data, dict):
        return {"available": False, "message": "Hub 中继状态格式非法"}
    return data


class SessionBridge:
    """Local loopback TCP endpoint forwarded to one Hub relay session."""

    def __init__(
        self,
        server_url: str,
        token: str,
        environment_id: str,
        *,
        runner_id: str | None = None,
    ) -> None:
        self.server_url = server_url
        self.token = token
        self.environment_id = environment_id
        self.runner_id = runner_id
        self.ws: _WSClient | None = None
        self.listener: socket.socket | None = None
        self.port = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._reader_thread: threading.Thread | None = None
        self._local_lock = threading.Lock()
        self._local: socket.socket | None = None
        self._pending = bytearray()

    def start(self) -> int:
        url = ws_url(self.server_url, "/relay/session", {
            "environment_id": self.environment_id,
            **({"runner_id": self.runner_id} if self.runner_id else {}),
        })
        try:
            self.ws = connect_ws(url, {"Authorization": f"Bearer {self.token}"}, timeout=10.0)
        except RelayUnavailable as exc:
            message = exc.body
            try:
                parsed = json.loads(exc.body)
                message = parsed.get("message") or parsed.get("error") or message
            except ValueError:
                pass
            raise RelayUnavailable(message or str(exc), status=exc.status, body=exc.body) from exc
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(4)
        self.listener.settimeout(0.5)
        self.port = int(self.listener.getsockname()[1])
        self._reader_thread = threading.Thread(target=self._reader, name="ssh-relay-reader", daemon=True)
        self._reader_thread.start()
        self._thread = threading.Thread(target=self._run, name="ssh-relay-session", daemon=True)
        self._thread.start()
        return self.port

    def _send_local(self, data: bytes) -> None:
        with self._local_lock:
            sock = self._local
            if sock is None:
                # The runner opens sshd as soon as the relay session exists;
                # its initial banner/KEX packets can arrive before the local
                # ssh client connects. Buffer them instead of dropping them.
                if len(self._pending) < 1024 * 1024:
                    self._pending.extend(data)
                return
            try:
                sock.sendall(data)
            except OSError:
                pass

    def _reader(self) -> None:
        assert self.ws is not None
        try:
            while not self._stop.is_set():
                msg = self.ws.recv_json()
                if msg is None:
                    break
                typ = msg.get("type")
                if typ == "data":
                    try:
                        raw = base64.b64decode(msg.get("data") or "", validate=True)
                    except Exception:
                        continue
                    self._send_local(raw)
                elif typ in ("close", "error"):
                    with self._local_lock:
                        local = self._local
                    if local is not None:
                        try:
                            local.shutdown(socket.SHUT_RDWR)
                        except OSError:
                            pass
                    break
        except Exception:
            pass
        finally:
            self._stop.set()
            with self._local_lock:
                local = self._local
            if local is not None:
                try:
                    local.close()
                except OSError:
                    pass

    def _run(self) -> None:
        assert self.listener is not None
        conn: socket.socket | None = None
        while not self._stop.is_set():
            try:
                conn, _ = self.listener.accept()
                break
            except socket.timeout:
                continue
            except OSError:
                return
        if conn is None:
            return
        with self._local_lock:
            self._local = conn
            initial = bytes(self._pending)
            self._pending.clear()
        try:
            conn.settimeout(0.5)
            if initial:
                conn.sendall(initial)
            while not self._stop.is_set():
                try:
                    chunk = conn.recv(16384)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                if self.ws is not None:
                    self.ws.send_json({"type": "data", "data": base64.b64encode(chunk).decode("ascii")})
        except OSError:
            pass
        finally:
            with self._local_lock:
                if self._local is conn:
                    self._local = None
            try:
                conn.close()
            except OSError:
                pass
            if self.ws is not None and not self._stop.is_set():
                try:
                    self.ws.send_json({"type": "close"})
                except Exception:
                    pass
            self._stop.set()

    def close(self) -> None:
        self._stop.set()
        if self.listener is not None:
            try:
                self.listener.close()
            except OSError:
                pass
        with self._local_lock:
            local = self._local
            self._local = None
            self._pending.clear()
        if local is not None:
            try:
                local.close()
            except OSError:
                pass
        if self.ws is not None:
            self.ws.close()
        for thread in (self._thread, self._reader_thread):
            if thread is not None and thread.is_alive() and thread is not threading.current_thread():
                thread.join(timeout=1.0)


class RelayTunnel:
    """Runner-side persistent outbound tunnel that opens local sshd sessions."""

    def __init__(
        self,
        server_url: str,
        token: str,
        device_id: str,
        *,
        local_host: str = "127.0.0.1",
        local_port: int = 22,
    ) -> None:
        self.server_url = server_url
        self.token = token
        self.device_id = device_id
        self.local_host = local_host
        self.local_port = local_port
        self.ws: _WSClient | None = None
        self._ws_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._sessions: dict[str, socket.socket] = {}
        self._sessions_lock = threading.Lock()
        self._connected = threading.Event()

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="runner-ssh-relay", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._close_ws()
        if self._thread is not None and self._thread.is_alive() and self._thread is not threading.current_thread():
            self._thread.join(timeout=2.0)

    def _send(self, obj: dict[str, Any]) -> None:
        with self._ws_lock:
            ws = self.ws
            if ws is None:
                return
            ws.send_json(obj)

    def _close_ws(self) -> None:
        with self._ws_lock:
            ws, self.ws = self.ws, None
        if ws is not None:
            ws.close()

    def _close_session(self, sid: str) -> None:
        with self._sessions_lock:
            sock = self._sessions.pop(sid, None)
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def _run(self) -> None:
        delay = 2.0
        url = ws_url(self.server_url, "/relay/tunnel")
        headers = {"Authorization": f"Bearer {self.token}", "X-Runner-Device-Id": self.device_id}
        while not self._stop.is_set():
            try:
                ws = connect_ws(url, headers, timeout=10.0)
            except Exception:
                self._stop.wait(delay)
                delay = min(15.0, delay * 1.5)
                continue
            with self._ws_lock:
                self.ws = ws
            # Detect half-open relay sockets (Nginx/upstream restarts) and keep
            # idle tunnels alive through proxies with periodic WebSocket pings.
            ws.set_timeout(25.0)
            ping_stop = threading.Event()

            def _ping_loop() -> None:
                while not ping_stop.wait(15.0):
                    try:
                        ws.send_ping()
                    except Exception:
                        return

            threading.Thread(target=_ping_loop, name="ssh-relay-ping", daemon=True).start()
            self._connected.set()
            delay = 2.0
            try:
                while not self._stop.is_set():
                    msg = ws.recv_json()
                    if msg is None:
                        break
                    typ = msg.get("type")
                    sid = str(msg.get("sid") or "")
                    if typ == "open" and sid:
                        self._open_session(sid)
                    elif typ == "data" and sid:
                        try:
                            raw = base64.b64decode(msg.get("data") or "", validate=True)
                        except Exception:
                            continue
                        with self._sessions_lock:
                            sock = self._sessions.get(sid)
                        if sock is not None:
                            try:
                                sock.sendall(raw)
                            except OSError:
                                self._close_session(sid)
                                self._send({"type": "close", "sid": sid})
                    elif typ in ("close", "error") and sid:
                        self._close_session(sid)
            except Exception:
                pass
            finally:
                ping_stop.set()
                self._close_ws()
                for sid in list(self._sessions):
                    self._close_session(sid)
            if not self._stop.is_set():
                self._stop.wait(delay)

    def _open_session(self, sid: str) -> None:
        try:
            sock = socket.create_connection((self.local_host, self.local_port), timeout=10.0)
        except OSError as exc:
            try:
                self._send({"type": "error", "sid": sid, "message": str(exc)})
            except Exception:
                pass
            return
        with self._sessions_lock:
            self._sessions[sid] = sock
        try:
            self._send({"type": "opened", "sid": sid})
        except Exception:
            self._close_session(sid)
            return
        threading.Thread(target=self._read_session, args=(sid, sock), daemon=True).start()

    def _read_session(self, sid: str, sock: socket.socket) -> None:
        try:
            while not self._stop.is_set():
                with self._sessions_lock:
                    if self._sessions.get(sid) is not sock:
                        break
                try:
                    chunk = sock.recv(16384)
                except OSError:
                    break
                if not chunk:
                    break
                try:
                    self._send({"type": "data", "sid": sid, "data": base64.b64encode(chunk).decode("ascii")})
                except Exception:
                    break
        finally:
            self._close_session(sid)
            try:
                self._send({"type": "close", "sid": sid})
            except Exception:
                pass
