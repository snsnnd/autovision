# -*- coding: utf-8 -*-
"""MVP 原生接口清单与 CLI 覆盖报告。

该模块不调用 DLL，也不把静态导出表伪装成运行时成功。它把
``MVP_Backend_Interfaces.json`` 中已经确认的接口，与当前 VisionCLI
实际暴露的能力做可机器读取的对照，供 agent 在选择命令前识别缺口。
"""
from __future__ import annotations

import json
import struct
import sys
from pathlib import Path
from typing import Any

from . import paths

_DEFAULT_MANIFEST = paths.CLI_DIR / "MVP_Backend_Interfaces.json"

# status 只描述当前 CLI 的封装程度，不描述 DLL 本身是否存在。
_NATIVE_COVERAGE: dict[str, tuple[str, str, str]] = {
    "MVP_GetLocalFlag": ("not_exposed", "", "缺少原生 SDK 会话探针"),
    "MVP_Initial": ("not_exposed", "", "CLI 未建立原生 SDK 会话"),
    "MVP_Clear": ("not_exposed", "", "CLI 未建立原生 SDK 会话"),
    "MVP_RegiseterEventCallback": ("not_exposed", "", "没有通用事件订阅命令"),
    "MVP_InitialLicence": ("not_exposed", "", "许可证初始化未封装"),
    "MVP_GetComponentTree": ("partial", "mvp attr components / mvp cat live", "当前只读 WebApi 实例名，不解析原生消息树"),
    "MVP_GetComponentAttrInfo": ("partial", "mvp attr info / mvp cat live", "属性名、值、类型、范围来自 WebApi"),
    "MVP_GetComponentSlotInfo": ("partial", "mvp comp info", "当前 comp info 读工程 XML，未读原生运行时槽位"),
    "MVP_GetProcImageResult": ("partial", "mvp snap / mvp attr image", "可取图和属性，未输出原生显示结果结构"),
    "MVP_SetAttributeVal": ("partial", "mvp attr set / mvp comp set", "运行时写入走 WebApi，工程写入走 XML 安全层"),
    "MVP_SetAttributeLink": ("partial", "mvp link set", "当前主要修改工程 LinkAttr，未封装原生会话"),
    "MVP_ModifyStrList": ("partial", "mvp tool add/del/move", "当前按工程列表编辑，未调用原生列表命令"),
    "MVP_GetAttrInfo": ("partial", "mvp attr info", "WebApi 返回字段少于原生元数据结构"),
    "MVP_GetAttrVal": ("partial", "mvp attr get", "当前是 WebApi 值读取"),
    "MVP_GetAttrRealVal": ("partial", "mvp attr get", "未区分原生 Val 与 RealVal 语义"),
    "MVP_GetAttributeLink": ("partial", "mvp link list/check", "当前主要扫描工程 LinkAttr"),
    "MVP_AddNewComponent": ("partial", "mvp comp add", "当前是安全 XML 工程编辑，不是运行时 AddNewComponent"),
    "MVP_DelComponent": ("partial", "mvp comp del", "当前是安全 XML 工程编辑，不是运行时 DelComponent"),
    "MVP_GetInspectorByImageObj": ("not_exposed", "", "未封装图像对象到检测器的原生查询"),
    "MVP_ComponentCommand": ("partial", "mvp attr cmd", "仅有 WebApi 通用命令通道，未提供二进制 SDK 命令封装"),
    "MVP_QryComponentByLibName": ("partial", "mvp cat list / mvp resources", "当前为静态工程和 DLL 扫描"),
    "MVP_RegistEvent": ("not_exposed", "", "窗口事件句柄不能由当前 CLI 直接托管"),
    "MVP_UnRegistEvent": ("not_exposed", "", "窗口事件句柄不能由当前 CLI 直接托管"),
    "MVP_RegistInfoWnd": ("not_exposed", "", "需要原生 HWND"),
    "MVP_RegistWorkInfoCallBack": ("partial", "mvp log / mvp monitor", "当前从日志和状态观察，不接原生回调"),
    "UI_Printf": ("not_exposed", "", "CLI 不托管原生 UI 输出回调"),
    "UI_PrintLines": ("not_exposed", "", "CLI 不托管原生 UI 输出回调"),
}

