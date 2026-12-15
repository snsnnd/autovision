"""MVPlatform binary `.mem` template codec, multi-frame NCC averager, and shape mask builder."""

from __future__ import annotations

import re
import shutil
import struct
from pathlib import Path
from typing import Any, Sequence

from PIL import Image, ImageChops, ImageFilter

from .config import RuntimeConfig
from .errors import UsageError, ValidationError
from . import xml_store as xs

_HEADER_INTS = 26
_HEADER_BYTES = _HEADER_INTS * 4  # 104 bytes
_FOOTER_BYTES = 256
_VERIFY_RE = re.compile(rb"<VerifyFileLen>(\d{16})</VerifyFileLen>")


def parse_bbox(raw: str | Sequence[int]) -> tuple[int, int, int, int]:
    """Parse ``(x1,y1),(x2,y2)`` or ``x1,y1,x2,y2`` into normalized positive bounds."""
    if isinstance(raw, str):
        nums = [int(x) for x in re.findall(r"-?\d+", raw)]
    else:
        nums = [int(x) for x in raw]
    if len(nums) != 4:
        raise UsageError(f"裁剪区域需要 4 个整数 (x1,y1,x2,y2)，收到: {raw!r}")
    x1, y1, x2, y2 = nums
    if x2 <= x1 or y2 <= y1:
        raise UsageError(f"裁剪区域宽高必须为正數: ({x1},{y1},{x2},{y2})")
    return x1, y1, x2, y2


def encode_mem_bytes(
    gray_pixels: bytes,
    width: int,
    height: int,
    *,
    mode: str = "shape",
    mask_pixels: bytes | None = None,
    bbox: tuple[int, int, int, int] | None = None,
    anchor: tuple[int, int] | None = None,
) -> tuple[bytes, int]:
    """Encode grayscale pixels (and optional [0,255] mask) into MVPlatform `.mem` bytes.

    Returns ``(full_mem_bytes, xml_val_bytes)`` where ``xml_val_bytes = 104 + len(payload)``
    matches ``<Pt0-模板图像><Val>...</Val>`` in MVPlatform XML.
    """
    if mode not in ("shape", "ncc"):
        raise UsageError(f"mode 必须为 shape 或 ncc，收到: {mode}")
    if width <= 0 or height <= 0:
        raise UsageError(f"模板尺寸必须为正整数: {width}x{height}")
    expected = width * height
    if len(gray_pixels) != expected:
        raise UsageError(f"灰度像素长度 {len(gray_pixels)} 与尺寸 {width}x{height} ({expected}) 不匹配")

    if bbox is None:
        x1, y1, x2, y2 = 0, 0, width, height
    else:
        x1, y1, x2, y2 = bbox
        if (x2 - x1) != width or (y2 - y1) != height:
            raise UsageError(f"bbox 宽高 ({x2 - x1}x{y2 - y1}) 与像素尺寸 ({width}x{height}) 不一致")

    if anchor is None:
        ax, ay = width // 2, height // 2
    else:
        ax, ay = int(anchor[0]), int(anchor[1])

    if mode == "shape":
        if mask_pixels is None:
            norm_mask = bytes([255]) * expected
        else:
            if len(mask_pixels) != expected:
                raise UsageError(f"掩码长度 {len(mask_pixels)} 与尺寸 {expected} 不匹配")
            norm_mask = bytes(255 if b > 0 else 0 for b in mask_pixels)
        payload = gray_pixels + norm_mask
        has_mask_flag = 1
    else:
        payload = gray_pixels
        has_mask_flag = 0

    header = struct.pack(
        f"<{_HEADER_INTS}i",
        x1,
        y1,
        x2,
        y2,
        1,
        len(payload),
        has_mask_flag,
        ax,
        ay,
        *([0] * (_HEADER_INTS - 9)),
    )
    xml_val_bytes = _HEADER_BYTES + len(payload)
    total_len = xml_val_bytes + _FOOTER_BYTES
    verify_tag = f"<VerifyFileLen>{total_len:016d}</VerifyFileLen>\n".encode("ascii")
    footer = verify_tag + (b"\x00" * (_FOOTER_BYTES - len(verify_tag)))
    return header + payload + footer, xml_val_bytes


