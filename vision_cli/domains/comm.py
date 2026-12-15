"""Lightweight TCP & Win32 Serial communication self-test commands (no external dependencies)."""

from __future__ import annotations

import ctypes
import socket
import sys
import time
from ctypes import POINTER, Structure, byref, c_byte, c_uint32, c_uint16, c_uint8, c_void_p
from typing import Any

from ..config import RuntimeConfig
from ..envelope import CommandResult
from ..errors import RuntimeFailure, UsageError

_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_OPEN_EXISTING = 3
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_PURGE_RXCLEAR = 0x0008
_PURGE_TXCLEAR = 0x0004

_PARITY_MAP = {"N": 0, "O": 1, "E": 2, "M": 3, "S": 4}
_STOPBITS_MAP = {"1": 0, "1.5": 1, "2": 2}


class _DCB(Structure):
    _fields_ = [
        ("DCBlength", c_uint32),
        ("BaudRate", c_uint32),
        ("fFlags", c_uint32),
        ("wReserved", c_uint16),
        ("XonLim", c_uint16),
        ("XoffLim", c_uint16),
        ("ByteSize", c_uint8),
        ("Parity", c_uint8),
        ("StopBits", c_uint8),
        ("XonChar", c_byte),
        ("XoffChar", c_byte),
        ("ErrorChar", c_byte),
        ("EofChar", c_byte),
        ("EvtChar", c_byte),
        ("wReserved1", c_uint16),
    ]


class _COMMTIMEOUTS(Structure):
    _fields_ = [
        ("ReadIntervalTimeout", c_uint32),
        ("ReadTotalTimeoutMultiplier", c_uint32),
        ("ReadTotalTimeoutConstant", c_uint32),
        ("WriteTotalTimeoutMultiplier", c_uint32),
        ("WriteTotalTimeoutConstant", c_uint32),
    ]


def _encode_payload(payload: str, *, as_hex: bool) -> bytes:
    if as_hex:
        cleaned = payload.replace(" ", "").replace("-", "")
        try:
            return bytes.fromhex(cleaned)
        except ValueError as exc:
            raise UsageError(f"无效十六进制报文: {payload}") from exc
    return payload.encode("utf-8")


def _format_rx(raw: bytes) -> dict[str, Any]:
    return {
        "bytes": len(raw),
        "hex": raw.hex(" ").upper() if raw else "",
        "text": raw.decode("utf-8", errors="replace") if raw else "",
    }


def _win32_open_serial(
    port: str,
    *,
    baud: int = 9600,
    data_bits: int = 8,
    parity: str = "N",
    stop_bits: str = "1",
    timeout_s: float = 1.5,
) -> tuple[Any, int]:
    if sys.platform != "win32":
        raise RuntimeFailure("串口探测仅支持 Windows 平台")
    norm = port.strip().upper()
    if not norm.startswith("\\\\.\\"):
        dev_path = f"\\\\.\\{norm}"
    else:
        dev_path = norm

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.argtypes = [
        ctypes.c_wchar_p,
        c_uint32,
        c_uint32,
        c_void_p,
        c_uint32,
        c_uint32,
        c_void_p,
    ]
    k32.CreateFileW.restype = c_void_p

    handle = k32.CreateFileW(dev_path, _GENERIC_READ | _GENERIC_WRITE, 0, None, _OPEN_EXISTING, 0, None)
    if handle == _INVALID_HANDLE_VALUE or handle is None:
        err = ctypes.get_last_error()
        return None, err

    try:
        dcb = _DCB()
        dcb.DCBlength = ctypes.sizeof(_DCB)
        if not k32.GetCommState(c_void_p(handle), byref(dcb)):
            err = ctypes.get_last_error()
            k32.CloseHandle(c_void_p(handle))
            return None, err
        dcb.BaudRate = int(baud)
        dcb.ByteSize = int(data_bits)
        p_code = _PARITY_MAP.get(parity.upper())
        if p_code is None:
            k32.CloseHandle(c_void_p(handle))
            raise UsageError(f"不支持的校验位 {parity!r}（可选 N/E/O/M/S）")
        s_code = _STOPBITS_MAP.get(str(stop_bits))
        if s_code is None:
            k32.CloseHandle(c_void_p(handle))
            raise UsageError(f"不支持的停止位 {stop_bits!r}（可选 1/1.5/2）")
        dcb.Parity = p_code
        dcb.StopBits = s_code
        dcb.fFlags = (dcb.fFlags | 0x0001) & ~0x0002
        if p_code != 0:
            dcb.fFlags |= 0x0002
        if not k32.SetCommState(c_void_p(handle), byref(dcb)):
            err = ctypes.get_last_error()
            k32.CloseHandle(c_void_p(handle))
            return None, err

        ms = max(50, int(timeout_s * 1000))
        timeouts = _COMMTIMEOUTS(
            ReadIntervalTimeout=50,
            ReadTotalTimeoutMultiplier=10,
            ReadTotalTimeoutConstant=ms,
            WriteTotalTimeoutMultiplier=10,
            WriteTotalTimeoutConstant=ms,
        )
        k32.SetCommTimeouts(c_void_p(handle), byref(timeouts))
        k32.PurgeComm(c_void_p(handle), _PURGE_RXCLEAR | _PURGE_TXCLEAR)
        return handle, 0
    except Exception:
        k32.CloseHandle(c_void_p(handle))
        raise