_SUBCOMMAND_COVERAGE: dict[int, tuple[str, str, str]] = {
    100: ("not_exposed", "", "属性元数据修改结构未封装"),
    101: ("not_exposed", "", "内存/模板写入需要二进制结构和所有权验证"),
    102: ("not_exposed", "", "内存/模板读取需要二进制结构和所有权验证"),
    200: ("not_exposed", "", "组件库列表未通过原生命令读取"),
    201: ("not_exposed", "", "图像设备状态查询未封装"),
    202: ("not_exposed", "", "牌号列表未封装"),
    203: ("not_exposed", "", "删除牌号未封装，且原资料指出旧脚本编号有误风险"),
    204: ("not_exposed", "", "内核文件列表未封装"),
    205: ("partial", "mvp attr image", "当前通过 WebApi 取图，不是原生 ATTR_IMAGE_DATA"),
    206: ("not_exposed", "", "内核文件读取未封装"),
    207: ("not_exposed", "", "内核文件写入未封装，不能与普通文件 API 混淆"),
    208: ("not_exposed", "", "内核文件删除未封装"),
    209: ("not_exposed", "", "应用/工程/牌号路径查询未封装"),
    210: ("partial", "mvp comp set --pairs", "当前批量写 XML/WebApi，未确认原生命令原子性"),
    300: ("not_exposed", "", "IO/通讯规则原生 XML 读取未封装"),
    301: ("not_exposed", "", "IO/通讯规则原生 XML 写入未封装"),
    302: ("not_exposed", "", "PCP 组件动态列表未封装"),
    303: ("not_exposed", "", "PCP 属性动态列表未封装"),
    304: ("partial", "mvp snap / mvp attr image", "当前不保证原生检测器当前图像语义"),
    305: ("partial", "mvp snap / mvp attr image", "当前不保证原生算法输出图像语义"),
    400: ("not_exposed", "", "只有头文件枚举，没有足够生产调用证据"),
    401: ("not_exposed", "", "生产调用长度存在疑点，必须先做 ABI 验证"),
}


def _load(path: str | Path | None) -> tuple[Path, dict[str, Any]]:
    target = Path(path) if path else _DEFAULT_MANIFEST
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise SystemExit("MVP 后端接口清单无法读取: %s" % exc) from exc
    if not isinstance(data, dict):
        raise SystemExit("MVP 后端接口清单根节点必须是对象: %s" % target)
    return target, data


def _pe_exports(path: Path) -> set[str]:
    """静态读取 PE 导出名，不加载 DLL、不执行 DllMain。"""
    blob = path.read_bytes()
    if len(blob) < 0x40 or blob[:2] != b"MZ":
        raise ValueError("不是 PE 文件")
    pe_offset = struct.unpack_from("<I", blob, 0x3c)[0]
    if pe_offset + 24 > len(blob) or blob[pe_offset:pe_offset + 4] != bytes((80, 69, 0, 0)):
        raise ValueError("PE 头无效")
    coff = pe_offset + 4
    section_count = struct.unpack_from("<H", blob, coff + 2)[0]
    optional_size = struct.unpack_from("<H", blob, coff + 16)[0]
    optional = coff + 20
    if optional + optional_size > len(blob) or optional_size < 2:
        raise ValueError("PE optional header 无效")
    magic = struct.unpack_from("<H", blob, optional)[0]
    directory_offset = 96 if magic == 0x10b else 112 if magic == 0x20b else None
    if directory_offset is None or directory_offset + 8 > optional_size:
        raise ValueError("不支持的 PE optional header")
    export_rva, export_size = struct.unpack_from("<II", blob, optional + directory_offset)
    if not export_rva or not export_size:
        return set()

    sections = []
    section_base = optional + optional_size
    for index in range(section_count):
        start = section_base + index * 40
        if start + 40 > len(blob):
            raise ValueError("PE section header 越界")
        virtual_size, virtual_addr, raw_size, raw_ptr = struct.unpack_from(
            "<IIII", blob, start + 8)
        sections.append((virtual_addr, max(virtual_size, raw_size), raw_ptr, raw_size))

    def rva_offset(rva: int) -> int:
        for virtual_addr, span, raw_ptr, raw_size in sections:
            if virtual_addr <= rva < virtual_addr + span:
                offset = raw_ptr + rva - virtual_addr
                if offset < 0 or offset >= len(blob):
                    break
                return offset
        if rva < len(blob):
            return rva
        raise ValueError("导出 RVA 无法映射")

    export = rva_offset(export_rva)
    if export + 40 > len(blob):
        raise ValueError("导出目录越界")
    number_names = struct.unpack_from("<I", blob, export + 24)[0]
    names_rva = struct.unpack_from("<I", blob, export + 32)[0]
    names = rva_offset(names_rva)
    result: set[str] = set()
    for index in range(number_names):
        item = names + index * 4
        if item + 4 > len(blob):
            raise ValueError("导出名称数组越界")
        name_offset = rva_offset(struct.unpack_from("<I", blob, item)[0])
        end = blob.find(bytes((0,)), name_offset)
        if end < 0:
            raise ValueError("导出名称未结束")
        result.add(blob[name_offset:end].decode("ascii", errors="replace"))
    return result


