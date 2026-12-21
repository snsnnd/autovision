export const api = "/api/ipc/monitor/";
export const modes = { counter: "同步计数器", poll: "定时属性", shm: "共享内存同帧", buffer: "已有采集缓存" };
export type Metric = { id: string; key: string; label: string; unit: string; low?: number; high?: number };
export type Source = {
  id: string;
  name: string;
  mode: keyof typeof modes;
  target: string;
  interval: number;
  alarm_capture_key?: string;
  alarm_capture_cooldown_ms?: number;
  metrics: Metric[];
};
export type Group = { id: string; name: string; overlay: boolean; refs: string[] };
export type Config = { sources: Source[]; groups: Group[] };
export type Sample = {
  id: number;
  source: string;
  ts: number;
  session: string;
  values: Record<string, number | null>;
  counter?: string;
  gap: number;
  reset: boolean;
  alarm?: boolean;
  alarms?: Record<string, "low" | "high">;
  image?: string;
  capture?: string;
  sync: string;
};
export type Batch = { rows: Sample[]; more: boolean; expired?: boolean };
export type Status = {
  running: boolean;
  project: string;
  error?: string;
  stopping: boolean;
  stats: Record<
    string,
    {
      count: number;
      interval_ms?: number;
      p95_ms?: number;
      transport?: "native" | "http";
      gaps: number;
      resets: number;
      missing: number;
      alarms?: number;
      captures?: number;
      last?: number;
      error?: string;
      target?: string;
    }
  >;
};
export const channels = (config: Config) =>
  config.sources.flatMap((s) =>
    s.metrics.map((m) => ({ ...m, label: m.label || m.key, source: s.id, origin: s.name })),
  );
export type Channel = ReturnType<typeof channels>[number];
export const stamp = (ts: number) => new Date(ts * 1000).toISOString().replace("T", " ").slice(0, 23);
export const timeLabel = (ts: number) =>
  new Date(ts * 1000).toLocaleTimeString("zh-CN", { hour12: false }) + "." + stamp(ts).slice(-3);
