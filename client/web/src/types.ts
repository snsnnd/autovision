export interface CommandEnvelope<T = Record<string, unknown>> {
  ok: boolean;
  returncode: number;
  operation: string;
  phase: string;
  data: T;
  text?: string;
  error: string | null;
}

export interface BootstrapData {
  paths: {
    bin_dir: string;
    project_dir: string;
    state_dir: string;
    com_dll_dir: string;
  };
  host: {
    running?: boolean;
    pid?: number;
    port?: number;
    url?: string;
    [k: string]: unknown;
  };
  hub: {
    configured: boolean;
    server_url: string;
    username?: string;
    token_present: boolean;
    token_masked?: string;
    token_type?: string;
    default_project_id?: string;
    default_project_slug?: string;
    deps_repo?: string;
    index_repo?: string;
    config_path?: string;
  };
  runner: RunnerStatusData;
  projects_count: number;
  projects_error: string | null;
  prefs: Record<string, unknown>;
}

export interface LocalProjectSummary {
  name: string;
  path: string;
  size: number;
  verify_ok: boolean;
  components?: number;
  error?: string;
  buffer?: {
    project: string;
    total_records: number;
    ng_count: number;
    ok_count: number;
    pinned_count: number;
    total_bytes: number;
  } | null;
}

export interface RunnerStatusData {
  running: boolean;
  started_at: string | null;
  polls: number;
  executed: number;
  last_job_id: string | null;
  last_state: string | null;
  last_error: string | null;
  config: {
    configured: boolean;
    server_url?: string;
    runner_id?: string;
    name?: string;
    token_masked?: string;
    platform?: string;
    labels?: Record<string, string>;
    config_path?: string;
  };
  events: Array<{
    ts: string;
    kind: string;
    message: string;
    extra?: Record<string, unknown>;
  }>;
}

export interface HubProjectItem {
  id: string;
  slug: string;
  name: string;
  description?: string;
}

export interface HubRepoItem {
  id: string;
  slug: string;
  name: string;
  project_id: string;
  project_slug?: string;
  default_branch?: string;
  description?: string;
}

export interface HubEnvironmentItem {
  id: string;
  slug: string;
  name: string;
  project_id: string;
  project_slug?: string;
  target_platform?: string;
  target_labels?: Record<string, string>;
  current_release_id?: string | null;
  previous_release_id?: string | null;
  state?: string;
  version?: number;
}

export interface HubRunnerItem {
  id: string;
  name: string;
  status?: string;
  platform?: string;
  labels?: Record<string, string>;
  last_seen_at?: string;
}

export interface HubReleaseItem {
  id: string;
  version_label: string;
  state: string;
  commit_oid: string;
  build_job_id: string;
  created_at?: string;
  artifacts?: Array<{ id: string; name: string; size?: number; sha256?: string }>;
}

export interface HubDeploymentItem {
  id: string;
  environment_id: string;
  release_id: string;
  action: string;
  state: string;
  job_id?: string;
  version?: number;
  error_code?: string;
  error_message?: string;
  created_at?: string;
  finished_at?: string;
  events?: Array<{ sequence: number; type: string; message?: string; created_at?: string }>;
}

export interface HubJobItem {
  id: string;
  repository_id: string;
  kind?: string;
  state: string;
  pipeline_path: string;
  commit_oid: string;
  attempt?: number;
  error_code?: string;
  error_message?: string;
  created_at?: string;
  finished_at?: string;
  actor?: { id?: string; kind?: string };
}

export interface HubSearchHit {
  repository_id?: string;
  repository_slug?: string;
  project_slug?: string;
  path: string;
  snippet?: string;
  title?: string;
}
