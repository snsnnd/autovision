# -*- coding: utf-8 -*-
"""一次取“图 + 关键指标”，供 agent 验证一次运行结果。

对应四层模型里的“证据层”：结构改完、参数调完，用 snap 判断有没有效果。
"""
from __future__ import annotations

import datetime
import hashlib
import json
import math
import os
import struct
import sys
import time
import zlib

from . import attrops, errors, frameops

DEFAULT_ATTRS = ["总处理时间", "是否合格", "错误对象列表", "检测数量", "发送帧数", "帧率fps"]
_COUNTERS = frameops.FRAME_COUNTERS
DEFAULT_IMAGE = "输出图像"


_IMAGE_NAMES = ("输出图像", "结果图像", "处理后图像", "图像", "输入图像")


def _image_candidates(available: list[str], preferred: str | None = None,
                      tool: bool = False) -> list[str]:
    """挑可取的图像属性（按固定候选名，不做“名字含图像”的模糊试探）。

    实测：`get-component-image` 对非图像属性也返回空数组，但会往平台日志写一行
    `不是图像属性`；模糊试探只会污染日志、拖慢响应。所以这里只试平台确实定义过的
    图像属性名，全空时再用 `_empty_image_notes` + 日志原因说明。
    """
    if preferred:
        return [preferred] if preferred in available else []
    return [n for n in _IMAGE_NAMES if n in available]


def _empty_image_notes(base: str, comp: str, available: list[str]) -> list[str]:
    """取图为空时，把图像相关属性的当前值提供给调用方。"""
    notes: list[str] = []
    img_attrs = [a for a in available if "图像" in a]
    keys = [comp + "." + a for a in img_attrs]
    vals = _get(base, keys) if keys else {}
    if img_attrs:
        shown = []
        for a in img_attrs:
            v = vals[comp + "." + a]
            shown.append("%s=%s" % (a, v if v is not None else "<无返回>"))
        notes.append("图像类属性的当前值: " + "; ".join(shown))
        notes.append("  （值若是文字如“初始图像/处理结果图”，说明它只是选择参数，不是像素）")
    counters = [a for a in ("发送帧数", "处理帧数", "总处理时间") if a in available]
    if counters:
        vals = _get(base, [comp + "." + a for a in counters])
        notes.append("采集/处理计数: " + ", ".join(
            "%s=%s" % (a, vals[comp + "." + a] if vals[comp + "." + a] is not None else "<无返回>")
            for a in counters))
    notes.append("  若帧数不增长：先 `mvp attr set <相机>.启停开关=true`；"
                 "再 `mvp attr wait <检测器>.处理帧数` 等本帧处理完")
    return notes


