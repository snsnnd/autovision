import { useEffect, useState } from "react";
import { Play, RefreshCw, ShieldAlert, X } from "lucide-react";
import { ipcGet, ipcPost } from "../core/api";
import { Badge, Button } from "../components/ui";

type ParamSpec = {
  type?: string;
  title?: string;
  description?: string;
  default?: unknown;
  enum?: unknown[];
  format?: string;
  placeholder?: string;
  minimum?: number;
  maximum?: number;
  sensitive?: boolean;
};

type PluginAction = {
  id: string;
  plugin_id: string;
  action_id: string;
  name: string;
  description: string;
  mutating: boolean;
  admin: boolean;
  danger: string;
  confirm?: string;
  timeout_seconds: number;
  params?: {
    properties?: Record<string, ParamSpec>;
    required?: string[];
  };
  presentation?: {
    result_kind?: string;
    button_label?: string;
    window?: string;
  };
};

type PluginInfo = {
  id: string;
  name: string;
  version: string;
  category: string;
  actions: PluginAction[];
};

type PluginList = { plugins: PluginInfo[] };

type PluginRun = {
  run_id?: string;
  ts?: string;
  ok?: boolean;
  error?: string | null;
  text?: string;
  write_state?: string;
  duration_ms?: number;
};

const INPUT_CLASS =
  "mt-1 w-full rounded-xl border border-zinc-200 bg-white px-3 py-2 text-xs text-zinc-800 focus:border-zinc-400 focus:outline-none";

function initialValue(spec: ParamSpec): string | boolean {
  if (spec.type === "boolean") return Boolean(spec.default);
  if (spec.default === undefined || spec.default === null) {
    return spec.type === "array" || spec.type === "object"
      ? JSON.stringify(spec.type === "array" ? [] : {}, null, 2)
      : "";
  }
  if (spec.type === "array" || spec.type === "object") return JSON.stringify(spec.default, null, 2);
  return String(spec.default);
}

function buildParams(action: PluginAction, raw: Record<string, string | boolean>): Record<string, unknown> {
  const props = action.params?.properties || {};
  const required = action.params?.required || [];
  const out: Record<string, unknown> = {};
  for (const [key, spec] of Object.entries(props)) {
    const value = raw[key];
    const title = spec.title || key;
    if (value === "" || value === undefined || value === null) {
      if (required.includes(key)) throw new Error(`请填写参数：${title}`);
      continue;
    }
    const ptype = spec.type || "string";
    if (ptype === "boolean") out[key] = Boolean(value);
    else if (ptype === "integer") {
      const n = Number(value);
      if (!Number.isInteger(n)) throw new Error(`参数「${title}」必须是整数`);
      out[key] = n;
    } else if (ptype === "number") {
      const n = Number(value);
      if (!Number.isFinite(n)) throw new Error(`参数「${title}」必须是数字`);
      out[key] = n;
    } else if (ptype === "array" || ptype === "object") {
      try {
        out[key] = JSON.parse(String(value));
      } catch {
        throw new Error(`参数「${title}」不是合法 JSON`);
      }
    } else if (spec.enum && spec.enum.length) {
      const match = spec.enum.find((item) => String(item) === String(value));
      out[key] = match !== undefined ? match : value;
    } else out[key] = String(value);
  }
  return out;
}