def _enum_registry_com_ports() -> list[dict[str, str]]:
    if sys.platform != "win32":
        return []
    import winreg

    out: list[dict[str, str]] = []
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DEVICEMAP\SERIALCOMM") as key:
            idx = 0
            while True:
                try:
                    dev_name, port_name, _ = winreg.EnumValue(key, idx)
                    out.append({"device": str(dev_name), "port": str(port_name)})
                    idx += 1
                except OSError:
                    break
    except OSError:
        return []
    return sorted(out, key=lambda r: (len(r["port"]), r["port"]))


def _native_call_bytes(cfg: RuntimeConfig, component: str, command_id: int, payload: bytes | None = None):
    """Run a native component command with a raw GBK/binary payload via a temp file."""
    import tempfile
    from pathlib import Path

    from .. import native_client as nc

    if payload is None:
        result = nc.component_command(cfg, component, command_id)
    else:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "input.bin"
            path.write_bytes(payload)
            result = nc.component_command(cfg, component, command_id, input_file=path)
    return result["output"]


def _split_gbk_list(raw: bytes) -> list[str]:
    from ..native_client import _gbk_decode  # local helper

    text = _gbk_decode(raw)
    return [item for item in text.split(";") if item]


def _require_host(cfg: RuntimeConfig) -> str:
    from .. import host_client as hc
    from .. import native_client as nc

    base = hc.discover_base(cfg.exe_path)
    if not nc.is_native_url(base):
        raise RuntimeFailure("该命令需要运行中的 native 18066 宿主")
    return nc.parse_native_host(base)


def comm_platform_list(cfg: RuntimeConfig, component: str) -> CommandResult:
    """List platform (PLC/comm) component names via PCP_GETCOMLIST (302)."""
    host = _require_host(cfg)
    from .. import native_client as nc

    result = nc.component_command(cfg, component, 302, host=host)
    names = _split_gbk_list(result["output"])
    return CommandResult(
        data={"component": component, "command_id": 302, "names": names,
              "output_size": result["output_size"], "transport": "native_live"},
        text="\n".join(names) or "(空)",
    )


def comm_platform_attrs(cfg: RuntimeConfig, component: str, platform: str) -> CommandResult:
    """List a selected platform's attributes via PCP_GETATTRLIST (303)."""
    host = _require_host(cfg)
    from .. import native_client as nc

    selected = platform.encode("gbk")
    if len(selected) >= 256:
        raise UsageError("platform 名称过长（最大 255 字节）")
    payload = selected + b"\x00" * (256 - len(selected))
    raw = _native_call_bytes(cfg, component, 303, payload)
    names = _split_gbk_list(raw)
    return CommandResult(
        data={"component": component, "platform": platform, "command_id": 303,
              "attributes": names, "output_size": len(raw), "transport": "native_live"},
        text="\n".join(names) or "(空)",
    )