def png_bytes(width: int, height: int, channels: int, data: bytes) -> bytes:
    """把裸像素编码成无损 PNG（只用标准库，不依赖 PIL）。

    channels: 1=灰度(MONO8) 3=BGR24(内部转 RGB) 4=带 alpha 不支持。
    """
    if channels not in (1, 3):
        raise SystemExit("PNG 只支持 MONO8(1 通道) / BGR24(3 通道)，收到 %d 通道" % channels)
    need = width * height * channels
    if len(data) < need:
        raise SystemExit("像素数据不足：%dx%dx%d 需要 %d 字节，实际 %d"
                         % (width, height, channels, need, len(data)))
    if channels == 3:
        buf = bytearray(need)
        for i in range(0, need, 3):
            buf[i], buf[i + 1], buf[i + 2] = data[i + 2], data[i + 1], data[i]
        data = bytes(buf)
    raw = b"".join(b"\x00" + data[y * width * channels:(y + 1) * width * channels]
                   for y in range(height))
    color = {1: 0, 3: 2}[channels]

    def chunk(tag: bytes, payload: bytes) -> bytes:
        return (struct.pack(">I", len(payload)) + tag + payload
                + struct.pack(">I", zlib.crc32(tag + payload) & 0xffffffff))

    ihdr = struct.pack(">IIBBBBB", width, height, 8, color, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


def _image_path(name: str, fmt: str, png: bool, out: str | None) -> str:
    path = out or attrops._default_out(name, fmt)
    if png:
        base, _ext = os.path.splitext(path)
        # 只有真拿到原始像素才配叫 .png；回退 jpg 时保留 .jpg，避免误判无损
        path = base + (".png" if fmt != "jpg" else ".jpg")
    return path if os.path.isabs(path) else os.path.abspath(path)


def _info(base: str, comp: str) -> dict:
    try:
        _st, data, _ = attrops._post(base + "get-component-info",
                                     dict(attrops.ROUTES["get-component-info"], compName=comp), 3.0)
    except SystemExit:
        raise SystemExit("组件不存在或名称不对：%s\n用 `mvpcli mvp attr components` 看可用组件名" % comp)
    if (not isinstance(data, dict) or not isinstance(data.get("attrNames"), list)
            or any(not isinstance(name, str) for name in data["attrNames"])):
        raise errors.RuntimeFailure("get-component-info 响应必须包含字符串 attrNames 数组")
    return data


def _get(base: str, attrs: list[str]) -> dict:
    _st, data, _ = attrops._post(base + "get-attributes",
                                 dict(attrops.ROUTES["get-attributes"], attrNames=attrs), 3.0)
    if not isinstance(data, dict) or not isinstance(data.get("attrVals"), list):
        raise errors.RuntimeFailure("get-attributes 响应必须包含 attrVals 数组")
    vals = data["attrVals"]
    if "attrNames" in data:
        names = data["attrNames"]
        if not isinstance(names, list) or len(names) != len(vals):
            raise errors.RuntimeFailure("get-attributes 属性名/值数组不匹配")
        seen = set()
        for name in names:
            if not isinstance(name, str) or name not in attrs or name in seen:
                raise errors.RuntimeFailure("get-attributes 返回未请求或重复的属性: %s" % repr(name)[:200])
            seen.add(name)
        values = dict(zip(names, vals))
        return {a: values.get(a) for a in attrs}
    if len(vals) > len(attrs):
        raise errors.RuntimeFailure("get-attributes 返回的值多于请求的属性")
    return {a: (vals[i] if i < len(vals) else None) for i, a in enumerate(attrs)}


def _write_image_evidence(path: str, data: bytes, width, height,
                          attribute: str, used_fmt: str, requested_png: bool,
                          lossless: bool) -> dict:
    """写图并返回可供 Harness 校验的完整证据。"""
    try:
        w, h = int(width), int(height)
    except (TypeError, ValueError):
        raise SystemExit("平台返回的图像尺寸非法: %r x %r" % (width, height))
    if w <= 0 or h <= 0:
        raise SystemExit("平台返回的图像尺寸非法: %dx%d" % (w, h))
    if not data:
        raise SystemExit("平台返回空图像数据: %s" % attribute)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    actual = os.path.getsize(path)
    if actual != len(data):
        raise SystemExit("图像落盘大小不一致: 内存=%d，文件=%d" % (len(data), actual))
    return {
        "path": path,
        "attribute": attribute,
        "width": w,
        "height": h,
        "bytes": actual,
        "format": "png" if (requested_png and lossless) else used_fmt,
        "source_format": used_fmt,
        "lossless": bool(lossless),
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def _snap_impl(comp: str, attrs: list[str] | None = None, image_attr: str | None = None,
         out: str | None = None, wait: float = 0.0, fmt: str = "jpg",
         as_json: bool = False, url: str | None = None, tool: bool = False,
         png: bool = False, sync_comp: str | None = None) -> int:
    base = attrops._need_url(url)
    info = _info(base, comp)
    available = info.get("attrNames") or []
    if not available:
        raise SystemExit("组件 %s 没有读到属性，确认名字是否正确：mvpcli mvp attr components" % comp)

    requested_attrs = attrs if attrs is not None else DEFAULT_ATTRS
    picked = list(dict.fromkeys(a for a in requested_attrs if a in available))
    missing = [a for a in (attrs or []) if a not in available]
    notes: list[str] = []
    if missing:
        notes.append("请求的属性不存在：%s" % ", ".join(missing))
    sync_name = sync_comp or comp
    sync_info = info if sync_name == comp else _info(base, sync_name)
    sync_available = sync_info.get("attrNames") or []
    counters = [a for a in _COUNTERS if a in sync_available]
    if wait > 0 and not counters:
        notes.append("同步组件 %s 没有可用计数器（支持: %s）；未能证明等待到了新帧"
                     % (sync_name, ", ".join(sync_available[:12]) or "无"))
    # get-attributes 只认 "组件.属性"，组件信息里给的是裸属性名。
    picked_q = [comp + "." + a for a in picked]
    counters_q = [sync_name + "." + a for a in counters]

    fresh = None
    counter_before = _get(base, counters_q) if counters_q else {}
    counter_after_wait = None
    counter_failure = None
    if wait > 0 and counters_q:
        primary = counters_q[0]
        baseline = frameops.counter_value(counter_before.get(primary))
        fresh = False
        if any(frameops.counter_value(counter_before.get(k)) is None for k in counters_q):
            counter_failure = "invalid_counter_evidence"
        else:
            deadline = time.monotonic() + wait
            while time.monotonic() < deadline:
                now = _get(base, counters_q)
                if any(frameops.counter_value(now.get(k)) is None for k in counters_q):
                    counter_after_wait = now
                    counter_failure = "invalid_counter_evidence"
                    break
                current = frameops.counter_value(now[primary])
                if current > baseline:
                    fresh = True
                    counter_after_wait = now
                    break
                if current < baseline:
                    counter_after_wait = now
                    counter_failure = "counter_reset"
                    break
                time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))

    raw = _get(base, picked_q) if picked_q else {}
    vals = {a: raw.get(comp + "." + a) for a in picked}
    unavailable = list(dict.fromkeys(a for a in (attrs or [])
                                    if a not in available or vals.get(a) is None))
    unread = [a for a in unavailable if a not in missing]
    if unread:
        notes.append("请求的属性未返回值：%s" % ", ".join(unread))

    image = None
    cands = _image_candidates(available, image_attr, tool)
    # 实测（2026-11-27 真机）：这个平台的 WebApi 只认 jpg；
    # MONO8/ABGR32/BGR24 一律返回空数组，日志写“不支持输出图像类型(BGR24)”。
    # 所以 --png 先按“原始像素优先”试，拿不到就回退 jpg 并明确说明是有损的。
    fmts = ["BGR24", "MONO8", "jpg"] if png else [fmt]
    if not cands:
        if image_attr is not None:
            notes.append("请求的图像属性不存在：%s" % image_attr)
        elif tool:
            notes.append("工具 %s 没有图像属性（现有: %s）；"
                         "可先用 `mvp snap <检测器>` 取图"
                         % (comp, ", ".join(available[:6])))
        else:
            notes.append("该组件没有 %s 属性，已跳过取图" % DEFAULT_IMAGE)
    else:
        chosen, frame, used_fmt = None, None, None
        log_before = attrops.log_size()
        for name in cands:
            for cand_fmt in fmts:
                frames = [f for f in attrops.fetch_images(base, [comp + "." + name], cand_fmt)
                          if f["data"]]
                if frames:
                    chosen, frame, used_fmt = name, frames[0], cand_fmt
                    break
            if frame is not None:
                break
        if frame is None:
            notes.append("取图为空（试过: %s / %s）：组件可能还没处理过图，或采集未启动"
                         % (", ".join(cands), "/".join(fmts)))
            for line in attrops.image_log_reasons(log_before):
                notes.append("平台日志: " + line)
            notes += _empty_image_notes(base, comp, available)
        else:
            data = frame["data"]
            lossless = used_fmt != "jpg"
            path = _image_path(comp + "." + chosen, used_fmt, png, out)
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            if png and lossless:
                ch = 1 if used_fmt == "MONO8" else 3
                data = png_bytes(frame["width"], frame["height"], ch, data)
            elif png:
                notes.append("平台不支持原始像素（BGR24/MONO8 都为空），只能存成有损 JPG: %s"
                             % path)
            image = _write_image_evidence(
                path, data, frame["width"], frame["height"], chosen,
                used_fmt, png, lossless)

    counter_after_image = _get(base, counters_q) if counters_q else {}
    frame_identity = frameops.derive_frame_identity(
        component=sync_name,
        counter_attributes=counters,
        before=counter_before,
        after_wait=counter_after_wait,
        after_image=counter_after_image,
        image=image,
        wait=wait,
        fresh=fresh,
    )
    sync = {
        "component": sync_name,
        "wait_s": wait,
        "counter_attributes": counters,
        "before": counter_before,
        "after_wait": counter_after_wait,
        "after_image": counter_after_image,
        "fresh": fresh,
        "frame_identity": frame_identity,
        "correlation": (
            "counter_changed_before_capture" if fresh is True
            else ("not_requested" if wait <= 0
                  else ("no_counter_available" if not counters
                        else (counter_failure or "no_counter_change")))
        ),
        "atomic_frame_id": False,
    }
    if wait > 0 and not counters:
        returncode = 4
        failure_phase = "sync"
        failure_reason = "no_counter_available"
    elif wait > 0 and fresh is not True:
        returncode = 4
        failure_phase = "sync"
        failure_reason = counter_failure or "no_counter_change"
    elif unavailable:
        returncode = 4
        failure_phase = "attributes"
        failure_reason = "requested_attributes_unavailable"
    elif image is None and (image_attr is not None or out is not None or png):
        returncode = 4
        failure_phase = "capture"
        failure_reason = "requested_image_unavailable"
    elif wait > 0 and not frame_identity.get("verified", False):
        returncode = 4
        failure_phase = "capture"
        failure_reason = frame_identity.get("reason", "frame_identity_unverified")
    elif image is None and not any(v is not None for v in vals.values()):
        returncode = 4
        failure_phase = "capture"
        failure_reason = "no_image_or_attributes"
    else:
        returncode = 0
        failure_phase = None
        failure_reason = None
    result = {
        "ok": returncode == 0,
        "returncode": returncode,
        "operation": "snap",
        "component": comp,
        "timestamp": datetime.datetime.now().isoformat(timespec="seconds"),
        "fresh": fresh,
        "sync": sync,
        "attrs": vals,
        "image": image,
        "notes": notes,
    }
    if failure_phase:
        result["failure"] = {"phase": failure_phase, "reason": failure_reason}
        if failure_phase == "attributes":
            result["failure"]["attributes"] = unavailable
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return returncode

    print("组件     : %s" % comp)
    print("时间     : %s" % result["timestamp"])
    for k, v in vals.items():
        print("  %-12s = %s" % (k, v))
    if image:
        print("图像     : %sx%s  %d 字节  -> %s"
              % (image["width"], image["height"], image["bytes"], image["path"]))
    if fresh is not None:
        print("新鲜帧   : %s" % ("是" if fresh else "否（等待 %.1fs 无变化）" % wait))
    for n in notes:
        print("注意     : %s" % n)
    return returncode


