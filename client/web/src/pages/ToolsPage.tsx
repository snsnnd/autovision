import { useEffect, useMemo, useState } from "react";
import {
  Activity,
  AlertTriangle,
  Cable,
  Check,
  ChevronDown,
  ChevronRight,
  Clock,
  Copy,
  Cpu,
  ExternalLink,
  FileText,
  Globe,
  Lock,
  Network,
  Play,
  RefreshCw,
  Search,
  Server,
  Settings,
  Shield,
  ShieldAlert,
  Terminal,
  Wrench,
} from "lucide-react";
import { IpcContext, ipcGet, ipcPost } from "../core/api";
import { Badge, Button, Card, SectionTitle } from "../components/ui";
import { PluginMarketPanel } from "../components/PluginMarketPanel";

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
    type?: string;
    properties?: Record<string, ParamSpec>;
    required?: string[];
    additionalProperties?: boolean;
  };
  presentation?: {
    placement?: string[];
    result_kind?: string;
    order?: number;
    button_label?: string;
    hidden?: boolean;
    window?: string;
    width?: number;
    height?: number;
  };
};

type PluginInfo = {
  id: string;
  name: string;
  version: string;
  description: string;
  usage?: string;
  category: string;
  root: string;
  directory: string;
  package_sha256?: string;
  presentation?: { icon?: string; tags?: string[]; order?: number };
  actions: PluginAction[];
};

type PluginList = {
  roots: { path: string; source: string; exists: boolean; plugin_count?: number }[];
  plugins: PluginInfo[];
  errors: { path?: string; error: string }[];
};

type RunResult = {
  ok: boolean;
  data?: Record<string, any>;
  error?: string | null;
  code?: string;
};

type PluginRun = {
  run_id?: string;
  ts?: string;
  action?: string;
  plugin_id?: string;
  name?: string;
  ok?: boolean;
  returncode?: number;
  phase?: string;
  error?: string | null;
  text?: string;
  write_state?: string;
  applied?: boolean;
  duration_ms?: number;
  params?: Record<string, any>;
};

type PluginHistory = { runs: PluginRun[] };

const INPUT_CLASS =
  "mt-1 w-full rounded-xl border border-zinc-200 bg-white px-3 py-1.5 text-xs text-zinc-800 focus:border-zinc-400 focus:outline-none";

const ICONS: Record<string, React.ComponentType<{ className?: string }>> = {
  activity: Activity,
  cable: Cable,
  cpu: Cpu,
  file: FileText,
  filetext: FileText,
  globe: Globe,
  lock: Lock,
  network: Network,
  server: Server,
  settings: Settings,
  shield: Shield,
  shieldalert: ShieldAlert,
  terminal: Terminal,
  wrench: Wrench,
};

function iconFor(name?: string) {
  const key = String(name || "").toLowerCase().replace(/[^a-z]/g, "");
  return ICONS[key] || Wrench;
}

function actionPresentation(action: PluginAction) {
  const p = action.presentation || {};
  return {
    placement: p.placement?.length ? p.placement : ["tools"],
    result_kind: p.result_kind || "json",
    order: Number(p.order ?? 0),
    button_label: p.button_label || "",
    hidden: Boolean(p.hidden),
    window: p.window || "inline",
    width: Number(p.width ?? 960),
    height: Number(p.height ?? 700),
  };
}

function initialValue(spec: ParamSpec): string | boolean {
  if (spec.type === "boolean") return Boolean(spec.default);
  if (spec.default === undefined || spec.default === null) {
    return spec.type === "array" || spec.type === "object"
      ? JSON.stringify(spec.type === "array" ? [] : {}, null, 2)
      : "";
  }
  if (spec.type === "array" || spec.type === "object") {
    return JSON.stringify(spec.default, null, 2);
  }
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
    if (ptype === "boolean") {
      out[key] = Boolean(value);
    } else if (ptype === "integer") {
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
    } else {
      out[key] = String(value);
    }
  }
  return out;
}

function pretty(value: unknown): string {
  return JSON.stringify(value, null, 2);
}

function StatusBadge({ ok }: { ok: boolean }) {
  return <Badge tone={ok ? "success" : "danger"}>{ok ? "成功" : "失败"}</Badge>;
}

