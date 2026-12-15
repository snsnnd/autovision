"""Self-contained Win64 ctypes client for Hikvision MVS (MvCameraControl.dll)."""

from __future__ import annotations

import ctypes
import ipaddress
import os
from ctypes import POINTER, Structure, byref, c_char, c_int, c_int64, c_ubyte, c_uint, c_uint64, c_ushort, c_void_p
from pathlib import Path
from typing import Any

from .errors import RuntimeFailure, UsageError

DEFAULT_MVS_DLL = Path(r"C:\Program Files (x86)\Common Files\MVS\Runtime\Win64_x64\MvCameraControl.dll")

MV_OK = 0
MV_GIGE_DEVICE = 0x00000001
MV_USB_DEVICE = 0x00000004
MV_MAX_DEVICE_NUM = 256
MV_ACCESS_Exclusive = 1
MV_IP_CFG_STATIC = 0x05000000
MV_IP_CFG_DHCP = 0x06000000
MV_IP_CFG_LLA = 0x04000000
MV_IMAGE_JPEG = 2
MV_IMAGE_BMP = 1
MV_IMAGE_PNG = 3


class MV_GIGE_DEVICE_INFO(Structure):
    _fields_ = [
        ("nIpCfgOption", c_uint),
        ("nIpCfgCurrent", c_uint),
        ("nCurrentIp", c_uint),
        ("nCurrentSubNetMask", c_uint),
        ("nDefultGateWay", c_uint),
        ("chManufacturerName", c_ubyte * 32),
        ("chModelName", c_ubyte * 32),
        ("chDeviceVersion", c_ubyte * 32),
        ("chManufacturerSpecificInfo", c_ubyte * 48),
        ("chSerialNumber", c_ubyte * 16),
        ("chUserDefinedName", c_ubyte * 16),
        ("nNetExport", c_uint),
        ("nHostIP", c_uint),
        ("nGenTLType", c_uint),
        ("nMulticastIP", c_uint),
        ("nMulticastPort", c_uint),
    ]


class _SpecialInfoUnion(ctypes.Union):
    _fields_ = [
        ("stGigEInfo", MV_GIGE_DEVICE_INFO),
        ("raw", c_ubyte * 604),
    ]


class MV_CC_DEVICE_INFO(Structure):
    _fields_ = [
        ("nMajorVer", c_ushort),
        ("nMinorVer", c_ushort),
        ("nMacAddrHigh", c_uint),
        ("nMacAddrLow", c_uint),
        ("nTLayerType", c_uint),
        ("nDevTypeInfo", c_uint),
        ("nReserved", c_uint * 3),
        ("SpecialInfo", _SpecialInfoUnion),
    ]


class MV_CC_DEVICE_INFO_LIST(Structure):
    _fields_ = [
        ("nDeviceNum", c_uint),
        ("pDeviceInfo", POINTER(MV_CC_DEVICE_INFO) * MV_MAX_DEVICE_NUM),
    ]


class MV_FRAME_OUT_INFO_EX(Structure):
    _fields_ = [
        ("nWidth", c_ushort),
        ("nHeight", c_ushort),
        ("enPixelType", c_uint),
        ("nFrameNum", c_uint),
        ("nDevTimeStampHigh", c_uint),
        ("nDevTimeStampLow", c_uint),
        ("nReserved0", c_uint),
        ("nHostTimeStamp", c_int64),
        ("nFrameLen", c_uint),
        ("nSecondCount", c_uint),
        ("nCycleCount", c_uint),
        ("nCycleOffset", c_uint),
        ("fGain", ctypes.c_float),
        ("fExposureTime", ctypes.c_float),
        ("nAverageBrightness", c_uint),
        ("nRed", c_uint),
        ("nGreen", c_uint),
        ("nBlue", c_uint),
        ("nFrameCounter", c_uint),
        ("nTriggerIndex", c_uint),
        ("nInput", c_uint),
        ("nOutput", c_uint),
        ("nOffsetX", c_ushort),
        ("nOffsetY", c_ushort),
        ("nChunkWidth", c_ushort),
        ("nChunkHeight", c_ushort),
        ("nLostPacket", c_uint),
        ("nUnparsedChunkNum", c_uint),
        ("pUnparsedChunkContent", c_void_p),
        ("nExtendWidth", c_uint),
        ("nExtendHeight", c_uint),
        ("nFrameLenEx", c_uint64),
        ("nExtraType", c_uint),
        ("nSubImageNum", c_uint),
        ("SubImageList", c_void_p),
        ("UserPtr", c_void_p),
        ("nFirstLineEncoderCount", c_uint),
        ("nLastLineEncoderCount", c_uint),
        ("nLastFrameFlag", c_uint),
        ("nReserved", c_uint * 23),
    ]


