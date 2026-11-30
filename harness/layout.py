"""DAG topological auto-layout and orthogonal wire corridor generator for MVP canvases."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Mapping, Sequence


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

    boxes: dict[str, Box] = {}
    for col_idx, members in sorted(by_col.items()):
        for row_idx, alias in enumerate(members):
            if alias in explicit:
                boxes[alias] = _parse_box(explicit[alias])
            else:
                x1 = start_x + col_idx * (box_width + col_gap)
                y1 = start_y + row_idx * (box_height + row_gap)
                boxes[alias] = Box(x1, y1, x1 + box_width, y1 + box_height)
    return boxes


def route_orthogonal_wires(
    boxes: Mapping[str, Box],
    edges: Sequence[tuple[str, str, str, str]],
) -> list[str]:
    """Generate valid orthogonal left-to-right polylines for ``(src_alias, src_slot, dst_alias, dst_slot)``.

    Guarantees:
      - Exact orthogonal segments (2-point straight or 4-point Z-corridor);
      - Staggered vertical corridor ``mx`` per edge so parallel branches do not overlap;
      - Every horizontal segment strictly moves left-to-right (``sx < tx``).
    """
    # Group outgoing/incoming slots per node to spread vertical anchor y cleanly.
    out_slots: dict[str, list[str]] = {}
    in_slots: dict[str, list[str]] = {}
    for src, sslot, dst, dslot in edges:
        if sslot not in out_slots.setdefault(src, []):
            out_slots[src].append(sslot)
        if dslot not in in_slots.setdefault(dst, []):
            in_slots[dst].append(dslot)

    corridor_counts: dict[tuple[int, int], int] = {}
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

        if sy == ty:
            results.append(f"2,({sx},{sy}),({tx},{ty}),")
        else:
            key = (sx, tx)
            idx = corridor_counts.get(key, 0)
            corridor_counts[key] = idx + 1
            mid = (sx + tx) // 2 + ((idx - 0) * 12)
            # Clamp inside corridor so every segment remains strictly left-to-right
            mx = max(sx + 8, min(tx - 8, mid))
            results.append(f"4,({sx},{sy}),({mx},{sy}),({mx},{ty}),({tx},{ty}),")
    return results


def _anchor_y(box: Box, slot_index: int, total_slots: int) -> int:
    pad_top = 34
    usable = max(20, box.height - pad_top - 16)
    step = usable // (total_slots + 1)
    return box.y1 + pad_top + step * (slot_index + 1)


def _parse_box(raw: str) -> Box:
    import re

    nums = [int(x) for x in re.findall(r"-?\d+", raw)]
    if len(nums) != 4:
        raise ValueError(f"无法解析矩形坐标: {raw}")
    return Box(nums[0], nums[1], nums[2], nums[3])