function ResultView({ action, result }: { action: PluginAction; result: RunResult }) {
  const [copied, setCopied] = useState(false);
  const kind = actionPresentation(action).result_kind;
  const data = result.data || {};
  const summary = data._summary ? String(data._summary) : "";
  const rawData = useMemo(() => {
    const clone = { ...data };
    delete clone._summary;
    return clone;
  }, [data]);

  async function copyJson() {
    try {
      await navigator.clipboard.writeText(pretty(rawData));
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1200);
    } catch {
      setCopied(false);
    }
  }

  let body: React.ReactNode = null;
  if (kind === "text") {
    const text = summary || (typeof rawData.text === "string" ? rawData.text : typeof rawData.value === "string" ? rawData.value : "");
    if (text) {
      body = (
        <pre className="mt-2 max-h-72 overflow-auto whitespace-pre-wrap break-words rounded-xl border border-zinc-200 bg-white p-3 font-mono text-[11px] text-zinc-800">
          {text}
        </pre>
      );
    }
  } else if (kind === "log") {
    const lines = Array.isArray(rawData.lines)
      ? rawData.lines
      : Array.isArray(rawData.logs)
      ? rawData.logs
      : summary
      ? summary.split(/\r?\n/)
      : [];
    if (lines.length) {
      body = (
        <pre className="mt-2 max-h-72 overflow-auto whitespace-pre-wrap break-all rounded-xl border border-zinc-800 bg-zinc-950 p-3 font-mono text-[11px] leading-relaxed text-zinc-100">
          {lines.map((line: any) => (typeof line === "string" ? line : pretty(line))).join("\n")}
        </pre>
      );
    }
  } else if (kind === "table") {
    const rows = (Array.isArray(rawData.items) ? rawData.items : Array.isArray(rawData.rows) ? rawData.rows : []) as any[];
    if (rows.length && rows.every((row) => row && typeof row === "object" && !Array.isArray(row))) {
      const columns = Array.from(new Set(rows.flatMap((row) => Object.keys(row)))).slice(0, 12);
      body = (
        <div className="mt-2 max-h-72 overflow-auto rounded-xl border border-zinc-200 bg-white">
          <table className="w-full border-collapse text-left text-[11px]">
            <thead className="bg-zinc-50 text-zinc-500">
              <tr>
                {columns.map((col) => (
                  <th key={col} className="border-b border-zinc-200 px-2.5 py-1.5 font-medium">
                    {col}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.slice(0, 200).map((row, index) => (
                <tr key={index} className="border-b border-zinc-100 last:border-0">
                  {columns.map((col) => (
                    <td key={col} className="max-w-[260px] truncate px-2.5 py-1 font-mono">
                      {typeof row[col] === "object" ? pretty(row[col]) : String(row[col] ?? "")}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      );
    }
  } else if (kind === "image") {
    const src = rawData.src || rawData.image || rawData.data_url;
    if (typeof src === "string" && src) {
      body = <img src={src} alt={action.name} className="mt-2 max-h-80 rounded-xl border border-zinc-200" />;
    }
  }

  return (
    <div
      className={`mt-3 rounded-xl border p-3 text-xs ${
        result.ok
          ? "border-emerald-200 bg-emerald-50/60 text-emerald-950"
          : "border-rose-200 bg-rose-50/60 text-rose-950"
      }`}
    >
      <div className="flex flex-wrap items-center gap-2">
        <StatusBadge ok={result.ok} />
        <span className="font-medium">{result.ok ? "执行完成" : "执行失败"}</span>
        {summary && <span className="min-w-0 flex-1 truncate text-zinc-600" title={summary}>{summary}</span>}
        {data.write_state && (
          <Badge tone={data.write_state === "verified" ? "success" : data.write_state === "unknown" ? "warn" : "neutral"}>
            {String(data.write_state)}
          </Badge>
        )}
        {typeof data.duration_ms === "number" && (
          <span className="text-[11px] text-zinc-500">{Math.round(data.duration_ms)} ms</span>
        )}
        <button
          type="button"
          onClick={() => void copyJson()}
          title="复制结果 JSON"
          className="inline-flex items-center gap-1 rounded-lg border border-zinc-200 bg-white px-2 py-1 text-[11px] text-zinc-600 hover:bg-zinc-50"
        >
          {copied ? <Check className="h-3 w-3" /> : <Copy className="h-3 w-3" />}
          {copied ? "已复制" : "复制 JSON"}
        </button>
      </div>
      {result.error && <div className="mt-2 break-all">{result.error}</div>}
      {result.code && <div className="mt-1 font-mono text-[10px] opacity-70">{result.code}</div>}
      {body}
      <details className="mt-2" open={kind === "json"}>
        <summary className="cursor-pointer select-none text-[11px] text-zinc-500 hover:text-zinc-800">
          原始 JSON
        </summary>
        <pre className="mt-2 max-h-72 overflow-auto whitespace-pre-wrap break-all rounded-xl border border-zinc-200 bg-zinc-950 p-3 font-mono text-[11px] leading-relaxed text-zinc-100">
          {pretty(rawData)}
        </pre>
      </details>
    </div>
  );
}

function HistoryPanel({
  runs,
  loading,
  onRefresh,
  onSelectAction,
}: {
  runs: PluginRun[];
  loading: boolean;
  onRefresh: () => void;
  onSelectAction: (actionId: string) => void;
}) {
  const [open, setOpen] = useState(false);
  return (
    <Card>
      <SectionTitle
        title="最近执行记录"
        subtitle="本地保存的插件执行审计（不自动上传 Hub；参数中的敏感字段已脱敏）"
        right={
          <div className="flex items-center gap-2">
            <Badge tone="neutral">{runs.length} 条</Badge>
            <Button variant="secondary" size="sm" disabled={loading} onClick={onRefresh}>
              <RefreshCw className={`h-3.5 w-3.5 ${loading ? "animate-spin" : ""}`} />
              刷新
            </Button>
            <Button variant="ghost" size="sm" onClick={() => setOpen((v) => !v)}>
              {open ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
              {open ? "收起" : "展开"}
            </Button>
          </div>
        }
      />
      {!open && (
        <div className="text-xs text-zinc-500">
          {runs.length
            ? `最近一次：${runs[0].name || runs[0].action} · ${runs[0].ok ? "成功" : "失败"} · ${runs[0].ts || ""}`
            : "尚无插件执行记录"}
        </div>
      )}
      {open && (
        <div className="max-h-80 overflow-auto rounded-xl border border-zinc-200">
          {runs.length === 0 ? (
            <div className="p-4 text-xs text-zinc-500">尚无插件执行记录</div>
          ) : (
            <table className="w-full border-collapse text-left text-[11px]">
              <thead className="sticky top-0 bg-zinc-50 text-zinc-500">
                <tr>
                  <th className="border-b border-zinc-200 px-3 py-2 font-medium">时间</th>
                  <th className="border-b border-zinc-200 px-3 py-2 font-medium">动作</th>
                  <th className="border-b border-zinc-200 px-3 py-2 font-medium">结果</th>
                  <th className="border-b border-zinc-200 px-3 py-2 font-medium">写态</th>
                  <th className="border-b border-zinc-200 px-3 py-2 font-medium">耗时</th>
                  <th className="border-b border-zinc-200 px-3 py-2 font-medium">摘要 / 错误</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-zinc-100">
                {runs.map((run, index) => (
                  <tr key={run.run_id || index} className="hover:bg-zinc-50">
                    <td className="whitespace-nowrap px-3 py-1.5 font-mono text-zinc-500">{run.ts || "-"}</td>
                    <td className="px-3 py-1.5">
                      <button
                        type="button"
                        className="text-left font-mono text-zinc-700 hover:underline"
                        onClick={() => run.action && onSelectAction(run.action)}
                        title={run.action}
                      >
                        {run.action}
                      </button>
                    </td>
                    <td className="px-3 py-1.5">
                      <Badge tone={run.ok ? "success" : "danger"}>{run.ok ? "成功" : "失败"}</Badge>
                    </td>
                    <td className="px-3 py-1.5 font-mono text-[10px] text-zinc-500">{run.write_state || "-"}</td>
                    <td className="whitespace-nowrap px-3 py-1.5 font-mono text-zinc-500">
                      {typeof run.duration_ms === "number" ? `${Math.round(run.duration_ms)} ms` : "-"}
                    </td>
                    <td className="max-w-[340px] truncate px-3 py-1.5 text-zinc-600" title={run.error || run.text || ""}>
                      {run.error || run.text || "-"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      )}
    </Card>
  );
}

export function ToolsPage({ context }: { context: IpcContext }) {
  const [catalog, setCatalog] = useState<PluginList | null>(null);
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState("");
  const [values, setValues] = useState<Record<string, Record<string, string | boolean>>>({});
  const [running, setRunning] = useState("");
  const [results, setResults] = useState<Record<string, RunResult>>({});
  const [formErrors, setFormErrors] = useState<Record<string, string>>({});
  const [search, setSearch] = useState("");
  const [category, setCategory] = useState("all");
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({});
  const [rootsOpen, setRootsOpen] = useState(false);
  const [history, setHistory] = useState<PluginRun[]>([]);
  const [historyLoading, setHistoryLoading] = useState(false);
  const [highlightedAction, setHighlightedAction] = useState("");
  const [view, setView] = useState<"local" | "market">("local");

  async function loadHistory() {
    setHistoryLoading(true);
    const res = await ipcGet<PluginHistory>("/api/ipc/plugins/history?limit=60");
    setHistoryLoading(false);
    if (res.ok && res.data?.runs) setHistory(res.data.runs);
  }

  async function load() {
    setLoading(true);
    setLoadError("");
    const [res] = await Promise.all([
      ipcGet<PluginList>("/api/ipc/plugins"),
      loadHistory(),
    ]);
    setLoading(false);
    if (!res.ok || !res.data) {
      setLoadError(res.error || "读取外挂插件失败");
      return;
    }
    const data = res.data;
    setCatalog(data);
    setValues((prev) => {
      const next = { ...prev };
      for (const plugin of data.plugins || []) {
        for (const action of plugin.actions || []) {
          if (next[action.id]) continue;
          const init: Record<string, string | boolean> = {};
          for (const [key, spec] of Object.entries(action.params?.properties || {})) {
            init[key] = initialValue(spec);
          }
          next[action.id] = init;
        }
      }
      return next;
    });
  }

  useEffect(() => {
    void load();
    // Reload when the selected Edge instance/state directory changes.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [context.project, context.paths?.state_dir]);

  const categories = useMemo(
    () => Array.from(new Set((catalog?.plugins || []).map((p) => p.category).filter(Boolean))).sort(),
    [catalog],
  );

  const filteredPlugins = useMemo(() => {
    const needle = search.trim().toLowerCase();
    const rows = (catalog?.plugins || []).filter((plugin) => {
      if (category !== "all" && plugin.category !== category) return false;
      if (!needle) return true;
      const haystack = [
        plugin.id,
        plugin.name,
        plugin.description,
        plugin.category,
        ...(plugin.presentation?.tags || []),
        ...plugin.actions.flatMap((a) => [a.id, a.name, a.description]),
      ]
        .join(" ")
        .toLowerCase();
      return haystack.includes(needle);
    });
    return rows.slice().sort((a, b) => {
      const orderA = Number(a.presentation?.order ?? 0);
      const orderB = Number(b.presentation?.order ?? 0);
      return orderA - orderB || a.name.localeCompare(b.name);
    });
  }, [catalog, search, category]);

  const stats = useMemo(() => {
    const plugins = catalog?.plugins || [];
    const actions = plugins.flatMap((p) => p.actions || []);
    return {
      plugins: plugins.length,
      actions: actions.length,
      mutating: actions.filter((a) => a.mutating).length,
      errors: catalog?.errors?.length || 0,
    };
  }, [catalog]);

  function setValue(actionId: string, key: string, value: string | boolean) {
    setValues((prev) => ({
      ...prev,
      [actionId]: { ...(prev[actionId] || {}), [key]: value },
    }));
  }

  async function runAction(action: PluginAction) {
    if (running) return;
    setFormErrors((prev) => {
      const next = { ...prev };
      delete next[action.id];
      return next;
    });
    let params: Record<string, unknown>;
    try {
      params = buildParams(action, values[action.id] || {});
    } catch (err) {
      setFormErrors((prev) => ({
        ...prev,
        [action.id]: err instanceof Error ? err.message : String(err),
      }));
      return;
    }
    if (action.mutating) {
      const prompt =
        action.confirm ||
        `${action.name} 会修改系统或设备状态，确定继续执行吗？${action.admin ? "（需要管理员权限）" : ""}`;
      if (!window.confirm(`[${action.id}] ${prompt}`)) return;
    }
    setRunning(action.id);
    const res = await ipcPost<Record<string, any>>("/api/ipc/plugins/run", {
      action: action.id,
      params,
      apply: action.mutating,
    });
    setRunning("");
    setResults((prev) => ({
      ...prev,
      [action.id]: {
        ok: Boolean(res.ok),
        data: res.data,
        error: res.error,
        code: res.code,
      },
    }));
    void loadHistory();
    setTimeout(() => {
      if (highlightedAction === action.id) setHighlightedAction("");
      setHighlightedAction(action.id);
    }, 0);
  }

  function openDetachedWindow(action: PluginAction) {
    const pres = actionPresentation(action);
    const url = new URL("/plugin-window", window.location.origin);
    url.searchParams.set("action", action.id);
    if (context.instance_id && context.instance_id !== "main") {
      url.searchParams.set("instance", context.instance_id);
    }
    const features = `popup=yes,width=${Math.min(2400, Math.max(520, pres.width))},height=${Math.min(1600, Math.max(420, pres.height))}`;
    const opened = window.open(url.toString(), `vcli-plugin-${action.id}`, features);
    if (!opened) {
      setFormErrors((prev) => ({
        ...prev,
        [action.id]: "浏览器/客户端阻止了新窗口，请允许弹出窗口后重试",
      }));
    }
  }

  function focusAction(actionId: string) {
    setSearch("");
    setCategory("all");
    setHighlightedAction(actionId);
    const plugin = (catalog?.plugins || []).find((p) => p.actions.some((a) => a.id === actionId));
    if (plugin) setCollapsed((prev) => ({ ...prev, [plugin.id]: false }));
    setTimeout(() => {
      document.getElementById(`action-${actionId}`)?.scrollIntoView({ behavior: "smooth", block: "center" });
    }, 50);
  }

  return (
    <div className="space-y-5">
      <Card>
        <SectionTitle
          title="现场小工具（外挂插件）"
          subtitle="把插件目录放到约定位置即可被 CLI 与 Edge 自动发现，无需修改源码"
          right={
            <Button variant="secondary" size="sm" disabled={loading} onClick={() => void load()}>
              <RefreshCw className={`h-3.5 w-3.5 ${loading ? "animate-spin" : ""}`} />
              刷新插件
            </Button>
          }
        />
        <div className="grid gap-2.5 text-xs sm:grid-cols-2 lg:grid-cols-4">
          <div className="rounded-xl border border-zinc-200/80 bg-[#FAFAFA] p-3">
            <div className="flex items-center gap-1.5 text-zinc-500">
              <Wrench className="h-3.5 w-3.5" />
              已加载插件
            </div>
            <div className="mt-1 font-mono text-lg font-semibold text-zinc-900">{stats.plugins}</div>
          </div>
          <div className="rounded-xl border border-zinc-200/80 bg-[#FAFAFA] p-3">
            <div className="flex items-center gap-1.5 text-zinc-500">
              <Terminal className="h-3.5 w-3.5" />
              可执行动作
            </div>
            <div className="mt-1 font-mono text-lg font-semibold text-zinc-900">{stats.actions}</div>
          </div>
          <div className="rounded-xl border border-zinc-200/80 bg-[#FAFAFA] p-3">
            <div className="flex items-center gap-1.5 text-zinc-500">
              <ShieldAlert className="h-3.5 w-3.5" />
              会修改动作
            </div>
            <div className="mt-1 font-mono text-lg font-semibold text-zinc-900">{stats.mutating}</div>
          </div>
          <div className="rounded-xl border border-zinc-200/80 bg-[#FAFAFA] p-3">
            <div className="flex items-center gap-1.5 text-zinc-500">
              <AlertTriangle className="h-3.5 w-3.5" />
              加载告警
            </div>
            <div className={`mt-1 font-mono text-lg font-semibold ${stats.errors ? "text-amber-700" : "text-zinc-900"}`}>
              {stats.errors}
            </div>
          </div>
        </div>

        <div className="mt-4 flex flex-wrap items-center gap-2">
          <div className="relative min-w-[220px] flex-1">
            <Search className="pointer-events-none absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-zinc-400" />
            <input
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder="搜索插件、动作、标签或说明..."
              className="w-full rounded-xl border border-zinc-200 bg-white py-1.5 pl-8 pr-3 text-xs text-zinc-800 focus:border-zinc-400 focus:outline-none"
            />
          </div>
          <select
            aria-label="插件分类"
            value={category}
            onChange={(e) => setCategory(e.target.value)}
            className="rounded-xl border border-zinc-200 bg-white px-3 py-1.5 text-xs text-zinc-700"
          >
            <option value="all">全部分类</option>
            {categories.map((item) => (
              <option key={item} value={item}>
                {item}
              </option>
            ))}
          </select>
          <button
            type="button"
            onClick={() => setRootsOpen((v) => !v)}
            className="inline-flex items-center gap-1 rounded-xl border border-zinc-200 bg-white px-3 py-1.5 text-xs text-zinc-600 hover:bg-zinc-50"
          >
            {rootsOpen ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
            插件目录与说明
          </button>
        </div>

        {rootsOpen && (
          <div className="mt-3 grid gap-3 text-xs md:grid-cols-2">
            <div className="rounded-xl border border-zinc-200/80 bg-[#FAFAFA] p-3 text-zinc-600">
              <div className="font-medium text-zinc-800">当前扫描目录</div>
              <div className="mt-2 space-y-1">
                {(catalog?.roots || []).map((root) => (
                  <div key={`${root.source}-${root.path}`} className="flex items-start justify-between gap-2">
                    <span className="min-w-0 break-all font-mono text-[11px]">{root.path}</span>
                    <Badge tone={root.exists ? "neutral" : "warn"}>
                      {root.source} · {root.plugin_count || 0}
                    </Badge>
                  </div>
                ))}
                {!catalog?.roots?.length && <span>读取中…</span>}
              </div>
            </div>
            <div className="rounded-xl border border-zinc-200/80 bg-[#FAFAFA] p-3 text-zinc-600">
              每个插件是一个目录，包含 <code className="font-mono">plugin.json</code> 和入口脚本。支持 Python
              函数或外部命令（PowerShell/EXE）；<code className="mx-1 font-mono">mutating: true</code>
              的动作必须确认，<code className="mx-1 font-mono">admin: true</code> 需要管理员权限。
              使用 <code className="font-mono">presentation.result_kind</code> 可声明
              text/log/table/image 结果展示，<code className="font-mono">placement</code> 可把动作放到总览页快捷工具。
            </div>
          </div>
        )}

        {loadError && (
          <p role="alert" className="mt-3 text-xs text-rose-700">
            {loadError}
          </p>
        )}
        {(catalog?.errors || []).length > 0 && (
          <div className="mt-3 rounded-xl border border-amber-200 bg-amber-50 p-3 text-xs text-amber-900">
            <div className="flex items-center gap-1.5 font-medium">
              <AlertTriangle className="h-3.5 w-3.5" />
              插件加载告警
            </div>
            {(catalog?.errors || []).map((item, index) => (
              <div key={index} className="mt-1 break-all font-mono text-[11px]">
                {item.path ? `${item.path}: ` : ""}
                {item.error}
              </div>
            ))}
          </div>
        )}
      </Card>

      <div className="flex items-center gap-2">
        <button
          type="button"
          onClick={() => setView("local")}
          className={`rounded-xl px-3 py-1.5 text-xs font-medium border ${
            view === "local"
              ? "bg-zinc-900 text-white border-zinc-900"
              : "bg-white text-zinc-600 border-zinc-200 hover:bg-zinc-50"
          }`}
        >
          本地插件
        </button>
        <button
          type="button"
          onClick={() => setView("market")}
          className={`rounded-xl px-3 py-1.5 text-xs font-medium border ${
            view === "market"
              ? "bg-zinc-900 text-white border-zinc-900"
              : "bg-white text-zinc-600 border-zinc-200 hover:bg-zinc-50"
          }`}
        >
          Hub 插件市场
        </button>
      </div>

      {view === "market" ? (
        <PluginMarketPanel onInstalled={() => void load()} />
      ) : (
        <>
      <HistoryPanel
        runs={history}
        loading={historyLoading}
        onRefresh={() => void loadHistory()}
        onSelectAction={focusAction}
      />

      {!loading && catalog && filteredPlugins.length === 0 && (
        <Card>
          <div className="rounded-xl border border-dashed border-zinc-300 bg-[#FAFAFA] p-8 text-center text-sm text-zinc-500">
            {pluginsCount(catalog) === 0
              ? "还没有发现外挂插件。把插件目录放到插件目录或 %LOCALAPPDATA%\\AutoVisionEdge\\plugins 即可自动加载。"
              : "没有匹配当前搜索/分类条件的插件。"}
          </div>
        </Card>
      )}

      {filteredPlugins.map((plugin) => {
        const Icon = iconFor(plugin.presentation?.icon);
        const isCollapsed = Boolean(collapsed[plugin.id]);
        const actions = (plugin.actions || [])
          .slice()
          .sort((a, b) => actionPresentation(a).order - actionPresentation(b).order);
        const mutatingCount = actions.filter((a) => a.mutating).length;
        return (
          <Card key={plugin.id} className={highlightedAction && plugin.actions.some((a) => a.id === highlightedAction) ? "ring-2 ring-zinc-300" : ""}>
            <div className="flex items-start justify-between gap-3">
              <button
                type="button"
                onClick={() => setCollapsed((prev) => ({ ...prev, [plugin.id]: !prev[plugin.id] }))}
                className="flex min-w-0 flex-1 items-start gap-3 text-left"
              >
                <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-zinc-900 text-white">
                  <Icon className="h-4 w-4" />
                </div>
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-sm font-semibold text-zinc-900">{plugin.name}</span>
                    <code className="rounded bg-zinc-100 px-1.5 py-0.5 font-mono text-[10px] text-zinc-500">
                      {plugin.id}
                    </code>
                    <Badge tone="neutral">v{plugin.version}</Badge>
                    <Badge tone="neutral">{plugin.category}</Badge>
                    {(plugin.presentation?.tags || []).map((tag) => (
                      <Badge key={tag} tone="neutral">
                        {tag}
                      </Badge>
                    ))}
                    {mutatingCount > 0 && <Badge tone="warn">{mutatingCount} 个修改动作</Badge>}
                  </div>
                  {plugin.description && (
                    <p className="mt-1 text-xs leading-relaxed text-zinc-600">{plugin.description}</p>
                  )}
                  {plugin.usage && (
                    <details className="mt-2 rounded-lg border border-zinc-200 bg-white px-2.5 py-1.5 text-[11px] text-zinc-600">
                      <summary className="cursor-pointer select-none font-medium text-zinc-700">使用说明 / 演示</summary>
                      <pre className="mt-2 whitespace-pre-wrap break-words font-sans leading-relaxed">{plugin.usage}</pre>
                    </details>
                  )}
                  {plugin.package_sha256 && (
                    <p className="mt-1 truncate font-mono text-[10px] text-zinc-400" title={plugin.directory}>
                      sha256 {plugin.package_sha256.slice(0, 16)}… · {plugin.root}
                    </p>
                  )}
                </div>
              </button>
              <button
                type="button"
                aria-label={isCollapsed ? "展开插件" : "收起插件"}
                onClick={() => setCollapsed((prev) => ({ ...prev, [plugin.id]: !prev[plugin.id] }))}
                className="rounded-lg p-1.5 text-zinc-400 hover:bg-zinc-100 hover:text-zinc-700"
              >
                {isCollapsed ? <ChevronRight className="h-4 w-4" /> : <ChevronDown className="h-4 w-4" />}
              </button>
            </div>

            {!isCollapsed && (
              <div className="mt-4 space-y-3">
                {actions.map((action) => {
                  const pres = actionPresentation(action);
                  if (pres.hidden) return null;
                  const props = Object.entries(action.params?.properties || {});
                  const required = action.params?.required || [];
                  const rawValues = values[action.id] || {};
                  const result = results[action.id];
                  const highlighted = highlightedAction === action.id;
                  return (
                    <div
                      id={`action-${action.id}`}
                      key={action.id}
                      className={`rounded-xl border p-4 transition-colors ${
                        highlighted ? "border-zinc-400 bg-white shadow-sm" : "border-zinc-200/80 bg-[#FAFAFA]"
                      }`}
                    >
                      <div className="flex flex-wrap items-start justify-between gap-3">
                        <div className="min-w-0 flex-1">
                          <div className="flex flex-wrap items-center gap-2">
                            <span className="text-sm font-semibold text-zinc-900">{action.name}</span>
                            <code className="rounded bg-white px-1.5 py-0.5 font-mono text-[10px] text-zinc-500">
                              {action.id}
                            </code>
                            {action.mutating ? (
                              <Badge tone={action.danger === "high" ? "danger" : "warn"}>
                                <ShieldAlert className="h-3 w-3" />
                                {action.danger === "high" ? "高风险修改" : "会修改"} · 需确认
                              </Badge>
                            ) : (
                              <Badge tone="success">只读</Badge>
                            )}
                            {action.admin && <Badge tone="warn">需管理员</Badge>}
                            {pres.placement.includes("dashboard") && <Badge tone="neutral">总览快捷</Badge>}
                            {pres.window === "detached" && <Badge tone="neutral">独立窗口</Badge>}
                            {pres.window === "external" && <Badge tone="neutral">外部窗口</Badge>}
                            {pres.result_kind !== "json" && <Badge tone="neutral">{pres.result_kind}</Badge>}
                          </div>
                          {action.description && (
                            <p className="mt-1 text-xs leading-relaxed text-zinc-600">{action.description}</p>
                          )}
                        </div>
                      </div>

                      {props.length > 0 && (
                        <div className="mt-3 grid gap-3 md:grid-cols-2">
                          {props.map(([key, spec]) => {
                            const id = `${action.id}-${key}`;
                            const title = spec.title || key;
                            const value = rawValues[key] ?? initialValue(spec);
                            const isSensitive = Boolean(spec.sensitive) || spec.format === "password";
                            return (
                              <label key={key} htmlFor={id} className="block text-xs text-zinc-600">
                                <span className="font-medium text-zinc-700">
                                  {title}
                                  {required.includes(key) && <span className="ml-0.5 text-rose-600">*</span>}
                                </span>
                                {spec.description && (
                                  <span className="ml-1 text-[11px] text-zinc-400">{spec.description}</span>
                                )}
                                {spec.type === "boolean" ? (
                                  <span className="mt-2 flex items-center gap-2">
                                    <input
                                      id={id}
                                      type="checkbox"
                                      checked={Boolean(value)}
                                      onChange={(e) => setValue(action.id, key, e.target.checked)}
                                    />
                                    <span>{Boolean(value) ? "是" : "否"}</span>
                                  </span>
                                ) : spec.enum && spec.enum.length ? (
                                  <select
                                    id={id}
                                    className={INPUT_CLASS}
                                    value={String(value)}
                                    onChange={(e) => setValue(action.id, key, e.target.value)}
                                  >
                                    {spec.enum.map((item) => (
                                      <option key={String(item)} value={String(item)}>
                                        {String(item)}
                                      </option>
                                    ))}
                                  </select>
                                ) : spec.type === "array" || spec.type === "object" || spec.format === "textarea" ? (
                                  <textarea
                                    id={id}
                                    rows={4}
                                    className={`${INPUT_CLASS} font-mono`}
                                    value={String(value)}
                                    onChange={(e) => setValue(action.id, key, e.target.value)}
                                  />
                                ) : (
                                  <input
                                    id={id}
                                    type={
                                      isSensitive
                                        ? "password"
                                        : spec.type === "integer" || spec.type === "number"
                                        ? "number"
                                        : "text"
                                    }
                                    step={spec.type === "number" ? "any" : undefined}
                                    min={spec.minimum}
                                    max={spec.maximum}
                                    className={`${INPUT_CLASS} font-mono`}
                                    placeholder={spec.placeholder || ""}
                                    value={String(value)}
                                    onChange={(e) => setValue(action.id, key, e.target.value)}
                                  />
                                )}
                              </label>
                            );
                          })}
                        </div>
                      )}

                      <div className="mt-3 flex flex-wrap items-center gap-3">
                        {pres.window === "detached" ? (
                          <>
                            <Button
                              variant={action.mutating ? "danger" : "primary"}
                              size="sm"
                              onClick={() => openDetachedWindow(action)}
                            >
                              <ExternalLink className="h-3 w-3" />
                              {pres.button_label || "打开独立窗口"}
                            </Button>
                            <Button
                              variant="secondary"
                              size="sm"
                              disabled={!!running}
                              onClick={() => void runAction(action)}
                            >
                              <Play className="h-3 w-3" />
                              {running === action.id ? "执行中…" : "内嵌执行"}
                            </Button>
                          </>
                        ) : (
                          <Button
                            variant={action.mutating ? "danger" : "primary"}
                            size="sm"
                            disabled={!!running}
                            onClick={() => void runAction(action)}
                          >
                            <Play className="h-3 w-3" />
                            {running === action.id
                              ? "启动中…"
                              : pres.button_label || (action.mutating ? "确认执行" : "执行")}
                          </Button>
                        )}
                        <span className="inline-flex items-center gap-1 text-[11px] text-zinc-400">
                          <Clock className="h-3 w-3" />
                          超时 {action.timeout_seconds}s
                        </span>
                        {formErrors[action.id] && (
                          <span role="alert" className="text-xs text-rose-700">
                            {formErrors[action.id]}
                          </span>
                        )}
                      </div>

                      {result && <ResultView action={action} result={result} />}
                    </div>
                  );
                })}
              </div>
            )}
          </Card>
        );
      })}
        </>
      )}
    </div>
  );
}

function pluginsCount(catalog: PluginList): number {
  return (catalog.plugins || []).length;
}
