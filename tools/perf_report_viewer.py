"""Standalone interactive viewer for mask_perf_monitor JSON reports.

The monitor now saves data only (JSON/CSV).  This viewer loads the JSON report
and provides a draggable/zoomable waveform with a hover tooltip showing the
exact frame, counter, value, timestamp and counter gap.

Usage:
    python tools/perf_report_viewer.py <report.json>
"""

from __future__ import annotations

import argparse
import bisect
import json
import math
import sys
import tkinter as tk
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from tkinter import ttk

BG = "#131820"
PANEL = "#1c2430"
INK = "#eef2f7"
MUTED = "#9aa8b6"
GRID = "#2a3645"
AXIS = "#4d6076"
LINE = "#34d399"
DISCARDED = "#fb923c"
HOVER = "#facc15"
TOOLTIP_BG = "#0b1220"


@dataclass
class Point:
    x: float
    value: float | None
    raw: str
    counter: str = ""
    observed_at: str = ""
    counter_gap: int = 0
    discarded: bool = False


@dataclass
class Series:
    key: str
    points: list[Point] = field(default_factory=list)
    discarded: list[Point] = field(default_factory=list)
    summary: dict[str, Any] = field(default_factory=dict)

    @property
    def numeric(self) -> list[Point]:
        return [point for point in self.points if point.value is not None]


def load_report(path: str | Path) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def _number(value: Any) -> float | None:
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _point(raw: dict[str, Any], fallback_x: int, *, discarded: bool) -> Point:
    x = _number(raw.get("source_frame_index", raw.get("frame_index", fallback_x)))
    value = _number(raw.get("value"))
    if value is None:
        value = _number(raw.get("processing_time_us"))
    return Point(
        x=float(x if x is not None else fallback_x),
        value=value,
        raw=str(raw.get("value", raw.get("processing_time_us", ""))),
        counter=str(raw.get("counter", "")),
        observed_at=str(raw.get("observed_at", "")),
        counter_gap=int(raw.get("counter_gap", 0) or 0),
        discarded=discarded,
    )


def build_series(report: dict[str, Any]) -> tuple[dict[str, Series], str | None]:
    """Return ``({metric_key: Series}, primary_key)`` from a report payload."""
    metrics = report.get("metrics")
    out: dict[str, Series] = {}
    if isinstance(metrics, dict) and metrics:
        for key, entry in metrics.items():
            if not isinstance(entry, dict):
                continue
            samples = entry.get("samples") or []
            discarded = entry.get("discarded_samples") or []
            series = Series(
                key=str(key),
                points=[_point(row, i + 1, discarded=False) for i, row in enumerate(samples) if isinstance(row, dict)],
                discarded=[_point(row, i + 1, discarded=True) for i, row in enumerate(discarded) if isinstance(row, dict)],
                summary=dict(entry.get("summary") or {}),
            )
            out[series.key] = series
        primary = str(report.get("primary_metric_key") or "") or next(iter(out), None)
        return out, primary

    key = str(report.get("metric_key") or report.get("primary_metric_key") or "metric")
    samples = report.get("samples") or []
    discarded = report.get("discarded_samples") or []
    out[key] = Series(
        key=key,
        points=[_point(row, i + 1, discarded=False) for i, row in enumerate(samples) if isinstance(row, dict)],
        discarded=[_point(row, i + 1, discarded=True) for i, row in enumerate(discarded) if isinstance(row, dict)],
        summary=dict(report.get("summary") or {}),
    )
    return out, key


def nearest_index(xs: list[float], target: float) -> int:
    """Index of the closest x value; callers may inspect neighbours."""
    if not xs:
        return 0
    right = bisect.bisect_left(xs, target)
    if right <= 0:
        return 0
    if right >= len(xs):
        return len(xs) - 1
    return right if abs(xs[right] - target) < abs(xs[right - 1] - target) else right - 1


