import React from "react";
import {
  Activity,
  Camera,
  Cpu,
  Lock,
  PanelLeftClose,
  PanelLeftOpen,
  ShieldAlert,
} from "lucide-react";
import { IpcContext } from "../core/api";
import { Badge } from "./ui";

export type IpcNavKey = "guard" | "hardware" | "vault" | "agent";

interface NavItem {
  key: IpcNavKey;
  label: string;
  desc: string;
  icon: React.ComponentType<{ className?: string }>;
}

const NAV_ITEMS: NavItem[] = [
  { key: "guard", label: "产线看护", desc: "宿主状态 · 抓拍与NG拼图", icon: Activity },
  { key: "hardware", label: "硬件点检", desc: "相机预览 · 网卡与PLC通讯", icon: Camera },
  { key: "vault", label: "应急保险箱", desc: "参数回滚 · 变更哨兵与诊断", icon: ShieldAlert },
  { key: "agent", label: "后台代理", desc: "Daemon · Runner 接单托管", icon: Cpu },
];

export function IpcShell({
  activeNav,
  onNavChange,
  context,
  sidebarCollapsed,
  onToggleSidebar,
  children,
}: {
  activeNav: IpcNavKey;
  onNavChange: (key: IpcNavKey) => void;
  context: IpcContext;
  sidebarCollapsed: boolean;
  onToggleSidebar: () => void;
  children: React.ReactNode;
}) {
  return (
    <div className="flex h-screen w-screen overflow-hidden bg-[#F3F3F0] p-3 text-zinc-900">
      {/* Left Rail */}
      <aside
        className={`flex shrink-0 flex-col justify-between transition-all duration-200 ${
          sidebarCollapsed ? "w-[68px] pr-2" : "w-[248px] pr-3"
        }`}
      >
        <div>
          {/* Brand + Lock Pill */}
          <div className="mb-3 flex items-center justify-between px-1.5 pt-1">
            {!sidebarCollapsed && (
              <div className="flex items-center gap-2.5">
                <div className="flex h-8 w-8 items-center justify-center rounded-xl bg-zinc-900 text-xs font-semibold text-white">
                  AV
                </div>
                <div>
                  <div className="whitespace-nowrap text-sm font-semibold tracking-tight text-zinc-900">
                    产线看护终端
                  </div>
                  <div className="text-[11px] text-zinc-500">IPC Edge · 零运维</div>
                </div>
              </div>
            )}
            <button
              type="button"
              onClick={onToggleSidebar}
              title={sidebarCollapsed ? "展开侧栏" : "收起侧栏"}
              className="flex h-8 w-8 items-center justify-center rounded-xl text-zinc-500 transition-colors hover:bg-zinc-200/70 hover:text-zinc-900"
            >
              {sidebarCollapsed ? (
                <PanelLeftOpen className="h-4 w-4" />
              ) : (
                <PanelLeftClose className="h-4 w-4" />
              )}
            </button>
          </div>

          {/* Locked Line Card (Replaces Server Multi-Project Switcher) */}
          {!sidebarCollapsed && (
            <div className="mb-4 rounded-2xl border border-zinc-200/80 bg-white/80 p-3">
              <div className="flex items-center justify-between">
                <span className="inline-flex whitespace-nowrap items-center gap-1 text-[11px] font-medium text-zinc-500">
                  <Lock className="h-3 w-3 text-zinc-400" />
                  本机锁定工程
                </span>
                <Badge tone="neutral">只读锁定</Badge>
              </div>
              <div className="mt-1.5 truncate text-sm font-semibold text-zinc-900">
                {context.project}
              </div>
              <div className="mt-0.5 truncate text-xs text-zinc-500">{context.line_name}</div>
            </div>
          )}

          {/* Nav Items */}
          <nav className="flex flex-col gap-1">
            {NAV_ITEMS.map((item) => {
              const Icon = item.icon;
              const active = activeNav === item.key;
              return (
                <button
                  key={item.key}
                  type="button"
                  onClick={() => onNavChange(item.key)}
                  title={item.label}
                  className={`flex w-full items-center gap-3 rounded-xl px-3 py-2.5 text-left transition-all ${
                    active
                      ? "bg-white text-zinc-900 shadow-[0_1px_3px_rgba(24,24,27,0.06)] ring-1 ring-zinc-200/80"
                      : "text-zinc-600 hover:bg-zinc-200/50 hover:text-zinc-900"
                  }`}
                >
                  <Icon
                    className={`h-4 w-4 shrink-0 ${
                      active ? "text-zinc-900" : "text-zinc-500"
                    }`}
                  />
                  {!sidebarCollapsed && (
                    <div className="min-w-0">
                      <div className="text-[13px] font-medium leading-tight">{item.label}</div>
                      <div className="mt-0.5 truncate text-[11px] text-zinc-400">
                        {item.desc}
                      </div>
                    </div>
                  )}
                </button>
              );
            })}
          </nav>
        </div>

        {/* Bottom Agent Heartbeat Pill */}
        <div className="px-1 pb-1">
          {sidebarCollapsed ? (
            <div className="flex justify-center">
              <span
                className={`h-2.5 w-2.5 rounded-full ${
                  context.daemon_running || context.runner_running
                    ? "bg-emerald-500"
                    : "bg-zinc-400"
                }`}
              />
            </div>
          ) : (
            <div className="rounded-2xl border border-zinc-200/80 bg-white/80 p-3 text-xs">
              <div className="flex items-center justify-between">
                <span className="font-medium text-zinc-700">后台代理状态</span>
                <span
                  className={`h-2 w-2 rounded-full ${
                    context.daemon_running || context.runner_running
                      ? "bg-emerald-500"
                      : "bg-amber-500"
                  }`}
                />
              </div>
              <div className="mt-2 flex items-center justify-between text-[11px] text-zinc-500">
                <span>Daemon :{context.daemon_port}</span>
                <span className={context.daemon_running ? "text-emerald-600 font-medium" : "text-zinc-400"}>
                  {context.daemon_running ? "在线" : "待机"}
                </span>
              </div>
              <div className="mt-1 flex items-center justify-between text-[11px] text-zinc-500">
                <span>Hub Runner</span>
                <span className={context.runner_running ? "text-emerald-600 font-medium" : "text-zinc-400"}>
                  {context.runner_running ? "接单中" : "已暂停"}
                </span>
              </div>
            </div>
          )}
        </div>
      </aside>

      {/* Main White Inset Workspace */}
      <main className="flex min-w-0 flex-1 flex-col overflow-hidden rounded-2xl border border-zinc-200/80 bg-white shadow-[0_2px_8px_rgba(24,24,27,0.03)]">
        {/* Top Context Strip */}
        <header className="flex shrink-0 items-center justify-between border-b border-zinc-100 px-6 py-3.5">
          <div className="flex items-center gap-3">
            <h1 className="whitespace-nowrap text-sm font-semibold text-zinc-900">
              {NAV_ITEMS.find((n) => n.key === activeNav)?.label}
            </h1>
            <span className="text-zinc-300">/</span>
            <span className="whitespace-nowrap text-xs text-zinc-500">{context.line_name}</span>
          </div>
          <div className="flex items-center gap-2">
            <Badge tone="neutral">
              <Lock className="h-3 w-3" />
              零运维权限模式
            </Badge>
            <Badge tone={context.daemon_running ? "success" : "warn"}>
              {context.daemon_running ? "看护服务在线" : "本地预览模式"}
            </Badge>
          </div>
        </header>

        {/* Scrollable Content Area */}
        <div className="flex-1 overflow-y-auto bg-[#FAFAFA] p-6">{children}</div>
      </main>
    </div>
  );
}