def _with_temp_payload(payload: bytes, callback):
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "payload.bin"
        path.write_bytes(payload)
        return callback(path)


def comm_image_device_status(cfg: RuntimeConfig, component: str) -> CommandResult:
    """Read CHECKIMGDEVICESTATUS (201); first returned byte 1 means running."""
    host = _require_host(cfg)
    from .. import native_client as nc

    raw = _native_call_bytes(cfg, component, 201, component.encode("gbk"))
    running = bool(raw and raw[0] == 1)
    return CommandResult(
        data={"component": component, "command_id": 201, "running": running,
              "raw_size": len(raw), "transport": "native_live"},
        text=f"{component}: {'running' if running else 'stopped'}",
    )


def comm_xml_data(cfg: RuntimeConfig, component: str) -> CommandResult:
    """Read an IO component's XML description via IOD_GETXMLDATA (300)."""
    host = _require_host(cfg)
    from .. import native_client as nc

    result = nc.component_command(cfg, component, 300, host=host)
    from ..native_client import _gbk_decode

    xml = _gbk_decode(result["output"])
    return CommandResult(
        data={"component": component, "command_id": 300, "xml": xml,
              "xml_size": len(xml.encode("utf-8")), "transport": "native_live"},
        text=xml,
    )


def comm_xml_set(
    cfg: RuntimeConfig,
    component: str,
    *,
    xml_text: str | None = None,
    xml_file: str | None = None,
    apply: bool = False,
) -> CommandResult:
    """Preview/apply IOD_SETXMLDATA (301). Writes require ``--apply`` and readback."""
    host = _require_host(cfg)
    from .. import native_client as nc

    if bool(xml_text) == bool(xml_file):
        raise UsageError("需要且只能提供 --xml-text 或 --xml-file 之一")
    if xml_file:
        from pathlib import Path

        src = Path(xml_file)
        if not src.is_file():
            raise UsageError(f"XML 文件不存在: {xml_file}")
        xml_text = src.read_text(encoding="utf-8-sig")
    assert xml_text is not None
    payload = xml_text.encode("gbk")
    preview = {
        "component": component,
        "command_id": 301,
        "bytes": len(payload),
        "xml": xml_text,
        "applied": False,
        "effect_tier": "previewed",
    }
    if not apply:
        return CommandResult(data=preview, text=f"预览写入 IO XML: {component} ({len(payload)} bytes)")
    before = nc.component_command(cfg, component, 300, host=host)
    _with_temp_payload(
        payload + b"\x00",
        lambda path: nc.component_command(cfg, component, 301, input_file=path, host=host),
    )
    after = nc.component_command(cfg, component, 300, host=host)
    from ..native_client import _gbk_decode

    if _gbk_decode(after["output"]) != xml_text:
        raise RuntimeFailure(
            "IOD_SETXMLDATA 后读回 XML 与写入内容不一致",
            details={"component": component, "before": _gbk_decode(before["output"]),
                     "readback": _gbk_decode(after["output"])},
        )
    return CommandResult(
        data={**preview, "applied": True, "effect_tier": "applied_to_host_runtime",
              "readback_xml": _gbk_decode(after["output"]), "transport": "native_live"},
        text=f"已写入 IO XML: {component} ({len(payload)} bytes)",
    )


def serial_list(cfg: RuntimeConfig) -> CommandResult:
    ports = _enum_registry_com_ports()
    k32 = ctypes.WinDLL("kernel32", use_last_error=True) if sys.platform == "win32" else None
    rows: list[dict[str, Any]] = []
    for item in ports:
        row: dict[str, Any] = dict(item)
        handle, err = _win32_open_serial(item["port"], timeout_s=0.2)
        if handle is not None and k32 is not None:
            k32.CloseHandle(c_void_p(handle))
            row["status"] = "available"
            row["win32_error"] = 0
        else:
            row["status"] = "busy_or_locked" if err in (5, 32, 170) else "error"
            row["win32_error"] = err
        rows.append(row)
    lines = [f"{r['port']:8s} {r['status']:15s} ({r['device']})" for r in rows]
    return CommandResult(data={"count": len(rows), "ports": rows}, text="\n".join(lines) or "(未发现串口设备)")