def _dll_candidates(name: str) -> list[Path]:
    candidates = [
        paths.BIN / name,
        paths.CLI_DIR / "MVP_MutiOS2.5界面源码(1)" / "bin_win64" / name,
        paths.CLI_DIR / "MVP_MutiOS2.5界面源码(1)" / "bin_x86" / name,
    ]
    return list(dict.fromkeys(candidates))


def _probe_payload(path: Path, data: dict[str, Any], dll: str | None) -> dict[str, Any]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for item in data.get("primary_native_sdk") or []:
        if isinstance(item, dict):
            grouped.setdefault(str(item.get("dll") or "MVP_BaseLib.dll"), []).append(item)
    if dll:
        grouped = {dll: grouped.get(dll, [])}

    libraries = []
    for name, items in grouped.items():
        target = next((candidate for candidate in _dll_candidates(name) if candidate.is_file()), None)
        row: dict[str, Any] = {"name": name, "path": str(target) if target else None}
        if target is None:
            row.update({"status": "missing", "expected": len(items), "matched": [],
                        "missing_exports": []})
            libraries.append(row)
            continue
        row.update({"size": target.stat().st_size,
                    "mtime_ns": target.stat().st_mtime_ns})
        try:
            exports = _pe_exports(target)
        except (OSError, ValueError) as exc:
            row.update({"status": "unreadable", "error": str(exc),
                        "expected": len(items), "matched": [], "missing_exports": []})
            libraries.append(row)
            continue
        expected = []
        missing = []
        matched = []
        for item in items:
            candidates = [str(x.get("name")) for x in item.get("export_matches", [])
                          if isinstance(x, dict) and x.get("name")]
            # 一个 SDK 声明可对应多个重载导出；任一候选存在即可视为静态匹配。
            expected.append(item.get("name", ""))
            found = [candidate for candidate in candidates if candidate in exports]
            if found:
                matched.append({"name": item.get("name", ""), "exports": found})
            else:
                missing.append({"name": item.get("name", ""), "candidates": candidates})
        row.update({"status": "ok" if not missing else "partial",
                    "export_count": len(exports), "expected": len(expected),
                    "matched": matched, "missing_exports": missing})
        libraries.append(row)
    return {
        "source": str(path),
        "runtime_execution_verified": bool(data.get("runtime_execution_verified")),
        "load_performed": False,
        "call_performed": False,
        "libraries": libraries,
        "note": "仅静态读取 PE 导出表；没有加载 DLL、调用 SDK 或验证 ABI/运行时语义。",
    }


def probe(as_json: bool = False, file: str | None = None,
          dll: str | None = None, check: bool = False) -> int:
    """检查本机 DLL 文件和 C++ 修饰导出，绝不调用 Native SDK。"""
    path, data = _load(file)
    payload = _probe_payload(path, data, dll)
    bad = any(row.get("status") != "ok" for row in payload["libraries"])
    payload["check"] = {"requested": check, "passed": not bad}
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 4 if check and bad else 0
    print("MVP Native 静态探针（不加载、不调用 DLL）")
    for row in payload["libraries"]:
        print("%-20s %-10s %s" % (row["name"], row["status"], row.get("path") or "未找到"))
        if row.get("status") in ("ok", "partial"):
            print("  导出数=%s；匹配=%s；缺失=%s" %
                  (row.get("export_count"), len(row.get("matched", [])),
                   len(row.get("missing_exports", []))))
    print(payload["note"])
    if check and bad:
        print("静态检查未通过；使用 --json 查看缺失导出。", file=sys.stderr)
    return 4 if check and bad else 0


def _native_rows(data: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for item in data.get("primary_native_sdk") or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "")
        status, command, note = _NATIVE_COVERAGE.get(
            name, ("unknown", "", "清单中存在，但当前 CLI 尚未登记覆盖关系"))
        rows.append({
            "name": name,
            "declaration": item.get("declaration", ""),
            "dll": item.get("dll", ""),
            "evidence_level": item.get("evidence_level", ""),
            "coverage": status,
            "cli": command,
            "note": note,
        })
    return rows


