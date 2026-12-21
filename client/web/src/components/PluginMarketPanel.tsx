import { useEffect, useState } from "react";
import { Download, RefreshCw, Search, ShieldAlert, Store } from "lucide-react";
import { ipcGet, ipcPost } from "../core/api";
import { Badge, Button, Card, SectionTitle } from "./ui";

type MarketAction = {
  id: string;
  name?: string;
  mutating?: boolean;
  admin?: boolean;
  presentation?: { window?: string };
};

type MarketPackage = {
  id: string;
  name: string;
  description: string;
  category: string;
  author: string;
  latest_version: string;
  latest_sha256: string;
  latest_size: number;
  manifest?: { actions?: MarketAction[]; usage?: string };
  versions?: { version: string; status?: string }[];
};

type MarketPage = {
  items: MarketPackage[];
  next_cursor?: string | null;
  hub_server?: string;
  installed?: Record<string, { version?: string; name?: string }>;
};

export function PluginMarketPanel({ onInstalled }: { onInstalled?: () => void }) {
  const [page, setPage] = useState<MarketPage | null>(null);
  const [search, setSearch] = useState("");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [installing, setInstalling] = useState("");
  const [messages, setMessages] = useState<Record<string, { ok: boolean; text: string }>>({});

  async function load() {
    setLoading(true);
    setError("");
    const query = search.trim();
    const res = await ipcGet<MarketPage>(
      `/api/ipc/plugins/market?limit=100${query ? `&q=${encodeURIComponent(query)}` : ""}`
    );
    setLoading(false);
    if (!res.ok || !res.data) {
      setError(res.error || "读取 Hub 插件市场失败");
      return;
    }
    setPage(res.data);
  }

  useEffect(() => {
    void load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  async function install(plugin: MarketPackage) {
    if (installing) return;
    const version = plugin.latest_version;
    setInstalling(plugin.id);
    const res = await ipcPost<Record<string, any>>("/api/ipc/plugins/market/install", {
      id: plugin.id,
      version,
    });
    setInstalling("");
    const text = res.ok
      ? `${plugin.id}@${res.data?.version || version} 已安装`
      : res.error || "安装失败";
    setMessages((prev) => ({ ...prev, [plugin.id]: { ok: Boolean(res.ok), text } }));
    if (res.ok) {
      await load();
      onInstalled?.();
    }
  }

  const items = page?.items || [];

  return (
    <Card>
      <SectionTitle
        title="Hub 插件市场"
        subtitle={
          page?.hub_server
            ? `来源 ${page.hub_server} · 使用当前本机 Runner 绑定下载并校验 SHA-256`
            : "使用本机 Runner 绑定从 Hub 拉取已发布插件"
        }
        right={
          <Button variant="secondary" size="sm" disabled={loading} onClick={() => void load()}>
            <RefreshCw className={`h-3.5 w-3.5 ${loading ? "animate-spin" : ""}`} />
            刷新市场
          </Button>
        }
      />
      <div className="flex flex-wrap items-center gap-2">
        <div className="relative min-w-[220px] flex-1">
          <Search className="pointer-events-none absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-zinc-400" />
          <input
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") void load();
            }}
            placeholder="搜索 Hub 插件 id / 名称 / 描述，回车刷新..."
            className="w-full rounded-xl border border-zinc-200 bg-white py-1.5 pl-8 pr-3 text-xs text-zinc-800 focus:border-zinc-400 focus:outline-none"
          />
        </div>
        <Button variant="secondary" size="sm" disabled={loading} onClick={() => void load()}>
          <Search className="h-3.5 w-3.5" />
          搜索
        </Button>
      </div>
      {error && (
        <div role="alert" className="mt-3 rounded-xl border border-amber-200 bg-amber-50 p-3 text-xs text-amber-900">
          {error}
          <div className="mt-1 text-[11px] text-amber-800">
            请先在「本机设置」完成 Hub 地址与设备激活（Runner 绑定），再返回此处浏览/安装插件。
          </div>
        </div>
      )}
      {!error && !loading && page && items.length === 0 && (
        <div className="mt-3 rounded-xl border border-dashed border-zinc-300 bg-[#FAFAFA] p-6 text-center text-xs text-zinc-500">
          Hub 插件市场暂无匹配插件。管理员可在 Hub Web「插件市场」发布插件包。
        </div>
      )}
      <div className="mt-3 space-y-2.5">
        {items.map((plugin) => {
          const installedVersion = page?.installed?.[plugin.id]?.version || "";
          const upToDate = installedVersion && installedVersion === plugin.latest_version;
          const actions = plugin.manifest?.actions || [];
          const mutating = actions.filter((a) => a.mutating).length;
          const admin = actions.filter((a) => a.admin).length;
          const windows = actions.filter((a) => a.presentation?.window === "detached" || a.presentation?.window === "external").length;
          const message = messages[plugin.id];
          return (
            <div key={plugin.id} className="rounded-xl border border-zinc-200/80 bg-[#FAFAFA] p-4">
              <div className="flex flex-wrap items-start justify-between gap-3">
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <Store className="h-3.5 w-3.5 text-zinc-500" />
                    <span className="text-sm font-semibold text-zinc-900">{plugin.name}</span>
                    <code className="rounded bg-white px-1.5 py-0.5 font-mono text-[10px] text-zinc-500">
                      {plugin.id}@{plugin.latest_version}
                    </code>
                    <Badge tone="neutral">{plugin.category || "通用"}</Badge>
                    {installedVersion && (
                      <Badge tone={upToDate ? "success" : "warn"}>
                        {upToDate ? `已安装 ${installedVersion}` : `已安装 ${installedVersion} · 可更新`}
                      </Badge>
                    )}
                    {mutating > 0 && <Badge tone="warn">{mutating} 个修改动作</Badge>}
                    {admin > 0 && <Badge tone="warn">{admin} 个需管理员</Badge>}
                    {windows > 0 && <Badge tone="neutral">{windows} 个独立窗口</Badge>}
                  </div>
                  {plugin.description && (
                    <p className="mt-1 text-xs leading-relaxed text-zinc-600">{plugin.description}</p>
                  )}
                  {actions.length > 0 && (
                    <div className="mt-2 flex flex-wrap gap-1.5 text-[10px] text-zinc-500">
                      {actions.slice(0, 8).map((action) => (
                        <span key={action.id} className="rounded bg-white px-1.5 py-0.5 font-mono border border-zinc-200">
                          {plugin.id}.{action.id}
                          {action.mutating ? " · 修改" : " · 只读"}
                        </span>
                      ))}
                      {actions.length > 8 && <span>+{actions.length - 8}</span>}
                    </div>
                  )}
                  <div className="mt-1 font-mono text-[10px] text-zinc-400">
                    sha256 {plugin.latest_sha256.slice(0, 16)}… · {Math.round((plugin.latest_size || 0) / 1024)} KB
                    {plugin.author ? ` · ${plugin.author}` : ""}
                  </div>
                  {plugin.manifest?.usage && (
                    <details className="mt-2 rounded-lg border border-zinc-200 bg-white px-2.5 py-1.5 text-[11px] text-zinc-600">
                      <summary className="cursor-pointer select-none font-medium text-zinc-700">使用说明 / 演示</summary>
                      <pre className="mt-2 whitespace-pre-wrap break-words font-sans leading-relaxed">{plugin.manifest.usage}</pre>
                    </details>
                  )}
                </div>
                <Button
                  variant={upToDate ? "secondary" : "primary"}
                  size="sm"
                  disabled={Boolean(installing) || Boolean(upToDate)}
                  onClick={() => void install(plugin)}
                >
                  <Download className="h-3 w-3" />
                  {installing === plugin.id
                    ? "安装中…"
                    : upToDate
                    ? "已安装"
                    : installedVersion
                    ? "更新"
                    : "安装"}
                </Button>
              </div>
              {message && (
                <div
                  role="status"
                  className={`mt-2 rounded-lg px-2.5 py-1.5 text-[11px] ${
                    message.ok ? "bg-emerald-50 text-emerald-800" : "bg-rose-50 text-rose-800"
                  }`}
                >
                  {message.ok ? "" : <ShieldAlert className="mr-1 inline h-3 w-3" />}
                  {message.text}
                </div>
              )}
            </div>
          );
        })}
      </div>
    </Card>
  );
}
