import { useEffect, useMemo, useRef, useState } from "react";
import {
  Activity,
  AlertTriangle,
  Download,
  Eye,
  EyeOff,
  Image as ImageIcon,
  Pause,
  Play,
  RotateCcw,
  ZoomIn,
  ZoomOut,
} from "lucide-react";
import { api, Batch, Channel, channels, Config, Sample, stamp, timeLabel } from "../core/monitor";
import { mediaUrl } from "../core/api";
import { useLive } from "../core/useLive";
import { Badge, Button, Card } from "./ui";

const palette = ["#059669", "#2563eb", "#d97706", "#9333ea", "#0891b2", "#e11d48", "#4f46e5", "#65a30d"];
const fmt = (n?: number | null) => (n == null ? "缺值" : Number(n.toPrecision(6)).toString());
type Props = { project: string; config: Config; history: boolean; fps: number };
type Trace = Channel & { color: string };

function download(rows: Sample[], metrics: Channel[], format: "csv" | "json") {
  const quote = (value: unknown) => {
    const text = String(value ?? "");
    const safe = typeof value === "string" && /^[=+\-@\t\r]/.test(text) ? "'" + text : text;
    return `"${safe.replace(/"/g, '""')}"`;
  };
  const table = [
    [
      "UTC",
      "id",
      "source",
      "counter",
      "gap",
      "reset",
      "alarm",
      "alarms",
      "capture",
      ...metrics.map((m) => `${m.origin}/${m.label} ${m.unit}`),
    ],
    ...rows.map((r) => [
      stamp(r.ts),
      r.id,
      r.source,
      r.counter,
      r.gap,
      r.reset,
      r.alarm ? "1" : "0",
      Object.entries(r.alarms ?? {}).map(([id, side]) => `${id}:${side}`).join(";"),
      r.capture,
      ...metrics.map((m) => r.values[m.id]),
    ]),
  ];
  const content =
    format === "csv"
      ? "\uFEFF" + table.map((row) => row.map(quote).join(",")).join("\r\n")
      : JSON.stringify(
          {
            primary_metric_key: metrics[0]?.id,
            metrics: Object.fromEntries(
              metrics.map((m) => [
                m.id,
                {
                  ...m,
                  samples: rows
                    .filter((r) => m.id in r.values)
                    .map((r) => ({
                      index: r.id,
                      value: r.values[m.id],
                      counter: r.counter,
                      counter_gap: r.gap,
                      counter_reset: r.reset,
                      alarm: Boolean(r.alarm),
                      alarms: r.alarms ?? {},
                      observed_at: stamp(r.ts),
                      capture_id: r.capture,
                    })),
                },
              ]),
            ),
          },
          null,
          2,
        );
  const a = document.createElement("a");
  a.href = URL.createObjectURL(
    new Blob([content], { type: format === "csv" ? "text/csv" : "application/json" }),
  );
  a.download = `monitor-${Date.now()}.${format}`;
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 10000);
}

export function MonitorPlots({ project, config, history, fps }: Props) {
  const [groupId, setGroupId] = useState(config.groups[0].id);
  const group = config.groups.find((g) => g.id === groupId) ?? config.groups[0];
  const [pages, setPages] = useState<number[]>([0]);
  const [paused, setPaused] = useState(false);
  const [rows, setRows] = useState<Sample[]>([]);
  const [warning, setWarning] = useState("");
  const [resetKey, setResetKey] = useState(0);
  const cursor = useRef(0);
  const before = pages[pages.length - 1];
  const url = `${api}rows?project=${encodeURIComponent(project)}&before=${before}`;
  const live = useLive<Batch>(paused ? "" : url, history ? 60000 : 100, project, history ? undefined : cursor);
  useEffect(() => {
    const data = live.data;
    if (!data) return;
    if (data.expired) setWarning("部分旧记录已超出保留范围。");
    if (history) setRows(data.rows);
    else if (data.rows.length) {
      const fresh = data.rows.filter((row) => row.id > cursor.current);
      if (!fresh.length) return;
      cursor.current = fresh[fresh.length - 1].id;
      setRows((old) => [...old, ...fresh].slice(-2000));
      if (data.more && data.rows[0].id > 1) live.refresh();
    }
  }, [live.data, history]);
  useEffect(() => {
    setWarning("");
    setResetKey((v) => v + 1);
  }, [groupId]);
  const metrics = useMemo(() => {
    const all = channels(config);
    return group.refs.map((id) => all.find((m) => m.id === id)).filter((m): m is NonNullable<typeof m> => Boolean(m));
  }, [config, group]);
  return (
    <Card>
      <div className="mb-4 flex flex-wrap items-center gap-2">
        <div className="flex flex-wrap items-center gap-1">
          {config.groups.map((g) => (
            <Button
              key={g.id}
              size="sm"
              variant={group.id === g.id ? "primary" : "ghost"}
              onClick={() => setGroupId(g.id)}
            >
              {g.name}
            </Button>
          ))}
        </div>
        <div className="ml-auto flex flex-wrap items-center gap-2">
          {history ? (
            <>
              <Button
                size="sm"
                disabled={!rows.length || !live.data?.more}
                onClick={() => {
                  setPages([...pages, rows[0].id]);
                  setRows([]);
                  setResetKey((v) => v + 1);
                }}
              >
                更早
              </Button>
              <Button
                size="sm"
                disabled={pages.length < 2}
                onClick={() => {
                  setPages(pages.slice(0, -1));
                  setRows([]);
                  setResetKey((v) => v + 1);
                }}
              >
                更新
              </Button>
            </>
          ) : (
            <Button
              size="sm"
              variant={paused ? "primary" : "secondary"}
              onClick={() => setPaused(!paused)}
            >
              {paused ? <Play className="h-3.5 w-3.5" /> : <Pause className="h-3.5 w-3.5" />}
              {paused ? "恢复实时" : "暂停显示"}
            </Button>
          )}
        </div>
      </div>
      {(live.error || warning) && (
        <p className="mb-3 text-xs text-rose-700" role="alert">
          {live.error || warning}
        </p>
      )}
      {rows.length ? (
        <WaveformWorkbench
          key={`${group.id}:${before}:${resetKey}`}
          rows={rows}
          metrics={metrics}
          fps={fps}
          overlay={group.overlay}
          history={history}
          paused={paused}
          freeze={history ? undefined : () => setPaused(true)}
        />
      ) : (
        <div className="flex h-56 flex-col items-center justify-center gap-2 rounded-2xl border border-dashed border-zinc-200 bg-zinc-50/70 text-xs text-zinc-500">
          <Activity className="h-5 w-5 text-zinc-300" />
          {live.loading && !paused ? "正在读取样本…" : "暂无记录，请检查采集任务和数据来源。"}
        </div>
      )}
    </Card>
  );
}