class ReportViewer:
    def __init__(self, root: tk.Tk, report_path: Path) -> None:
        self.root = root
        self.report_path = report_path
        self.report = load_report(report_path)
        self.series_map, primary = build_series(self.report)
        self.current_key = primary if primary in self.series_map else next(iter(self.series_map))
        self.xs: list[float] = []
        self.x0 = 0.0
        self.x1 = 1.0
        self.y0 = 0.0
        self.y1 = 1.0
        self.full_x0 = 0.0
        self.full_x1 = 1.0
        self.full_y0 = 0.0
        self.full_y1 = 1.0
        self.drag_start: tuple[float, float] | None = None
        self.drag_view: tuple[float, float, float, float] | None = None
        self.hover: Point | None = None
        self.hover_xy: tuple[float, float] | None = None
        self.plot = (86, 64, 0, 0)
        self._build_ui()
        self._select_series(self.current_key)

    # ---- UI -------------------------------------------------------------
    def _build_ui(self) -> None:
        self.root.title(f"性能数据解析器 - {self.report_path.name}")
        self.root.geometry("1280x760")
        self.root.minsize(900, 560)
        self.root.configure(background=BG)

        top = tk.Frame(self.root, background=BG)
        top.pack(fill="x", padx=12, pady=(10, 4))
        tk.Label(top, text="指标", background=BG, foreground=MUTED).pack(side="left")
        self.metric_var = tk.StringVar(value=self.current_key)
        self.metric_box = ttk.Combobox(
            top,
            textvariable=self.metric_var,
            values=list(self.series_map),
            state="readonly",
            width=42,
        )
        self.metric_box.pack(side="left", padx=6)
        self.metric_box.bind("<<ComboboxSelected>>", lambda _e: self._select_series(self.metric_var.get()))
        tk.Button(top, text="重置视图", command=self.reset_view).pack(side="left", padx=6)
        self.show_discarded = tk.BooleanVar(value=True)
        tk.Checkbutton(
            top,
            text="显示预热/丢弃帧",
            variable=self.show_discarded,
            command=self.redraw,
            background=BG,
            foreground=MUTED,
            selectcolor=PANEL,
            activebackground=BG,
            activeforeground=INK,
        ).pack(side="left", padx=6)
        self.status = tk.StringVar(value="")
        tk.Label(top, textvariable=self.status, background=BG, foreground=MUTED).pack(side="right")

        self.canvas = tk.Canvas(self.root, background=BG, highlightthickness=0)
        self.canvas.pack(fill="both", expand=True, padx=12, pady=(4, 10))
        self.canvas.bind("<Configure>", lambda _e: self.redraw())
        self.canvas.bind("<ButtonPress-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.canvas.bind("<Motion>", self._on_motion)
        self.canvas.bind("<MouseWheel>", self._on_wheel)
        self.canvas.bind("<Button-4>", lambda e: self._zoom_at(e.x, e.y, 1.2))
        self.canvas.bind("<Button-5>", lambda e: self._zoom_at(e.x, e.y, 1 / 1.2))

    def _series(self) -> Series:
        return self.series_map[self.current_key]

    def _select_series(self, key: str) -> None:
        if key not in self.series_map:
            return
        self.current_key = key
        self.metric_var.set(key)
        self.xs = [point.x for point in self._series().numeric]
        self.reset_view()

    def reset_view(self) -> None:
        numeric = self._series().numeric
        discarded = [p for p in self._series().discarded if p.value is not None]
        all_points = numeric + (discarded if self.show_discarded.get() else [])
        if not all_points:
            self.full_x0, self.full_x1, self.full_y0, self.full_y1 = 0.0, 1.0, 0.0, 1.0
        else:
            xs = [p.x for p in all_points]
            ys = [p.value for p in all_points if p.value is not None]
            x0, x1 = min(xs), max(xs)
            y0, y1 = min(ys), max(ys)
            if math.isclose(x0, x1):
                x1 = x0 + 1.0
            if math.isclose(y0, y1):
                pad = max(abs(y1) * 0.1, 1.0)
                y0, y1 = y0 - pad, y1 + pad
            else:
                pad = (y1 - y0) * 0.08
                y0, y1 = y0 - pad, y1 + pad
            self.full_x0, self.full_x1, self.full_y0, self.full_y1 = x0, x1, y0, y1
        self.x0, self.x1 = self.full_x0, self.full_x1
        self.y0, self.y1 = self.full_y0, self.full_y1
        self.hover = None
        self.redraw()

    # ---- coordinate helpers --------------------------------------------
    def _plot_rect(self) -> tuple[int, int, int, int]:
        width = max(self.canvas.winfo_width(), 400)
        height = max(self.canvas.winfo_height(), 300)
        return 86, 62, width - 34, height - 62

    def _x_to_px(self, x: float, left: int, right: int) -> float:
        return left + (right - left) * (x - self.x0) / max(self.x1 - self.x0, 1e-9)

    def _y_to_px(self, y: float, top: int, bottom: int) -> float:
        return bottom - (bottom - top) * (y - self.y0) / max(self.y1 - self.y0, 1e-9)

    def _px_to_x(self, px: float, left: int, right: int) -> float:
        return self.x0 + (self.x1 - self.x0) * (px - left) / max(right - left, 1)

    def _px_to_y(self, py: float, top: int, bottom: int) -> float:
        return self.y0 + (self.y1 - self.y0) * (bottom - py) / max(bottom - top, 1)

    # ---- drawing --------------------------------------------------------
    def redraw(self) -> None:
        self.canvas.delete("all")
        series = self._series()
        left, top, right, bottom = self._plot_rect()
        self.plot = (left, top, right, bottom)
        canvas = self.canvas
        canvas.create_rectangle(left, top, right, bottom, fill=PANEL, outline=AXIS)
        canvas.create_text(24, 20, text=series.key, anchor="nw", fill=INK, font=("Segoe UI", 13, "bold"))
        canvas.create_text(right, 22, text=f"{len(series.points):,} samples", anchor="ne", fill=MUTED, font=("Segoe UI", 9))

        self._draw_grid(left, top, right, bottom)
        numeric = [p for p in series.points if p.value is not None]
        if not numeric:
            canvas.create_text(
                (left + right) / 2,
                (top + bottom) / 2,
                text="该指标没有数值样本（分类属性）",
                fill=MUTED,
                font=("Segoe UI", 14),
            )
            self._status(series)
            return

        self._draw_series(numeric, left, top, right, bottom)
        if self.show_discarded.get():
            self._draw_discarded(series, left, top, right, bottom)
        self._draw_hover(left, top, right, bottom)
        self._status(series)

    def _draw_grid(self, left: int, top: int, right: int, bottom: int) -> None:
        canvas = self.canvas
        for index in range(6):
            ratio = index / 5
            y = top + (bottom - top) * ratio
            value = self.y1 - (self.y1 - self.y0) * ratio
            canvas.create_line(left, y, right, y, fill=GRID)
            canvas.create_text(left - 10, y, text=f"{value:.2f}", anchor="e", fill=MUTED, font=("Segoe UI", 9))
        for index in range(6):
            ratio = index / 5
            x = left + (right - left) * ratio
            value = self.x0 + (self.x1 - self.x0) * ratio
            canvas.create_line(x, top, x, bottom, fill=GRID)
            canvas.create_text(x, bottom + 14, text=f"{value:.0f}", anchor="n", fill=MUTED, font=("Segoe UI", 9))
        canvas.create_text(left, bottom + 38, text="帧序号 / counter", anchor="w", fill=MUTED, font=("Segoe UI", 9))
        canvas.create_text(left - 60, top, text="值", anchor="e", fill=MUTED, font=("Segoe UI", 9))

    def _draw_series(self, points: list[Point], left: int, top: int, right: int, bottom: int) -> None:
        visible = [p for p in points if self.x0 <= p.x <= self.x1]
        if not visible:
            return
        # Keep rendering bounded: one representative per pixel column (plus
        # min/max per bucket) while hover still uses the full data.
        width = max(1, right - left)
        if len(visible) > width * 2:
            buckets: dict[int, list[Point]] = {}
            for point in visible:
                column = int(self._x_to_px(point.x, left, right)) - left
                buckets.setdefault(max(0, min(width - 1, column)), []).append(point)
            rendered: list[Point] = []
            for column in sorted(buckets):
                group = buckets[column]
                low = min(group, key=lambda p: p.value if p.value is not None else 0)
                high = max(group, key=lambda p: p.value if p.value is not None else 0)
                if low is high:
                    rendered.append(low)
                else:
                    rendered.extend((low, high))
        else:
            rendered = visible
        coords: list[float] = []
        for point in rendered:
            coords.extend((self._x_to_px(point.x, left, right), self._y_to_px(point.value or 0.0, top, bottom)))
        if len(coords) >= 4:
            self.canvas.create_line(*coords, fill=LINE, width=2)

    def _draw_discarded(self, series: Series, left: int, top: int, right: int, bottom: int) -> None:
        for point in series.discarded:
            if point.value is None or not (self.x0 <= point.x <= self.x1):
                continue
            x = self._x_to_px(point.x, left, right)
            y = self._y_to_px(point.value, top, bottom)
            self.canvas.create_oval(x - 2, y - 2, x + 2, y + 2, fill=DISCARDED, outline="")

    def _draw_hover(self, left: int, top: int, right: int, bottom: int) -> None:
        if self.hover is None or self.hover.value is None or self.hover_xy is None:
            return
        x = self._x_to_px(self.hover.x, left, right)
        y = self._y_to_px(self.hover.value, top, bottom)
        self.canvas.create_line(x, top, x, bottom, fill=HOVER, dash=(3, 3))
        self.canvas.create_oval(x - 5, y - 5, x + 5, y + 5, fill=BG, outline=HOVER, width=2)
        text = (
            f"帧: {self.hover.x:.0f}\n"
            f"值: {self.hover.raw}\n"
            f"counter: {self.hover.counter or '-'}\n"
            f"时间: {self.hover.observed_at or '-'}\n"
            f"gap: {self.hover.counter_gap}"
        )
        anchor_x = min(max(x + 14, left + 8), right - 230)
        anchor_y = min(max(y - 70, top + 8), bottom - 90)
        self.canvas.create_rectangle(anchor_x - 6, anchor_y - 6, anchor_x + 220, anchor_y + 82, fill=TOOLTIP_BG, outline=AXIS)
        self.canvas.create_text(anchor_x, anchor_y, text=text, anchor="nw", fill=INK, font=("Consolas", 10))

    def _status(self, series: Series) -> None:
        numeric = [p.value for p in series.numeric if p.value is not None]
        if not numeric:
            self.status.set("无数值样本")
            return
        ordered = sorted(numeric)
        p95 = ordered[min(len(ordered) - 1, max(0, math.ceil(len(ordered) * 0.95) - 1))]
        self.status.set(
            f"n={len(numeric):,}  min={min(numeric):.2f}  mean={sum(numeric)/len(numeric):.2f}  "
            f"p95={p95:.2f}  max={max(numeric):.2f}"
        )

    # ---- interaction ----------------------------------------------------
    def _on_press(self, event: tk.Event) -> None:
        self.drag_start = (event.x, event.y)
        self.drag_view = (self.x0, self.x1, self.y0, self.y1)

    def _on_drag(self, event: tk.Event) -> None:
        if self.drag_start is None or self.drag_view is None:
            return
        left, top, right, bottom = self.plot
        dx = (event.x - self.drag_start[0]) * (self.x1 - self.x0) / max(right - left, 1)
        dy = (event.y - self.drag_start[1]) * (self.y1 - self.y0) / max(bottom - top, 1)
        self.x0, self.x1 = self.drag_view[0] - dx, self.drag_view[1] - dx
        self.y0, self.y1 = self.drag_view[2] + dy, self.drag_view[3] + dy
        self._clamp_view()
        self.hover = None
        self.redraw()

    def _on_release(self, _event: tk.Event) -> None:
        self.drag_start = None
        self.drag_view = None

    def _on_wheel(self, event: tk.Event) -> None:
        delta = int(getattr(event, "delta", 0) or 0)
        if delta == 0:
            return
        self._zoom_at(event.x, event.y, 1.2 if delta > 0 else 1 / 1.2)

    def _zoom_at(self, px: int, py: int, factor: float) -> None:
        left, top, right, bottom = self.plot
        if right <= left or bottom <= top:
            return
        anchor_x = self._px_to_x(px, left, right)
        anchor_y = self._px_to_y(py, top, bottom)
        self.x0 = anchor_x - (anchor_x - self.x0) / factor
        self.x1 = anchor_x + (self.x1 - anchor_x) / factor
        self.y0 = anchor_y - (anchor_y - self.y0) / factor
        self.y1 = anchor_y + (self.y1 - anchor_y) / factor
        self._clamp_view()
        self.redraw()

    def _clamp_view(self) -> None:
        span_x = self.x1 - self.x0
        span_y = self.y1 - self.y0
        full_x = self.full_x1 - self.full_x0
        full_y = self.full_y1 - self.full_y0
        if span_x > full_x * 1.5:
            self.x0, self.x1 = self.full_x0, self.full_x1
        if span_y > full_y * 1.5:
            self.y0, self.y1 = self.full_y0, self.full_y1
        if span_x < full_x * 1e-6:
            self.x1 = self.x0 + max(full_x * 1e-6, 1e-9)
        if span_y < full_y * 1e-6:
            self.y1 = self.y0 + max(full_y * 1e-6, 1e-9)
        # Keep the viewport inside the full data range so panning never drifts
        # into an empty region.
        span_x = self.x1 - self.x0
        span_y = self.y1 - self.y0
        if self.x0 < self.full_x0:
            self.x0, self.x1 = self.full_x0, self.full_x0 + span_x
        if self.x1 > self.full_x1:
            self.x0, self.x1 = self.full_x1 - span_x, self.full_x1
        if self.y0 < self.full_y0:
            self.y0, self.y1 = self.full_y0, self.full_y0 + span_y
        if self.y1 > self.full_y1:
            self.y0, self.y1 = self.full_y1 - span_y, self.full_y1

    def _on_motion(self, event: tk.Event) -> None:
        if self.drag_start is not None:
            return
        left, top, right, bottom = self.plot
        if not (left <= event.x <= right and top <= event.y <= bottom):
            if self.hover is not None:
                self.hover = None
                self.redraw()
            return
        numeric = self._series().numeric
        if not numeric:
            return
        target_x = self._px_to_x(event.x, left, right)
        index = nearest_index(self.xs, target_x)
        best: Point | None = None
        best_distance = 14.0
        for offset in (-2, -1, 0, 1, 2):
            pos = index + offset
            if 0 <= pos < len(numeric):
                point = numeric[pos]
                if point.value is None:
                    continue
                px = self._x_to_px(point.x, left, right)
                py = self._y_to_px(point.value, top, bottom)
                distance = math.hypot(px - event.x, py - event.y)
                if distance < best_distance:
                    best, best_distance = point, distance
        changed = best is not self.hover
        self.hover = best
        self.hover_xy = (event.x, event.y) if best else None
        if changed or best is not None:
            self.redraw()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="交互式查看 mask_perf_monitor JSON 报告")
    parser.add_argument("report", type=Path, help="mask_perf_results/*.json")
    parser.add_argument("--headless-check", action="store_true", help="只解析报告并输出摘要，不打开窗口")
    args = parser.parse_args(argv)
    report = load_report(args.report)
    series_map, primary = build_series(report)
    if args.headless_check:
        payload = {
            "report": str(args.report),
            "primary": primary,
            "series": {
                key: {"samples": len(series.points), "discarded": len(series.discarded), "numeric": len(series.numeric)}
                for key, series in series_map.items()
            },
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    root = tk.Tk()
    ReportViewer(root, args.report)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
