import { useEffect, useRef, useState } from "react";
import {
  ChevronRight,
  FolderKanban,
  PanelLeftClose,
  PanelLeftOpen,
  Plug,
  Search,
} from "lucide-react";
import type { ServerModule, ServerShellContext } from "../core/moduleRegistry";
import { Badge } from "./ui";

export function ServerShell({
  modules,
  ctx,
  children,
}: {
  modules: ServerModule[];
  ctx: ServerShellContext;
  children: React.ReactNode;
}) {
  const [collapsed, setCollapsed] = useState<boolean>(() => {
    try {
      return localStorage.getItem("autovision.server.sidebarCollapsed") === "1";
    } catch {
      return false;
    }
  });
  const [searchQuery, setSearchQuery] = useState("");
  const searchInputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    try {
      localStorage.setItem("autovision.server.sidebarCollapsed", collapsed ? "1" : "0");
    } catch {
      // ignore
    }
  }, [collapsed]);

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "b") {
        e.preventDefault();
        setCollapsed((v) => !v);
      }
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        searchInputRef.current?.focus();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);

  const handleGlobalSearch = (e: React.FormEvent) => {
    e.preventDefault();
    const q = searchQuery.trim();
    if (!q) return;
    ctx.navigate("hub-knowledge", { q });
  };

  return (
    <div className="h-screen w-screen bg-[#F3F3F0] p-2 flex gap-2 overflow-hidden">
      {/* Left Navigation Rail */}
      <aside
        className={`${
          collapsed ? "w-[56px]" : "w-[236px]"
        } shrink-0 flex flex-col transition-all duration-200 select-none`}
      >
        <div className="h-11 px-2 flex items-center justify-between gap-1">
          {!collapsed && (
            <div className="flex items-center gap-2 min-w-0 px-1">
              <div className="w-6 h-6 rounded-lg bg-[#111827] text-white flex items-center justify-center text-[11px] font-bold shrink-0">
                AV
              </div>
              <div className="min-w-0">
                <div className="text-[13px] font-semibold text-[#111827] truncate leading-tight">
                  AutoVision Server
                </div>
                <div className="text-[10.5px] text-[#6B7280] truncate leading-tight">项目运维中心</div>
              </div>
            </div>
          )}
          <button
            type="button"
            onClick={() => setCollapsed((v) => !v)}
            title={collapsed ? "展开侧边栏 (⌘B)" : "收起侧边栏 (⌘B)"}
            className="p-1.5 rounded-xl text-[#6B7280] hover:bg-[#E7E7E2] hover:text-[#111827] cursor-pointer mx-auto"
          >
            {collapsed ? <PanelLeftOpen size={16} /> : <PanelLeftClose size={16} />}
          </button>
        </div>

        {/* Project Switcher */}
        {!collapsed && (
          <div className="px-1.5 pb-2 pt-1">
            <div className="p-2 rounded-xl bg-white border border-[#E5E5E0] shadow-[0_1px_2px_rgba(0,0,0,0.03)]">
              <div className="flex items-center gap-1.5 text-[10.5px] font-medium text-[#6B7280] mb-1">
                <FolderKanban size={12} />
                <span>当前管理项目</span>
              </div>
              <select
                value={ctx.selectedProject}
                onChange={(e) => ctx.setSelectedProject(e.target.value)}
                className="w-full text-[12.5px] font-medium text-[#111827] bg-[#FAFAF8] border border-[#E5E5E0] rounded-lg px-2 py-1 focus:outline-none focus:border-[#111827]"
              >
                <option value="">全部项目（全局视角）</option>
                {ctx.projects.map((p) => {
                  const val = String(p.slug || p.name || p.id);
                  return (
                    <option key={p.id} value={val}>
                      {p.name || p.slug}
                    </option>
                  );
                })}
              </select>
            </div>
          </div>
        )}

        <nav className="flex-1 overflow-y-auto px-1 py-1.5 space-y-4">
          {modules.map((mod) => (
            <div key={mod.id} className="space-y-1">
              {!collapsed && (
                <div className="px-2.5 flex items-center justify-between">
                  <span className="text-[11px] font-semibold text-[#6B7280] uppercase tracking-wider truncate">
                    {mod.title}
                  </span>
                </div>
              )}

              <div className="space-y-0.5">
                {mod.routes.map((r) => {
                  const active = ctx.activeRouteId === r.id;
                  return (
                    <button
                      key={r.id}
                      type="button"
                      onClick={() => ctx.navigate(r.id)}
                      title={collapsed ? r.label : undefined}
                      className={`w-full flex items-center gap-2.5 px-2.5 py-2 rounded-xl text-[13px] transition-all cursor-pointer ${
                        active
                          ? "bg-white text-[#111827] font-medium shadow-[0_1px_2px_rgba(0,0,0,0.05)] border border-[#E5E5E1]"
                          : "text-[#4B5563] hover:bg-[#E9E9E4] hover:text-[#111827] border border-transparent"
                      } ${collapsed ? "justify-center px-0" : ""}`}
                    >
                      <span className="shrink-0">{r.icon}</span>
                      {!collapsed && <span className="truncate flex-1 text-left">{r.label}</span>}
                      {!collapsed && r.badge !== undefined && (
                        <span className="text-[11px] px-1.5 py-0.5 rounded-full bg-[#F3F3F0] text-[#4B5563]">
                          {r.badge}
                        </span>
                      )}
                    </button>
                  );
                })}
              </div>
            </div>
          ))}
        </nav>

        {/* Bottom Hub Connection Anchor */}
        <div className="p-1.5 border-t border-[#E5E5E0]">
          <button
            type="button"
            onClick={ctx.openHubAuthModal}
            title="配置 Hub 连接"
            className={`w-full flex items-center gap-2 px-2.5 py-2 rounded-xl hover:bg-[#E7E7E2] transition-colors cursor-pointer ${
              collapsed ? "justify-center px-0" : ""
            }`}
          >
            <Plug
              size={15}
              className={ctx.hubStatus?.configured ? "text-[#047857] shrink-0" : "text-[#B45309] shrink-0"}
            />
            {!collapsed && (
              <div className="min-w-0 flex-1 text-left">
                <div className="text-[12px] font-medium text-[#111827] truncate">
                  {ctx.hubStatus?.configured ? ctx.hubStatus.username || "Hub 已连接" : "连接 Hub"}
                </div>
                <div className="text-[10.5px] text-[#6B7280] truncate">
                  {ctx.hubStatus?.server || "点击配置地址与令牌"}
                </div>
              </div>
            )}
            {!collapsed && <ChevronRight size={14} className="text-[#9CA3AF] shrink-0" />}
          </button>
        </div>
      </aside>

      {/* Main Inset Rounded Workspace */}
      <main className="flex-1 min-w-0 bg-white rounded-2xl border border-[#E5E5E0] shadow-[0_1px_3px_rgba(0,0,0,0.03)] flex flex-col overflow-hidden">
        {/* Top Utility Bar */}
        <header className="h-12 shrink-0 px-4 border-b border-[#EFEFEA] flex items-center justify-between gap-4">
          <form onSubmit={handleGlobalSearch} className="flex-1 max-w-md relative">
            <Search
              size={14}
              className="absolute left-3.5 top-1/2 -translate-y-1/2 text-[#9CA3AF] pointer-events-none"
            />
            <input
              ref={searchInputRef}
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              placeholder="检索当前项目或跨仓视觉知识库 (⌘K)..."
              className="w-full pl-9 pr-4 py-1.5 text-[12.5px] rounded-full bg-[#F5F5F2] border border-[#E6E6E1] focus:bg-white focus:outline-none focus:border-[#111827] transition-colors"
            />
          </form>

          <div className="flex items-center gap-2 shrink-0">
            {ctx.selectedProject && <Badge tone="info">项目: {ctx.selectedProject}</Badge>}
            <Badge tone={ctx.hubStatus?.healthy ? "ok" : ctx.hubStatus?.configured ? "info" : "warn"}>
              <span
                className={`w-1.5 h-1.5 rounded-full ${
                  ctx.hubStatus?.healthy
                    ? "bg-[#047857]"
                    : ctx.hubStatus?.configured
                    ? "bg-[#1D4ED8]"
                    : "bg-[#B45309]"
                }`}
              />
              {ctx.hubStatus?.healthy
                ? "Hub 就绪"
                : ctx.hubStatus?.configured
                ? "Hub 已配置"
                : "Hub 未连接"}
            </Badge>
          </div>
        </header>

        {/* Active Module Page Canvas */}
        <div className="flex-1 min-h-0 p-4 overflow-hidden">{children}</div>
      </main>
    </div>
  );
}
