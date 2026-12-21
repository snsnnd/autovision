"""Send the vendor exit command only to a dedicated Windows console."""

import ctypes
import sys
from ctypes import wintypes as wt


class KeyRecord(ctypes.Structure):
    _fields_ = [
        ("event", wt.WORD), ("down", wt.BOOL), ("repeat", wt.WORD),
        ("key", wt.WORD), ("scan", wt.WORD), ("char", wt.WCHAR), ("state", wt.DWORD),
    ]


def send_exit(pid: int) -> bool:
    kernel = ctypes.WinDLL("kernel32")
    if not kernel.AttachConsole(pid):
        return False
    processes = (wt.DWORD * 2)()
    if kernel.GetConsoleProcessList(processes, 2) != 2 or set(processes) != {pid, kernel.GetCurrentProcessId()}:
        return False
    kernel.CreateFileW.restype = wt.HANDLE
    handle = kernel.CreateFileW("CONIN$", 0xC0000000, 3, None, 3, 0, None)
    if handle == wt.HANDLE(-1).value:
        return False
    records = [
        KeyRecord(1, down, 1, ord(ch.upper()), 0, ch, 0)
        for ch in "exit\r" for down in (True, False)
    ]
    written = wt.DWORD()
    return bool(kernel.WriteConsoleInputW(
        wt.HANDLE(handle), (KeyRecord * len(records))(*records), len(records), ctypes.byref(written)
    )) and written.value == len(records)


if __name__ == "__main__":
    sys.exit(0 if send_exit(int(sys.argv[1])) else 1)
