"""DAG topological auto-layout and orthogonal wire corridor generator for MVP canvases."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Mapping, Sequence


@dataclass(frozen=True)
class Box:
    x1: int
    y1: int
    x2: int
    y2: int

    def rect_str(self) -> str:
        return f"({self.x1},{self.y1}),({self.x2},{self.y2})"

    @property
    def height(self) -> int:
        return self.y2 - self.y1


def compute_canvas_layout(
    node_aliases: Sequence[str],
    edges: Sequence[tuple[str, str]],
    *,
    explicit_rects: Mapping[str, str] | None = None,
    start_x: int = 20,
    start_y: int = 160,
    box_width: int = 110,
    box_height: int = 140,
    col_gap: int = 110,
    row_gap: int = 50,
) -> dict[str, Box]:
    """Assign non-overlapping left-to-right columns by DAG depth."""
    explicit = explicit_rects or {}
    in_degree: dict[str, int] = {n: 0 for n in node_aliases}
    adj: dict[str, list[str]] = {n: [] for n in node_aliases}
    depth: dict[str, int] = {n: 0 for n in node_aliases}

    for src, dst in edges:
        if src in adj and dst in in_degree and src != dst:
            adj[src].append(dst)
            in_degree[dst] += 1

    queue = [n for n in node_aliases if in_degree[n] == 0]
    visited: set[str] = set()
    while queue:
        cur = queue.pop(0)
        visited.add(cur)
        for nxt in adj[cur]:
            depth[nxt] = max(depth[nxt], depth[cur] + 1)
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                queue.append(nxt)

    # Preserve deterministic order for any nodes in cycles (if present)
    for n in node_aliases:
        if n not in visited:
            depth[n] = max(depth.values(), default=0)

    by_col: dict[int, list[str]] = {}
    for n in node_aliases:
        by_col.setdefault(depth[n], []).append(n)

    # Center each column vertically around a common horizontal axis for cleaner DAG balance.
    max_rows = max((len(m) for m in by_col.values()), default=1)
    span_h = max_rows * box_height + max(0, max_rows - 1) * row_gap
    center_y = start_y + span_h // 2

    boxes: dict[str, Box] = {}
    for col_idx, members in sorted(by_col.items()):
        col_h = len(members) * box_height + max(0, len(members) - 1) * row_gap
        col_top = max(24, center_y - col_h // 2)
        for row_idx, alias in enumerate(members):
            if alias in explicit:
                boxes[alias] = _parse_box(explicit[alias])
            else:
                x1 = start_x + col_idx * (box_width + col_gap)
                y1 = col_top + row_idx * (box_height + row_gap)
                boxes[alias] = Box(x1, y1, x1 + box_width, y1 + box_height)
    return boxes


def _segment_hits_box(ax: int, ay: int, bx: int, by: int, box: Box, *, pad: int = 4) -> bool:
    min_x, max_x = (ax, bx) if ax <= bx else (bx, ax)
    min_y, max_y = (ay, by) if ay <= by else (by, ay)
    return not (
        max_x < box.x1 - pad
        or min_x > box.x2 + pad
        or max_y < box.y1 - pad
        or min_y > box.y2 + pad
    )


def _route_avoids_obstacles(
    sb: Box,
    db: Box,
    sx: int,
    sy: int,
    tx: int,
    ty: int,
    all_boxes: Sequence[Box],
    corridor_counts: dict[tuple[int, int], int],
    bypass_lanes: dict[str, int],
) -> str:
    others = [b for b in all_boxes if b is not sb and b is not db]
    blockers = [
        b for b in others
        if b.x1 - 8 < tx and b.x2 + 8 > sx and max(b.y1 - 10, min(sy, ty) - 10) <= min(b.y2 + 10, max(sy, ty) + 10)
    ]

    if not blockers:
        if sy == ty:
            return f"2,({sx},{sy}),({tx},{ty}),"
        key = (sx, tx)
        idx = corridor_counts.get(key, 0)
        corridor_counts[key] = idx + 1
        mid = (sx + tx) // 2 + (idx * 12)
        mx = max(sx + 8, min(tx - 8, mid))
        return f"4,({sx},{sy}),({mx},{sy}),({mx},{ty}),({tx},{ty}),"

    # Obstacle exists between sb and db (e.g. skip-column edge): route a 6-point orthogonal bypass above or below.
    blockers_sorted = sorted(blockers, key=lambda b: b.x1)
    first_b = blockers_sorted[0]
    last_b = max(blockers_sorted, key=lambda b: b.x2)
    min_top = min(b.y1 for b in blockers_sorted)
    max_bot = max(b.y2 for b in blockers_sorted)

    above_lane = bypass_lanes.get("above", 0)
    below_lane = bypass_lanes.get("below", 0)
    cand_above = min_top - 26 - above_lane * 14
    cand_below = max_bot + 26 + below_lane * 14

    if cand_above >= 20 and above_lane <= below_lane:
        bypass_y = cand_above
        bypass_lanes["above"] = above_lane + 1
        lane_idx = above_lane
    else:
        bypass_y = cand_below
        bypass_lanes["below"] = below_lane + 1
        lane_idx = below_lane

    out_x = min(first_b.x1 - 12 - lane_idx * 8, sx + 22 + lane_idx * 10)
    out_x = max(sx + 8, out_x)
    in_x = max(last_b.x2 + 12 + lane_idx * 8, tx - 22 - lane_idx * 10)
    in_x = min(tx - 8, in_x)

    if out_x >= in_x:
        mid = (sx + tx) // 2
        out_x = max(sx + 8, mid - 6)
        in_x = min(tx - 8, mid + 6)

    span_boxes = [b for b in others if b.x1 - 6 < in_x and b.x2 + 6 > out_x]
    while any(_segment_hits_box(out_x, bypass_y, in_x, bypass_y, b, pad=6) for b in span_boxes):
        bypass_y = (bypass_y - 16) if bypass_y < min_top else (bypass_y + 16)

    return f"6,({sx},{sy}),({out_x},{sy}),({out_x},{bypass_y}),({in_x},{bypass_y}),({in_x},{ty}),({tx},{ty}),"


def route_orthogonal_wires(
    boxes: Mapping[str, Box],
    edges: Sequence[tuple[str, str, str, str]],
) -> list[str]:
    """Generate valid orthogonal left-to-right polylines avoiding intermediate component boxes."""
    out_slots: dict[str, list[str]] = {}
    in_slots: dict[str, list[str]] = {}
    for src, sslot, dst, dslot in edges:
        if sslot not in out_slots.setdefault(src, []):
            out_slots[src].append(sslot)
        if dslot not in in_slots.setdefault(dst, []):
            in_slots[dst].append(dslot)

    all_boxes = list(boxes.values())
    corridor_counts: dict[tuple[int, int], int] = {}
    bypass_lanes: dict[str, int] = {"above": 0, "below": 0}
    results: list[str] = []
    for src, sslot, dst, dslot in edges:
        sb = boxes[src]
        db = boxes[dst]
        sx = sb.x2 - 6
        tx = db.x1 + 5
        if tx <= sx:
            raise ValueError(f"布局违反从左向右约束: {src}(x2={sb.x2}) -> {dst}(x1={db.x1})")

        sy = _anchor_y(sb, out_slots[src].index(sslot), len(out_slots[src]))
        ty = _anchor_y(db, in_slots[dst].index(dslot), len(in_slots[dst]))

        results.append(
            _route_avoids_obstacles(
                sb, db, sx, sy, tx, ty, all_boxes, corridor_counts, bypass_lanes
            )
        )
    return results


def _anchor_y(box: Box, slot_index: int, total_slots: int) -> int:
    pad_top = 34
    usable = max(20, box.height - pad_top - 16)
    step = usable // (total_slots + 1)
    return box.y1 + pad_top + step * (slot_index + 1)


def _parse_box(raw: str) -> Box:
    nums = [int(x) for x in re.findall(r"-?\d+", raw)]
    if len(nums) != 4:
        raise ValueError(f"无法解析矩形坐标: {raw}")
    return Box(nums[0], nums[1], nums[2], nums[3])
