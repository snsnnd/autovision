export interface PathProbe {
  bin_dir: string;
  project_dir: string;
  state_dir: string;
  exe_exists: boolean;
  cfg_exists: boolean;
  project_dir_exists: boolean;
  state_dir_exists: boolean;
  detected_projects: string[];
  suggested_project?: string;
}

export interface DesktopPreferences {
  render_mode: "auto" | "hardware" | "software";
  release_seconds: number;
  idle_seconds?: number;
  wave_fps: 30 | 60;
  login_start: boolean;
}

export interface RunnerIdentity {
  id: string;
  name: string;
  status: string;
  platform: string;
  labels: Record<string, string>;
  max_concurrency?: number;
  version?: number;
  config_version?: number;
  device_id?: string | null;
  client_version?: string | null;
  report?: Record<string, unknown>;
  last_seen_at?: string | null;
  last_report_at?: string | null;
  activated_at?: string | null;
}

export interface RunnerServerConfig {
  runner_id: string;
  config_version: number;
  status: string;
  platform: string;
  labels: Record<string, string>;
  max_concurrency: number;
  poll_seconds: number;
  report_interval_seconds: number;
}

export interface IpcContext {
  instance_id?: string;
  instances?: { id: string; name: string; project: string; bin_dir: string }[];
  desktop?: DesktopPreferences | null;
  project: string;
  line_name: string;
  mode: "ipc_zero_ops";
  hub_server: string;
  runner_configured: boolean;
  runner_device_id?: string;
  runner_identity?: Partial<RunnerIdentity>;
  runner_server_config?: Partial<RunnerServerConfig>;
  runner_autostart?: boolean;
  daemon_running: boolean | null;
  daemon_error?: string;
  runner_error?: string;
  jobs_error?: string;
  daemon_port: number;
  daemon_pid?: number | null;
  runner_running: boolean;
  freeze_remote_jobs: boolean;
  first_run?: boolean;
  settings_file?: string;
  paths?: PathProbe;
}

export interface WaveformPoint {
  index: number;
  capture_id: string;
  ts: string;
  value: number;
  unit: string;
  status: string;
  camera_id: string;
  seq?: number | null;
  pinned?: boolean;
  image_path?: string;
}

export interface WatchEvent {
  ts?: string;
  event_id?: string;
  changed_files?: string[];
  parameter_diff_count?: number;
  snapshot_dir?: string;
}

export interface AutoWatchStatus {
  running?: boolean;
  interval?: number;
  project?: string;
  initialized?: boolean;
  scan_count?: number;
  last_scan?: string | null;
  last_event_at?: string | null;
  last_event_id?: string | null;
  last_changed_files?: string[];
  error?: string;
}

export interface HistoryEvent {
  ts?: string;
  event_id?: string;
  op?: string;
  ok?: boolean;
  duration_ms?: number;
  project?: string;
  summary?: string;
}

export interface ApiResponse<T = any> {
  ok: boolean;
  data?: T;
  error?: string;
  code?: string;
}

const instance = new URLSearchParams(location.search).get("instance");
function scoped(path: string) {
  return instance ? `${path}${path.includes("?") ? "&" : "?"}instance=${encodeURIComponent(instance)}` : path;
}

export function switchInstance(id: string) {
  location.assign(id === "main" ? "/" : `/?instance=${encodeURIComponent(id)}`);
}

export function mediaUrl(filePath: string): string {
  return scoped(`/api/ipc/media?path=${encodeURIComponent(filePath)}`);
}

export async function ipcGet<T = any>(path: string, signal?: AbortSignal): Promise<ApiResponse<T>> {
  try {
    const res = await fetch(scoped(path), { signal, headers: { Accept: "application/json" } });
    return (await res.json()) as ApiResponse<T>;
  } catch (err) {
    return { ok: false, error: err instanceof Error ? err.message : String(err) };
  }
}

export async function ipcPost<T = any>(
  path: string,
  body: Record<string, unknown> = {}
): Promise<ApiResponse<T>> {
  try {
    const res = await fetch(scoped(path), {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Accept: "application/json",
      },
      body: JSON.stringify(body),
    });
    return (await res.json()) as ApiResponse<T>;
  } catch (err) {
    return { ok: false, error: err instanceof Error ? err.message : String(err) };
  }
}