def serial_test(
    cfg: RuntimeConfig,
    port: str,
    *,
    baud: int = 9600,
    data_bits: int = 8,
    parity: str = "N",
    stop_bits: str = "1",
    send: str | None = None,
    as_hex: bool = False,
    timeout: float = 1.5,
    expect: str | None = None,
    recv_bytes: int = 1024,
) -> CommandResult:
    handle, err = _win32_open_serial(
        port, baud=baud, data_bits=data_bits, parity=parity, stop_bits=stop_bits, timeout_s=timeout
    )
    if handle is None:
        hint = "（端口正被其他程序占用）" if err in (5, 32, 170) else ""
        raise RuntimeFailure(f"打开串口 {port} 失败 (WinError {err}){hint}")

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    tx_bytes = _encode_payload(send, as_hex=as_hex) if send is not None else b""
    rx_bytes = b""
    try:
        if tx_bytes:
            written = c_uint32(0)
            tx_buf = (ctypes.c_ubyte * len(tx_bytes)).from_buffer_copy(tx_bytes)
            if not k32.WriteFile(c_void_p(handle), tx_buf, len(tx_bytes), byref(written), None):
                raise RuntimeFailure(f"串口 {port} 写入失败 (WinError {ctypes.get_last_error()})")
            rx_buf = (ctypes.c_ubyte * max(1, recv_bytes))()
            read_cnt = c_uint32(0)
            if k32.ReadFile(c_void_p(handle), rx_buf, len(rx_buf), byref(read_cnt), None) and read_cnt.value > 0:
                rx_bytes = bytes(rx_buf[: read_cnt.value])
    finally:
        k32.CloseHandle(c_void_p(handle))

    rx_info = _format_rx(rx_bytes)
    echo_matched = bool(tx_bytes) and rx_bytes == tx_bytes
    expect_matched = None
    ok = True
    error_msg: str | None = None
    if tx_bytes and not rx_bytes:
        ok = False
        error_msg = f"串口 {port} 已发送 {len(tx_bytes)} 字节，但 {timeout}s 内未收到任何回包"
    if expect is not None:
        exp_bytes = _encode_payload(expect, as_hex=as_hex)
        expect_matched = exp_bytes in rx_bytes
        if not expect_matched:
            ok = False
            error_msg = f"串口 {port} 回包未包含预期内容 {expect!r}"

    data = {
        "port": port.upper(),
        "opened": True,
        "baud": baud,
        "format": f"{data_bits}{parity.upper()}{stop_bits}",
        "sent": _format_rx(tx_bytes) if tx_bytes else None,
        "received": rx_info if tx_bytes else None,
        "echo_matched": echo_matched if tx_bytes else None,
        "expect_matched": expect_matched,
    }
    return CommandResult(
        data=data,
        text=f"serial {port.upper()} ({baud} {data_bits}{parity.upper()}{stop_bits}): ok={ok}",
        returncode=0 if ok else 1,
        phase="ok" if ok else "runtime",
        error=error_msg,
    )