class MV_SAVE_IMAGE_TO_FILE_PARAM_EX(Structure):
    _fields_ = [
        ("nWidth", c_uint),
        ("nHeight", c_uint),
        ("enPixelType", c_uint),
        ("pData", POINTER(c_ubyte)),
        ("nDataLen", c_uint),
        ("enImageType", c_int),
        ("pcImagePath", ctypes.c_char_p),
        ("nQuality", c_uint),
        ("iMethodValue", c_int),
        ("nEndian", c_uint),
        ("nReserved", c_uint * 7),
    ]


class MVCC_INTVALUE_EX(Structure):
    _fields_ = [
        ("nCurValue", c_int64),
        ("nMax", c_int64),
        ("nMin", c_int64),
        ("nInc", c_int64),
        ("nReserved", c_uint * 16),
    ]


class MVCC_STRINGVALUE(Structure):
    _fields_ = [
        ("chCurValue", c_char * 256),
        ("nMaxLength", c_int64),
        ("nReserved", c_uint * 2),
    ]


def int_to_ip(val: int) -> str:
    return str(ipaddress.IPv4Address(int(val) & 0xFFFFFFFF))


def ip_to_int(ip_str: str) -> int:
    try:
        return int(ipaddress.IPv4Address(ip_str.strip()))
    except ipaddress.AddressValueError as exc:
        raise UsageError(f"无效 IPv4 地址: {ip_str}") from exc


def mac_str(high: int, low: int) -> str:
    val = ((int(high) & 0xFFFF) << 32) | (int(low) & 0xFFFFFFFF)
    return ":".join(f"{(val >> shift) & 0xFF:02X}" for shift in range(40, -1, -8))


def _decode_cbytes(buf: Any) -> str:
    raw = bytes(buf).split(b"\x00", 1)[0]
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc).strip()
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace").strip()


def _ip_cfg_label(cfg_val: int) -> str:
    if cfg_val == MV_IP_CFG_STATIC or (cfg_val & 0x80000000) or cfg_val == 5:
        return "static"
    if cfg_val == MV_IP_CFG_DHCP or (cfg_val & 0x40000000) or cfg_val == 6:
        return "dhcp"
    if cfg_val == MV_IP_CFG_LLA or (cfg_val & 0x20000000) or cfg_val == 4:
        return "lla"
    return f"0x{cfg_val:x}"


def _same_subnet(ip_a: str, ip_b: str, mask_str: str) -> bool:
    try:
        net_a = ipaddress.IPv4Interface(f"{ip_a}/{mask_str}").network
        net_b = ipaddress.IPv4Interface(f"{ip_b}/{mask_str}").network
        return net_a == net_b
    except Exception:
        return False