function useWidth() {
  const ref = useRef<HTMLDivElement>(null);
  const [width, setWidth] = useState(960);
  useEffect(() => {
    const node = ref.current;
    if (!node) return;
    const measure = () => setWidth(Math.max(520, Math.round(node.clientWidth)));
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(node);
    return () => observer.disconnect();
  }, []);
  return { ref, width };
}

function niceRange(values: number[], lows: Array<number | undefined>, highs: Array<number | undefined>) {
  const nums = [...values, ...lows, ...highs].filter((v): v is number => typeof v === "number" && Number.isFinite(v));
  if (!nums.length) return { lo: 0, hi: 1, ticks: [0, 0.5, 1], step: 0.5 };
  let lo = Math.min(...nums);
  let hi = Math.max(...nums);
  if (lo === hi) {
    const pad = Math.max(Math.abs(lo) * 0.08, 0.5);
    lo -= pad;
    hi += pad;
  } else {
    const pad = (hi - lo) * 0.08;
    lo -= pad;
    hi += pad;
  }
  const rawStep = (hi - lo) / 4;
  const exponent = Math.floor(Math.log10(rawStep || 1));
  const fraction = rawStep / Math.pow(10, exponent);
  const niceFraction = fraction <= 1 ? 1 : fraction <= 2 ? 2 : fraction <= 2.5 ? 2.5 : fraction <= 5 ? 5 : 10;
  const step = niceFraction * Math.pow(10, exponent);
  const start = Math.floor(lo / step) * step;
  const end = Math.ceil(hi / step) * step;
  const ticks: number[] = [];
  for (let v = start, i = 0; v <= end + step * 0.001 && i < 16; i++, v += step) ticks.push(Number(v.toPrecision(12)));
  return { lo: start, hi: end, ticks, step };
}

function axisNumber(n: number, step: number) {
  if (!Number.isFinite(n)) return "-";
  const decimals = Math.max(0, Math.min(6, -Math.floor(Math.log10(Math.abs(step) || 1)) + (step < 1 ? 1 : 0)));
  const text = n.toFixed(decimals);
  return text.replace(/\.?0+$/, "") || "0";
}