def tcp_test(
    cfg: RuntimeConfig,
    host: str,
    port: int,
    *,
    send: str | None = None,
    as_hex: bool = False,
    timeout: float = 2.0,
    recv_bytes: int = 4096,
    expect: str | None = None,
) -> CommandResult:
    if not (1 <= int(port) <= 65535):
        raise UsageError(f"无效端口号: {port}")
    tx_bytes = _encode_payload(send, as_hex=as_hex) if send is not None else b""

    t0 = time.monotonic()
    try:
        sock = socket.create_connection((host.strip(), int(port)), timeout=timeout)
    except OSError as exc:
        raise RuntimeFailure(f"TCP 连接 {host}:{port} 失败: {exc}") from exc

    rtt_ms = round((time.monotonic() - t0) * 1000.0, 2)
    rx_bytes = b""
    try:
        local_addr = sock.getsockname()
        remote_addr = sock.getpeername()
        sock.settimeout(timeout)
        if tx_bytes:
            sock.sendall(tx_bytes)
            try:
                rx_bytes = sock.recv(max(1, recv_bytes))
            except socket.timeout:
                rx_bytes = b""
    finally:
        sock.close()

    rx_info = _format_rx(rx_bytes)
    echo_matched = bool(tx_bytes) and rx_bytes == tx_bytes
    expect_matched = None
    ok = True
    error_msg: str | None = None
    if tx_bytes and not rx_bytes:
        ok = False
        error_msg = f"TCP 已连接并发送 {len(tx_bytes)} 字节到 {host}:{port}，但 {timeout}s 内无回包"
    if expect is not None:
        exp_bytes = _encode_payload(expect, as_hex=as_hex)
        expect_matched = exp_bytes in rx_bytes
        if not expect_matched:
            ok = False
            error_msg = f"TCP 回包未包含预期内容 {expect!r}"

    data = {
        "host": host.strip(),
        "port": int(port),
        "connected": True,
        "rtt_ms": rtt_ms,
        "local": f"{local_addr[0]}:{local_addr[1]}",
        "remote": f"{remote_addr[0]}:{remote_addr[1]}",
        "sent": _format_rx(tx_bytes) if tx_bytes else None,
        "received": rx_info if tx_bytes else None,
        "echo_matched": echo_matched if tx_bytes else None,
        "expect_matched": expect_matched,
    }
    return CommandResult(
        data=data,
        text=f"tcp {host}:{port} connected rtt={rtt_ms}ms ok={ok}",
        returncode=0 if ok else 1,
        phase="ok" if ok else "runtime",
        error=error_msg,
    )


def tcp_listen(
    cfg: RuntimeConfig,
    port: int,
    *,
    host: str = "0.0.0.0",
    timeout: float = 15.0,
    reply: str | None = None,
    as_hex: bool = False,
    count: int = 1,
    recv_bytes: int = 4096,
) -> CommandResult:
    if not (1 <= int(port) <= 65535):
        raise UsageError(f"无效端口号: {port}")
    reply_bytes = _encode_payload(reply, as_hex=as_hex) if reply is not None else b""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        srv.bind((host, int(port)))
        srv.listen(max(1, count))
    except OSError as exc:
        srv.close()
        raise RuntimeFailure(f"监听 {host}:{port} 失败（端口可能被占用）: {exc}") from exc

    events: list[dict[str, Any]] = []
    deadline = time.monotonic() + timeout
    try:
        while len(events) < count:
            remain = deadline - time.monotonic()
            if remain <= 0:
                break
            srv.settimeout(remain)
            try:
                conn, addr = srv.accept()
            except socket.timeout:
                break
            with conn:
                conn.settimeout(min(2.0, max(0.2, deadline - time.monotonic())))
                try:
                    rx = conn.recv(max(1, recv_bytes))
                except socket.timeout:
                    rx = b""
                if reply_bytes:
                    conn.sendall(reply_bytes)
                events.append({
                    "peer": f"{addr[0]}:{addr[1]}",
                    "received": _format_rx(rx),
                    "replied": _format_rx(reply_bytes) if reply_bytes else None,
                })
    finally:
        srv.close()

    ok = len(events) >= count
    return CommandResult(
        data={"host": host, "port": int(port), "expected": count, "accepted": len(events), "connections": events},
        text=f"tcp listen {host}:{port}: accepted {len(events)}/{count}",
        returncode=0 if ok else 1,
        phase="ok" if ok else "timeout",
        error=None if ok else f"{timeout}s 内仅收到 {len(events)}/{count} 次外部连接",
    )