class MvsSdk:
    """Thin lifecycle-managed wrapper around ``MvCameraControl.dll``."""

    def __init__(self, dll_path: Path | None = None) -> None:
        self.dll_path = dll_path or Path(os.environ.get("VISION_MVS_DLL") or DEFAULT_MVS_DLL)
        if not self.dll_path.is_file():
            raise RuntimeFailure(
                f"未找到海康 MVS 运行库: {self.dll_path}（请安装 MVS Runtime 或设置 VISION_MVS_DLL）"
            )
        self.dll = ctypes.WinDLL(str(self.dll_path))
        self._bind_signatures()
        self._initialized = False

    def _bind_signatures(self) -> None:
        d = self.dll
        # Older MVS runtimes (for example MVS 2020) do not export the newer
        # global Initialize/Finalize entry points; the SDK works without them.
        # Keep them optional instead of failing at import-time binding.
        self._init_fn = getattr(d, "MV_CC_Initialize", None)
        self._finalize_fn = getattr(d, "MV_CC_Finalize", None)
        if self._init_fn is not None:
            self._init_fn.restype = c_uint
        if self._finalize_fn is not None:
            self._finalize_fn.restype = c_uint
        d.MV_CC_EnumDevices.argtypes = (c_uint, c_void_p)
        d.MV_CC_EnumDevices.restype = c_uint
        d.MV_CC_CreateHandle.argtypes = (POINTER(c_void_p), POINTER(MV_CC_DEVICE_INFO))
        d.MV_CC_CreateHandle.restype = c_uint
        d.MV_CC_DestroyHandle.argtypes = (c_void_p,)
        d.MV_CC_DestroyHandle.restype = c_uint
        d.MV_CC_OpenDevice.argtypes = (c_void_p, c_uint, c_ushort)
        d.MV_CC_OpenDevice.restype = c_uint
        d.MV_CC_CloseDevice.argtypes = (c_void_p,)
        d.MV_CC_CloseDevice.restype = c_uint
        d.MV_GIGE_ForceIpEx.argtypes = (c_void_p, c_uint, c_uint, c_uint)
        d.MV_GIGE_ForceIpEx.restype = c_uint
        d.MV_GIGE_SetIpConfig.argtypes = (c_void_p, c_uint)
        d.MV_GIGE_SetIpConfig.restype = c_uint
        d.MV_CC_SetStringValue.argtypes = (c_void_p, ctypes.c_char_p, ctypes.c_char_p)
        d.MV_CC_SetStringValue.restype = c_uint
        d.MV_CC_GetStringValue.argtypes = (c_void_p, ctypes.c_char_p, POINTER(MVCC_STRINGVALUE))
        d.MV_CC_GetStringValue.restype = c_uint
        d.MV_CC_GetIntValueEx.argtypes = (c_void_p, ctypes.c_char_p, POINTER(MVCC_INTVALUE_EX))
        d.MV_CC_GetIntValueEx.restype = c_uint
        d.MV_CC_SetEnumValue.argtypes = (c_void_p, ctypes.c_char_p, c_uint)
        d.MV_CC_SetEnumValue.restype = c_uint
        d.MV_CC_SetCommandValue.argtypes = (c_void_p, ctypes.c_char_p)
        d.MV_CC_SetCommandValue.restype = c_uint
        d.MV_CC_StartGrabbing.argtypes = (c_void_p,)
        d.MV_CC_StartGrabbing.restype = c_uint
        d.MV_CC_StopGrabbing.argtypes = (c_void_p,)
        d.MV_CC_StopGrabbing.restype = c_uint
        d.MV_CC_GetOneFrameTimeout.argtypes = (
            c_void_p,
            POINTER(c_ubyte),
            c_uint,
            POINTER(MV_FRAME_OUT_INFO_EX),
            c_uint,
        )
        d.MV_CC_GetOneFrameTimeout.restype = c_uint
        # IntStream export (MVS >= 4.x / 2021+). Old runtimes only expose the
        # deprecated MV_CC_SaveImageToFile; scanning still works without it.
        self._save_image_ex_fn = getattr(d, "MV_CC_SaveImageToFileEx", None)
        if self._save_image_ex_fn is not None:
            self._save_image_ex_fn.argtypes = (c_void_p, POINTER(MV_SAVE_IMAGE_TO_FILE_PARAM_EX))
            self._save_image_ex_fn.restype = c_uint

    def __enter__(self) -> "MvsSdk":
        if self._init_fn is not None:
            ret = self._init_fn()
            if ret != MV_OK:
                raise RuntimeFailure(f"MV_CC_Initialize 失败: 0x{ret:08x}")
        self._initialized = True
        return self

    def __exit__(self, *_args: Any) -> None:
        if self._initialized:
            try:
                if self._finalize_fn is not None:
                    self._finalize_fn()
            finally:
                self._initialized = False

    def enum_gige(self) -> list[tuple[MV_CC_DEVICE_INFO, dict[str, Any]]]:
        dev_list = MV_CC_DEVICE_INFO_LIST()
        ret = self.dll.MV_CC_EnumDevices(MV_GIGE_DEVICE, byref(dev_list))
        if ret != MV_OK:
            raise RuntimeFailure(f"MV_CC_EnumDevices 失败: 0x{ret:08x}")
        out: list[tuple[MV_CC_DEVICE_INFO, dict[str, Any]]] = []
        count = min(int(dev_list.nDeviceNum), MV_MAX_DEVICE_NUM)
        for idx in range(count):
            ptr = dev_list.pDeviceInfo[idx]
            if not ptr:
                continue
            info = MV_CC_DEVICE_INFO()
            ctypes.memmove(byref(info), ptr, ctypes.sizeof(MV_CC_DEVICE_INFO))
            gige = info.SpecialInfo.stGigEInfo
            cur_ip = int_to_ip(gige.nCurrentIp)
            mask = int_to_ip(gige.nCurrentSubNetMask)
            gw = int_to_ip(gige.nDefultGateWay)
            host_ip = int_to_ip(gige.nNetExport) if gige.nNetExport else int_to_ip(gige.nHostIP)
            row = {
                "index": idx,
                "mac": mac_str(info.nMacAddrHigh, info.nMacAddrLow),
                "ip": cur_ip,
                "mask": mask,
                "gateway": gw,
                "host_ip": host_ip,
                "same_subnet": _same_subnet(cur_ip, host_ip, mask),
                "ip_cfg": _ip_cfg_label(gige.nIpCfgCurrent),
                "manufacturer": _decode_cbytes(gige.chManufacturerName),
                "model": _decode_cbytes(gige.chModelName),
                "version": _decode_cbytes(gige.chDeviceVersion),
                "serial": _decode_cbytes(gige.chSerialNumber),
                "user_name": _decode_cbytes(gige.chUserDefinedName),
            }
            out.append((info, row))
        return out

    def force_ip(self, dev_info: MV_CC_DEVICE_INFO, ip: str, mask: str, gateway: str, *, persist_static: bool) -> None:
        handle = c_void_p()
        ret = self.dll.MV_CC_CreateHandle(byref(handle), byref(dev_info))
        if ret != MV_OK:
            raise RuntimeFailure(f"MV_CC_CreateHandle 失败: 0x{ret:08x}")
        try:
            ret = self.dll.MV_GIGE_ForceIpEx(handle, ip_to_int(ip), ip_to_int(mask), ip_to_int(gateway))
            if ret != MV_OK:
                raise RuntimeFailure(f"MV_GIGE_ForceIpEx 失败: 0x{ret:08x}")
            if persist_static:
                ret = self.dll.MV_GIGE_SetIpConfig(handle, MV_IP_CFG_STATIC)
                if ret != MV_OK:
                    raise RuntimeFailure(f"MV_GIGE_SetIpConfig(STATIC) 失败: 0x{ret:08x}")
        finally:
            self.dll.MV_CC_DestroyHandle(handle)

    def set_user_name(self, dev_info: MV_CC_DEVICE_INFO, name: str) -> str:
        clean = name.strip()
        if not clean:
            raise UsageError("相机名称不能为空")
        if len(clean.encode("utf-8")) > 15:
            raise UsageError("GigE DeviceUserID 最长不超过 15 字节（ASCII/UTF-8）")
        handle = c_void_p()
        ret = self.dll.MV_CC_CreateHandle(byref(handle), byref(dev_info))
        if ret != MV_OK:
            raise RuntimeFailure(f"MV_CC_CreateHandle 失败: 0x{ret:08x}")
        try:
            ret = self.dll.MV_CC_OpenDevice(handle, MV_ACCESS_Exclusive, 0)
            if ret != MV_OK:
                raise RuntimeFailure(f"MV_CC_OpenDevice 失败: 0x{ret:08x}")
            try:
                ret = self.dll.MV_CC_SetStringValue(handle, b"DeviceUserID", clean.encode("utf-8"))
                if ret != MV_OK:
                    raise RuntimeFailure(f"写入 DeviceUserID 失败: 0x{ret:08x}")
                val = MVCC_STRINGVALUE()
                if self.dll.MV_CC_GetStringValue(handle, b"DeviceUserID", byref(val)) == MV_OK:
                    return bytes(val.chCurValue).split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()
                return clean
            finally:
                self.dll.MV_CC_CloseDevice(handle)
        finally:
            self.dll.MV_CC_DestroyHandle(handle)

    def capture_preview(self, dev_info: MV_CC_DEVICE_INFO, out_path: Path, *, timeout_ms: int = 2000) -> dict[str, Any]:
        handle = c_void_p()
        ret = self.dll.MV_CC_CreateHandle(byref(handle), byref(dev_info))
        if ret != MV_OK:
            raise RuntimeFailure(f"MV_CC_CreateHandle 失败: 0x{ret:08x}")
        try:
            ret = self.dll.MV_CC_OpenDevice(handle, MV_ACCESS_Exclusive, 0)
            if ret != MV_OK:
                raise RuntimeFailure(f"MV_CC_OpenDevice 失败: 0x{ret:08x}")
            try:
                payload = MVCC_INTVALUE_EX()
                ret = self.dll.MV_CC_GetIntValueEx(handle, b"PayloadSize", byref(payload))
                buf_size = max(int(payload.nCurValue) if ret == MV_OK else 0, 4 * 1024 * 1024)
                # Ensure free-run or software trigger works reliably for single preview frame
                self.dll.MV_CC_SetEnumValue(handle, b"TriggerMode", 0)
                ret = self.dll.MV_CC_StartGrabbing(handle)
                if ret != MV_OK:
                    raise RuntimeFailure(f"MV_CC_StartGrabbing 失败: 0x{ret:08x}")
                try:
                    buf = (c_ubyte * buf_size)()
                    frame_info = MV_FRAME_OUT_INFO_EX()
                    ret = self.dll.MV_CC_GetOneFrameTimeout(handle, buf, buf_size, byref(frame_info), timeout_ms)
                    if ret != MV_OK:
                        raise RuntimeFailure(f"MV_CC_GetOneFrameTimeout 失败: 0x{ret:08x}")
                    out_path.parent.mkdir(parents=True, exist_ok=True)
                    if self._save_image_ex_fn is None:
                        raise RuntimeFailure(
                            "当前 MVS 运行库不支持 MV_CC_SaveImageToFileEx（需要 MVS 4.x+，"
                            "请升级 MVS Runtime 或改用运行中的 MVP 抓图）"
                        )
                    ext = out_path.suffix.lower()
                    img_type = MV_IMAGE_PNG if ext == ".png" else (MV_IMAGE_BMP if ext == ".bmp" else MV_IMAGE_JPEG)
                    save_param = MV_SAVE_IMAGE_TO_FILE_PARAM_EX()
                    save_param.nWidth = frame_info.nExtendWidth or frame_info.nWidth
                    save_param.nHeight = frame_info.nExtendHeight or frame_info.nHeight
                    save_param.enPixelType = frame_info.enPixelType
                    save_param.pData = buf
                    save_param.nDataLen = frame_info.nFrameLen
                    save_param.enImageType = img_type
                    save_param.pcImagePath = str(out_path).encode("mbcs", errors="replace")
                    save_param.nQuality = 90
                    save_param.iMethodValue = 2
                    ret = self._save_image_ex_fn(handle, byref(save_param))
                    if ret != MV_OK:
                        raise RuntimeFailure(f"MV_CC_SaveImageToFileEx 失败: 0x{ret:08x}")
                    return {
                        "path": str(out_path),
                        "width": int(save_param.nWidth),
                        "height": int(save_param.nHeight),
                        "frame_num": int(frame_info.nFrameNum),
                        "bytes": out_path.stat().st_size if out_path.is_file() else 0,
                    }
                finally:
                    self.dll.MV_CC_StopGrabbing(handle)
            finally:
                self.dll.MV_CC_CloseDevice(handle)
        finally:
            self.dll.MV_CC_DestroyHandle(handle)
