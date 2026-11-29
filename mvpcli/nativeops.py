# -*- coding: utf-8 -*-
"""实验性 Native MVP 只读探针。

这里只实现受控的初始化、清理、模式读取和组件树消息头探针。所有更复杂的接口都暂不暴露，避免把未知 MSG_HEAD/PROC_IMAGE_RESULT 布局或共享缓冲区生命周期误封装成生产能力。Native 调用放在子进程中，避免错误 ABI 或 DLL 内部访问异常直接破坏 CLI 主进程。
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from . import backendops, errors


_WORKER = r'''
import ctypes
import json
import sys

path, symbol = sys.argv[1:3]
try:
    library = ctypes.WinDLL(path)
    function = getattr(library, symbol)
    function.argtypes = []
    function.restype = ctypes.c_bool
    value = bool(function())
    print(json.dumps({"ok": True, "value": value}))
except BaseException as exc:
    print(json.dumps({"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}))
    raise
'''


_INITIAL_WORKER = r'''
import ctypes
import hashlib
import json
import struct
import sys

path, initial_symbol, clear_symbol, mode, address = sys.argv[1:6]
flag_symbol = sys.argv[6] if len(sys.argv) > 6 else ""
tree_symbol = sys.argv[7] if len(sys.argv) > 7 else ""
set_attr_symbol = sys.argv[8] if len(sys.argv) > 8 else ""
project_path = sys.argv[9] if len(sys.argv) > 9 else ""
licence_symbol = sys.argv[10] if len(sys.argv) > 10 else ""
licence_path = sys.argv[11] if len(sys.argv) > 11 else ""
local = mode == "local"
server = b"local" if local else address.encode("gbk")
accepted = False
cleared = False
flag_checked = False
flag_value = None
tree_checked = False
tree = None
project_set = False
project_value = None
licence_checked = False
licence_value = None
try:
    library = ctypes.WinDLL(path)
    initial = getattr(library, initial_symbol)
    clear = getattr(library, clear_symbol)
    initial.argtypes = [ctypes.c_bool, ctypes.c_char_p, ctypes.c_bool]
    initial.restype = ctypes.c_bool
    clear.argtypes = []
    clear.restype = None
    accepted = bool(initial(local, server, False))
    try:
        if accepted and licence_symbol:
            licence = getattr(library, licence_symbol)
            licence.argtypes = [ctypes.c_char_p, ctypes.c_void_p]
            licence.restype = ctypes.c_bool
            licence_value = bool(licence(licence_path.encode("gbk") if licence_path else None, None))
            licence_checked = True
        if accepted and project_path and set_attr_symbol:
            setter = getattr(library, set_attr_symbol)
            setter.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p]
            setter.restype = ctypes.c_bool
            project_value = project_path
            project_set = bool(setter("组件管理器".encode("gbk"),
                                      "当前工程名称".encode("gbk"),
                                      project_path.encode("gbk")))
        if accepted and flag_symbol:
            flag = getattr(library, flag_symbol)
            flag.argtypes = []
            flag.restype = ctypes.c_bool
            flag_value = bool(flag())
            flag_checked = True
        if accepted and tree_symbol:
            tree_function = getattr(library, tree_symbol)
            tree_function.argtypes = []
            tree_function.restype = ctypes.c_void_p
            pointer = tree_function()
            tree_checked = True
            if pointer:
                head = ctypes.string_at(pointer, 12)
                msg_len, msg_code, segment_count, value = struct.unpack("<IHHI", head)
                if msg_len < 12 or msg_len > 64 * 1024 * 1024:
                    raise ValueError("MSG_HEAD.MsgLen 超出安全范围: %s" % msg_len)
                copied = ctypes.string_at(pointer, msg_len)
                tree = {"msg_len": msg_len, "msg_code": msg_code,
                        "data_seg_num": segment_count, "i_val": value,
                        "sha256": hashlib.sha256(copied).hexdigest()}
            else:
                tree = {"pointer_null": True}
    finally:
        if accepted:
            clear()
            cleared = True
    print(json.dumps({"ok": True, "accepted": accepted, "cleared": cleared,
                      "licence_checked": licence_checked, "licence": licence_value,
                      "project_set": project_set, "project": project_value,
                      "flag_checked": flag_checked, "flag_value": flag_value,
                      "tree_checked": tree_checked, "tree": tree}))
except BaseException as exc:
    print(json.dumps({"ok": False, "accepted": accepted, "cleared": cleared,
                      "licence_checked": licence_checked, "licence": licence_value,
                      "project_set": project_set, "project": project_value,
                      "flag_checked": flag_checked, "flag_value": flag_value,
                      "tree_checked": tree_checked, "tree": tree,
                      "error": "%s: %s" % (type(exc).__name__, exc)}))
    raise
'''


def _manifest_item(data: dict[str, Any], name: str) -> dict[str, Any]:
    for item in data.get("primary_native_sdk") or []:
        if isinstance(item, dict) and item.get("name") == name:
            return item
    raise errors.RuntimeFailure("接口清单中没有 %s" % name)


def _target_dll(data: dict[str, Any], dll: str | None,
                interface: str = "MVP_GetLocalFlag") -> tuple[str, Path]:
    item = _manifest_item(data, interface)
    name = dll or str(item.get("dll") or "MVP_BaseLib.dll")
    target = next((path for path in backendops._dll_candidates(name) if path.is_file()), None)
    if target is None:
        raise errors.RuntimeFailure("找不到 Native DLL: %s" % name)
    return name, target


def _symbol_candidates(item: dict[str, Any]) -> list[str]:
    return [str(entry["name"]) for entry in item.get("export_matches", [])
            if isinstance(entry, dict) and entry.get("name")]


def _run_isolated(target: Path, symbol: str) -> dict[str, Any]:
    """在独立 Python 进程中加载并调用一个已静态匹配的导出。"""
    try:
        completed = subprocess.run(
            [sys.executable, "-c", _WORKER, str(target), symbol],
            cwd=str(backendops.paths.CLI_DIR),
            capture_output=True,
            text=True,
            timeout=10.0,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise errors.RuntimeFailure("Native 隔离探针启动失败: %s" % exc) from exc
    stdout = (completed.stdout or "").strip()
    try:
        payload = json.loads(stdout.splitlines()[-1]) if stdout else {}
    except (ValueError, IndexError) as exc:
        raise errors.RuntimeFailure(
            "Native 隔离探针返回非 JSON（退出码 %s）: %s" %
            (completed.returncode, stdout or completed.stderr or "")) from exc
    if completed.returncode != 0 or not payload.get("ok"):
        detail = payload.get("error") or completed.stderr or stdout
        raise errors.RuntimeFailure(
            "Native MVP_GetLocalFlag 调用失败（隔离进程退出码 %s）: %s" %
            (completed.returncode, detail))
    return payload


def _run_initial_isolated(target: Path, initial_symbol: str,
                          clear_symbol: str, local: bool,
                          server: str | None,
                          flag_symbol: str | None = None,
                          tree_symbol: str | None = None,
                          set_attr_symbol: str | None = None,
                          project: str | None = None,
                          licence_symbol: str | None = None,
                          licence_path: str | None = None) -> dict[str, Any]:
    """在独立进程中尝试初始化并在成功后清理 MVP 会话。"""
    address = "local" if local else (server or "")
    argv = [sys.executable, "-c", _INITIAL_WORKER, str(target),
            initial_symbol, clear_symbol, "local" if local else "server", address,
            flag_symbol or "", tree_symbol or "", set_attr_symbol or "", project or "",
            licence_symbol or "", licence_path or ""]
    try:
        completed = subprocess.run(
            argv,
            cwd=str(backendops.paths.CLI_DIR),
            capture_output=True,
            text=True,
            timeout=20.0,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise errors.RuntimeFailure("Native 初始化探针启动失败: %s" % exc) from exc
    stdout = (completed.stdout or "").strip()
    try:
        payload = json.loads(stdout.splitlines()[-1]) if stdout else {}
    except (ValueError, IndexError) as exc:
        raise errors.RuntimeFailure(
            "Native 初始化探针返回非 JSON（退出码 %s）: %s" %
            (completed.returncode, stdout or completed.stderr or "")) from exc
    if completed.returncode != 0 or not payload.get("ok"):
        detail = payload.get("error") or completed.stderr or stdout
        raise errors.RuntimeFailure(
            "Native MVP_Initial 调用失败（隔离进程退出码 %s）: %s" %
            (completed.returncode, detail))
    return payload


def _resolve_export(data: dict[str, Any], name: str, exports: set[str]) -> str:
    item = _manifest_item(data, name)
    resolved = next((candidate for candidate in _symbol_candidates(item)
                     if candidate in exports), None)
    if resolved is None:
        raise errors.RuntimeFailure("Native DLL 中找不到 %s 的修饰导出" % name)
    return resolved


def initial(as_json: bool = False, file: str | None = None,
            dll: str | None = None, call: bool = False,
            local: bool = False, server: str | None = None,
            check_local_flag: bool = False, check_tree: bool = False,
            project: str | None = None, licence_path: str | None = None) -> int:
    """显式尝试 MVP_Initial，并在成功后调用 MVP_Clear。"""
    path, data = backendops._load(file)
    if not call:
        payload = {
            "ok": False,
            "call_performed": False,
            "interface": "MVP_Initial",
            "message": "这是实验性 Native 初始化；必须显式增加 --call。",
        }
        if as_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(payload["message"])
        return 2
    if local == bool(server):
        raise errors.RuntimeFailure("Native 初始化必须明确选择 --local 或 --server <地址>")

    dll_name, target = _target_dll(data, dll, "MVP_Initial")
    try:
        exports = backendops._pe_exports(target)
    except (OSError, ValueError) as exc:
        raise errors.RuntimeFailure("无法读取 Native DLL 导出表: %s" % exc) from exc
    initial_symbol = _resolve_export(data, "MVP_Initial", exports)
    clear_symbol = _resolve_export(data, "MVP_Clear", exports)
    flag_symbol = _resolve_export(data, "MVP_GetLocalFlag", exports) if check_local_flag else None
    tree_symbol = _resolve_export(data, "MVP_GetComponentTree", exports) if check_tree else None
    set_attr_symbol = _resolve_export(data, "MVP_SetAttributeVal", exports) if project else None
    licence_symbol = _resolve_export(data, "MVP_InitialLicence", exports) if licence_path else None
    result = _run_initial_isolated(target, initial_symbol, clear_symbol, local, server,
                                   flag_symbol, tree_symbol, set_attr_symbol, project,
                                   licence_symbol, licence_path)
    accepted = bool(result.get("accepted"))
    cleared = bool(result.get("cleared"))
    licence_checked = bool(result.get("licence_checked"))
    licence_ok = (not licence_checked) or bool(result.get("licence"))
    probe_ok = accepted and cleared and licence_ok
    payload = {
        "ok": probe_ok,
        "call_performed": True,
        "isolated_process": True,
        "interface": "MVP_Initial",
        "clear_interface": "MVP_Clear",
        "mode": "local" if local else "server",
        "server": None if local else server,
        "dll": dll_name,
        "path": str(target),
        "resolved_exports": {"initial": initial_symbol, "clear": clear_symbol},
        "accepted": bool(result.get("accepted")),
        "cleared": bool(result.get("cleared")),
        "local_flag_checked": bool(result.get("flag_checked")),
        "local_flag": result.get("flag_value"),
        "component_tree_checked": bool(result.get("tree_checked")),
        "component_tree": result.get("tree"),
        "project_set": bool(result.get("project_set")),
        "project": result.get("project"),
        "project_loaded": False,
        "project_load_method": "MVPlatform.OpenDocumentFile 未在隔离 Native 会话中执行",
        "licence_checked": bool(result.get("licence_checked")),
        "licence": result.get("licence"),
        "runtime_execution_verified_in_manifest": bool(data.get("runtime_execution_verified")),
        "warning": "仅验证初始化接受/清理，不代表工程已由 MVPlatform OpenDocumentFile 加载、许可证、组件树或业务链路已通过。",
    }
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print("MVP_Initial accepted=%s, MVP_Clear called=%s" %
              (payload["accepted"], payload["cleared"]))
        if project:
            print("工程名称属性写入=%s, 工程已加载=%s（%s）" %
                  (payload["project_set"], payload["project_loaded"],
                   payload["project_load_method"]))
        if licence_path:
            print("MVP_InitialLicence checked=%s, accepted=%s" %
                  (payload["licence_checked"], payload["licence"]))
        print(payload["warning"])
    return 0 if probe_ok else 5


def local_flag(as_json: bool = False, file: str | None = None,
               dll: str | None = None, call: bool = False) -> int:
    """显式调用 MVP_GetLocalFlag；不初始化、不加载工程、不写盘。"""
    path, data = backendops._load(file)
    if not call:
        payload = {
            "ok": False,
            "call_performed": False,
            "interface": "MVP_GetLocalFlag",
            "message": "这是实验性 Native 调用；必须显式增加 --call。",
        }
        if as_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(payload["message"])
        return 2

    dll_name, target = _target_dll(data, dll)
    item = _manifest_item(data, "MVP_GetLocalFlag")
    candidates = _symbol_candidates(item)
    try:
        exports = backendops._pe_exports(target)
    except (OSError, ValueError) as exc:
        raise errors.RuntimeFailure("无法读取 Native DLL 导出表: %s" % exc) from exc
    resolved = next((candidate for candidate in candidates if candidate in exports), None)
    if resolved is None:
        raise errors.RuntimeFailure("Native DLL 中找不到 MVP_GetLocalFlag 的修饰导出")
    result = _run_isolated(target, resolved)

    payload = {
        "ok": True,
        "call_performed": True,
        "isolated_process": True,
        "initialized": False,
        "project_loaded": False,
        "interface": "MVP_GetLocalFlag",
        "dll": dll_name,
        "path": str(target),
        "resolved_export": resolved,
        "value": bool(result["value"]),
        "runtime_execution_verified_in_manifest": bool(data.get("runtime_execution_verified")),
        "warning": "仅验证一个无参 bool 导出调用；不代表 MVP 初始化、工程加载或其他 ABI 已通过。",
    }
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print("MVP_GetLocalFlag 调用成功: %s" % payload["value"])
        print("导出: %s（隔离进程）" % resolved)
        print(payload["warning"])
    return 0