def inspect_mem_file(
    path: Path,
    *,
    export_image: Path | None = None,
    export_mask: Path | None = None,
) -> dict[str, Any]:
    """Decode and validate an existing MVPlatform `.mem` file and optionally export PNG previews."""
    p = Path(path).resolve()
    if not p.is_file():
        raise UsageError(f".mem 文件不存在: {p}")
    data = p.read_bytes()
    if len(data) < _HEADER_BYTES + _FOOTER_BYTES:
        raise ValidationError(f".mem 文件过短（{len(data)} bytes）: {p}")

    ints = struct.unpack(f"<{_HEADER_INTS}i", data[:_HEADER_BYTES])
    x1, y1, x2, y2, plane_flag, payload_sz, mask_flag, ax, ay = ints[:9]
    w, h = x2 - x1, y2 - y1
    footer = data[-_FOOTER_BYTES:]
    m = _VERIFY_RE.search(footer)
    declared_total = int(m.group(1)) if m else None

    expected_min = _HEADER_BYTES + payload_sz + _FOOTER_BYTES
    if w <= 0 or h <= 0 or payload_sz <= 0 or len(data) < expected_min:
        raise ValidationError(f".mem 头部字段或载荷长度异常: bbox=({x1},{y1},{x2},{y2}), payload_sz={payload_sz}, file_len={len(data)}")

    ratio = payload_sz / float(w * h)
    mode = "shape" if (payload_sz == 2 * w * h or mask_flag == 1 and payload_sz >= 2 * w * h) else (
        "ncc" if payload_sz == w * h else f"custom({ratio:.2f}x)"
    )

    payload = data[_HEADER_BYTES : _HEADER_BYTES + payload_sz]
    gray_buf = payload[: w * h]
    mask_buf = payload[w * h : 2 * w * h] if payload_sz >= 2 * w * h else None

    if export_image is not None:
        out_img = Path(export_image).resolve()
        out_img.parent.mkdir(parents=True, exist_ok=True)
        Image.frombytes("L", (w, h), gray_buf).save(out_img, format="PNG")
    if export_mask is not None and mask_buf is not None:
        out_msk = Path(export_mask).resolve()
        out_msk.parent.mkdir(parents=True, exist_ok=True)
        Image.frombytes("L", (w, h), mask_buf).save(out_msk, format="PNG")

    active_mask_px = sum(1 for b in mask_buf if b > 0) if mask_buf is not None else None
    return {
        "path": str(p),
        "file_bytes": len(data),
        "xml_val_bytes": _HEADER_BYTES + payload_sz,
        "footer_verify_len": declared_total,
        "verify_len_ok": declared_total == len(data),
        "mode": mode,
        "bbox": [x1, y1, x2, y2],
        "width": w,
        "height": h,
        "plane_flag": plane_flag,
        "has_mask_flag": mask_flag,
        "anchor": [ax, ay],
        "payload_bytes": payload_sz,
        "mask_active_pixels": active_mask_px,
        "mask_active_ratio": round(active_mask_px / float(w * h), 4) if active_mask_px is not None else None,
        "exported_image": str(Path(export_image).resolve()) if export_image else None,
        "exported_mask": str(Path(export_mask).resolve()) if (export_mask and mask_buf is not None) else None,
    }


def _load_crop_gray(path: Path, bbox: tuple[int, int, int, int] | None) -> tuple[Image.Image, tuple[int, int, int, int]]:
    if not path.is_file():
        raise UsageError(f"输入图像不存在: {path}")
    with Image.open(path) as im:
        gray = im.convert("L")
        if bbox is None:
            used_box = (0, 0, gray.width, gray.height)
            cropped = gray.copy()
        else:
            x1, y1, x2, y2 = bbox
            if x1 < 0 or y1 < 0 or x2 > gray.width or y2 > gray.height:
                raise UsageError(f"裁剪框 ({x1},{y1},{x2},{y2}) 超出图像范围 ({gray.width}x{gray.height}): {path.name}")
            used_box = (x1, y1, x2, y2)
            cropped = gray.crop(used_box)
    return cropped, used_box


