"""Win32 SPSC Shared Memory Ring + seq-lock atomic frame bundle transport.

Provides lock-free, non-blocking single-producer (MVPlatform TCC C script) ->
single-consumer (vision_cli daemon collector / snap) frame + metrics delivery
with mathematical torn-read detection via even/odd sequence locks.
"""

from __future__ import annotations

import ctypes
import json
import mmap
import re
import struct
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

RING_MAGIC = 0x4D565231  # 'MVR1'
SLOT_MAGIC = 0x4D565331  # 'MVS1'
RING_VERSION = 1
DEFAULT_SLOT_COUNT = 4
DEFAULT_SLOT_BYTES = 4 * 1024 * 1024  # 4 MiB per slot

RING_HDR_STRUCT = struct.Struct("<IIIIQQ")          # 32 bytes
SLOT_HDR_STRUCT = struct.Struct("<QQQIIIIIIII")     # 56 bytes
RING_HDR_SIZE = RING_HDR_STRUCT.size
SLOT_HDR_SIZE = SLOT_HDR_STRUCT.size


def normalize_shm_name(name: str) -> str:
    raw = str(name or "").strip()
    if not raw:
        raise ValueError("共享内存名称不能为空")
    if raw.startswith(("Local\\", "Global\\")):
        return raw
    safe = re.sub(r"[^0-9A-Za-z_.-]+", "_", raw).strip("_") or "default"
    return f"Local\\vcli_atomic_{safe}"


@dataclass(frozen=True)
class AtomicShmFrame:
    """One verified atomic image + metrics frame extracted under seq-lock."""

    shm_name: str
    slot_index: int
    seq: int
    inspection_id: int
    timestamp_us: int
    width: int
    height: int
    bpp: int
    pixels: bytes
    metrics: dict[str, Any]
    atomic: bool = True
    sync_status: str = "exact"


def encode_png_bytes(width: int, height: int, bpp: int, pixels: bytes) -> bytes:
    """Encode raw top-down MONO8/BGR24/RGB24/BGRA32 pixels cleanly into PNG bytes."""
    import io
    from PIL import Image

    if bpp == 1:
        im = Image.frombytes("L", (width, height), pixels)
    elif bpp == 3:
        im = Image.frombytes("RGB", (width, height), pixels, "raw", "BGR")
    elif bpp == 4:
        im = Image.frombytes("RGBA", (width, height), pixels, "raw", "BGRA")
    else:
        raise ValueError(f"不支持的像素通道数 bpp={bpp}")
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


