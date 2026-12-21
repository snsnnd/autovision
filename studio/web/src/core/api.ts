export interface LocalProjectItem {
  name: string;
  path: string;
  kind: "file" | "dir";
  mtime: string;
}

export interface WorkspaceProbe {
  bin_dir: string;
  project_dir: string;
  state_dir: string;
  exe_exists: boolean;
  project_dir_exists: boolean;
  state_dir_exists: boolean;
  local_projects: LocalProjectItem[];
}

export interface StudioCapabilities {
  protocol_version: string;
  hub_adapter: string;
  edge_transports: string[];
  write_semantics: string[];
}

export interface StudioContext {
  first_run: boolean;
  settings_file: string;
  engineer_name: string;
  active_project: string;
  active_target: string;
  hub_server: string;
  hub_configured: boolean;
  daemon_running: boolean;
  daemon_port: number;
  workspace: WorkspaceProbe;
  capabilities: StudioCapabilities;
}

export interface ManagedProjectItem {
  name: string;
  local_exists: boolean;
  local_path: string;
  mtime: string;
  hub_synced: boolean;
  latest_version: string;
  bound_ipcs: string[];
  owner: string;
  description: string;
}

export interface ProjectsManageData {
  projects: ManagedProjectItem[];
  hub_error: string;
}

export interface CurrentProjectData {
  project: string;
  info: Record<string, any>;
  routes: Array<Record<string, any>>;
  machine_bindings: string[];
  scripts: Array<Record<string, any>>;
  studies: Array<Record<string, any>>;
  algos: Array<Record<string, any>>;
}

export interface WaveformPoint {
  index: number;
  capture_id: string;
  ts: string;
  value: number;
  unit: string;
  status: string;
  camera_id: string;
  image_path: string;
}

export interface WaveformPayload {
  project: string;
  unit: string;
  points: WaveformPoint[];
}

export interface SentinelLogItem {
  ts: string;
  kind: string;
  summary: string;
  write_state: string;
  ok: boolean;
}

export interface RemoteIpcData {
  target: string;
  project: string;
  online: boolean | null;
  production_freeze: boolean | null;
  qapp_running: boolean | null;
  daemon_port: number | null;
  waveform: WaveformPayload;
  sentinel_logs: SentinelLogItem[];
  hardware: {
    cpu_pct: number | null;
    mem_pct: number | null;
    disk_free_gb: number | null;
    cameras_online: number | null;
  };
}

export interface ReleaseChangeItem {
  scope: string;
  target: string;
  kind: "param" | "script" | "route" | "model";
  before: string;
  after: string;
}

export interface ReleaseVersionItem {
  version: string;
  published_at: string;
  author: string;
  summary: string;
  deployed_to: string[];
  changes: ReleaseChangeItem[];
}

export interface ReleasesData {
  project: string;
  environments: Array<Record<string, any>>;
  versions: ReleaseVersionItem[];
  hub_error: string;
}

export interface KnowledgeData {
  memos: Array<Record<string, any>>;
  skills: Array<Record<string, any>>;
  hub_pages: Array<Record<string, any>>;
}

export interface AgentTraceEvent {
  event_id?: string;
  trace_id?: string;
  ts?: string;
  command?: string;
  action?: string;
  target?: string;
  ok?: boolean;
  write_state?: string;
  error_code?: string;
  error_owner?: string;
  retryable?: boolean;
  summary?: string;
  [key: string]: any;
}

export interface AgentTraceGroup {
  trace_id: string;
  steps: AgentTraceEvent[];
  started_at: string;
  latest_at: string;
  ok: boolean;
}

export interface AgentTracesData {
  events: AgentTraceEvent[];
  traces: AgentTraceGroup[];
}

export interface ApiEnvelope<T = any> {
  ok: boolean;
  data?: T;
  error?: string;
  code?: string;
}

export async function studioGet<T = any>(path: string): Promise<ApiEnvelope<T>> {
  try {
    const res = await fetch(path, { cache: "no-store" });
    return (await res.json()) as ApiEnvelope<T>;
  } catch (err) {
    return { ok: false, error: err instanceof Error ? err.message : "网络请求失败" };
  }
}

export async function studioPost<T = any>(
  path: string,
  body: Record<string, unknown> = {}
): Promise<ApiEnvelope<T>> {
  try {
    const res = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    return (await res.json()) as ApiEnvelope<T>;
  } catch (err) {
    return { ok: false, error: err instanceof Error ? err.message : "网络请求失败" };
  }
}

export function studioMediaUrl(path: string): string {
  return `/api/studio/media?path=${encodeURIComponent(path)}`;
}
