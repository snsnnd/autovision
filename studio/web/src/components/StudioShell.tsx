import React from "react";
import {
  BookOpen,
  Cpu,
  FolderKanban,
  GitCommitHorizontal,
  Layers,
  MonitorPlay,
  PanelRightClose,
  PanelRightOpen,
  RefreshCw,
  Sliders,
  Sparkles,
} from "lucide-react";
import { StudioContext } from "../core/api";
import { Badge, Button } from "./ui";

export type StudioTab = "projects" | "current" | "remote_ipc" | "releases" | "knowledge";

const NAV_ITEMS: Array<{
  id: StudioTab;
  label: string;
  desc: string;
  icon: React.ComponentType<{ className?: string }>;
}> = [
  { id: "projects", label: "项目管理", desc: "对接服务端 Hub", icon: FolderKanban },
  { id: "current", label: "当前工程", desc: "拓扑/脚本/调优", icon: Layers },
  { id: "remote_ipc", label: "远程看护", desc: "工控机波形与哨兵", icon: MonitorPlay },
  { id: "releases", label: "产线发布", desc: "历史版本与改动", icon: GitCommitHorizontal },
  { id: "knowledge", label: "经验知识库", desc: "Memo/技能/Hub", icon: BookOpen },
];

export function StudioShell({
  activeTab,
  onTabChange,
  context,
  environments,
  onSelectProject,
  onSelectTarget,
  drawerOpen,
  onToggleDrawer,
  traceCount,
  onOpenOnboarding,
  onRefreshAll,
  refreshing,
  drawer,
  children,
}: {
  activeTab: StudioTab;
  onTabChange: (tab: StudioTab) => void;
  context: StudioContext | null;
  environments: Array<Record<string, any>>;
  onSelectProject: (proj: string) => void;
  onSelectTarget: (target: string) => void;
  drawerOpen: boolean;
  onToggleDrawer: () => void;
  traceCount: number;
  onOpenOnboarding: () => void;
  onRefreshAll: () => void;
  refreshing: boolean;
  drawer: React.ReactNode;
  children: React.ReactNode;
}) {
  const localProjects = context?.workspace.local_projects || [];

  return (
    <div className="flex h-screen w-screen overflow-hidden bg-[#F3F3F0] text-zinc-900">
      {/* Left Navigation Rail */}
      <aside className="flex w-[212px] shrink-0 flex-col border-r border-zinc-200/80 bg-[#ECECE7]/80 px-3 py-4">
        <div className="mb-5 flex items-center gap-2.5 px-2">
          <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-zinc-900 text-white shadow-sm">
            <Cpu className="h-4.5 w-4.5" />
          </div>
          <div className="min-w-0">
            <div className="truncate text-sm font-semibold tracking-tight text-zinc-900">
              AutoVision
            </div>
            <div className="truncate text-[11px] font-medium text-zinc-500">
              Engineer Studio
            </div>
          </div>
        </div>

        <nav className="flex-1 space-y-1">
          {NAV_ITEMS.map((item) => {
            const Icon = item.icon;
            const active = activeTab === item.id;
            return (
              <button
                key={item.id}
                type="button"
                onClick={() => onTabChange(item.id)}
                className={`flex w-full items-center gap-2.5 rounded-xl px-3 py-2.5 text-left transition-colors ${
                  active
                    ? "bg-zinc-900 text-white shadow-sm"
                    : "text-zinc-700 hover:bg-zinc-200/70 hover:text-zinc-900"
                }`}
              >
                <Icon
                  className={`h-4 w-4 shrink-0 ${active ? "text-white" : "text-zinc-500"}`}
                />
                <div className="min-w-0">
                  <div className="truncate text-xs font-semibold">{item.label}</div>
                  <div
                    className={`truncate text-[10px] ${
                      active ? "text-zinc-300" : "text-zinc-500"
                    }`}
                  >
                    {item.desc}
                  </div>
                </div>
              </button>
            );
          })}
        </nav>

        {/* Engineer & Protocol Status Card */}
        <div className="mt-4 rounded-2xl border border-zinc-200/90 bg-white/85 p-3">
          <div className="flex items-center justify-between gap-2">
            <span className="truncate text-xs font-semibold text-zinc-800">
              {context?.engineer_name || "工程师"}
            </span>
            <Badge tone={context?.hub_configured ? "success" : "neutral"}>
              {context?.hub_configured ? "Hub 已连" : "离线本地"}
            </Badge>
          </div>
          <p className="mt-1.5 text-[10px] text-zinc-500">
            协议 {context?.capabilities.protocol_version || "v1"} ·{" "}
            {context?.daemon_running
              ? `Daemon :${context.daemon_port}`
              : "Daemon 未运行"}
          </p>
          <button
            type="button"
            onClick={onOpenOnboarding}
            className="mt-2.5 flex w-full items-center justify-center gap-1.5 rounded-lg border border-zinc-200 bg-zinc-50 px-2.5 py-1.5 text-[11px] font-medium text-zinc-700 hover:bg-zinc-100"
          >
            <Sliders className="h-3 w-3" />
            工作区与连接配置
          </button>
        </div>
      </aside>

      {/* Main Column */}
      <div className="flex min-w-0 flex-1 flex-col overflow-hidden">
        {/* Dual-Context Header Bar */}
        <header className="flex h-14 shrink-0 items-center justify-between gap-3 border-b border-zinc-200/80 bg-[#F7F7F4]/90 px-5 backdrop-blur">
          <div className="flex min-w-0 items-center gap-3">
            {/* Active Project Selector */}
            <div className="flex items-center gap-2 rounded-xl border border-zinc-200/90 bg-white px-2.5 py-1.5">
              <span className="text-[11px] font-medium text-zinc-400">当前工程</span>
              <select
                value={context?.active_project || ""}
                onChange={(e) => onSelectProject(e.target.value)}
                className="max-w-[200px] bg-transparent text-xs font-semibold text-zinc-900 focus:outline-none"
              >
                {localProjects.length === 0 ? (
                  <option value="">未发现本地工程</option>
                ) : (
                  localProjects.map((p) => (
                    <option key={p.name} value={p.name}>
                      {p.name}
                    </option>
                  ))
                )}
              </select>
            </div>

            <span className="text-xs text-zinc-300">×</span>

            {/* Target IPC Selector (driven by live environments) */}
            <div className="flex items-center gap-2 rounded-xl border border-zinc-200/90 bg-white px-2.5 py-1.5">
              <span className="text-[11px] font-medium text-zinc-400">远程工控机</span>
              <select
                value={context?.active_target || "local"}
                onChange={(e) => onSelectTarget(e.target.value)}
                className="max-w-[210px] bg-transparent text-xs font-semibold text-zinc-900 focus:outline-none"
              >
                <option value="local">本机调试 (Local Daemon)</option>
                {environments.map((env, idx) => {
                  const name = String(env.name || env.slug || env.id || env.env_id || `ipc-${idx + 1}`);
                  return (
                    <option key={name} value={name}>
                      {name}
                    </option>
                  );
                })}
              </select>
            </div>
          </div>

          <div className="flex shrink-0 items-center gap-2">
            <Button size="sm" variant="secondary" onClick={onRefreshAll}>
              <RefreshCw className={`h-3.5 w-3.5 ${refreshing ? "animate-spin" : ""}`} />
              刷新
            </Button>
            <Button
              size="sm"
              variant={drawerOpen ? "primary" : "secondary"}
              onClick={onToggleDrawer}
            >
              <Sparkles className="h-3.5 w-3.5" />
              Agent 动作
              <span
                className={`ml-0.5 rounded-full px-1.5 py-0.2 text-[10px] ${
                  drawerOpen ? "bg-white/20 text-white" : "bg-zinc-100 text-zinc-700"
                }`}
              >
                {traceCount}
              </span>
              {drawerOpen ? (
                <PanelRightClose className="h-3.5 w-3.5" />
              ) : (
                <PanelRightOpen className="h-3.5 w-3.5" />
              )}
            </Button>
          </div>
        </header>

        {/* Body + Collapsible Right Agent Drawer */}
        <div className="flex min-h-0 flex-1 overflow-hidden">
          <main className="min-w-0 flex-1 overflow-y-auto p-6">{children}</main>
          {drawer}
        </div>
      </div>
    </div>
  );
}
