import React, { useEffect, useMemo, useRef, useState } from "react";
import { GripHorizontal, Image as ImageIcon, MoveHorizontal } from "lucide-react";
import { WaveformPoint } from "../core/api";
import { Badge } from "./ui";

const STEP_PX = 28; // Fixed horizontal spacing per sample (no squishing/rescaling)
const CHART_H = 220;
const PAD_TOP = 24;
const PAD_BOTTOM = 30;
const PAD_LEFT = 46;
const PAD_RIGHT = 24;

export const InteractiveWaveform = React.memo(function InteractiveWaveform({
  fps,
  points,
  unit,
  loading,
  onInspectPoint,
}: {
  fps: 30 | 60;
  points: WaveformPoint[];
  unit: string;
  loading: boolean;
  onInspectPoint: (pt: WaveformPoint) => void;
}) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const [viewportW, setViewportW] = useState(860);
  const [scrollX, setScrollX] = useState(0);
  const [dragging, setDragging] = useState(false);
  const dragStartRef = useRef({ clientX: 0, startScrollX: 0 });
  const [hoverIdx, setHoverIdx] = useState<number | null>(null);

  useEffect(() => {
    const el = containerRef.current;
    if (!el) return;
    const measure = () => setViewportW(Math.max(360, el.clientWidth));
    measure();
    const ro = new ResizeObserver(measure);
    ro.observe(el);
    return () => ro.disconnect();
  }, [points.length > 0]);

  const plotW = Math.max(100, viewportW - PAD_LEFT - PAD_RIGHT);
  const totalTrackW = Math.max(plotW, (Math.max(1, points.length - 1)) * STEP_PX + 24);
  const maxScrollX = Math.max(0, totalTrackW - plotW);

  // Auto-align to newest (rightmost) window when points load
  useEffect(() => {
    setScrollX(maxScrollX);
  }, [points.length, maxScrollX]);

  const { minVal, maxVal, yTicks } = useMemo(() => {
    if (points.length === 0) {
      return { minVal: 0, maxVal: 100, yTicks: [0, 50, 100] };
    }
    let lo = Infinity;
    let hi = -Infinity;
    for (const p of points) {
      if (p.value < lo) lo = p.value;
      if (p.value > hi) hi = p.value;
    }
    if (lo === hi) {
      lo = Math.max(0, lo - 1);
      hi = hi + 1;
    }
    const pad = (hi - lo) * 0.14;
    const minV = Math.max(0, lo - pad);
    const maxV = hi + pad;
    const mid = (minV + maxV) / 2;
    return {
      minVal: minV,
      maxVal: maxV,
      yTicks: [minV, mid, maxV],
    };
  }, [points]);

  const plotH = CHART_H - PAD_TOP - PAD_BOTTOM;

  const yOf = (v: number) => {
    const ratio = (v - minVal) / (maxVal - minVal || 1);
    return PAD_TOP + plotH - ratio * plotH;
  };

  const xOf = (idx: number) => PAD_LEFT + 12 + idx * STEP_PX - scrollX;

  const visiblePoints = useMemo(() => {
    if (points.length === 0) return [];
    const startIdx = Math.max(0, Math.floor((scrollX - 40) / STEP_PX));
    const endIdx = Math.min(points.length - 1, Math.ceil((scrollX + plotW + 40) / STEP_PX));
    return points.slice(startIdx, endIdx + 1).map((p, i) => ({
      pt: p,
      idx: startIdx + i,
      x: xOf(startIdx + i),
      y: yOf(p.value),
    }));
  }, [points, scrollX, plotW, minVal, maxVal]);

  const polylineStr = useMemo(
    () => visiblePoints.map((d) => `${d.x.toFixed(1)},${d.y.toFixed(1)}`).join(" "),
    [visiblePoints]
  );

  const areaStr = useMemo(() => {
    if (visiblePoints.length < 2) return "";
    const first = visiblePoints[0];
    const last = visiblePoints[visiblePoints.length - 1];
    const baseY = PAD_TOP + plotH;
    return `${first.x.toFixed(1)},${baseY} ${polylineStr} ${last.x.toFixed(1)},${baseY}`;
  }, [visiblePoints, polylineStr, plotH]);

  const clampScroll = (next: number) => Math.min(maxScrollX, Math.max(0, next));

  // Keep only the newest pointer position; wheel distances must accumulate.
  const pending = useRef<{ frame: number; last: number; scroll?: number; hover?: number | null }>({frame: 0, last: 0});
  const schedule = () => {
    const state = pending.current;
    if (state.frame) return;
    const flush = (now: number) => {
      if (now - state.last < 1000 / fps - 0.6) {
        state.frame = requestAnimationFrame(flush);
        return;
      }
      state.frame = 0;
      state.last = now;
      if (state.scroll !== undefined) setScrollX(state.scroll);
      if (state.hover !== undefined) setHoverIdx(state.hover);
      state.scroll = state.hover = undefined;
    };
    state.frame = requestAnimationFrame(flush);
  };

  useEffect(() => {
    const state = pending.current;
    return () => {
      cancelAnimationFrame(state.frame);
      state.frame = 0;
      state.scroll = state.hover = undefined;
    };
  }, [fps, maxScrollX, points]);

  const onPointerDown = (e: React.PointerEvent<SVGSVGElement>) => {
    setDragging(true);
    dragStartRef.current = { clientX: e.clientX, startScrollX: pending.current.scroll ?? scrollX };
    e.currentTarget.setPointerCapture(e.pointerId);
  };

  const onPointerMove = (e: React.PointerEvent<SVGSVGElement>) => {
    if (dragging) {
      const dx = e.clientX - dragStartRef.current.clientX;
      pending.current.scroll = clampScroll(dragStartRef.current.startScrollX - dx);
      pending.current.hover = null;
      schedule();
      return;
    }
    if (points.length === 0) return;
    const rect = e.currentTarget.getBoundingClientRect();
    const localX = e.clientX - rect.left;
    const rawIdx = Math.round((localX - PAD_LEFT - 12 + scrollX) / STEP_PX);
    pending.current.hover = localX >= PAD_LEFT && localX <= viewportW - PAD_RIGHT
      && rawIdx >= 0 && rawIdx < points.length ? rawIdx : null;
    schedule();
  };

  const onPointerUp = (e: React.PointerEvent<SVGSVGElement>) => {
    if (dragging) {
      setDragging(false);
      e.currentTarget.releasePointerCapture(e.pointerId);
    }
  };

  useEffect(() => {
    const el = containerRef.current?.querySelector("svg[data-plot]");
    if (!el || maxScrollX <= 0) return;
    const onWheel = (event: Event) => {
      const e = event as WheelEvent;
      if (e.ctrlKey) return;
      const delta = Math.abs(e.deltaX) > Math.abs(e.deltaY) ? e.deltaX : e.deltaY;
      const prev = pending.current.scroll ?? scrollX;
      const next = clampScroll(prev + delta);
      if (next === prev) return;
      e.preventDefault();
      pending.current.scroll = next;
      pending.current.hover = null;
      schedule();
    };
    el.addEventListener("wheel", onWheel, {passive: false});
    return () => el.removeEventListener("wheel", onWheel);
  }, [scrollX, maxScrollX, fps]);

  const hovered = hoverIdx !== null ? points[hoverIdx] : null;
  const hoveredX = hoverIdx !== null ? xOf(hoverIdx) : 0;

  if (loading && points.length === 0) {
    return (
      <div className="flex h-[240px] items-center justify-center rounded-xl border border-zinc-200/80 bg-[#FAFAFA] text-xs text-zinc-500">
        正在读取本机采集波形数据...
      </div>
    );
  }

  if (points.length === 0) {
    return (
      <div className="flex h-[240px] flex-col items-center justify-center gap-2 rounded-xl border border-dashed border-zinc-200 bg-[#FAFAFA] px-6 text-center">
        <MoveHorizontal className="h-5 w-5 text-zinc-400" />
        <div className="text-xs font-medium text-zinc-700">当前工程暂无历史采集波形记录</div>
        <div className="max-w-md text-[11px] leading-relaxed text-zinc-500">
          当本机 Daemon 或产线采集任务写入缓冲样本后，波形会自动在此处按固定比例尺展开；支持左右拖拽查看不同时间段，悬停看数值，双击数据点查看对应图像。
        </div>
      </div>
    );
  }

  const firstVisibleTs = visiblePoints[0]?.pt.ts?.slice(11, 19) || visiblePoints[0]?.pt.ts || "-";
  const lastVisibleTs =
    visiblePoints[visiblePoints.length - 1]?.pt.ts?.slice(11, 19) ||
    visiblePoints[visiblePoints.length - 1]?.pt.ts ||
    "-";

  return (
    <div ref={containerRef} className="select-none">
      {/* Toolbar Info */}
      <div className="mb-2 flex flex-wrap items-center justify-between gap-2 text-[11px] text-zinc-500">
        <div className="flex items-center gap-2">
          <Badge tone="neutral">固定步距 {STEP_PX}px/点</Badge>
          <span>总计 {points.length} 个采样点</span>
          <span className="font-mono text-zinc-400">
            窗口: {firstVisibleTs} → {lastVisibleTs}
          </span>
        </div>
        <div className="flex items-center gap-3 text-zinc-400">
          <span className="inline-flex items-center gap-1">
            <GripHorizontal className="h-3.5 w-3.5" />
            按住左右拖拽平移时间轴
          </span>
          <span className="inline-flex items-center gap-1">
            <ImageIcon className="h-3.5 w-3.5" />
            双击数据点查看原图
          </span>
        </div>
      </div>

      {/* Main Fixed-Scale Pannable SVG */}
      <div className="relative overflow-hidden rounded-xl border border-zinc-200/80 bg-[#FAFAFA]">
        <svg
          data-plot=""
          width={viewportW}
          height={CHART_H}
          className={`block ${dragging ? "cursor-grabbing" : "cursor-grab"}`}
          onPointerDown={onPointerDown}
          onPointerMove={onPointerMove}
          onPointerUp={onPointerUp}
          onPointerLeave={() => {
            pending.current.hover = null;
            setDragging(false);
            setHoverIdx(null);
          }}
          onDoubleClick={() => {
            if (hovered) onInspectPoint(hovered);
          }}
        >
          <defs>
            <linearGradient id="av-wave-fill" x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stopColor="#18181B" stopOpacity="0.14" />
              <stop offset="100%" stopColor="#18181B" stopOpacity="0.01" />
            </linearGradient>
            <clipPath id="av-plot-clip">
              <rect x={PAD_LEFT} y={PAD_TOP - 8} width={plotW} height={plotH + 16} />
            </clipPath>
          </defs>

          {/* Horizontal Y-axis Grid & Labels */}
          {yTicks.map((tv, i) => {
            const y = yOf(tv);
            return (
              <g key={i}>
                <line
                  x1={PAD_LEFT}
                  x2={viewportW - PAD_RIGHT}
                  y1={y}
                  y2={y}
                  stroke="#E4E4E7"
                  strokeDasharray="3 3"
                />
                <text
                  x={PAD_LEFT - 8}
                  y={y + 3.5}
                  textAnchor="end"
                  className="fill-zinc-400 font-mono text-[10px]"
                >
                  {tv.toFixed(1)}
                </text>
              </g>
            );
          })}

          {/* Clipped Waveform Plot */}
          <g clipPath="url(#av-plot-clip)">
            {areaStr && <polygon points={areaStr} fill="url(#av-wave-fill)" />}
            {polylineStr && (
              <polyline
                fill="none"
                stroke="#18181B"
                strokeWidth="1.75"
                strokeLinejoin="round"
                strokeLinecap="round"
                points={polylineStr}
              />
            )}

            {/* Hover Crosshair */}
            {hovered && (
              <line
                x1={hoveredX}
                x2={hoveredX}
                y1={PAD_TOP}
                y2={PAD_TOP + plotH}
                stroke="#71717A"
                strokeDasharray="3 3"
              />
            )}

            {/* Sample Points */}
            {visiblePoints.map(({ pt, idx, x, y }) => {
              const isNg = pt.status === "NG";
              const isHover = idx === hoverIdx;
              return (
                <circle
                  key={pt.capture_id}
                  cx={x}
                  cy={y}
                  r={isHover ? 5.5 : isNg ? 4 : 2.8}
                  fill={isNg ? "#E11D48" : isHover ? "#18181B" : "#FFFFFF"}
                  stroke={isNg ? "#BE123C" : "#18181B"}
                  strokeWidth={isHover ? 2 : 1.5}
                />
              );
            })}
          </g>

          {/* X-axis Time Labels (every 4th visible point) */}
          {visiblePoints
            .filter((_, i) => i % 4 === 0)
            .map(({ pt, x }) => (
              <text
                key={`t-${pt.capture_id}`}
                x={x}
                y={CHART_H - 9}
                textAnchor="middle"
                className="fill-zinc-400 font-mono text-[10px]"
              >
                {(pt.ts || "").slice(11, 19) || `#${pt.index}`}
              </text>
            ))}
        </svg>

        {/* Floating Hover Tooltip */}
        {hovered && (
          <div
            className="pointer-events-none absolute top-2.5 z-10 w-56 rounded-xl border border-zinc-200 bg-white/95 p-2.5 text-[11px] shadow-md backdrop-blur"
            style={{
              left: Math.min(viewportW - 236, Math.max(PAD_LEFT + 8, hoveredX + 12)),
            }}
          >
            <div className="flex items-center justify-between">
              <span className="font-mono font-semibold text-zinc-900">{hovered.capture_id}</span>
              <Badge tone={hovered.status === "NG" ? "danger" : "success"}>
                {hovered.status}
              </Badge>
            </div>
            <div className="mt-1.5 space-y-0.5 text-zinc-600">
              <div className="flex justify-between">
                <span className="text-zinc-400">数值</span>
                <span className="font-mono font-medium text-zinc-900">
                  {hovered.value} {unit || hovered.unit}
                </span>
              </div>
              <div className="flex justify-between">
                <span className="text-zinc-400">时间</span>
                <span className="font-mono">{hovered.ts || "-"}</span>
              </div>
              <div className="flex justify-between">
                <span className="text-zinc-400">相机</span>
                <span className="font-mono">{hovered.camera_id}</span>
              </div>
            </div>
            <div className="mt-1.5 border-t border-zinc-100 pt-1 text-[10px] text-zinc-400">
              双击该数据点查看对应图像
            </div>
          </div>
        )}
      </div>

      {/* Horizontal Pan Scrubber Bar */}
      {maxScrollX > 0 && (
        <div className="mt-2.5 flex items-center gap-3">
          <span className="shrink-0 font-mono text-[10px] text-zinc-400">较早</span>
          <input
            type="range"
            min={0}
            max={maxScrollX}
            value={Math.round(scrollX)}
            onChange={(e) => setScrollX(Number(e.target.value))}
            className="h-1.5 w-full cursor-pointer accent-zinc-900"
          />
          <span className="shrink-0 font-mono text-[10px] text-zinc-400">最新</span>
        </div>
      )}
    </div>
  );
});