function tickTime(ts: number, span: number) {
  const d = new Date(ts * 1000);
  const pad = (n: number, width = 2) => String(n).padStart(width, "0");
  const base = `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
  return span < 20 ? `${base}.${pad(d.getMilliseconds(), 3)}` : base;
}

function fmtDuration(seconds: number) {
  if (!Number.isFinite(seconds)) return "-";
  if (seconds < 1) return `${Math.round(seconds * 1000)} ms`;
  if (seconds < 60) return `${seconds.toFixed(2)} s`;
  return `${Math.floor(seconds / 60)}m ${Math.round(seconds % 60)}s`;
}

function nearestRow(rows: Sample[], ts: number, metricId?: string) {
  let best: Sample | undefined;
  let bestDiff = Infinity;
  for (const row of rows) {
    if (metricId && !(metricId in row.values)) continue;
    const diff = Math.abs(row.ts - ts);
    if (diff < bestDiff) {
      best = row;
      bestDiff = diff;
    }
  }
  return best;
}

function WaveformWorkbench({
  rows,
  metrics,
  fps,
  overlay,
  history,
  paused,
  freeze,
}: {
  rows: Sample[];
  metrics: Channel[];
  fps: number;
  overlay: boolean;
  history: boolean;
  paused: boolean;
  freeze?: () => void;
}) {
  const { ref: widthRef, width } = useWidth();
  const traces = useMemo<Trace[]>(
    () => metrics.map((m, i) => ({ ...m, color: palette[i % palette.length] })),
    [metrics],
  );
  const mixedUnits = new Set(traces.map((t) => t.unit)).size > 1;
  const [stackMode, setStackMode] = useState(!overlay || mixedUnits);
  const [hiddenIds, setHiddenIds] = useState<Set<string>>(new Set());
  const [viewCount, setViewCount] = useState(300);
  const [offset, setOffset] = useState(0);
  const [hoverTs, setHoverTs] = useState<number | null>(null);
  const [photo, setPhoto] = useState<Sample | null>(null);
  const wrapRef = useRef<HTMLDivElement>(null);
  const dragRef = useRef<{ x: number; offset: number; moved: boolean } | null>(null);
  const lastHoverUpdate = useRef(0);

  const ordered = useMemo(() => {
    const ids = new Set(metrics.map((m) => m.id));
    const selected = rows.filter((r) => Object.keys(r.values).some((id) => ids.has(id)));
    if (selected.some((row, i) => i > 0 && row.ts < selected[i - 1].ts)) {
      selected.sort((a, b) => a.ts - b.ts || a.id - b.id);
    }
    return selected;
  }, [rows, metrics]);
  const maxOffset = Math.max(0, ordered.length - viewCount);
  const safeOffset = Math.min(offset, maxOffset);
  const end = ordered.length - safeOffset;
  const start = Math.max(0, end - viewCount);
  const view = useMemo(() => ordered.slice(start, end), [ordered, start, end]);
  const from = view[0]?.ts ?? 0;
  const rawTo = view[view.length - 1]?.ts ?? from;
  const span = Math.max(rawTo - from, 0.001);
  const to = from + span;

  const visibleTraces = useMemo(() => traces.filter((t) => !hiddenIds.has(t.id)), [traces, hiddenIds]);
  const panels = useMemo(() => {
    if (!visibleTraces.length) return [];
    if (!stackMode && !mixedUnits) return [{ key: "overlay", channels: visibleTraces }];
    return visibleTraces.map((t) => ({ key: t.id, channels: [t] }));
  }, [visibleTraces, stackMode, mixedUnits]);

  const leftPad = 70;
  const rightPad = 18;
  const topPad = 16;
  const bottomAxis = 38;
  const panelHeight = stackMode ? 220 : 340;
  const panelGap = 18;
  const chartWidth = width;
  const plotW = Math.max(120, chartWidth - leftPad - rightPad);
  const totalHeight = Math.max(260, panels.length * panelHeight + Math.max(0, panels.length - 1) * panelGap + bottomAxis);
  const xOf = (ts: number) => leftPad + ((ts - from) / span) * plotW;
  const tsOf = (x: number) => from + Math.max(0, Math.min(1, (x - leftPad) / plotW)) * span;

  const xTicks = useMemo(() => {
    const count = Math.max(4, Math.min(8, Math.floor(plotW / 125)));
    return Array.from({ length: count + 1 }, (_, i) => from + (span * i) / count);
  }, [from, span, plotW]);

  const traceRows = useMemo(() => {
    const map = new Map<string, Sample[]>();
    for (const trace of traces) {
      map.set(trace.id, view.filter((r) => r.source === trace.source && r.values[trace.id] != null));
    }
    return map;
  }, [view, traces]);

  useEffect(() => {
    setOffset((old) => Math.min(old, Math.max(0, ordered.length - viewCount)));
  }, [ordered.length, viewCount]);

  useEffect(() => {
    const node = widthRef.current;
    if (!node) return;
    const onWheel = (event: WheelEvent) => {
      if (event.ctrlKey) return;
      event.preventDefault();
      const delta = Math.abs(event.deltaY) >= Math.abs(event.deltaX) ? event.deltaY : event.deltaX;
      setViewCount((old) => {
        const next = Math.round(old * (delta > 0 ? 1.25 : 0.8));
        return Math.max(20, Math.min(2000, Math.min(Math.max(20, ordered.length), next)));
      });
    };
    node.addEventListener("wheel", onWheel, { passive: false });
    return () => node.removeEventListener("wheel", onWheel);
  }, [ordered.length, widthRef]);

  function toggleTrace(id: string) {
    setHiddenIds((old) => {
      const next = new Set(old);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }

  function hoverFromClientX(clientX: number) {
    const rect = wrapRef.current?.getBoundingClientRect();
    if (!rect) return null;
    const x = clientX - rect.left;
    if (x < leftPad || x > chartWidth - rightPad) return null;
    return tsOf(x);
  }

  const hoverEntries = useMemo(() => {
    if (hoverTs == null) return [];
    return visibleTraces.map((trace) => {
      const row = nearestRow(traceRows.get(trace.id) ?? [], hoverTs, trace.id);
      return { trace, row, value: row?.values[trace.id] ?? null };
    });
  }, [hoverTs, visibleTraces, traceRows]);

  function inspectAt(ts: number) {
    const candidates = visibleTraces.length ? visibleTraces : traces;
    let best: Sample | undefined;
    let bestDiff = Infinity;
    for (const trace of candidates) {
      const row = nearestRow(traceRows.get(trace.id) ?? [], ts, trace.id);
      if (!row) continue;
      const diff = Math.abs(row.ts - ts);
      if (diff < bestDiff) {
        best = row;
        bestDiff = diff;
      }
    }
    if (best) setPhoto(best);
  }

  const windowStats = useMemo(() => {
    const result: Record<string, { mean: number | null; p95: number | null; min: number | null; max: number | null }> = {};
    for (const trace of traces) {
      const nums = (traceRows.get(trace.id) ?? [])
        .map((r) => r.values[trace.id])
        .filter((n): n is number => typeof n === "number" && Number.isFinite(n))
        .sort((a, b) => a - b);
      if (!nums.length) {
        result[trace.id] = { mean: null, p95: null, min: null, max: null };
        continue;
      }
      result[trace.id] = {
        mean: nums.reduce((a, b) => a + b, 0) / nums.length,
        p95: nums[Math.max(0, Math.ceil(nums.length * 0.95) - 1)],
        min: nums[0],
        max: nums[nums.length - 1],
      };
    }
    return result;
  }, [traces, traceRows]);

  function traceValueAt(trace: Trace, ts: number | null) {
    if (ts != null) {
      const row = nearestRow(traceRows.get(trace.id) ?? [], ts, trace.id);
      return row?.values[trace.id] ?? null;
    }
    const list = traceRows.get(trace.id) ?? [];
    return list[list.length - 1]?.values[trace.id] ?? null;
  }

  function resetView() {
    setOffset(0);
    setViewCount(300);
    setHiddenIds(new Set());
    setHoverTs(null);
  }

  if (!view.length) return <p className="py-8 text-center text-xs text-zinc-500">当前记录范围没有本组指标。</p>;
  const hoverX = hoverTs == null ? null : xOf(hoverTs);
  const visibleCount = view.length;

  return (
    <>
      {/* Metric summary cards */}
      <div className="mb-4 grid gap-2 sm:grid-cols-2 xl:grid-cols-3 2xl:grid-cols-4">
        {traces.map((trace) => {
          const active = !hiddenIds.has(trace.id);
          const value = traceValueAt(trace, hoverTs);
          const stat = windowStats[trace.id];
          const outside =
            value != null &&
            ((trace.low != null && value < trace.low) || (trace.high != null && value > trace.high));
          const outsideCount = (traceRows.get(trace.id) ?? []).filter((row) => {
            const v = row.values[trace.id];
            return v != null && ((trace.low != null && v < trace.low) || (trace.high != null && v > trace.high));
          }).length;
          return (
            <div
              key={trace.id}
              className={`rounded-xl border px-3 py-2.5 transition ${
                active ? "border-zinc-200 bg-white shadow-sm" : "border-zinc-200/70 bg-zinc-50 opacity-55"
              }`}
            >
              <div className="flex items-center justify-between gap-2">
                <button
                  className="flex min-w-0 items-center gap-2 text-left"
                  onClick={() => toggleTrace(trace.id)}
                  title={active ? "点击隐藏该通道" : "点击显示该通道"}
                >
                  <span className="h-2.5 w-2.5 shrink-0 rounded-full" style={{ background: trace.color }} />
                  <span className="truncate text-[11px] font-semibold text-zinc-700">
                    {trace.origin} / {trace.label}
                  </span>
                </button>
                <button
                  className="rounded p-1 text-zinc-400 hover:bg-zinc-100 hover:text-zinc-700"
                  onClick={() => toggleTrace(trace.id)}
                  aria-label={active ? "隐藏通道" : "显示通道"}
                >
                  {active ? <Eye className="h-3.5 w-3.5" /> : <EyeOff className="h-3.5 w-3.5" />}
                </button>
              </div>
              <div className="mt-1.5 flex items-baseline gap-1.5 tabular-nums">
                <span
                  className={`text-xl font-semibold tracking-tight ${outside ? "text-rose-700" : "text-zinc-900"}`}
                >
                  {fmt(value)}
                </span>
                <span className="text-[11px] text-zinc-500">{trace.unit}</span>
                {outside && <Badge tone="danger">超限</Badge>}
              </div>
              <div className="mt-1 flex flex-wrap gap-x-3 gap-y-0.5 text-[10px] tabular-nums text-zinc-500">
                <span>均值 {fmt(stat.mean)}</span>
                <span>P95 {fmt(stat.p95)}</span>
                <span>范围 {fmt(stat.min)} ~ {fmt(stat.max)}</span>
              </div>
              {(trace.low != null || trace.high != null) && (
                <div className="mt-0.5 flex items-center gap-2 text-[10px] text-zinc-400">
                  <span>
                    目标 {trace.low ?? "不限"} ~ {trace.high ?? "不限"} {trace.unit}
                  </span>
                  {outsideCount > 0 && (
                    <span className="font-medium text-rose-700">窗口内超限 {outsideCount} 条</span>
                  )}
                </div>
              )}
            </div>
          );
        })}
      </div>

      {/* View controls */}
      <div className="mb-3 flex flex-wrap items-center gap-x-3 gap-y-2 text-[11px] text-zinc-600">
        <div className="flex items-center gap-2 font-mono">
          <Activity className="h-3.5 w-3.5 text-emerald-600" />
          <span>{timeLabel(from)}</span>
          <span className="text-zinc-400">→</span>
          <span>{timeLabel(to)}</span>
          <span className="text-zinc-400">· {visibleCount} 条 · 跨度 {fmtDuration(to - from)}</span>
        </div>
        <div className="ml-auto flex flex-wrap items-center gap-1.5">
          <Button
            size="sm"
            variant={stackMode ? "primary" : "ghost"}
            onClick={() => setStackMode(true)}
          >
            上下分图
          </Button>
          <Button
            size="sm"
            variant={!stackMode ? "primary" : "ghost"}
            disabled={mixedUnits}
            onClick={() => setStackMode(false)}
          >
            同单位叠加
          </Button>
          <span className="mx-1 h-4 w-px bg-zinc-200" />
          <button
            className="rounded-lg border border-zinc-200 bg-white p-1.5 hover:bg-zinc-50 disabled:opacity-40"
            disabled={viewCount <= 20}
            onClick={() => setViewCount((n) => Math.max(20, Math.round(n * 0.75)))}
            title="放大时间轴（减少显示点数）"
          >
            <ZoomIn className="h-3.5 w-3.5" />
          </button>
          <button
            className="rounded-lg border border-zinc-200 bg-white p-1.5 hover:bg-zinc-50 disabled:opacity-40"
            disabled={viewCount >= Math.max(20, ordered.length)}
            onClick={() => setViewCount((n) => Math.min(Math.max(20, ordered.length), Math.round(n * 1.33)))}
            title="缩小时间轴（增加显示点数）"
          >
            <ZoomOut className="h-3.5 w-3.5" />
          </button>
          {safeOffset > 0 && (
            <Button size="sm" variant="secondary" onClick={() => setOffset(0)}>
              回到最新
            </Button>
          )}
          <Button size="sm" variant="ghost" onClick={resetView}>
            <RotateCcw className="h-3.5 w-3.5" />
            重置
          </Button>
          <Button size="sm" variant="ghost" onClick={() => download(view, metrics, "csv")}>
            <Download className="h-3.5 w-3.5" />
            CSV
          </Button>
          <Button size="sm" variant="ghost" onClick={() => download(view, metrics, "json")}>
            <Download className="h-3.5 w-3.5" />
            JSON
          </Button>
        </div>
      </div>

      {/* Chart */}
      <div ref={widthRef} className="relative overflow-hidden rounded-2xl border border-zinc-200 bg-white shadow-inner">
        {!visibleTraces.length ? (
          <div className="flex h-56 flex-col items-center justify-center gap-2 text-xs text-zinc-500">
            <EyeOff className="h-5 w-5 text-zinc-300" />
            所有通道已隐藏
            <Button size="sm" onClick={() => setHiddenIds(new Set())}>
              显示全部通道
            </Button>
          </div>
        ) : (
          <div
            ref={wrapRef}
            className="relative touch-none select-none"
            onPointerDown={(event) => {
              if (event.button !== 0) return;
              dragRef.current = { x: event.clientX, offset: safeOffset, moved: false };
              event.currentTarget.setPointerCapture(event.pointerId);
            }}
            onPointerMove={(event) => {
              const drag = dragRef.current;
              if (drag) {
                const dx = event.clientX - drag.x;
                if (Math.abs(dx) > 2) {
                  drag.moved = true;
                  freeze?.();
                  const shift = Math.round((dx / plotW) * viewCount);
                  setOffset(Math.max(0, Math.min(maxOffset, drag.offset + shift)));
                  setHoverTs(null);
                }
                return;
              }
              const now = performance.now();
              if (now - lastHoverUpdate.current < 1000 / Math.max(15, fps) - 0.5) return;
              lastHoverUpdate.current = now;
              setHoverTs(hoverFromClientX(event.clientX));
            }}
            onPointerUp={(event) => {
              dragRef.current = null;
              if (event.currentTarget.hasPointerCapture(event.pointerId)) {
                event.currentTarget.releasePointerCapture(event.pointerId);
              }
            }}
            onPointerCancel={() => {
              dragRef.current = null;
            }}
            onPointerLeave={() => {
              if (!dragRef.current) setHoverTs(null);
            }}
            onDoubleClick={(event) => {
              const ts = hoverFromClientX(event.clientX);
              if (ts != null) inspectAt(ts);
            }}
          >
            <svg
              width={chartWidth}
              height={totalHeight}
              className={`block ${dragRef.current?.moved ? "cursor-grabbing" : "cursor-crosshair"}`}
              role="img"
              aria-label="采集波形图"
            >
              <defs>
                <pattern id="wf-grid" width={plotW / Math.max(1, xTicks.length - 1)} height="24" patternUnits="userSpaceOnUse">
                  <path d="M 24 0 L 0 0 0 24" fill="none" stroke="#f4f4f5" strokeWidth="1" />
                </pattern>
                <clipPath id="wf-clip">
                  <rect x={leftPad} y={0} width={plotW} height={totalHeight} />
                </clipPath>
              </defs>

              {/* X grid & labels */}
              {xTicks.map((ts, idx) => {
                const x = xOf(ts);
                return (
                  <g key={idx}>
                    <line
                      x1={x}
                      x2={x}
                      y1={topPad}
                      y2={totalHeight - bottomAxis}
                      stroke="#e4e4e7"
                      strokeDasharray="3 4"
                    />
                    <text
                      x={x}
                      y={totalHeight - 13}
                      textAnchor={idx === 0 ? "start" : idx === xTicks.length - 1 ? "end" : "middle"}
                      className="fill-zinc-400 font-mono text-[10px]"
                    >
                      {tickTime(ts, span)}
                    </text>
                  </g>
                );
              })}

              {panels.map((panel, panelIdx) => {
                const top = topPad + panelIdx * (panelHeight + panelGap);
                const plotTop = top + 14;
                const plotH = panelHeight - 34;
                const panelChannels = panel.channels;
                const values = panelChannels.flatMap((trace) =>
                  (traceRows.get(trace.id) ?? [])
                    .map((r) => r.values[trace.id])
                    .filter((n): n is number => typeof n === "number" && Number.isFinite(n)),
                );
                const range = niceRange(
                  values,
                  panelChannels.map((t) => t.low),
                  panelChannels.map((t) => t.high),
                );
                const yOf = (value: number) =>
                  plotTop + plotH - ((value - range.lo) / Math.max(1e-12, range.hi - range.lo)) * plotH;
                const unitLabel = panelChannels.length === 1
                  ? `${panelChannels[0].origin} / ${panelChannels[0].label}${panelChannels[0].unit ? ` (${panelChannels[0].unit})` : ""}`
                  : `叠加 ${panelChannels.length} 个通道${panelChannels[0].unit ? ` (${panelChannels[0].unit})` : ""}`;
                return (
                  <g key={panel.key}>
                    {/* panel label */}
                    <text x={leftPad} y={top + 10} className="fill-zinc-500 text-[10px] font-medium">
                      {unitLabel}
                    </text>
                    {/* horizontal grid & y labels */}
                    {range.ticks.map((tick) => {
                      const y = yOf(tick);
                      return (
                        <g key={tick}>
                          <line
                            x1={leftPad}
                            x2={chartWidth - rightPad}
                            y1={y}
                            y2={y}
                            stroke="#e4e4e7"
                            strokeDasharray="2 4"
                          />
                          <text
                            x={leftPad - 8}
                            y={y + 3}
                            textAnchor="end"
                            className="fill-zinc-400 font-mono text-[10px]"
                          >
                            {axisNumber(tick, range.step)}
                          </text>
                        </g>
                      );
                    })}
                    {/* reference lines */}
                    {panelChannels.map((trace) => (
                      <g key={`ref-${trace.id}`}>
                        {[
                          { value: trace.low, label: "下限" },
                          { value: trace.high, label: "上限" },
                        ].map(({ value, label }) =>
                          value != null && Number.isFinite(value) ? (
                            <g key={label}>
                              <line
                                x1={leftPad}
                                x2={chartWidth - rightPad}
                                y1={yOf(value)}
                                y2={yOf(value)}
                                stroke={trace.color}
                                strokeOpacity="0.75"
                                strokeDasharray="6 4"
                              />
                              <text
                                x={chartWidth - rightPad - 4}
                                y={yOf(value) - 3}
                                textAnchor="end"
                                className="font-mono text-[9px]"
                                fill={trace.color}
                              >
                                {label} {fmt(value)}
                              </text>
                            </g>
                          ) : null,
                        )}
                      </g>
                    ))}
                    {/* traces */}
                    <g clipPath="url(#wf-clip)">
                      {panelChannels.map((trace) => {
                        const points = traceRows.get(trace.id) ?? [];
                        let d = "";
                        let prev: Sample | undefined;
                        for (const row of points) {
                          const val = row.values[trace.id];
                          if (typeof val !== "number" || !Number.isFinite(val)) continue;
                          const x = xOf(row.ts);
                          const y = yOf(val);
                          const broken =
                            !prev ||
                            prev.session !== row.session ||
                            row.gap > 0 ||
                            row.reset;
                          d += `${broken ? "M" : "L"}${x.toFixed(2)},${y.toFixed(2)}`;
                          if (!broken) d += " ";
                          prev = row;
                        }
                        const lastRow = points[points.length - 1];
                        const lastVal = lastRow?.values[trace.id];
                        return (
                          <g key={trace.id}>
                            {d && (
                              <path
                                d={d}
                                fill="none"
                                stroke={trace.color}
                                strokeWidth={panelChannels.length > 1 ? 1.6 : 1.9}
                                strokeLinecap="round"
                                strokeLinejoin="round"
                                vectorEffect="non-scaling-stroke"
                              />
                            )}
                            {points.length <= 120 &&
                              points.map((row) => {
                                const val = row.values[trace.id];
                                if (typeof val !== "number") return null;
                                return (
                                  <circle
                                    key={row.id}
                                    cx={xOf(row.ts)}
                                    cy={yOf(val)}
                                    r={row.gap > 0 || row.reset || row.alarms?.[trace.id] || row.alarm ? 3 : 1.7}
                                    fill={
                                      row.gap > 0 || row.reset || row.alarms?.[trace.id] || row.alarm
                                        ? "#e11d48"
                                        : trace.color
                                    }
                                    stroke="#fff"
                                    strokeWidth="0.8"
                                  />
                                );
                              })}
                            {lastRow && typeof lastVal === "number" && (
                              <circle cx={xOf(lastRow.ts)} cy={yOf(lastVal)} r="3" fill={trace.color} stroke="#fff" strokeWidth="1.2" />
                            )}
                          </g>
                        );
                      })}
                    </g>
                    {/* hover markers */}
                    {hoverEntries.map(({ trace, row, value }) => {
                      if (!panelChannels.some((t) => t.id === trace.id) || row == null || typeof value !== "number") return null;
                      return (
                        <circle
                          key={`hover-${trace.id}`}
                          cx={xOf(row.ts)}
                          cy={yOf(value)}
                          r="4.5"
                          fill={row.alarms?.[trace.id] || row.alarm ? "#e11d48" : "#fff"}
                          stroke={row.alarms?.[trace.id] || row.alarm ? "#e11d48" : trace.color}
                          strokeWidth="2"
                        />
                      );
                    })}
                  </g>
                );
              })}

              {/* hover crosshair */}
              {hoverX != null && (
                <line
                  x1={hoverX}
                  x2={hoverX}
                  y1={topPad}
                  y2={totalHeight - bottomAxis}
                  stroke="#52525b"
                  strokeWidth="1"
                  strokeDasharray="4 3"
                  pointerEvents="none"
                />
              )}
            </svg>

            {/* hover tooltip */}
            {hoverTs != null && hoverEntries.length > 0 && (
              <div
                className="pointer-events-none absolute top-3 z-20 w-72 rounded-xl border border-zinc-200 bg-white/95 p-3 text-[11px] shadow-xl backdrop-blur"
                style={{
                  left: Math.max(8, Math.min(chartWidth - 296, (hoverX ?? 0) + 14)),
                }}
              >
                <div className="flex items-center justify-between border-b border-zinc-100 pb-2">
                  <span className="font-mono font-semibold text-zinc-900">{timeLabel(hoverTs)}</span>
                  <span className="font-mono text-[10px] text-zinc-400">最近采样</span>
                </div>
                <div className="mt-2 space-y-1.5">
                  {hoverEntries.map(({ trace, row, value }) => {
                    const side = row?.alarms?.[trace.id];
                    const outHigh = value != null && trace.high != null && value > trace.high;
                    const outLow = value != null && trace.low != null && value < trace.low;
                    const outside = outHigh || outLow;
                    return (
                      <div key={trace.id} className="flex items-center justify-between gap-3">
                        <span className="flex min-w-0 items-center gap-1.5 truncate text-zinc-600">
                          <span className="h-2 w-2 shrink-0 rounded-full" style={{ background: trace.color }} />
                          <span className="truncate">{trace.label}</span>
                        </span>
                        <span
                          className={`shrink-0 font-mono font-semibold tabular-nums ${
                            side || outside ? "text-rose-700" : "text-zinc-900"
                          }`}
                        >
                          {fmt(value)} {trace.unit}
                          {outHigh && " · 超上限"}
                          {outLow && " · 超下限"}
                        </span>
                      </div>
                    );
                  })}
                </div>
                {hoverEntries[0]?.row && (
                  <div className="mt-2 border-t border-zinc-100 pt-1.5 text-[10px] text-zinc-400">
                    {hoverEntries[0].row.counter != null && <span>计数器 #{hoverEntries[0].row.counter} · </span>}
                    {hoverEntries[0].row.gap > 0 && (
                      <span className="text-rose-600">缺 {hoverEntries[0].row.gap} 帧 · </span>
                    )}
                    {hoverEntries[0].row.reset && <span className="text-rose-600">计数回退 · </span>}
                    {hoverEntries[0].row.alarm && <span className="text-rose-600">超限 · </span>}
                    {hoverEntries[0].row.capture || `记录 ${hoverEntries[0].row.id}`}
                  </div>
                )}
                <div className="mt-1 text-[10px] text-zinc-400">双击打开采样详情与图像</div>
              </div>
            )}
          </div>
        )}
      </div>

      <div className="mt-2 flex flex-wrap items-center gap-x-4 gap-y-1 text-[10px] text-zinc-400">
        <span>滚轮缩放时间轴 · 按住拖动回看 · 双击查看样本/图像</span>
        {Math.abs(span) > 0 && <span>窗口 {fmtDuration(span)}</span>}
        {paused && <span className="text-amber-700">已暂停实时刷新</span>}
        {history && <span>历史记录视图</span>}
      </div>

      {/* Sample detail modal */}
      {photo && (
        <div
          role="dialog"
          aria-label="采样详情"
          className="fixed inset-0 z-50 grid place-items-center bg-black/40 p-5"
          onClick={() => setPhoto(null)}
        >
          <div
            className="max-h-full w-full max-w-3xl overflow-auto rounded-2xl bg-white p-5 shadow-2xl"
            onClick={(event) => event.stopPropagation()}
          >
            <div className="mb-4 flex items-start justify-between gap-4">
              <div>
                <div className="flex items-center gap-2 text-sm font-semibold text-zinc-900">
                  <ImageIcon className="h-4 w-4 text-zinc-400" />
                  采样详情
                </div>
                <div className="mt-1 font-mono text-[11px] text-zinc-500">
                  {timeLabel(photo.ts)} · {photo.capture || `记录 ${photo.id}`} · {photo.sync} · {photo.source}
                </div>
              </div>
              <Button size="sm" onClick={() => setPhoto(null)}>
                关闭
              </Button>
            </div>
            <div className="grid grid-cols-2 gap-2 sm:grid-cols-3">
              {metrics
                .filter((m) => m.id in photo.values)
                .map((m) => {
                  const side = photo.alarms?.[m.id];
                  return (
                    <div
                      key={m.id}
                      className={`rounded-xl border px-3 py-2 ${
                        side ? "border-rose-300 bg-rose-50" : "border-zinc-200 bg-zinc-50"
                      }`}
                    >
                      <div className="flex items-center justify-between gap-2">
                        <div className="truncate text-[10px] text-zinc-500">{m.origin} / {m.label}</div>
                        {side && <Badge tone="danger">{side === "high" ? "超上限" : "低于下限"}</Badge>}
                      </div>
                      <div className="mt-1 font-mono text-sm font-semibold tabular-nums text-zinc-900">
                        {fmt(photo.values[m.id])} <span className="text-[10px] font-normal text-zinc-500">{m.unit}</span>
                      </div>
                    </div>
                  );
                })}
            </div>
            {(photo.counter != null || photo.gap > 0 || photo.reset || photo.alarm) && (
              <div className="mt-3 flex flex-wrap gap-2 text-[11px]">
                {photo.counter != null && <Badge tone="neutral">计数器 #{photo.counter}</Badge>}
                {photo.gap > 0 && <Badge tone="danger">缺口 {photo.gap}</Badge>}
                {photo.reset && <Badge tone="danger">计数回退</Badge>}
                {photo.alarm && <Badge tone="danger">超出监测目标</Badge>}
              </div>
            )}
            <div className="mt-4 overflow-hidden rounded-xl border border-zinc-200 bg-zinc-50">
              {photo.image ? (
                <img className="mx-auto max-h-[60vh]" src={mediaUrl(photo.image)} alt="关联图像已过期或无法读取" />
              ) : (
                <div className="flex h-28 items-center justify-center text-xs text-zinc-500">
                  本条记录没有关联图像（定时属性/同步计数器模式不抓图，缓存或共享内存模式条目可带图像）。
                </div>
              )}
            </div>
          </div>
        </div>
      )}

      {history && (
        <div className="mt-2 flex justify-end text-[10px] text-zinc-400">
          当前页共 {view.length} 条 · 时间范围 {stamp(from)} ~ {stamp(to)}
        </div>
      )}

      {!visibleTraces.length && (
        <div className="mt-3 text-xs text-zinc-500">
          <AlertTriangle className="mr-1 inline h-3.5 w-3.5 text-amber-500" />
          请使用上方通道卡片恢复显示。
        </div>
      )}
    </>
  );
}