class ShmRingWriter:
    """SPSC Shared Memory Ring writer implementing the seq-lock commit protocol."""

    def __init__(
        self,
        name: str,
        *,
        slot_count: int = DEFAULT_SLOT_COUNT,
        slot_bytes: int = DEFAULT_SLOT_BYTES,
    ) -> None:
        if slot_count < 2 or slot_count > 64:
            raise ValueError("slot_count 必须在 2..64 之间")
        if slot_bytes < 4096:
            raise ValueError("slot_bytes 必须 >= 4096")
        self.shm_name = normalize_shm_name(name)
        self.slot_count = int(slot_count)
        self.slot_bytes = int(slot_bytes)
        self.total_bytes = RING_HDR_SIZE + self.slot_count * self.slot_bytes
        self._mmap = mmap.mmap(-1, self.total_bytes, tagname=self.shm_name, access=mmap.ACCESS_WRITE)
        self._write_cursor = 0
        self._inspection_id = 0
        # Zero-initialize ring header & slot headers
        RING_HDR_STRUCT.pack_into(
            self._mmap, 0, RING_MAGIC, RING_VERSION, self.slot_count, self.slot_bytes, 0, 0
        )
        for idx in range(self.slot_count):
            off = RING_HDR_SIZE + idx * self.slot_bytes
            self._mmap[off : off + SLOT_HDR_SIZE] = b"\x00" * SLOT_HDR_SIZE

    def write_frame(
        self,
        *,
        width: int,
        height: int,
        bpp: int,
        pixels: bytes,
        metrics: Mapping[str, Any] | None = None,
        timestamp_us: int = 0,
        inspection_id: int | None = None,
        flags: int = 0,
    ) -> int:
        if width <= 0 or height <= 0 or bpp not in (1, 3, 4):
            raise ValueError(f"非法图像尺寸/通道: {width}x{height} bpp={bpp}")
        expected_img = int(width) * int(height) * int(bpp)
        if len(pixels) < expected_img:
            raise ValueError(f"像素字节不足: {len(pixels)} < {expected_img}")
        json_raw = json.dumps(dict(metrics or {}), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if SLOT_HDR_SIZE + expected_img + len(json_raw) > self.slot_bytes:
            raise ValueError("帧载荷超出单槽最大容量")

        slot_idx = self._write_cursor % self.slot_count
        slot_off = RING_HDR_SIZE + slot_idx * self.slot_bytes
        cur_seq = struct.unpack_from("<Q", self._mmap, slot_off)[0]
        if cur_seq & 1:
            cur_seq += 1
        busy_seq = cur_seq + 1
        commit_seq = cur_seq + 2

        self._inspection_id = int(inspection_id) if inspection_id is not None else (self._inspection_id + 1)

        # 1. Enter odd seq (writer active)
        struct.pack_into("<Q", self._mmap, slot_off, busy_seq)
        # 2. Write metadata + payload
        SLOT_HDR_STRUCT.pack_into(
            self._mmap,
            slot_off,
            busy_seq,
            self._inspection_id,
            int(timestamp_us),
            SLOT_MAGIC,
            int(width),
            int(height),
            int(bpp),
            expected_img,
            len(json_raw),
            int(flags),
            0,
        )
        p_start = slot_off + SLOT_HDR_SIZE
        self._mmap[p_start : p_start + expected_img] = pixels[:expected_img]
        j_start = p_start + expected_img
        self._mmap[j_start : j_start + len(json_raw)] = json_raw
        # 3. Commit even seq + update ring write_cursor
        struct.pack_into("<Q", self._mmap, slot_off, commit_seq)
        self._write_cursor += 1
        struct.pack_into("<Q", self._mmap, 16, self._write_cursor)
        return self._inspection_id

    def close(self) -> None:
        if getattr(self, "_mmap", None) is not None:
            try:
                self._mmap.close()
            except Exception:
                pass
            self._mmap = None  # type: ignore[assignment]

    def __enter__(self) -> "ShmRingWriter":
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()


class ShmRingReader:
    """Lock-free seq-lock reader for Win32 SPSC Shared Memory Ring buffers."""

    def __init__(self, name: str) -> None:
        self.shm_name = normalize_shm_name(name)
        self._mmap: mmap.mmap | None = None
        self.slot_count: int = 0
        self.slot_bytes: int = 0
        self.total_bytes: int = 0
        self._last_inspection_id: int = 0

    def _ensure_open(self) -> mmap.mmap:
        if self._mmap is not None:
            return self._mmap
        if sys.platform == "win32":
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenFileMappingW.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p]
            kernel32.OpenFileMappingW.restype = ctypes.c_void_p
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_int
            file_map_read = 0x0004
            hmap = kernel32.OpenFileMappingW(file_map_read, 0, self.shm_name)
            if not hmap:
                err = ctypes.get_last_error()
                if err == 2:  # ERROR_FILE_NOT_FOUND
                    raise FileNotFoundError(f"共享内存尚未创建: {self.shm_name}")
                raise OSError(err, f"打开共享内存失败: {self.shm_name}")
            kernel32.CloseHandle(hmap)
        # On Windows, mmap(-1, size, tagname=...) requires >0 length; probe header first.
        probe = mmap.mmap(-1, RING_HDR_SIZE, tagname=self.shm_name, access=mmap.ACCESS_READ)
        try:
            magic, ver, scount, sbytes, _cursor, _res = RING_HDR_STRUCT.unpack_from(probe, 0)
            if magic != RING_MAGIC or ver != RING_VERSION:
                raise RuntimeError(f"共享内存头魔数/版本不匹配: magic={magic:#x}, ver={ver}")
            if scount < 1 or scount > 64 or sbytes < 4096:
                raise RuntimeError(f"共享内存参数非法: slots={scount}, slot_bytes={sbytes}")
            self.slot_count = int(scount)
            self.slot_bytes = int(sbytes)
            self.total_bytes = RING_HDR_SIZE + self.slot_count * self.slot_bytes
        finally:
            probe.close()
        self._mmap = mmap.mmap(-1, self.total_bytes, tagname=self.shm_name, access=mmap.ACCESS_READ)
        return self._mmap

    def _read_slot_seqlock(self, mm: mmap.mmap, slot_idx: int) -> AtomicShmFrame | None:
        slot_off = RING_HDR_SIZE + slot_idx * self.slot_bytes
        s1 = struct.unpack_from("<Q", mm, slot_off)[0]
        if s1 == 0 or (s1 & 1):
            return None
        (
            _s_hdr,
            inspection_id,
            timestamp_us,
            slot_magic,
            width,
            height,
            bpp,
            img_bytes,
            json_bytes,
            _flags,
            _res,
        ) = SLOT_HDR_STRUCT.unpack_from(mm, slot_off)
        if slot_magic != SLOT_MAGIC or inspection_id == 0:
            return None
        if width == 0 or height == 0 or bpp not in (1, 3, 4):
            return None
        expected_img = width * height * bpp
        if img_bytes != expected_img or SLOT_HDR_SIZE + img_bytes + json_bytes > self.slot_bytes:
            return None
        p_start = slot_off + SLOT_HDR_SIZE
        pixels = bytes(mm[p_start : p_start + img_bytes])
        json_raw = bytes(mm[p_start + img_bytes : p_start + img_bytes + json_bytes])
        s2 = struct.unpack_from("<Q", mm, slot_off)[0]
        if s1 != s2 or (s2 & 1):
            return None
        parsed_metrics: dict[str, Any] = {}
        if json_raw:
            try:
                try:
                    json_text = json_raw.decode("utf-8")
                except UnicodeDecodeError:
                    json_text = json_raw.decode("gbk", errors="replace")
                loaded = json.loads(json_text)
                if isinstance(loaded, dict):
                    parsed_metrics = loaded
            except Exception:
                return None
        return AtomicShmFrame(
            shm_name=self.shm_name,
            slot_index=slot_idx,
            seq=s2,
            inspection_id=inspection_id,
            timestamp_us=timestamp_us,
            width=width,
            height=height,
            bpp=bpp,
            pixels=pixels,
            metrics=parsed_metrics,
        )

    def read_latest(self, *, only_new: bool = False) -> AtomicShmFrame | None:
        """Read the highest committed inspection_id frame cleanly without tearing."""
        mm = self._ensure_open()
        best: AtomicShmFrame | None = None
        for idx in range(self.slot_count):
            for _attempt in range(3):
                frame = self._read_slot_seqlock(mm, idx)
                if frame is not None:
                    if best is None or frame.inspection_id > best.inspection_id:
                        best = frame
                    break
        if best is None:
            return None
        if only_new and best.inspection_id <= self._last_inspection_id:
            return None
        if best.inspection_id > self._last_inspection_id:
            self._last_inspection_id = best.inspection_id
        return best

    def drain_new(self) -> list[AtomicShmFrame]:
        """Collect all committed frames newer than last seen inspection_id, sorted oldest -> newest."""
        mm = self._ensure_open()
        frames: list[AtomicShmFrame] = []
        for idx in range(self.slot_count):
            for _attempt in range(3):
                frame = self._read_slot_seqlock(mm, idx)
                if frame is not None:
                    if frame.inspection_id > self._last_inspection_id:
                        frames.append(frame)
                    break
        frames.sort(key=lambda f: f.inspection_id)
        if frames:
            self._last_inspection_id = frames[-1].inspection_id
        return frames

    def close(self) -> None:
        if self._mmap is not None:
            try:
                self._mmap.close()
            except Exception:
                pass
            self._mmap = None

    def __enter__(self) -> "ShmRingReader":
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()


