# -*- coding: utf-8 -*-
"""只读审计固定灰度夹具的三份 snap JSON 和 JPEG：原ROI → 小ROI → 恢复。

本工具不启动/关闭宿主、不调用 WebApi、不改参数、不写文件。采集由调用方使用
明确的 CLI 原语完成；审计成功也不是宿主原子帧或生产工程认证。需要 Pillow。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
from pathlib import Path

SAMPLE_HASH = "d46c8e784cc26a477c363c21427930c199bd9be9ae3eabda5e7bb1a1c437777f"
STAGES = (
    ("before", "(200,160),(440,320)", (240, 160)),
    ("changed", "(220,180),(340,300)", (120, 120)),
    ("restored", "(200,160),(440,320)", (240, 160)),
)


class AuditFailure(Exception):
    pass


def _check(condition, message):
    if not condition:
        raise AuditFailure(message)


def audit_snapshots(sample: Path, snapshots: list[Path]) -> dict:
    """只读检查已保存的证据；不能证明这些文件确实来自可信宿主。"""
    from PIL import Image

    _check(len(snapshots) == 3, "需要依次提供 before/changed/restored 三份 JSON")
    _check(hashlib.sha256(sample.read_bytes()).hexdigest() == SAMPLE_HASH, "固定输入样本指纹不匹配")
    records = []
    components, sync_components = set(), set()
    for source, (label, roi, dimensions) in zip(snapshots, STAGES):
        snap = json.loads(source.read_text(encoding="utf-8-sig"))
        _check(snap["ok"] is True and snap["returncode"] == 0 and snap["fresh"] is True,
               "%s 快照未成功取得新帧" % label)
        sync, image = snap["sync"], snap["image"]
        identity = sync["frame_identity"]
        _check(sync["atomic_frame_id"] is False and identity["native"] is False
               and identity["verified"] is True and identity["allocator_version"] == 2,
               "%s 不具备已验证的v2派生帧证据" % label)
        _check(isinstance(identity["id"], str) and identity["id"].startswith("mvpcli-derived-"),
               "%s 派生帧ID格式不符" % label)
        components.add(snap["component"])
        sync_components.add(sync["component"])
        actual_roi = re.sub(r"\s+", "", snap["attrs"]["区域位置"])
        _check(actual_roi == roi, "%s ROI读回与目标不一致" % label)
        mean = float(str(snap["attrs"]["实际均值"]).strip().rstrip(";"))
        _check(math.isfinite(mean) and abs(mean - 180) < 0.01, "%s 工具均值不等于180" % label)
        image_path = Path(image["path"])
        if not image_path.is_absolute():
            image_path = source.parent / image_path
        data = image_path.read_bytes()
        sha = hashlib.sha256(data).hexdigest()
        _check(len(data) == image["bytes"] and sha == image["sha256"], "%s 落盘字节/指纹不一致" % label)
        _check(image["format"] == "jpg" and (image["width"], image["height"]) == dimensions,
               "%s JSON图像格式/尺寸不符" % label)
        with Image.open(image_path) as decoded:
            _check(decoded.format == "JPEG" and decoded.size == dimensions,
                   "%s 实际JPEG格式/尺寸不符" % label)
            decoded.load()
            extrema = decoded.convert("RGB").getextrema()
            # 不用另一个工具的均值替代像素检查；黑图即使元数据全对也必须失败。
            _check(all(178 <= low <= high <= 182 for low, high in extrema),
                   "%s 实际图像像素并非预期灰度180" % label)
        records.append({"label": label, "roi": roi, "width": dimensions[0],
                        "height": dimensions[1], "sha256": sha, "pixel_extrema": extrema,
                        "frame_id": identity["id"]})
    _check(len(components) == len(sync_components) == 1, "三份证据的目标或同步组件不一致")
    hashes = [r["sha256"] for r in records]
    _check(hashes[0] != hashes[1] and hashes[0] == hashes[2], "ROI变化/恢复的图像指纹不符合预期")
    _check(len({r["frame_id"] for r in records}) == 3, "三次新帧的派生身份重复")
    return {"ok": True, "passed": True, "returncode": 0, "operation": "audit_dynamic_evidence",
            "native": False, "atomic_frame_id": False, "records": records,
            "notes": ["仅审计所提供文件；宿主身份、输入目录和采集来源由调用方另行核对"]}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshots", nargs=3, type=Path, metavar="SNAPSHOT_JSON")
    parser.add_argument("--sample", type=Path, required=True, help="已核对指纹的01_180.bmp固定输入")
    args = parser.parse_args()
    try:
        result = audit_snapshots(args.sample, args.snapshots)
    except (AuditFailure, ValueError, KeyError, TypeError) as exc:
        result = {"ok": False, "passed": False, "returncode": 4,
                  "operation": "audit_dynamic_evidence", "error": str(exc)}
    except (OSError, ImportError) as exc:
        result = {"ok": False, "passed": False, "returncode": 5,
                  "operation": "audit_dynamic_evidence", "error": str(exc)}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return result["returncode"]


if __name__ == "__main__":
    raise SystemExit(main())