function ResultBody({ kind, data }: { kind: string; data: Record<string, any> }) {
  const summary = data._summary ? String(data._summary) : "";
  const raw = { ...data };
  delete raw._summary;
  if (kind === "log") {
    const lines = Array.isArray(raw.lines) ? raw.lines : Array.isArray(raw.logs) ? raw.logs : summary ? summary.split(/\r?\n/) : [];
    if (lines.length) {
      return (
        <pre className="mt-2 max-h-[55vh] overflow-auto whitespace-pre-wrap break-all rounded-xl border border-zinc-800 bg-zinc-950 p-3 font-mono text-[11px] leading-relaxed text-zinc-100">
          {lines.map((line: any) => (typeof line === "string" ? line : JSON.stringify(line))).join("\n")}
        </pre>
      );
    }
  }
  if (kind === "text") {
    const text = summary || (typeof raw.text === "string" ? raw.text : "");
    if (text) {
      return (
        <pre className="mt-2 max-h-[55vh] overflow-auto whitespace-pre-wrap break-words rounded-xl border border-zinc-200 bg-white p-3 font-mono text-[11px] text-zinc-800">
          {text}
        </pre>
      );
    }
  }
  if (kind === "table") {
    const rows = (Array.isArray(raw.items) ? raw.items : Array.isArray(raw.rows) ? raw.rows : []) as any[];
    if (rows.length && rows.every((row) => row && typeof row === "object" && !Array.isArray(row))) {
      const columns = Array.from(new Set(rows.flatMap((row) => Object.keys(row)))).slice(0, 16);
      return (
        <div className="mt-2 max-h-[55vh] overflow-auto rounded-xl border border-zinc-200 bg-white">
          <table className="w-full border-collapse text-left text-[11px]">
            <thead className="sticky top-0 bg-zinc-50 text-zinc-500">
              <tr>
                {columns.map((col) => (
                  <th key={col} className="border-b border-zinc-200 px-2.5 py-1.5 font-medium">{col}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.slice(0, 500).map((row, index) => (
                <tr key={index} className="border-b border-zinc-100 last:border-0">
                  {columns.map((col) => (
                    <td key={col} className="max-w-[320px] truncate px-2.5 py-1 font-mono">
                      {typeof row[col] === "object" ? JSON.stringify(row[col]) : String(row[col] ?? "")}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      );
    }
  }
  if (kind === "image") {
    const src = raw.src || raw.image || raw.data_url;
    if (typeof src === "string" && src) {
      return <img src={src} alt="" className="mt-2 max-h-[60vh] rounded-xl border border-zinc-200" />;
    }
  }
  return (
    <pre className="mt-2 max-h-[55vh] overflow-auto whitespace-pre-wrap break-all rounded-xl border border-zinc-800 bg-zinc-950 p-3 font-mono text-[11px] text-zinc-100">
      {JSON.stringify(raw, null, 2)}
    </pre>
  );
}

export function PluginWindowPage() {
  const params = new URLSearchParams(window.location.search);
  const actionId = params.get("action") || "";
  const [plugin, setPlugin] = useState<PluginInfo | null>(null);
  const [action, setAction] = useState<PluginAction | null>(null);
  const [values, setValues] = useState<Record<string, string | boolean>>({});
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState("");
  const [running, setRunning] = useState(false);
  const [formError, setFormError] = useState("");
  const [result, setResult] = useState<{ ok: boolean; data?: Record<string, any>; error?: string | null; code?: string } | null>(null);
  const [history, setHistory] = useState<PluginRun[]>([]);

  async function loadHistory() {
    if (!actionId) return;
    const res = await ipcGet<{ runs: PluginRun[] }>(
      `/api/ipc/plugins/history?limit=20&action=${encodeURIComponent(actionId)}`
    );
    if (res.ok && res.data?.runs) setHistory(res.data.runs);
  }

  async function load() {
    setLoading(true);
    setLoadError("");
    const res = await ipcGet<PluginList>("/api/ipc/plugins");
    setLoading(false);
    if (!res.ok || !res.data) {
      setLoadError(res.error || "读取插件失败");
      return;
    }
    for (const item of res.data.plugins || []) {
      const found = item.actions.find((candidate) => candidate.id === actionId);
      if (found) {
        setPlugin(item);
        setAction(found);
        const init: Record<string, string | boolean> = {};
        for (const [key, spec] of Object.entries(found.params?.properties || {})) {
          init[key] = initialValue(spec);
        }
        setValues(init);
        document.title = `${found.name} · AutoVision 小工具`;
        void loadHistory();
        return;
      }
    }
    setLoadError(`未找到插件动作：${actionId}`);
  }

  useEffect(() => {
    void load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [actionId]);

  async function run() {
    if (!action || running) return;
    setFormError("");
    let payload: Record<string, unknown>;
    try {
      payload = buildParams(action, values);
    } catch (err) {
      setFormError(err instanceof Error ? err.message : String(err));
      return;
    }
    if (action.mutating) {
      const prompt =
        action.confirm ||
        `${action.name} 会修改系统或设备状态，确定继续执行吗？${action.admin ? "（需要管理员权限）" : ""}`;
      if (!window.confirm(`[${action.id}] ${prompt}`)) return;
    }
    setRunning(true);
    const res = await ipcPost<Record<string, any>>("/api/ipc/plugins/run", {
      action: action.id,
      params: payload,
      apply: action.mutating,
    });
    setRunning(false);
    setResult({ ok: Boolean(res.ok), data: res.data, error: res.error, code: res.code });
    void loadHistory();
  }

  function setValue(key: string, value: string | boolean) {
    setValues((prev) => ({ ...prev, [key]: value }));
  }

  if (loading) {
    return <div className="flex h-screen items-center justify-center bg-[#F3F3F0] text-sm text-zinc-500">加载插件窗口…</div>;
  }
  if (loadError || !action) {
    return (
      <div className="flex h-screen flex-col items-center justify-center gap-3 bg-[#F3F3F0] p-6 text-sm text-zinc-600">
        <div role="alert" className="text-rose-700">{loadError || "未找到动作"}</div>
        <Button variant="secondary" size="sm" onClick={() => window.close()}>关闭窗口</Button>
      </div>
    );
  }

  const props = Object.entries(action.params?.properties || {});
  const required = action.params?.required || [];
  const kind = action.presentation?.result_kind || "json";

  return (
    <div className="min-h-screen bg-[#F3F3F0] p-4 text-zinc-900">
      <div className="mx-auto flex max-w-4xl flex-col gap-4">
        <header className="flex items-start justify-between gap-3 rounded-2xl border border-zinc-200 bg-white p-4 shadow-sm">
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <span className="text-base font-semibold">{action.name}</span>
              <code className="rounded bg-zinc-100 px-1.5 py-0.5 font-mono text-[10px] text-zinc-500">{action.id}</code>
              <Badge tone="neutral">v{plugin?.version}</Badge>
              <Badge tone="neutral">{plugin?.category}</Badge>
              {action.mutating ? <Badge tone="warn">会修改</Badge> : <Badge tone="success">只读</Badge>}
              {action.admin && <Badge tone="warn">需管理员</Badge>}
            </div>
            {action.description && <p className="mt-1 text-xs text-zinc-600">{action.description}</p>}
            <p className="mt-1 text-[11px] text-zinc-400">独立插件窗口 · 复用 Edge 本机 bridge 与权限/审计门禁</p>
          </div>
          <div className="flex shrink-0 items-center gap-2">
            <Button variant="secondary" size="sm" onClick={() => void load()}>
              <RefreshCw className="h-3.5 w-3.5" />
              刷新
            </Button>
            <Button variant="ghost" size="sm" onClick={() => window.close()}>
              <X className="h-3.5 w-3.5" />
              关闭
            </Button>
          </div>
        </header>

        <section className="rounded-2xl border border-zinc-200 bg-white p-4 shadow-sm">
          {props.length === 0 ? (
            <div className="text-xs text-zinc-500">该动作不需要参数。</div>
          ) : (
            <div className="grid gap-3 md:grid-cols-2">
              {props.map(([key, spec]) => {
                const id = `${action.id}-${key}`;
                const value = values[key] ?? initialValue(spec);
                const isSensitive = Boolean(spec.sensitive) || spec.format === "password";
                return (
                  <label key={key} htmlFor={id} className="block text-xs text-zinc-600">
                    <span className="font-medium text-zinc-700">
                      {spec.title || key}
                      {required.includes(key) && <span className="ml-0.5 text-rose-600">*</span>}
                    </span>
                    {spec.description && <span className="ml-1 text-[11px] text-zinc-400">{spec.description}</span>}
                    {spec.type === "boolean" ? (
                      <span className="mt-2 flex items-center gap-2">
                        <input id={id} type="checkbox" checked={Boolean(value)} onChange={(e) => setValue(key, e.target.checked)} />
                        <span>{Boolean(value) ? "是" : "否"}</span>
                      </span>
                    ) : spec.enum && spec.enum.length ? (
                      <select id={id} className={INPUT_CLASS} value={String(value)} onChange={(e) => setValue(key, e.target.value)}>
                        {spec.enum.map((item) => (
                          <option key={String(item)} value={String(item)}>{String(item)}</option>
                        ))}
                      </select>
                    ) : spec.type === "array" || spec.type === "object" || spec.format === "textarea" ? (
                      <textarea id={id} rows={5} className={`${INPUT_CLASS} font-mono`} value={String(value)} onChange={(e) => setValue(key, e.target.value)} />
                    ) : (
                      <input
                        id={id}
                        type={isSensitive ? "password" : spec.type === "integer" || spec.type === "number" ? "number" : "text"}
                        step={spec.type === "number" ? "any" : undefined}
                        min={spec.minimum}
                        max={spec.maximum}
                        className={`${INPUT_CLASS} font-mono`}
                        placeholder={spec.placeholder || ""}
                        value={String(value)}
                        onChange={(e) => setValue(key, e.target.value)}
                      />
                    )}
                  </label>
                );
              })}
            </div>
          )}
          <div className="mt-4 flex flex-wrap items-center gap-3">
            <Button variant={action.mutating ? "danger" : "primary"} disabled={running} onClick={() => void run()}>
              <Play className="h-3.5 w-3.5" />
              {running ? "执行中…" : action.presentation?.button_label || (action.mutating ? "确认执行" : "执行")}
            </Button>
            {action.mutating && (
              <span className="inline-flex items-center gap-1 text-[11px] text-amber-700">
                <ShieldAlert className="h-3.5 w-3.5" /> 将修改系统/设备状态，需要确认
              </span>
            )}
            <span className="text-[11px] text-zinc-400">超时 {action.timeout_seconds}s</span>
            {formError && <span role="alert" className="text-xs text-rose-700">{formError}</span>}
          </div>
          {result && (
            <div className={`mt-4 rounded-xl border p-3 text-xs ${result.ok ? "border-emerald-200 bg-emerald-50/60" : "border-rose-200 bg-rose-50/60"}`}>
              <div className="flex flex-wrap items-center gap-2">
                <Badge tone={result.ok ? "success" : "danger"}>{result.ok ? "成功" : "失败"}</Badge>
                {result.data?.write_state && <Badge tone="neutral">{String(result.data.write_state)}</Badge>}
                {typeof result.data?.duration_ms === "number" && <span className="text-zinc-500">{Math.round(result.data.duration_ms)} ms</span>}
                {result.data?._summary && <span className="min-w-0 flex-1 truncate text-zinc-600">{String(result.data._summary)}</span>}
              </div>
              {result.error && <div className="mt-2 break-all">{result.error}</div>}
              {result.data && <ResultBody kind={kind} data={result.data} />}
            </div>
          )}
        </section>

        {history.length > 0 && (
          <section className="rounded-2xl border border-zinc-200 bg-white p-4 shadow-sm">
            <div className="mb-2 text-xs font-semibold text-zinc-700">最近执行</div>
            <div className="space-y-1.5">
              {history.slice(0, 10).map((run) => (
                <div key={run.run_id || run.ts} className="flex items-center gap-2 rounded-lg border border-zinc-100 px-2.5 py-1.5 text-[11px]">
                  <Badge tone={run.ok ? "success" : "danger"}>{run.ok ? "成功" : "失败"}</Badge>
                  <span className="font-mono text-zinc-400">{run.ts}</span>
                  <span className="min-w-0 flex-1 truncate text-zinc-600" title={run.error || run.text || ""}>
                    {run.error || run.text || "-"}
                  </span>
                  <span className="font-mono text-zinc-400">{run.write_state || ""}</span>
                </div>
              ))}
            </div>
          </section>
        )}
      </div>
    </div>
  );
}