_SHM_DEFINE_RE = re.compile(r"VCLI_RING_MAGIC\s+0x4D565231", re.IGNORECASE)
_SHM_SET_ATTR_RE = re.compile(r'SET_ATTR_VAL\s*\(\s*"SHM名称"\s*,\s*"([^"]+)"\s*\)')


def is_shm_live(name: str) -> bool:
    """Return True if an initialized Win32 SHM Ring exists right now without creating ghost sections."""
    try:
        with ShmRingReader(name) as reader:
            reader._ensure_open()
            return True
    except (FileNotFoundError, OSError, RuntimeError, ValueError):
        return False


def _decode_script_text(raw: bytes) -> str:
    for enc in ("utf-8-sig", "gbk", "utf-8"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("gbk", errors="replace")


def _extract_shm_from_c_file(cpath: Path) -> str | None:
    if not cpath.is_file():
        return None
    try:
        txt = _decode_script_text(cpath.read_bytes())
    except OSError:
        return None
    if not _SHM_DEFINE_RE.search(txt):
        return None
    m = _SHM_SET_ATTR_RE.search(txt)
    if not m:
        return normalize_shm_name(cpath.stem)
    raw = m.group(1).replace("\\\\", "\\").strip()
    return normalize_shm_name(raw or cpath.stem)


def discover_project_shm_names(cfg: Any, project: str) -> list[str]:
    """Discover configured atomic-shm ring names for a project from its XML and companion .c scripts."""
    proj_raw = str(project or "").strip()
    if not proj_raw:
        return []
    stem = Path(proj_raw).stem
    proj_dir = Path(cfg.project_dir)
    xml_path = Path(proj_raw) if proj_raw.lower().endswith(".xml") and Path(proj_raw).is_file() else (proj_dir / f"{stem}.xml")
    script_dir = xml_path.parent / stem

    found: list[str] = []
    seen: set[str] = set()

    def _add(val: str | None) -> None:
        if not val:
            return
        try:
            norm = normalize_shm_name(val)
        except ValueError:
            return
        if norm not in seen:
            seen.add(norm)
            found.append(norm)

    if xml_path.is_file():
        try:
            tree = ET.parse(xml_path)
            root = tree.getroot()
            for elem in root.iter():
                props: dict[str, str] = {}
                for child in elem:
                    if child.tag in ("Property", "property", "Attr", "attr"):
                        pname = child.attrib.get("Name") or child.attrib.get("name") or ""
                        pval = child.attrib.get("Value") or child.attrib.get("value") or child.attrib.get("Val") or ""
                        if pname:
                            props[pname] = pval
                if not props and ("Name" in elem.attrib and ("Value" in elem.attrib or "Val" in elem.attrib)):
                    continue
                src_val = props.get("组件源代码文件", "").strip()
                shm_prop = props.get("SHM名称", "").strip()
                if shm_prop:
                    _add(shm_prop)
                elif src_val:
                    cand = Path(src_val)
                    if not cand.is_absolute():
                        cand = script_dir / cand.name if (script_dir / cand.name).is_file() else (Path(cfg.bin_dir) / "Com_dll" / cand.name)
                    _add(_extract_shm_from_c_file(cand))
        except Exception:
            pass

    if script_dir.is_dir():
        for cpath in sorted(script_dir.glob("*.c")):
            _add(_extract_shm_from_c_file(cpath))

    return found
