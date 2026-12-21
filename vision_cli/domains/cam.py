"""Windows NIC static IPv4 & MVS GigE camera discovery, preview capture, IP/name setup, and optional XML binding."""

from __future__ import annotations

import codecs
import ctypes
import hashlib
import ipaddress
import json
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from .. import mvs_client as mvs
from .. import xml_store as xs
from ..config import RuntimeConfig
from ..elevate import ElevationRequiredError
from ..envelope import CommandResult
from ..errors import RuntimeFailure, UsageError, ValidationError

_DEFAULT_PARA_FILES = {
    "hik": "HikPara.xml",
    "dahua": "DahuaPara.xml",
}


def _prefix_to_mask(prefix: int) -> str:
    return str(ipaddress.IPv4Network(f"0.0.0.0/{prefix}").netmask)


def _mask_to_prefix(mask: str) -> int:
    try:
        return ipaddress.IPv4Network(f"0.0.0.0/{mask.strip()}").prefixlen
    except Exception as exc:
        raise UsageError(f"无效子网掩码: {mask}") from exc


def list_nics() -> list[dict[str, Any]]:
    if sys.platform != "win32":
        return []
    ps_cmd = (
        "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
        "Get-NetIPAddress -AddressFamily IPv4 | "
        "Select-Object InterfaceAlias,InterfaceIndex,IPAddress,PrefixLength,PrefixOrigin | "
        "ConvertTo-Json -Compress"
    )
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps_cmd],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
    )
    if proc.returncode != 0:
        raise RuntimeFailure(f"读取本机网卡失败: {proc.stderr.strip() or proc.stdout.strip()}")
    raw = proc.stdout.strip()
    if not raw:
        return []
    parsed = json.loads(raw)
    rows = parsed if isinstance(parsed, list) else [parsed]
    origin_map = {1: "manual", 2: "well_known", 3: "dhcp", 4: "router_adv"}
    nics: list[dict[str, Any]] = []
    for r in rows:
        alias = str(r.get("InterfaceAlias") or "")
        ip = str(r.get("IPAddress") or "")
        prefix = int(r.get("PrefixLength") or 24)
        if not alias or not ip or ip == "127.0.0.1":
            continue
        nics.append({
            "interface": alias,
            "index": r.get("InterfaceIndex"),
            "ip": ip,
            "prefix": prefix,
            "mask": _prefix_to_mask(prefix),
            "origin": origin_map.get(int(r.get("PrefixOrigin") or 0), str(r.get("PrefixOrigin"))),
        })
    return nics


def nic_list(cfg: RuntimeConfig) -> CommandResult:
    nics = list_nics()
    lines = [f"{n['interface']:24s} {n['ip']:15s}/{n['prefix']} ({n['origin']})" for n in nics]
    return CommandResult(data={"count": len(nics), "nics": nics}, text="\n".join(lines) or "(未发现 IPv4 网卡)")


def nic_set(
    cfg: RuntimeConfig,
    interface: str,
    ip: str,
    *,
    mask: str = "255.255.255.0",
    prefix: int | None = None,
    gateway: str | None = None,
    apply: bool = False,
) -> CommandResult:
    mvs.ip_to_int(ip)
    resolved_prefix = prefix if prefix is not None else _mask_to_prefix(mask)
    resolved_mask = _prefix_to_mask(resolved_prefix)
    if gateway:
        mvs.ip_to_int(gateway)

    nics = list_nics()
    cur = [n for n in nics if n["interface"] == interface]
    if not cur:
        raise UsageError(f"未找到网卡: {interface}（可用: {', '.join(sorted({n['interface'] for n in nics}))}）")

    plan = {
        "applied": False,
        "effect_tier": "previewed",
        "interface": interface,
        "previous": cur,
        "target": {"ip": ip.strip(), "mask": resolved_mask, "prefix": resolved_prefix, "gateway": gateway},
    }
    if not apply:
        return CommandResult(
            data=plan,
            text=f"预览设置网卡 [{interface}] 静态 IPv4: {ip}/{resolved_prefix} (mask={resolved_mask})",
        )

    args = ["netsh", "interface", "ipv4", "set", "address", f"name={interface}", "static", ip.strip(), resolved_mask]
    if gateway:
        args.append(gateway.strip())
    proc = subprocess.run(args, capture_output=True, text=True, encoding="mbcs", errors="replace", timeout=15)
    combined = f"{proc.stdout}\n{proc.stderr}".strip()
    if proc.returncode != 0:
        low = combined.lower()
        if any(k in low for k in ("elevation", "access is denied")) or any(
            k in combined for k in ("需要提升", "以管理员身份运行", "拒绝访问")
        ):
            raise ElevationRequiredError(f"设置网卡静态 IP 需要管理员权限: {combined}")
        raise RuntimeFailure(f"netsh 设置静态 IP 失败: {combined}")

    plan["applied"] = True
    plan["effect_tier"] = "applied_to_system"
    plan["nics_after"] = [n for n in list_nics() if n["interface"] == interface]
    return CommandResult(data=plan, text=f"已设置网卡 [{interface}] 静态 IPv4: {ip}/{resolved_prefix}")


def _pick_temp_ip(host_ip: str, mask: str, used_ips: set[str]) -> str:
    net = ipaddress.IPv4Interface(f"{host_ip}/{mask}").network
    for last in range(201, 250):
        hosts = list(net.hosts())
        if net.prefixlen == 24:
            cand = str(ipaddress.IPv4Address(int(net.network_address) + last))
        elif hosts:
            cand = str(hosts[min(last % len(hosts), len(hosts) - 1)])
        else:
            break
        if cand != host_ip and cand not in used_ips and ipaddress.IPv4Address(cand) in net:
            return cand
    for addr in net.hosts():
        s = str(addr)
        if s != host_ip and s not in used_ips:
            return s
    raise RuntimeFailure(f"网段 {net} 内无可用临时 IP")