def snap(comp: str, attrs: list[str] | None = None, image_attr: str | None = None,
         out: str | None = None, wait: float = 0.0, fmt: str = "jpg",
         as_json: bool = False, url: str | None = None, tool: bool = False,
         png: bool = False, sync_comp: str | None = None) -> int:
    """取图快照；JSON 模式把领域/运行时异常收拢为单个失败对象。"""
    message = None
    if not math.isfinite(wait) or wait < 0:
        message = "--wait 必须是有限的非负秒数"
    elif image_attr is not None and not image_attr.strip():
        message = "--image 不能是空属性名"
    elif out is not None and not out.strip():
        message = "--out 不能是空路径"
    if message:
        if as_json:
            print(json.dumps({
                "ok": False, "returncode": 2, "operation": "snap",
                "phase": "parse", "component": comp, "error": message,
            }, ensure_ascii=False, indent=2))
        else:
            print(message, file=sys.stderr)
        return 2
    try:
        return _snap_impl(comp, attrs, image_attr, out, wait, fmt, as_json,
                          url, tool, png, sync_comp)
    except (errors.RuntimeFailure, OSError) as exc:
        if not as_json:
            raise
        print(json.dumps({
            "ok": False,
            "returncode": 5,
            "operation": "snap",
            "phase": "runtime",
            "component": comp,
            "error": str(exc),
        }, ensure_ascii=False, indent=2))
        return 5
    except SystemExit as exc:
        if not as_json:
            raise
        message = str(exc)
        phase = "component" if "组件" in message else "capture"
        print(json.dumps({
            "ok": False,
            "returncode": 4,
            "operation": "snap",
            "phase": phase,
            "component": comp,
            "error": message,
        }, ensure_ascii=False, indent=2))
        return 4