def _command_rows(data: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for item in data.get("component_subcommands") or []:
        if not isinstance(item, dict):
            continue
        try:
            command_id = int(item.get("id"))
        except (TypeError, ValueError):
            command_id = None
        status, command, note = _SUBCOMMAND_COVERAGE.get(
            command_id, ("unknown", "", "当前 CLI 尚未登记覆盖关系"))
        rows.append({
            "id": command_id,
            "name": item.get("name", ""),
            "target": item.get("target_zh", ""),
            "request": item.get("request_zh", ""),
            "response": item.get("response_zh", ""),
            "evidence_level": item.get("evidence_level", ""),
            "coverage": status,
            "cli": command,
            "note": note,
        })
    return rows


def _summary(rows: list[dict[str, Any]]) -> dict[str, int]:
    out: dict[str, int] = {}
    for row in rows:
        key = str(row.get("coverage") or "unknown")
        out[key] = out.get(key, 0) + 1
    return out


def _payload(path: Path, data: dict[str, Any]) -> dict[str, Any]:
    native = _native_rows(data)
    commands = _command_rows(data)
    return {
        "source": str(path),
        "schema_version": data.get("schema_version"),
        "analysis_date": data.get("analysis_date"),
        "runtime_execution_verified": bool(data.get("runtime_execution_verified")),
        "native_abi": data.get("native_abi"),
        "text_encoding": data.get("text_encoding"),
        "counts": {
            "primary_native_sdk": len(native),
            "cpp_user_interface": len(data.get("cpp_user_interface") or []),
            "component_subcommands": len(commands),
            "wire_command_ids": len(data.get("wire_command_ids") or []),
            "host_script_functions": len(data.get("host_script_functions") or []),
            "qapp_optional_c_exports": len(data.get("qapp_optional_c_exports") or []),
            "qapp_optional_inprocess_slots": len(data.get("qapp_optional_inprocess_slots") or []),
        },
        "coverage": {
            "primary_native_sdk": _summary(native),
            "component_subcommands": _summary(commands),
        },
        "runtime_discovery": data.get("runtime_discovery") or {},
        "native_sdk": native,
        "component_subcommands": commands,
        "completeness_limits": data.get("completeness_limits") or [],
    }


def inventory(as_json: bool = False, file: str | None = None) -> int:
    path, data = _load(file)
    payload = _payload(path, data)
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    print("MVP 后端接口清单: %s" % payload["source"])
    print("schema=%s  分析日期=%s  真实运行验证=%s" %
          (payload["schema_version"], payload["analysis_date"],
           payload["runtime_execution_verified"]))
    print("主 SDK: %s；组件子命令: %s；线协议命令: %s" %
          (payload["counts"]["primary_native_sdk"],
           payload["counts"]["component_subcommands"],
           payload["counts"]["wire_command_ids"]))
    print("CLI 覆盖: SDK %s；子命令 %s" %
          (payload["coverage"]["primary_native_sdk"],
           payload["coverage"]["component_subcommands"]))
    print("提示: manifest/export 证据不等于 Windows 本机真实调用成功；未知项不会被 CLI 猜测为已支持。")
    return 0


def commands(as_json: bool = False, file: str | None = None,
             only_gaps: bool = False) -> int:
    path, data = _load(file)
    rows = _command_rows(data)
    if only_gaps:
        rows = [r for r in rows if r["coverage"] not in ("covered",)]
    if as_json:
        print(json.dumps({"source": str(path), "count": len(rows), "commands": rows},
                         ensure_ascii=False, indent=2))
        return 0
    print("ID   名称                         覆盖       当前 CLI")
    for row in rows:
        print("%-4s %-28s %-10s %s" %
              (row["id"], row["name"], row["coverage"], row["cli"] or "未封装"))
    print("共 %d 项" % len(rows))
    return 0


def gaps(as_json: bool = False, file: str | None = None) -> int:
    path, data = _load(file)
    payload = _payload(path, data)
    native = [r for r in payload["native_sdk"] if r["coverage"] not in ("covered",)]
    commands_rows = [r for r in payload["component_subcommands"]
                     if r["coverage"] not in ("covered",)]
    out = {
        "source": str(path),
        "runtime_execution_verified": payload["runtime_execution_verified"],
        "native_sdk_gaps": native,
        "component_command_gaps": commands_rows,
        "completeness_limits": payload["completeness_limits"],
    }
    if as_json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    print("当前 MVP CLI 未完整封装的接口")
    print("原生 SDK 缺口: %d" % len(native))
    for row in native:
        print("  %-32s %-10s %s" % (row["name"], row["coverage"], row["note"]))
    print("组件子命令缺口: %d" % len(commands_rows))
    for row in commands_rows:
        print("  %-4s %-34s %-10s %s" %
              (row["id"], row["name"], row["coverage"], row["note"]))
    return 0