def _select_device(
    devices: list[tuple[Any, dict[str, Any]]],
    *,
    serial: str | None = None,
    mac: str | None = None,
    index: int | None = None,
) -> tuple[Any, dict[str, Any]]:
    norm_mac = mac.replace("-", ":").strip().upper() if mac else None
    matches: list[tuple[Any, dict[str, Any]]] = []
    for raw_info, row in devices:
        if serial and row["serial"].casefold() != serial.strip().casefold():
            continue
        if norm_mac and row["mac"].upper() != norm_mac:
            continue
        if index is not None and row["index"] != index:
            continue
        matches.append((raw_info, row))
    if not matches:
        raise UsageError(f"未匹配到 GigE 相机（当前在线 {len(devices)} 台）")
    if len(matches) > 1:
        raise UsageError(f"命中多台相机（{len(matches)} 台），请精确指定 --serial 或 --mac")
    return matches[0]


def cam_scan(cfg: RuntimeConfig) -> CommandResult:
    with mvs.MvsSdk() as sdk:
        rows = [row for _, row in sdk.enum_gige()]
    lines = [
        f"[{r['index']}] {r['model']} SN={r['serial']} MAC={r['mac']} "
        f"IP={r['ip']} ({r['ip_cfg']}, same_subnet={r['same_subnet']}) name={r['user_name'] or '-'}"
        for r in rows
    ]
    return CommandResult(
        data={"count": len(rows), "cameras": rows, "mvs_dll": str(mvs.DEFAULT_MVS_DLL)},
        text="\n".join(lines) or "(未扫描到 GigE 相机)",
    )


def cam_preview(
    cfg: RuntimeConfig,
    *,
    out_dir: str | None = None,
    serial: str | None = None,
    mac: str | None = None,
    index: int | None = None,
    temp_ip: str = "auto",
    timeout_ms: int = 2000,
) -> CommandResult:
    target_dir = Path(out_dir).resolve() if out_dir else (cfg.evidence_dir / "cam_previews")
    target_dir.mkdir(parents=True, exist_ok=True)
    norm_mac = mac.replace("-", ":").strip().upper() if mac else None

    results: list[dict[str, Any]] = []
    with mvs.MvsSdk() as sdk:
        devices = sdk.enum_gige()
        used_ips = {r["ip"] for _, r in devices} | {r["host_ip"] for _, r in devices}
        for raw_info, row in devices:
            if serial and row["serial"].casefold() != serial.strip().casefold():
                continue
            if norm_mac and row["mac"].upper() != norm_mac:
                continue
            if index is not None and row["index"] != index:
                continue

            entry = dict(row)
            entry["temp_ip_applied"] = None
            active_info = raw_info
            try:
                if not row["same_subnet"] and temp_ip != "none":
                    cand_ip = _pick_temp_ip(row["host_ip"], row["mask"], used_ips) if temp_ip == "auto" else temp_ip
                    sdk.force_ip(raw_info, cand_ip, row["mask"], row["gateway"] or "0.0.0.0", persist_static=False)
                    used_ips.add(cand_ip)
                    entry["temp_ip_applied"] = cand_ip
                    refreshed = sdk.enum_gige()
                    active_info, _ = _select_device(refreshed, mac=row["mac"])

                fname = f"cam_{row['index']}_{row['serial'] or row['mac'].replace(':', '')}.jpg"
                cap = sdk.capture_preview(active_info, target_dir / fname, timeout_ms=timeout_ms)
                entry["ok"] = True
                entry["preview"] = cap
            except Exception as exc:
                entry["ok"] = False
                entry["error"] = str(exc)
            results.append(entry)

    if (serial or mac or index is not None) and not results:
        raise UsageError("未找到匹配的 GigE 相机进行预览抓图")

    ok_cnt = sum(1 for r in results if r.get("ok"))
    lines = [
        f"预览抓图完成: {ok_cnt}/{len(results)} 台成功 -> {target_dir}"
    ] + [
        f"  [{r['index']}] SN={r['serial']} IP={r['temp_ip_applied'] or r['ip']} "
        f"ok={r.get('ok')} {r.get('preview', {}).get('path') or r.get('error', '')}"
        for r in results
    ]
    partial = bool(results) and 0 < ok_cnt < len(results)
    failed_all = bool(results) and ok_cnt == 0
    return CommandResult(
        data={"out_dir": str(target_dir), "count": len(results), "ok_count": ok_cnt, "previews": results},
        text="\n".join(lines),
        returncode=1 if failed_all else 0,
        phase="runtime" if failed_all else "ok",
        error="全部相机预览抓图失败" if failed_all else None,
        partial=partial,
    )


