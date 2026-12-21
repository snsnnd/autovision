export interface ApiEnvelope<T = Record<string, unknown>> {
  ok: boolean;
  returncode?: number;
  operation?: string;
  phase?: string;
  data: T;
  text?: string;
  error?: string | null;
}

declare global {
  interface Window {
    __AUTOVISION_SERVER_TOKEN__?: string;
    qt?: unknown;
  }
}

export function authHeaders(): Record<string, string> {
  const token = window.__AUTOVISION_SERVER_TOKEN__ || "";
  return token ? { "X-Server-Token": token } : {};
}

export async function apiGet<T = Record<string, unknown>>(path: string): Promise<ApiEnvelope<T>> {
  const res = await fetch(path, {
    method: "GET",
    headers: {
      ...authHeaders(),
    },
  });
  return (await res.json()) as ApiEnvelope<T>;
}

export async function apiPost<T = Record<string, unknown>>(
  path: string,
  body: Record<string, unknown> = {}
): Promise<ApiEnvelope<T>> {
  const res = await fetch(path, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      ...authHeaders(),
    },
    body: JSON.stringify(body),
  });
  return (await res.json()) as ApiEnvelope<T>;
}

export async function hubV1<T = Record<string, unknown>>(
  method: "GET" | "POST" | "PUT" | "PATCH" | "DELETE",
  path: string,
  body?: unknown,
  extraHeaders: Record<string, string> = {}
): Promise<{ ok: boolean; status: number; data: T; error?: string }> {
  const headers: Record<string, string> = {
    ...authHeaders(),
    ...extraHeaders,
  };
  let payload: BodyInit | undefined;
  if (body instanceof FormData) {
    payload = body;
  } else if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    payload = JSON.stringify(body);
  }
  const res = await fetch(`/api/v1${path}`, {
    method,
    headers,
    body: payload,
  });
  const text = await res.text();
  let parsed: Record<string, unknown> = {};
  try {
    parsed = text ? (JSON.parse(text) as Record<string, unknown>) : {};
  } catch {
    parsed = { raw: text };
  }
  if (!res.ok) {
    const errMsg =
      typeof parsed.message === "string"
        ? parsed.message
        : typeof parsed.error === "string"
        ? parsed.error
        : `HTTP ${res.status}`;
    return { ok: false, status: res.status, data: parsed as T, error: errMsg };
  }
  return { ok: true, status: res.status, data: parsed as T };
}