def _best_shift_sad(ref_bytes: bytes, cand_img: Image.Image, w: int, h: int, max_shift: int) -> tuple[int, int, float]:
    """Find small integer translation (dx, dy) minimizing L1/SAD over interior margin."""
    if max_shift <= 0:
        return 0, 0, 0.0
    margin_x = min(max_shift, max(0, (w - 4) // 4))
    margin_y = min(max_shift, max(0, (h - 4) // 4))
    if margin_x == 0 and margin_y == 0:
        return 0, 0, 0.0

    # Fast stride sampling keeps pure-Python alignment instant even on large patches
    step_y = max(1, (h - 2 * margin_y) // 40)
    step_x = max(1, (w - 2 * margin_x) // 40)
    cand_bytes = cand_img.tobytes()

    best_score = float("inf")
    best_dx, best_dy = 0, 0
    for dy in range(-margin_y, margin_y + 1):
        for dx in range(-margin_x, margin_x + 1):
            sad = 0
            cnt = 0
            for y in range(margin_y, h - margin_y, step_y):
                row_ref = y * w
                row_cand = (y - dy) * w
                for x in range(margin_x, w - margin_x, step_x):
                    sad += abs(ref_bytes[row_ref + x] - cand_bytes[row_cand + (x - dx)])
                    cnt += 1
            mean_sad = sad / float(cnt or 1)
            if mean_sad < best_score:
                best_score = mean_sad
                best_dx, best_dy = dx, dy
    return best_dx, best_dy, round(best_score, 3)


def make_shape_template(
    *,
    image_path: Path,
    out_mem: Path,
    mask_path: Path | None = None,
    bbox: tuple[int, int, int, int] | None = None,
    threshold: int | None = None,
    invert: bool = False,
    morph_close: bool = False,
    anchor: tuple[int, int] | None = None,
    preview_path: Path | None = None,
) -> dict[str, Any]:
    """Build a ``形状匹配工具`` `.mem` from gray image + explicit or auto-thresholded [0,255] mask."""
    gray_img, used_box = _load_crop_gray(image_path, bbox)
    w, h = gray_img.size

    if mask_path is not None:
        with Image.open(mask_path) as m_probe:
            mask_size = m_probe.size
        mask_img, _ = _load_crop_gray(mask_path, bbox if mask_size != (w, h) else None)
        if mask_img.size != (w, h):
            raise UsageError(f"掩码尺寸 {mask_img.size} 与图像裁剪尺寸 {(w, h)} 不一致")
        mask_bytes = bytes(255 if px >= 128 else 0 for px in mask_img.tobytes())
        mask_source = f"file:{mask_path.name}"
    elif threshold is not None:
        th = int(threshold)
        raw = gray_img.tobytes()
        mask_img = Image.frombytes(
            "L",
            (w, h),
            bytes((0 if b >= th else 255) if invert else (255 if b >= th else 0) for b in raw),
        )
        if morph_close:
            mask_img = mask_img.filter(ImageFilter.MaxFilter(3)).filter(ImageFilter.MinFilter(3))
        mask_bytes = bytes(255 if px >= 128 else 0 for px in mask_img.tobytes())
        mask_source = f"threshold:{th}{'_inv' if invert else ''}{'_close' if morph_close else ''}"
    else:
        mask_bytes = bytes([255]) * (w * h)
        mask_source = "full_rect"

    gray_bytes = gray_img.tobytes()
    mem_bytes, xml_val = encode_mem_bytes(
        gray_bytes,
        w,
        h,
        mode="shape",
        mask_pixels=mask_bytes,
        bbox=used_box,
        anchor=anchor,
    )
    out_p = Path(out_mem).resolve()
    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_p.write_bytes(mem_bytes)

    if preview_path is not None:
        _save_shape_preview(gray_img, mask_bytes, Path(preview_path).resolve())

    active_cnt = sum(1 for b in mask_bytes if b > 0)
    return {
        "mode": "shape",
        "target_tool_type": "形状匹配工具",
        "mem_path": str(out_p),
        "mem_bytes": len(mem_bytes),
        "xml_val_bytes": xml_val,
        "width": w,
        "height": h,
        "bbox": list(used_box),
        "mask_source": mask_source,
        "mask_active_pixels": active_cnt,
        "mask_active_ratio": round(active_cnt / float(w * h), 4),
        "preview_path": str(Path(preview_path).resolve()) if preview_path else None,
    }


def _save_shape_preview(gray_img: Image.Image, mask_bytes: bytes, out_path: Path) -> None:
    w, h = gray_img.size
    rgb_orig = gray_img.convert("RGB")
    g_bytes = gray_img.tobytes()
    overlay_buf = bytearray(w * h * 3)
    for i in range(w * h):
        v = g_bytes[i]
        if mask_bytes[i] > 0:
            overlay_buf[3 * i] = min(255, int(v * 0.45))
            overlay_buf[3 * i + 1] = min(255, int(v * 0.65) + 90)
            overlay_buf[3 * i + 2] = min(255, int(v * 0.45))
        else:
            overlay_buf[3 * i] = int(v * 0.35)
            overlay_buf[3 * i + 1] = int(v * 0.35)
            overlay_buf[3 * i + 2] = int(v * 0.35)
    rgb_mask = Image.frombytes("RGB", (w, h), bytes(overlay_buf))
    combined = Image.new("RGB", (w * 2 + 8, h), (20, 22, 28))
    combined.paste(rgb_orig, (0, 0))
    combined.paste(rgb_mask, (w + 8, 0))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    combined.save(out_path, format="PNG")


def make_ncc_template(
    *,
    image_paths: Sequence[Path],
    out_mem: Path,
    bbox: tuple[int, int, int, int] | None = None,
    align_shift: int = 8,
    denoise_radius: float = 0.6,
    anchor: tuple[int, int] | None = None,
    preview_path: Path | None = None,
) -> dict[str, Any]:
    """Build a ``模版匹配工具`` NCC `.mem` by aligning & averaging multi-frame ROI crops + light denoise."""
    if not image_paths:
        raise UsageError("make_ncc_template 至少需要提供 1 张图像")

    crops: list[Image.Image] = []
    used_box: tuple[int, int, int, int] | None = None
    for idx, p in enumerate(image_paths):
        crop, box = _load_crop_gray(Path(p), bbox)
        if idx == 0:
            used_box = box
        elif crop.size != crops[0].size:
            raise UsageError(f"第 {idx + 1} 张图裁剪尺寸 {crop.size} 与首张 {crops[0].size} 不一致")
        crops.append(crop)

    assert used_box is not None
    w, h = crops[0].size
    ref_bytes = crops[0].tobytes()
    accum = [float(b) for b in ref_bytes]
    alignments: list[dict[str, Any]] = [{"frame": str(image_paths[0]), "dx": 0, "dy": 0, "sad": 0.0}]

    for idx in range(1, len(crops)):
        cand = crops[idx]
        dx, dy, sad = _best_shift_sad(ref_bytes, cand, w, h, align_shift)
        shifted = ImageChops.offset(cand, dx, dy) if (dx != 0 or dy != 0) else cand
        s_bytes = shifted.tobytes()
        # Near borders shifted pixels wrap in ImageChops.offset; clamp border fallback to ref_bytes
        for y in range(h):
            row_off = y * w
            in_y = (0 <= y - dy < h)
            for x in range(w):
                if in_y and (0 <= x - dx < w):
                    accum[row_off + x] += s_bytes[row_off + x]
                else:
                    accum[row_off + x] += ref_bytes[row_off + x]
        alignments.append({"frame": str(image_paths[idx]), "dx": dx, "dy": dy, "sad": sad})

    n = float(len(crops))
    mean_bytes = bytes(max(0, min(255, int(round(v / n)))) for v in accum)
    mean_img = Image.frombytes("L", (w, h), mean_bytes)
    if denoise_radius > 0:
        mean_img = mean_img.filter(ImageFilter.GaussianBlur(radius=float(denoise_radius)))

    final_bytes = mean_img.tobytes()
    mem_bytes, xml_val = encode_mem_bytes(
        final_bytes,
        w,
        h,
        mode="ncc",
        bbox=used_box,
        anchor=anchor,
    )
    out_p = Path(out_mem).resolve()
    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_p.write_bytes(mem_bytes)

    if preview_path is not None:
        pv = Path(preview_path).resolve()
        pv.parent.mkdir(parents=True, exist_ok=True)
        mean_img.save(pv, format="PNG")

    return {
        "mode": "ncc",
        "target_tool_type": "模版匹配工具",
        "frame_count": len(crops),
        "align_shift": align_shift,
        "denoise_radius": denoise_radius,
        "alignments": alignments,
        "mem_path": str(out_p),
        "mem_bytes": len(mem_bytes),
        "xml_val_bytes": xml_val,
        "width": w,
        "height": h,
        "bbox": list(used_box),
        "preview_path": str(Path(preview_path).resolve()) if preview_path else None,
    }


def attach_mem_to_project(
    cfg: RuntimeConfig,
    project: str,
    tool_instance: str,
    mem_path: Path,
    *,
    slot_name: str = "Pt0-模板图像",
    apply: bool = False,
) -> dict[str, Any]:
    """Attach a validated `.mem` file to ``<project>/<tool_instance>-<slot_name>.mem`` and update XML cleanly."""
    mem_info = inspect_mem_file(mem_path)
    proj_path = cfg.resolve_project_file(project)
    doc = xs.ProjectDocument.open(proj_path)
    comps = doc._comps()
    if tool_instance not in comps:
        raise UsageError(f"工程 {proj_path.stem} 中不存在组件/工具: {tool_instance}")

    if tool_instance.startswith("形状匹配工具-") and mem_info["mode"] != "shape":
        raise ValidationError(f"形状匹配工具需要 mode=shape 的双平面 .mem，当前为 {mem_info['mode']}")
    if tool_instance.startswith("模版匹配工具-") and mem_info["mode"] != "ncc":
        raise ValidationError(f"模版匹配工具需要 mode=ncc 的灰度 .mem，当前为 {mem_info['mode']}")

    blk = comps[tool_instance]
    own = xs.own_text(blk)
    cur_list = xs.get_list(own, "模板列表") if "<模板列表" in own else []
    new_list = list(cur_list) if slot_name in cur_list else (list(cur_list) + [slot_name])
    doc.set_component_prop(tool_instance, "模板列表", ";".join(new_list))
    if "<模板个数" in own:
        doc.set_component_prop(tool_instance, "模板个数", str(len(new_list)))

    val_str = str(mem_info["xml_val_bytes"])
    if f"<{slot_name}" in xs.own_text(doc._comps()[tool_instance]):
        doc.set_component_prop(tool_instance, slot_name, val_str)
    else:
        cur_blk = doc._comps()[tool_instance]
        nl = xs.newline_of(cur_blk)
        prop_block = (
            f"<{slot_name} type=\"1\">{nl}"
            f"<Val>{val_str}</Val>{nl}"
            f"<UILevel>0</UILevel>{nl}"
            f"</{slot_name}>{nl}"
        )
        insert_pos = cur_blk.rfind("</Component>")
        if insert_pos < 0:
            raise ValidationError(f"工具 XML 块格式异常: {tool_instance}")
        new_blk = cur_blk[:insert_pos] + prop_block + cur_blk[insert_pos:]
        doc._replace_block(tool_instance, new_blk)
        doc.actions.append(f"新增属性 {tool_instance}.{slot_name} = {val_str}")

    companion_dir = proj_path.with_suffix("")
    dest_mem = (companion_dir / f"{tool_instance}-{slot_name}.mem").resolve()

    outcome = doc.commit(apply=apply, backup_root=cfg.backup_dir, strict=True)
    if apply:
        companion_dir.mkdir(parents=True, exist_ok=True)
        if dest_mem.is_file() and outcome.get("backup_dir"):
            shutil.copy2(dest_mem, Path(outcome["backup_dir"]) / dest_mem.name)
        shutil.copy2(Path(mem_path), dest_mem)

    outcome["tool"] = tool_instance
    outcome["slot_name"] = slot_name
    outcome["dest_mem"] = str(dest_mem)
    outcome["mem"] = mem_info
    return outcome
