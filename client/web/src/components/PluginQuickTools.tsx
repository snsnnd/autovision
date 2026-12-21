import { useEffect, useState } from "react";
import { Play, RefreshCw, Wrench } from "lucide-react";
import { ipcGet, ipcPost } from "../core/api";
import { Badge, Button, Card, SectionTitle } from "../components/ui";

type ParamSpec = {
  type?: string;
  default?: unknown;
  enum?: unknown[];
  sensitive?: boolean;
  format?: string;
};

type QuickAction = {
  id: string;
  plugin_id: string;
  plugin_name: string;
  plugin_icon?: string;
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
    placement?: string[];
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
  category: string;
  presentation?: { icon?: string };
  actions: Array<{
    id: string;
    plugin_id: string;
    name: string;
    description: string;
    mutating: boolean;
    admin: boolean;
    danger: string;
    confirm?: string;
    timeout_seconds: number;
    params?: QuickAction["params"];
    presentation?: QuickAction["presentation"];
  }>;
};

type PluginList = { plugins: PluginInfo[] };

function defaultParams(action: QuickAction): { ok: boolean; params: Record<string, unknown> } {
  const props = action.params?.properties || {};
  const required = action.params?.required || [];
  const params: Record<string, unknown> = {};
  for (const [key, spec] of Object.entries(props)) {
    if (spec.default !== undefined) params[key] = spec.default;
    else if (spec.type === "boolean") params[key] = false;
  }
  const missing = required.filter((key) => params[key] === undefined);
  return { ok: missing.length === 0, params };
}

export function PluginQuickTools({ onOpenTools }: { onOpenTools?: () => void }) {
  const [actions, setActions] = useState<QuickAction[]>([]);
  const [loading, setLoading] = useState(false);
  const [running, setRunning] = useState("");
  const [messages, setMessages] = useState<Record<string, { ok: boolean; text: string }>>({});

  async function load() {
    setLoading(true);
    const res = await ipcGet<PluginList>("/api/ipc/plugins");
    setLoading(false);
    if (!res.ok || !res.data) return;
    const rows: QuickAction[] = [];
    for (const plugin of res.data.plugins || []) {
      for (const action of plugin.actions || []) {
        const pres = action.presentation || {};
        if (pres.hidden) continue;
        if (!(pres.placement || []).includes("dashboard")) continue;
        rows.push({
          ...action,
          plugin_name: plugin.name,
          plugin_icon: plugin.presentation?.icon,
        });
      }
    }
    rows.sort((a, b) => {
      const oa = Number(a.presentation?.order ?? 0);
      const ob = Number(b.presentation?.order ?? 0);
      return oa - ob || a.name.localeCompare(b.name);
    });
    setActions(rows);
  }

  useEffect(() => {
    void load();
  }, []);

  function openDetachedWindow(action: QuickAction) {
    const url = new URL("/plugin-window", window.location.origin);
    url.searchParams.set("action", action.id);
    const instance = new URLSearchParams(window.location.search).get("instance");
    if (instance) url.searchParams.set("instance", instance);
    const pres = action.presentation || {};
    const width = Math.min(2400, Math.max(520, Number(pres.width ?? 960)));
    const height = Math.min(1600, Math.max(420, Number(pres.height ?? 700)));
    window.open(url.toString(), `vcli-plugin-${action.id}`, `popup=yes,width=${width},height=${height}`);
  }

  async function run(action: QuickAction) {
    if (running) return;
    if (action.presentation?.window === "detached") {
      openDetachedWindow(action);
      return;
    }
    const prepared = defaultParams(action);
    if (!prepared.ok) {
      onOpenTools?.();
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
      params: prepared.params,
      apply: action.mutating,
    });
    setRunning("");
    const summary = res.ok
      ? String(res.data?._summary || res.error || "执行成功")
      : String(res.error || "执行失败");
    setMessages((prev) => ({
      ...prev,
      [action.id]: { ok: Boolean(res.ok), text: summary },
    }));
  }

  const hasActions = actions.length > 0;
  if (!hasActions && !loading) return null;

  return (
    <Card>
      <SectionTitle
        title="快捷小工具"
        subtitle="由外挂插件通过 presentation.placement=dashboard 声明"
        right={
          <div className="flex items-center gap-2">
            <Button variant="secondary" size="sm" disabled={loading} onClick={() => void load()}>
              <RefreshCw className={`h-3.5 w-3.5 ${loading ? "animate-spin" : ""}`} />
              刷新
            </Button>
            <Button variant="ghost" size="sm" onClick={onOpenTools}>
              <Wrench className="h-3.5 w-3.5" />
              全部小工具
            </Button>
          </div>
        }
      />
      <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
        {actions.map((action) => {
          const ready = defaultParams(action);
          const message = messages[action.id];
          return (
            <div key={action.id} className="rounded-xl border border-zinc-200/80 bg-[#FAFAFA] p-3">
              <div className="flex flex-wrap items-center gap-2">
                <span className="text-xs font-semibold text-zinc-900">{action.name}</span>
                <code className="rounded bg-white px-1.5 py-0.5 font-mono text-[10px] text-zinc-500">
                  {action.id}
                </code>
                {action.mutating ? <Badge tone="warn">会修改</Badge> : <Badge tone="success">只读</Badge>}
                {action.admin && <Badge tone="neutral">需管理员</Badge>}
              </div>
              {action.description && (
                <p className="mt-1 line-clamp-2 text-[11px] leading-relaxed text-zinc-600">{action.description}</p>
              )}
              <div className="mt-2 flex items-center gap-2">
                <Button
                  variant={action.mutating ? "danger" : "primary"}
                  size="sm"
                  disabled={!!running}
                  onClick={() => void run(action)}
                >
                  <Play className="h-3 w-3" />
                  {running === action.id
                    ? "启动中…"
                    : action.presentation?.window === "detached"
                    ? action.presentation?.button_label || "打开独立窗口"
                    : ready.ok
                    ? action.presentation?.button_label || "执行"
                    : "配置参数"}
                </Button>
                {message && (
                  <span
                    role="status"
                    className={`min-w-0 flex-1 truncate text-[11px] ${message.ok ? "text-emerald-700" : "text-rose-700"}`}
                    title={message.text}
                  >
                    {message.text}
                  </span>
                )}
              </div>
            </div>
          );
        })}
      </div>
    </Card>
  );
}
