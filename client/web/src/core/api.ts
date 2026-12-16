export interface IpcContext {
  project: string;
  line_name: string;
  mode: "ipc_zero_ops";
  hub_server: string;
  runner_configured: boolean;
  daemon_running: boolean;
  daemon_port: number;
  runner_running: boolean;
}

export interface ApiResponse<T = any> {
  ok: boolean;
  data?: T;
  error?: string;
  code?: string;
}

export async function ipcGet<T = any>(path: string): Promise<ApiResponse<T>> {
  try {
    const res = await fetch(path, { headers: { Accept: "application/json" } });
    return (await res.json()) as ApiResponse<T>;
  } catch (err) {
    return { ok: false, error: err instanceof Error ? err.message : String(err) };
  }
}

export async function ipcPost<T = any>(path: string, body: Record<string, unknown> = {}): Promise<ApiResponse<T>> {
  try {
    const res = await fetch(path, {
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