def _bind_camera_to_project(
    cfg: RuntimeConfig,
    project: str,
    comp: str,
    device_value: str,
    *,
    para_file: str | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    proj_file = cfg.resolve_project_file(project)
    doc = xs.ProjectDocument.open(proj_file)
    blk = xs.top_component_map(doc.text).get(comp)
    if blk is None:
        raise UsageError(f"工程 {proj_file.stem} 中不存在组件: {comp}")
    own = xs.own_text(blk)
    props = dict(xs.props_of(own))
    if "选择相机设备" not in props:
        raise UsageError(f"组件 {comp} 不含 <选择相机设备> 属性，无法绑定相机（如为 虚拟相机设备 请先替换为 通用相机组件）")

    doc.set_component_prop(comp, "选择相机设备", device_value)
    if "连接相机" in props:
        doc.set_component_prop(comp, "连接相机", "true")
    if para_file and "参数描述文件" in props:
        doc.set_component_prop(comp, "参数描述文件", para_file)
    elif comp.startswith("通用相机组件-") and "参数描述文件" in props and not (props.get("参数描述文件") or "").strip():
        hik_xml = cfg.bin_dir / _DEFAULT_PARA_FILES["hik"]
        if hik_xml.is_file():
            doc.set_component_prop(comp, "参数描述文件", hik_xml.name)

    return doc.commit(apply=apply, backup_root=cfg.backup_dir, strict=True)


def _compat_text(
    compat: dict[str, Any], para_pruned: list[str], para_skipped: list[str]
) -> str:
    counts = compat.get("counts") or {}
    segment = (
        f"参数兼容性: {compat.get('status')} "
        f"支持={counts.get('supported', 0)} 不支持={counts.get('unsupported', 0)}"
    )
    if compat.get("cached"):
        segment += " (cache)"
    if para_pruned:
        segment += f" 已裁剪={len(para_pruned)}"
    if para_skipped:
        segment += f" 保留={len(para_skipped)}"
    if compat.get("error"):
        segment += f" error={compat['error']}"
    return segment


def cam_configure(
    cfg: RuntimeConfig,
    *,
    serial: str | None = None,
    mac: str | None = None,
    index: int | None = None,
    ip: str | None = None,
    mask: str = "255.255.255.0",
    gateway: str = "0.0.0.0",
    name: str | None = None,
    bind_project: str | None = None,
    comp: str | None = None,
    para_file: str | None = None,
    keep_unsupported_para: bool = False,
    para_strict: bool = False,
    use_cache: bool = True,
    apply: bool = False,
) -> CommandResult:
    if serial is None and mac is None and index is None:
        raise UsageError("请通过 --serial、--mac 或 --index 指定目标 GigE 相机")
    if not ip and not name and not bind_project:
        raise UsageError("至少需要指定 --ip、--name 或 --bind-project 之一")
    if bind_project and not comp:
        raise UsageError("--bind-project 需要同时指定 --comp <相机组件名>")
    if ip:
        mvs.ip_to_int(ip)
        mvs.ip_to_int(mask)
        mvs.ip_to_int(gateway)

    with mvs.MvsSdk() as sdk:
        devices = sdk.enum_gige()
        raw_info, cur_row = _select_device(devices, serial=serial, mac=mac, index=index)

        # Parameter compatibility is advisory: probe/parse/open failures are
        # reported but never block IP/name/XML configuration unless strict.
        para_path, para_label = _effective_para_path(cfg, para_file, comp)
        para_text: str | None = None
        para_has_bom = False
        para_pruned: list[str] = []
        para_skipped: list[str] = []
        compat = _empty_compat(para_file=para_label or None)
        if para_path is None:
            compat = _empty_compat(
                status="not_applicable",
                para_file=None,
                warnings=[],
            )
        else:
            try:
                para_text, para_has_bom = _read_para_text(para_path)
            except Exception as exc:
                compat = _empty_compat(
                    ok=False,
                    status="error",
                    para_file=para_label,
                    path=str(para_path),
                    error=str(exc),
                    warnings=[f"参数兼容性探测失败（不影响相机配置）: {exc}"],
                )
            else:
                now = time.time()
                key: dict[str, Any] | None = None
                digest: str | None = None
                cached: dict[str, Any] | None = None
                try:
                    key = _probe_cache_key(cur_row, para_path, _dll_identity(sdk))
                    _cache_path, digest = _cache_location(cfg, key)
                    if use_cache:
                        cached, digest = _load_probe_cache(cfg, key, now)
                except Exception:
                    # Cache/key bookkeeping must never block configuration.
                    key = None
                    digest = None
                    cached = None
                if cached is not None:
                    compat = _compat_from_cache(para_path, para_label, cached, digest or "")
                else:
                    try:
                        _text, _bom, _attrs, reports = _probe_para(sdk, raw_info, para_path)
                    except Exception as exc:
                        compat = _empty_compat(
                            ok=False,
                            status="error",
                            para_file=para_label,
                            path=str(para_path),
                            error=str(exc),
                            checked_at=_iso_ts(now),
                            cache_key=digest,
                            warnings=[f"参数兼容性探测失败（不影响相机配置）: {exc}"],
                        )
                        if key is not None:
                            try:
                                _store_probe_cache(cfg, key, digest or "", compat, now)
                            except Exception:
                                pass
                    else:
                        compat = _compat_from_reports(para_path, para_label, reports)
                        compat.update({
                            "cached": False,
                            "checked_at": _iso_ts(now),
                            "cache_key": digest,
                        })
                        if key is not None:
                            try:
                                _store_probe_cache(cfg, key, digest or "", compat, now)
                            except Exception:
                                pass

        unsupported = list(compat.get("unsupported") or [])
        if para_strict and unsupported:
            raise ValidationError(
                "参数描述文件存在当前相机不支持的节点，--para-strict 已阻止写入: "
                + ", ".join(unsupported),
                details={
                    "para_file": str(para_path) if para_path is not None else para_label,
                    "unsupported": unsupported,
                    "camera": cur_row,
                },
            )

        if unsupported:
            if not apply:
                para_skipped = list(unsupported)
                compat["warnings"].append(
                    "预览：存在不受支持参数（--apply 默认自动裁剪，或 --keep-unsupported-para 保留）"
                )
            elif keep_unsupported_para:
                para_skipped = list(unsupported)
                compat["warnings"].append("已按 --keep-unsupported-para 保留不支持参数")
            elif para_text is not None and para_path is not None:
                prune_result = _prune_para_file(
                    cfg, para_path, para_text, para_has_bom, unsupported
                )
                para_pruned = list(prune_result["removed"])
                para_skipped = list(prune_result["skipped"])
                compat.update({
                    "pruned": para_pruned,
                    "prune_skipped": para_skipped,
                    "backup_dir": prune_result["backup_dir"],
                })
                if para_skipped:
                    compat["warnings"].append(
                        "部分不受支持参数没有匹配到独立属性行，未裁剪: "
                        + ", ".join(para_skipped)
                    )

        planned_device_val = (name or cur_row["user_name"] or f"{cur_row['model']}:{cur_row['serial']}").strip()
        xml_preview: dict[str, Any] | None = None
        if bind_project and comp and not apply:
            xml_preview = _bind_camera_to_project(
                cfg, bind_project, comp, planned_device_val, para_file=para_file, apply=False
            )

        if not apply:
            return CommandResult(
                data={
                    "applied": False,
                    "effect_tier": "previewed",
                    "camera": cur_row,
                    "target": {"ip": ip, "mask": mask, "gateway": gateway, "user_name": name},
                    "xml_binding": xml_preview,
                    "para_compatibility": compat,
                    "para_pruned": para_pruned,
                    "para_skipped": para_skipped,
                },
                text=(
                    f"预览配置 GigE 相机 [{cur_row['serial'] or cur_row['mac']}]: "
                    f"ip={ip or '(不变)'}, name={name or '(不变)'}\n  "
                    + _compat_text(compat, para_pruned, para_skipped)
                ),
            )

        ip_applied = False
        active_info = raw_info
        if ip:
            sdk.force_ip(raw_info, ip, mask, gateway, persist_static=True)
            ip_applied = True
            active_info, _ = _select_device(sdk.enum_gige(), mac=cur_row["mac"])

        readback_name = cur_row["user_name"]
        if name:
            readback_name = sdk.set_user_name(active_info, name)

        _, final_row = _select_device(sdk.enum_gige(), mac=cur_row["mac"])
        xml_outcome: dict[str, Any] | None = None
        if bind_project and comp:
            final_device_val = readback_name or f"{final_row['model']}:{final_row['serial']}"
            xml_outcome = _bind_camera_to_project(
                cfg, bind_project, comp, final_device_val, para_file=para_file, apply=True
            )

    return CommandResult(
        data={
            "applied": True,
            "effect_tier": "applied_to_device" if not xml_outcome else "applied_to_device_and_xml",
            "ip_applied": ip_applied,
            "readback_name": readback_name,
            "camera_after": final_row,
            "xml_binding": xml_outcome,
            "para_compatibility": compat,
            "para_pruned": para_pruned,
            "para_skipped": para_skipped,
        },
        text=(
            f"已配置相机 [{final_row['mac']}]: IP={final_row['ip']} ({final_row['ip_cfg']}), "
            f"name={final_row['user_name']}\n  "
            + _compat_text(compat, para_pruned, para_skipped)
        ),
    )


class _MVCC_FLOATVALUE(ctypes.Structure):
    _fields_ = [
        ("fCurValue", ctypes.c_float),
        ("fMax", ctypes.c_float),
        ("fMin", ctypes.c_float),
        ("nReserved", ctypes.c_uint * 16),
    ]


class _MVCC_INTVALUE(ctypes.Structure):
    """Legacy ``MV_CC_GetIntValue`` value struct (pre-Ex runtimes)."""

    _fields_ = [
        ("nCurValue", ctypes.c_uint),
        ("nMax", ctypes.c_uint),
        ("nMin", ctypes.c_uint),
        ("nInc", ctypes.c_uint),
        ("nReserved", ctypes.c_uint * 16),
    ]


class _MVCC_ENUMVALUE(ctypes.Structure):
    _fields_ = [
        ("nCurValue", ctypes.c_uint),
        ("nSupportedNum", ctypes.c_uint),
        ("nSupportValue", ctypes.c_uint * 256),
        ("nReserved", ctypes.c_uint * 4),
    ]


_PARA_NODE_LINE_RE = re.compile(
    r'^\s*<([^\s/>]+)\b[^>]*\bNodeName\s*=\s*"([^"]*)"[^>]*>'
)
_SUPPORTED_PARA_TYPES = {"int", "float", "string", "bool", "command", "enum"}


def _parse_para_attributes(text: str) -> list[dict[str, Any]]:
    """Parse ``<AttributeMap>`` children into attribute/NodeName/type records."""
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise UsageError(f"参数描述文件不是有效 XML: {exc}") from exc
    rows: list[dict[str, Any]] = []
    for elem in root:
        node = (elem.attrib.get("NodeName") or "").strip()
        node_type = (elem.attrib.get("type") or "").strip().lower()
        rows.append({
            "attribute": elem.tag,
            "node_name": node,
            "type": node_type or "unknown",
            "readonly": (elem.attrib.get("ReadOnly") or "").strip().lower() == "true",
            "output": (elem.attrib.get("Output") or "").strip().lower() == "true",
            "enum_list": (elem.attrib.get("EnumList") or "").strip(),
        })
    return rows


def _open_probe_handle(sdk: mvs.MvsSdk, dev_info: Any) -> Any:
    dll = getattr(sdk, "dll", None)
    create = getattr(dll, "MV_CC_CreateHandle", None) if dll is not None else None
    open_fn = getattr(dll, "MV_CC_OpenDevice", None) if dll is not None else None
    if create is None or open_fn is None:
        raise RuntimeFailure("当前 MVS 运行库缺少 MV_CC_CreateHandle/MV_CC_OpenDevice，无法探测相机节点")
    handle = ctypes.c_void_p()
    ret = create(ctypes.byref(handle), ctypes.byref(dev_info))
    if ret != mvs.MV_OK:
        raise RuntimeFailure(f"MV_CC_CreateHandle 失败: 0x{ret & 0xFFFFFFFF:08x}")
    ret = open_fn(handle, mvs.MV_ACCESS_Exclusive, 0)
    if ret != mvs.MV_OK:
        destroy = getattr(dll, "MV_CC_DestroyHandle", None)
        if destroy is not None:
            try:
                destroy(handle)
            except Exception:
                pass
        raise RuntimeFailure(
            f"打开 GigE 相机失败: 0x{ret & 0xFFFFFFFF:08x}（请关闭 MVS 客户端/MVP 宿主后重试）"
        )
    return handle


def _close_probe_handle(sdk: mvs.MvsSdk, handle: Any) -> None:
    dll = getattr(sdk, "dll", None)
    if dll is None:
        return
    for name in ("MV_CC_CloseDevice", "MV_CC_DestroyHandle"):
        fn = getattr(dll, name, None)
        if fn is None:
            continue
        try:
            fn(handle)
        except Exception:
            continue


def _read_para_node(dll: Any, handle: Any, node_name: str, node_type: str) -> dict[str, Any]:
    """Try one MVS node getter and classify supported / unsupported / error."""
    if node_type == "command":
        return {"status": "skipped", "message": "command 节点无读取值，跳过探测（不参与裁剪）"}
    if node_type not in _SUPPORTED_PARA_TYPES:
        return {"status": "error", "message": f"未知属性类型: {node_type}"}

    node_bytes = node_name.encode("utf-8", errors="replace")
    getter_name = {
        "int": "MV_CC_GetIntValueEx",
        "float": "MV_CC_GetFloatValue",
        "bool": "MV_CC_GetBoolValue",
        "enum": "MV_CC_GetEnumValue",
        "string": "MV_CC_GetStringValue",
    }[node_type]
    fn = getattr(dll, getter_name, None)
    legacy_int = False
    if fn is None and node_type == "int":
        fn = getattr(dll, "MV_CC_GetIntValue", None)
        legacy_int = fn is not None
    if fn is None:
        # Tooling limitation, not proof the camera node is unsupported: never prune.
        return {
            "status": "error",
            "message": f"当前 MVS 运行库缺少 {getter_name}，无法判断该节点是否受支持",
        }

    value: Any
    if node_type == "int":
        value = _MVCC_INTVALUE() if legacy_int else mvs.MVCC_INTVALUE_EX()
    elif node_type == "float":
        value = _MVCC_FLOATVALUE()
    elif node_type == "bool":
        value = ctypes.c_bool(False)
    elif node_type == "enum":
        value = _MVCC_ENUMVALUE()
    else:
        value = mvs.MVCC_STRINGVALUE()

    try:
        ret = fn(handle, node_bytes, ctypes.byref(value))
    except Exception as exc:  # pragma: no cover - defensive against driver crashes
        return {"status": "error", "message": str(exc)}
    if ret != mvs.MV_OK:
        return {
            "status": "unsupported",
            "code": f"0x{ret & 0xFFFFFFFF:08x}",
            "message": "节点读取失败（相机型号不支持或权限不足）",
        }

    if node_type == "int":
        return {"status": "supported", "value": int(value.nCurValue)}
    if node_type == "float":
        return {"status": "supported", "value": float(value.fCurValue)}
    if node_type == "bool":
        return {"status": "supported", "value": bool(value.value)}
    if node_type == "enum":
        return {"status": "supported", "value": int(value.nCurValue)}
    raw = bytes(value.chCurValue).split(b"\x00", 1)[0]
    return {"status": "supported", "value": raw.decode("utf-8", errors="replace").strip()}


def _prune_para_text(text: str, unsupported_tags: set[str]) -> tuple[str, list[str]]:
    kept: list[str] = []
    removed: list[str] = []
    for line in text.splitlines(keepends=True):
        match = _PARA_NODE_LINE_RE.match(line)
        if match and match.group(1) in unsupported_tags:
            removed.append(match.group(1))
            continue
        kept.append(line)
    return "".join(kept), removed


def _read_para_text(path: Path) -> tuple[str, bool]:
    """Read a para XML preserving UTF-8 BOM intent."""
    raw = path.read_bytes()
    has_bom = raw.startswith(codecs.BOM_UTF8)
    try:
        return raw.decode("utf-8-sig" if has_bom else "utf-8"), has_bom
    except UnicodeDecodeError as exc:
        raise UsageError(f"参数描述文件不是有效 UTF-8: {exc}") from exc


def _resolve_para_path(cfg: RuntimeConfig, raw: str) -> Path:
    path = Path(raw).expanduser()
    if path.is_absolute():
        return path.resolve()
    if path.is_file():
        return path.resolve()
    return (cfg.bin_dir / raw).resolve()


def _effective_para_path(
    cfg: RuntimeConfig, para_file: str | None, comp: str | None
) -> tuple[Path | None, str]:
    """Resolve the para file that ``cam configure`` would actually use.

    Explicit ``--para-file`` wins.  Otherwise a 通用相机组件 falls back to the
    existing ``<bin_dir>/HikPara.xml`` exactly like XML binding does.
    """
    raw = (para_file or "").strip()
    if raw:
        return _resolve_para_path(cfg, raw), raw
    if comp and comp.startswith("通用相机组件-"):
        default = cfg.bin_dir / _DEFAULT_PARA_FILES["hik"]
        if default.is_file():
            return default.resolve(), default.name
    return None, ""


def _empty_compat(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "ok": None,
        "status": "not_applicable",
        "para_file": None,
        "path": None,
        "error": None,
        "warnings": [],
        "counts": {"total": 0, "supported": 0, "unsupported": 0, "error": 0, "skipped": 0},
        "attributes": [],
        "supported": [],
        "unsupported": [],
        "errors": [],
        "skipped": [],
        "pruned": [],
        "prune_skipped": [],
        "backup_dir": None,
        "cached": False,
        "checked_at": None,
        "cache_key": None,
    }
    base.update(overrides)
    return base


_PARA_CACHE_DIRNAME = "field_checks"
_PARA_CACHE_TTL_S = 600.0
_PARA_CACHE_FAILURE_TTL_S = 60.0


def _iso_ts(epoch: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(epoch))


def _dll_identity(sdk: mvs.MvsSdk) -> dict[str, Any]:
    raw = getattr(sdk, "dll_path", None) or mvs.DEFAULT_MVS_DLL
    path = Path(raw)
    try:
        stat = path.stat()
        size: int | None = stat.st_size
        mtime_ns: int | None = stat.st_mtime_ns
    except OSError:
        size = None
        mtime_ns = None
    return {"path": str(path), "size": size, "mtime_ns": mtime_ns}


def _probe_cache_key(
    camera: dict[str, Any], para_path: Path, dll_identity: dict[str, Any]
) -> dict[str, Any]:
    camera_id = str(camera.get("serial") or "").strip() or str(camera.get("mac") or "").strip()
    return {
        "camera": camera_id,
        "para_sha256": hashlib.sha256(para_path.read_bytes()).hexdigest(),
        "dll_path": dll_identity.get("path"),
        "dll_version": f"{dll_identity.get('size')}:{dll_identity.get('mtime_ns')}",
    }


def _cache_location(cfg: RuntimeConfig, key: dict[str, Any]) -> tuple[Path, str]:
    digest = hashlib.sha1(
        json.dumps(key, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    return cfg.state_dir / _PARA_CACHE_DIRNAME / f"para_probe_{digest}.json", digest


def _load_probe_cache(
    cfg: RuntimeConfig, key: dict[str, Any], now: float
) -> tuple[dict[str, Any] | None, str]:
    path, digest = _cache_location(cfg, key)
    if not path.is_file():
        return None, digest
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, digest
    if not isinstance(data, dict) or data.get("key") != key:
        return None, digest
    try:
        checked = float(data.get("checked_at_epoch") or 0)
    except (TypeError, ValueError):
        return None, digest
    failure = (
        data.get("status") == "error"
        or bool(data.get("error"))
        or bool(data.get("errors"))
    )
    ttl = _PARA_CACHE_FAILURE_TTL_S if failure else _PARA_CACHE_TTL_S
    if checked <= 0 or now - checked > ttl:
        return None, digest
    data["cache_path"] = str(path)
    return data, digest


def _store_probe_cache(
    cfg: RuntimeConfig,
    key: dict[str, Any],
    digest: str,
    compat: dict[str, Any],
    now: float,
) -> None:
    """Persist a probe result; failures are stored with status ``error`` only."""
    if compat.get("status") == "not_applicable":
        return
    path = cfg.state_dir / _PARA_CACHE_DIRNAME / f"para_probe_{digest}.json"
    payload = {
        "version": 1,
        "key": key,
        "cache_key": digest,
        "status": compat.get("status"),
        "error": compat.get("error"),
        "checked_at_epoch": now,
        "checked_at": _iso_ts(now),
        "counts": compat.get("counts"),
        "attributes": compat.get("attributes") or [],
        "supported": compat.get("supported") or [],
        "unsupported": compat.get("unsupported") or [],
        "errors": compat.get("errors") or [],
        "skipped": compat.get("skipped") or [],
    }
    xs.atomic_write_bytes(
        path, json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    )


def _compat_from_cache(
    para_path: Path, para_label: str, cached: dict[str, Any], digest: str
) -> dict[str, Any]:
    checked_at = cached.get("checked_at")
    if cached.get("status") == "error" or cached.get("error"):
        return _empty_compat(
            ok=False,
            status="error",
            para_file=para_label,
            path=str(para_path),
            error=cached.get("error") or "缓存记录的上次探测失败",
            cached=True,
            checked_at=checked_at,
            cache_key=digest,
            warnings=[f"参数兼容性探测失败（命中失败缓存，不影响相机配置）: {cached.get('error') or '未知错误'}"],
        )
    reports = cached.get("attributes") or []
    compat = _compat_from_reports(para_path, para_label, reports)
    compat.update({"cached": True, "checked_at": checked_at, "cache_key": digest})
    return compat


def _probe_para(
    sdk: mvs.MvsSdk, dev_info: Any, para_path: Path
) -> tuple[str, bool, list[dict[str, Any]], list[dict[str, Any]]]:
    """Open one camera handle and probe every parsed para attribute."""
    text, has_bom = _read_para_text(para_path)
    attributes = _parse_para_attributes(text)
    if not attributes:
        raise UsageError(f"参数描述文件未包含任何属性节点: {para_path}")
    reports: list[dict[str, Any]] = []
    handle = _open_probe_handle(sdk, dev_info)
    try:
        for meta in attributes:
            if not meta["node_name"]:
                reports.append({**meta, "status": "error", "message": "缺少 NodeName"})
                continue
            result = _read_para_node(sdk.dll, handle, meta["node_name"], meta["type"])
            reports.append({**meta, **result})
    finally:
        _close_probe_handle(sdk, handle)
    return text, has_bom, attributes, reports


def _compat_from_reports(
    para_path: Path, para_label: str, reports: list[dict[str, Any]]
) -> dict[str, Any]:
    supported = [r["attribute"] for r in reports if r["status"] == "supported"]
    unsupported = [r["attribute"] for r in reports if r["status"] == "unsupported"]
    errors = [r["attribute"] for r in reports if r["status"] == "error"]
    skipped = [r["attribute"] for r in reports if r["status"] == "skipped"]
    status = "unsupported" if unsupported else ("error" if errors else "ok")
    return _empty_compat(
        ok=not unsupported and not errors,
        status=status,
        para_file=para_label,
        path=str(para_path),
        counts={
            "total": len(reports),
            "supported": len(supported),
            "unsupported": len(unsupported),
            "error": len(errors),
            "skipped": len(skipped),
        },
        attributes=reports,
        supported=supported,
        unsupported=unsupported,
        errors=errors,
        skipped=skipped,
    )


def _prune_para_file(
    cfg: RuntimeConfig,
    para_path: Path,
    text: str,
    has_bom: bool,
    unsupported: list[str],
) -> dict[str, Any]:
    """Atomic + backed-up removal of unsupported attribute lines."""
    new_text, removed = _prune_para_text(text, set(unsupported))
    if not removed:
        return {
            "applied": False,
            "removed": [],
            "skipped": list(unsupported),
            "lines_removed": 0,
            "backup_dir": None,
        }
    payload = new_text.encode("utf-8")
    if has_bom:
        payload = codecs.BOM_UTF8 + payload
    backup_path, _ = xs.backup_file(para_path, cfg.backup_dir, f"para_{para_path.stem}")
    xs.atomic_write_bytes(para_path, payload)
    post_raw = para_path.read_bytes()
    post_bom = post_raw.startswith(codecs.BOM_UTF8)
    try:
        post_text = post_raw.decode("utf-8-sig" if post_bom else "utf-8")
    except UnicodeDecodeError as exc:
        raise ValidationError(f"裁剪后文件编码复检失败: {exc}") from exc
    if post_bom != has_bom:
        raise ValidationError("裁剪后 BOM 状态与原文不一致")
    remaining = {m["attribute"] for m in _parse_para_attributes(post_text)} & set(unsupported)
    if remaining:
        raise ValidationError(f"裁剪后仍存在不支持属性: {', '.join(sorted(remaining))}")
    return {
        "applied": True,
        "removed": removed,
        "skipped": [name for name in unsupported if name not in removed],
        "lines_removed": len(removed),
        "backup_dir": str(backup_path),
    }


def cam_para_check(
    cfg: RuntimeConfig,
    *,
    serial: str | None = None,
    mac: str | None = None,
    index: int | None = None,
    para_file: str,
    comp: str | None = None,
    prune: bool = False,
    apply: bool = False,
    no_cache: bool = False,
) -> CommandResult:
    """Probe every ``NodeName`` in a para XML against the live GigE camera.

    Read-only by default.  ``--apply --prune`` atomically rewrites the para file
    (with backup) removing only lines whose node is definitively unsupported.
    Results are cached under ``<state_dir>/field_checks`` keyed by camera, para
    file hash and MVS runtime identity; ``--no-cache`` forces a fresh open.
    Older MVS runtimes are supported: missing global init/finalize and
    ``SaveImageToFileEx`` are not required.
    """
    if serial is None and mac is None and index is None:
        raise UsageError("请通过 --serial、--mac 或 --index 指定目标 GigE 相机")
    para_path = Path(para_file).expanduser().resolve()
    if not para_path.is_file():
        raise UsageError(f"参数描述文件不存在: {para_path}")
    text, has_bom = _read_para_text(para_path)

    reports: list[dict[str, Any]] = []
    cached_hit = False
    checked_at: str | None = None
    digest: str | None = None
    now = time.time()
    with mvs.MvsSdk() as sdk:
        devices = sdk.enum_gige()
        raw_info, camera = _select_device(devices, serial=serial, mac=mac, index=index)
        key = _probe_cache_key(camera, para_path, _dll_identity(sdk))
        _cache_path, digest = _cache_location(cfg, key)
        if not no_cache:
            cached, digest = _load_probe_cache(cfg, key, now)
            if cached is not None:
                if cached.get("status") == "error" or cached.get("error"):
                    raise RuntimeFailure(
                        f"缓存记录最近一次探测失败: {cached.get('error') or '未知错误'}；"
                        "请稍后重试或使用 --no-cache 强制重新打开相机"
                    )
                reports = cached.get("attributes") or []
                cached_hit = True
                checked_at = cached.get("checked_at")
        if not cached_hit:
            try:
                _text, _bom, _attributes, reports = _probe_para(sdk, raw_info, para_path)
            except Exception as exc:
                failure = _empty_compat(
                    ok=False,
                    status="error",
                    para_file=para_path.name,
                    path=str(para_path),
                    error=str(exc),
                    checked_at=_iso_ts(now),
                    cache_key=digest,
                )
                _store_probe_cache(cfg, key, digest or "", failure, now)
                raise
            success = _compat_from_reports(para_path, para_path.name, reports)
            _store_probe_cache(cfg, key, digest or "", success, now)
            checked_at = _iso_ts(now)

    unsupported = [r["attribute"] for r in reports if r["status"] == "unsupported"]
    errors = [r["attribute"] for r in reports if r["status"] == "error"]
    supported = [r["attribute"] for r in reports if r["status"] == "supported"]
    skipped = [r["attribute"] for r in reports if r["status"] == "skipped"]

    applied = False
    removed: list[str] = []
    backup_dir: str | None = None
    prune_skipped: list[str] = []
    if prune and apply and unsupported:
        prune_result = _prune_para_file(cfg, para_path, text, has_bom, unsupported)
        removed = prune_result["removed"]
        prune_skipped = prune_result["skipped"]
        backup_dir = prune_result["backup_dir"]
        applied = bool(prune_result["applied"])

    counts = {
        "total": len(reports),
        "supported": len(supported),
        "unsupported": len(unsupported),
        "error": len(errors),
        "skipped": len(skipped),
    }
    prune_info = {
        "requested": bool(prune),
        "would_remove": unsupported,
        "removed": removed,
        "skipped": prune_skipped,
        "lines_removed": len(removed),
        "backup_dir": backup_dir,
    }
    lines = [
        f"参数探测: {para_path.name} -> {camera.get('model') or '?'} SN={camera.get('serial') or '?'}",
        f"  支持={counts['supported']} 不支持={counts['unsupported']} "
        f"错误={counts['error']} 跳过={counts['skipped']}",
    ]
    for row in reports:
        detail = row.get("code") or row.get("value")
        if detail in (None, ""):
            detail = row.get("message") or ""
        lines.append(f"  {row['status']:11s} {row['attribute']} ({row['node_name']}, {row['type']}) {detail}")
    if prune and not apply and unsupported:
        lines.append(f"  预览裁剪: 将删除 {len(unsupported)} 行 -> {', '.join(unsupported)}")
    if applied:
        lines.append(f"  已裁剪 {len(removed)} 行并备份到 {backup_dir}")
    elif prune and apply and unsupported:
        lines.append("  未匹配到可删除的独立属性行，文件未修改")

    return CommandResult(
        data={
            "applied": applied,
            "effect_tier": "applied_to_disk" if applied else "previewed",
            "persisted_to_disk": applied,
            "para_file": str(para_path),
            "component": comp,
            "camera": camera,
            "encoding": {"utf-8": True, "bom": has_bom},
            "counts": counts,
            "supported": supported,
            "unsupported": unsupported,
            "errors": errors,
            "skipped": skipped,
            "attributes": reports,
            "prune": prune_info,
            "cached": cached_hit,
            "checked_at": checked_at,
            "cache_key": digest,
        },
        text="\n".join(lines),
    )


_CAMERA_TRIGGER_ATTRS: tuple[str, ...] = (
    "触发模式",
    "触发源",
    "触发极性",
    "触发延时",
    "软触发",
    "连续采集",
    "曝光时间",
    "曝光",
    "增益",
    "帧率",
    "选择相机设备",
    "连接相机",
    "启停开关",
    "启用",
    "发送帧数",
    "采集帧数",
    "丢帧数",
)

_CAMERA_WRITE_TRIGGER_ATTRS: tuple[str, ...] = (
    "触发模式",
    "触发源",
    "触发极性",
    "触发延时",
    "连续采集",
    "曝光时间",
    "曝光",
    "增益",
    "帧率",
    "连接相机",
)


def _trigger_dir(cfg: RuntimeConfig) -> Path:
    return (cfg.state_dir / "cam_triggers").resolve()


def cam_native_status(
    cfg: RuntimeConfig,
    *,
    comp: str | None = None,
    url: str | None = None,
) -> CommandResult:
    """Read live camera component status, trigger/exposure config, and native CHECKIMGDEVICESTATUS."""
    from .. import host_client as hc
    from .. import native_client as nc
    from . import comm as comm_dom

    base = hc.discover_base(cfg.exe_path, url=url)
    all_comps = hc.get_components(base)
    if comp:
        if comp not in all_comps:
            raise UsageError(f"运行态中不存在相机组件: {comp}")
        targets = [comp]
    else:
        targets = [c for c in all_comps if any(h in c for h in ("相机", "图像源")) and not c.startswith("槽位连接线")]
        if not targets:
            raise UsageError("运行态组件树中未找到相机或图像源组件（请用 --comp 显式指定）")

    is_native = nc.is_native_url(base)
    cameras: list[dict[str, Any]] = []
    for cname in targets:
        info = hc.get_component_info(base, cname, allow_duplicates=True)
        attrs_map = {str(r.get("name") or ""): r.get("value") for r in info.get("attributes") or []}
        selected_attrs = {k: attrs_map[k] for k in _CAMERA_TRIGGER_ATTRS if k in attrs_map}
        dev_running: bool | None = None
        dev_source = "attribute_heuristic"
        if is_native:
            try:
                dev_running = bool(comm_dom.comm_image_device_status(cfg, cname).data.get("running"))
                dev_source = "COMMANAGER_CHECKIMGDEVICESTATUS"
            except Exception:
                dev_running = None
        cameras.append({
            "component": cname,
            "describe": info.get("describe") or "",
            "device_running": dev_running,
            "device_status_source": dev_source,
            "attributes": selected_attrs,
            "attribute_count": len(attrs_map),
        })

    lines = [f"相机运行态状态 ({'native_18066' if is_native else 'http_webapi'}): {len(cameras)} 台"]
    for row in cameras:
        lines.append(
            f"  - {row['component']} running={row['device_running']} "
            f"trigger={row['attributes'].get('触发模式', '-')} "
            f"frames={row['attributes'].get('采集帧数') or row['attributes'].get('发送帧数') or '-'}"
        )
    return CommandResult(
        data={
            "base": base,
            "transport": "native_18066" if is_native else "http_webapi",
            "count": len(cameras),
            "cameras": cameras,
        },
        text="\n".join(lines),
    )


def cam_trigger_save(
    cfg: RuntimeConfig,
    comp: str,
    *,
    name: str | None = None,
    url: str | None = None,
) -> CommandResult:
    """Snapshot live camera trigger/exposure/gain parameters under .state/cam_triggers/."""
    import re as _re
    import time as _time
    from .. import host_client as hc
    from .. import native_client as nc

    base = hc.discover_base(cfg.exe_path, url=url)
    info = hc.get_component_info(base, comp, allow_duplicates=True)
    attrs_map = {
        str(r.get("name") or ""): str(r.get("value") if r.get("value") is not None else "")
        for r in info.get("attributes") or []
        if not r.get("readonly")
    }
    captured = {k: attrs_map[k] for k in _CAMERA_WRITE_TRIGGER_ATTRS if k in attrs_map}
    if not captured:
        raise UsageError(f"组件 {comp} 未包含可保存的触发/曝光/相机配置属性")

    stamp = _time.strftime("%Y%m%d_%H%M%S")
    raw_label = (name or comp).strip()
    safe_label = _re.sub(r"[^0-9A-Za-z_\u4e00-\u9fff-]+", "_", raw_label).strip("_") or "camera"
    snap_id = f"trig_{safe_label}_{stamp}"
    tdir = _trigger_dir(cfg)
    tdir.mkdir(parents=True, exist_ok=True)
    out_file = tdir / f"{snap_id}.json"
    seq = 1
    while out_file.exists():
        snap_id = f"trig_{safe_label}_{stamp}_{seq}"
        out_file = tdir / f"{snap_id}.json"
        seq += 1

    payload = {
        "snapshot_id": snap_id,
        "component": comp,
        "created_at": _time.strftime("%Y-%m-%d %H:%M:%S"),
        "transport": "native_18066" if nc.is_native_url(base) else "http_webapi",
        "attributes": captured,
    }
    out_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return CommandResult(
        data={**payload, "path": str(out_file), "count": len(captured)},
        text=f"已保存相机触发配置 [{comp}] -> {snap_id} ({len(captured)} 项属性)",
    )


def cam_trigger_restore(
    cfg: RuntimeConfig,
    snapshot_id: str,
    *,
    strict: bool = True,
    apply: bool = False,
    url: str | None = None,
) -> CommandResult:
    """Preview or restore a saved camera trigger configuration snapshot with strict readback."""
    from .. import host_client as hc

    tdir = _trigger_dir(cfg)
    cand = Path(snapshot_id)
    if not cand.is_file():
        stem = snapshot_id[:-5] if snapshot_id.lower().endswith(".json") else snapshot_id
        cand = tdir / f"{stem}.json"
    if not cand.is_file():
        raise UsageError(f"未找到相机触发配置快照: {snapshot_id}")
    loaded = json.loads(cand.read_text(encoding="utf-8"))
    comp = str(loaded.get("component") or "")
    attrs = dict(loaded.get("attributes") or {})
    if not comp or not attrs:
        raise UsageError(f"相机触发配置快照损坏或为空: {cand}")

    pairs = [(f"{comp}.{k}", str(v)) for k, v in attrs.items()]
    if not apply:
        return CommandResult(
            data={
                "applied": False,
                "effect_tier": "previewed",
                "snapshot_id": loaded.get("snapshot_id") or cand.stem,
                "component": comp,
                "attributes": attrs,
                "path": str(cand),
            },
            text=f"预览恢复相机触发配置 [{comp}] ({len(pairs)} 项)，加 --apply 写入运行态",
        )

    base = hc.discover_base(cfg.exe_path, url=url)
    res = hc.set_attributes_verified(base, pairs, strict=strict)
    return CommandResult(
        data={
            "applied": True,
            "effect_tier": "runtime_verified",
            "snapshot_id": loaded.get("snapshot_id") or cand.stem,
            "component": comp,
            "writes": res["writes"],
            "transport": res.get("transport"),
            "readback_source": res.get("readback_source"),
            "path": str(cand),
        },
        text=f"已恢复相机触发配置 [{comp}]: {len(res['writes'])} 项并通过独立读回校验",
    )
