# -*- coding: utf-8 -*-
"""帧身份辅助。

MVP WebApi 当前没有在属性/图像响应中公开可确认的原子 frame id。本模块不伪造
宿主 ID，而是把“同步计数变化 + 取图 + 取图后计数未再次变化”压缩成一个可复现的
派生身份。派生身份只能作为 CLI 证据，不能替代宿主原子帧号。
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any


ALLOCATOR_VERSION = 2
# 完成计数优先；时间、NG 数不逐帧增长，不能充当帧号。
FRAME_COUNTERS = ("检测总数", "处理帧数", "发送帧数")


def counter_value(value: Any) -> int | None:
    """只接受非负整数计数；不经 float，避免大整数精度丢失。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]+", value.strip()):
        return None
    return int(value.strip())


def derive_frame_identity(
    *,
    component: str,
    counter_attributes: list[str],
    before: dict[str, Any],
    after_wait: dict[str, Any] | None,
    after_image: dict[str, Any],
    image: dict[str, Any] | None,
    wait: float,
    fresh: bool | None,
) -> dict[str, Any]:
    """为一次 snap 生成派生帧身份和证据等级。

    仅声明 fresh 不够：三个读数必须齐全且为非负整数，主计数确实增长。
    只有单步增长且取图前后计数稳定才 verified；跳帧/竞态只保留候选 ID。
    即使 verified 也不是宿主事务快照，不证明另一组件与它原子同帧。
    """
    empty = {
        "id": None,
        "kind": "none",
        "native": False,
        "confidence": "none",
        "verified": False,
        "allocator_version": ALLOCATOR_VERSION,
        "stable_during_capture": False,
        "reason": "no_new_frame_proof",
    }
    if fresh is not True or not after_wait or not image:
        return empty
    if not counter_attributes or any(a not in FRAME_COUNTERS for a in counter_attributes):
        return dict(empty, reason="no_frame_counter")

    keys = [component + "." + a for a in counter_attributes]
    snapshots = [before, after_wait, after_image]
    numeric = [[counter_value(s.get(k)) for k in keys] for s in snapshots]
    if any(value is None for row in numeric for value in row):
        return dict(empty, reason="invalid_counter_evidence")

    primary_delta = numeric[1][0] - numeric[0][0]
    if primary_delta <= 0:
        return dict(empty, reason="counter_not_advanced")
    stable = after_wait == after_image
    verified = stable and primary_delta == 1
    if verified:
        confidence = "high"
        reason = "counter_changed_and_stable_after_capture"
    elif stable:
        confidence = "low"
        reason = "counter_jump"
    else:
        confidence = "none"
        reason = "counter_changed_during_capture"

    basis = {
        "allocator_version": ALLOCATOR_VERSION,
        "component": component,
        "counter_attributes": list(counter_attributes),
        "counter_before": before,
        "counter_after_wait": after_wait,
        "counter_after_image": after_image,
        "primary_counter": keys[0],
        "primary_delta": primary_delta,
        "image": {
            "attribute": image.get("attribute"),
            "role": image.get("role", "output"),
            "width": image.get("width"),
            "height": image.get("height"),
            "sha256": image.get("sha256"),
        },
        "wait_s": wait,
    }
    encoded = json.dumps(basis, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":")).encode("utf-8")
    frame_id = "mvpcli-derived-" + hashlib.sha256(encoded).hexdigest()[:32]
    return {
        "id": frame_id,
        "kind": "derived",
        "native": False,
        "confidence": confidence,
        "verified": verified,
        "allocator_version": ALLOCATOR_VERSION,
        "stable_during_capture": stable,
        "reason": reason,
        "basis": basis,
    }
