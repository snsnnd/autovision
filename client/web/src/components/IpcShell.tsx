import React from "react";
import {
  Activity,
  ChartNoAxesCombined,
  Cpu,
  Lock,
  PanelLeftClose,
  PanelLeftOpen,
  RotateCcw,
  Settings,
  ShieldAlert,
  Wrench,
} from "lucide-react";
import { IpcContext, ipcPost, switchInstance } from "../core/api";
import { Badge } from "./ui";

export type IpcNavKey = "dashboard" | "monitor" | "agent" | "sentinel" | "tools" | "settings";

interface NavItem {
  key: IpcNavKey;
  label: string;
  desc: string;
  icon: React.ComponentType<{ className?: string }>;
}

const NAV_ITEMS: NavItem[] = [
  { key: "dashboard", label: "运行总览", desc: "波形趋势 · 宿主与错误流", icon: Activity },
  { key: "monitor", label: "数据监测", desc: "多通道波形 · 采集与历史", icon: ChartNoAxesCombined },
  { key: "agent", label: "代理与任务", desc: "Daemon · Runner 托管", icon: Cpu },
  { key: "sentinel", label: "哨兵与诊断", desc: "变更记录 · 回滚与点检", icon: ShieldAlert },
  { key: "tools", label: "现场小工具", desc: "外挂插件 · 串口/网络/系统", icon: Wrench },
  { key: "settings", label: "本机设置", desc: "工位、路径与后台运行", icon: Settings },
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
  const [restarting, setRestarting] = React.useState(false);
  const [restartError, setRestartError] = React.useState("");
  async function restartEdge() {
    if (restarting) return;
    if (!window.confirm("确定重启 AutoVision Edge 客户端？正在运行的宿主和采集任务会保留，界面会短暂断开并自动重新打开。")) return;
    setRestarting(true);
    setRestartError("");
    const res = await ipcPost("/api/ipc/edge/restart", {});
    if (!res.ok) {
      setRestarting(false);
      setRestartError(res.error || "重启失败");
    }
  }
  return (
    <div className="flex h-screen w-screen overflow-hidden bg-[#F3F3F0] p-3 text-zinc-900">
      {/* Left Rail */}
      <aside
        className={`flex shrink-0 flex-col justify-between transition-all duration-200 ${
          sidebarCollapsed ? "w-[68px] pr-2" : "w-[248px] pr-3"
        }`}
      >
        <div>
          <div className="mb-3 flex items-center justify-between px-1.5 pt-1">
            {!sidebarCollapsed && (
              <div className="flex items-center gap-2.5">
                <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-xl bg-zinc-900 text-xs font-semibold text-white">
                  AV
                </div>
                <div className="min-w-0">
                  <div className="whitespace-nowrap text-sm font-semibold tracking-tight text-zinc-900">
                    AutoVision Edge
                  </div>
                  <div className="text-[11px] text-zinc-500">工控机自动化代理</div>
                </div>
              </div>
            )}
            <button
              type="button"
              onClick={onToggleSidebar}
              title={sidebarCollapsed ? "展开侧栏" : "收起侧栏"}
              className="flex h-8 w-8 shrink-0 items-center justify-center rounded-xl text-zinc-500 transition-colors hover:bg-zinc-200/70 hover:text-zinc-900"
            >
              {sidebarCollapsed ? (
                <PanelLeftOpen className="h-4 w-4" />
              ) : (
                <PanelLeftClose className="h-4 w-4" />
              )}
            </button>
          </div>

          {/* Locked Station Card */}
          {!sidebarCollapsed && (
            <div className="mb-4 rounded-2xl border border-zinc-200/80 bg-white/85 p-3">
              <div className="flex items-center justify-between gap-2">
                <span className="inline-flex whitespace-nowrap items-center gap-1 text-[11px] font-medium text-zinc-500">
                  <Lock className="h-3 w-3 text-zinc-400" />
                  MVP 实例
                </span>
                <Badge tone={context.project ? "neutral" : "warn"}>
                  {context.project ? "已绑定" : "待配置"}
                </Badge>
              </div>
              <select aria-label="切换 MVP 实例" value={context.instance_id || "main"}
                className="mt-2 w-full truncate rounded-lg border border-zinc-200 bg-white p-1.5 text-xs"
                onChange={e => e.target.value === "add" ? onNavChange("settings") : switchInstance(e.target.value)}>
                {context.instances?.map(i => <option key={i.id} value={i.id} title={i.bin_dir}>
                  {i.id === "main" ? "主 · " : ""}{i.name}{i.project ? ` / ${i.project}` : ""}
                </option>)}
                <option value="add">＋ 添加实例</option>
              </select>
              <div className="mt-1.5 truncate text-sm font-semibold text-zinc-900">
                {context.project || "未指定工程"}
              </div>
              <div title={context.paths?.bin_dir} className="mt-0.5 truncate text-xs text-zinc-500">{context.paths?.bin_dir}</div>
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
            <div className="rounded-2xl border border-zinc-200/80 bg-white/85 p-3 text-xs">
              <div className="flex items-center justify-between">
                <span className="font-medium text-zinc-700">后台代理状态</span>
                <span
                  className={`h-2 w-2 rounded-full ${
                    context.daemon_running || context.runner_running
                      ? "bg-emerald-500"
                      : "bg-zinc-400"
                  }`}
                />
              </div>
              <div className="mt-2 flex items-center justify-between text-[11px] text-zinc-500">
                <span>Daemon :{context.daemon_port}</span>
                <span className={context.daemon_running ? "font-medium text-emerald-600" : "text-zinc-400"}>
                  {context.daemon_running === null ? "未知" : context.daemon_running ? "运行中" : "未启动"}
                </span>
              </div>
              <div className="mt-1 flex items-center justify-between text-[11px] text-zinc-500">
                <span>Hub Runner</span>
                <span
                  className={
                    context.freeze_remote_jobs
                      ? "font-medium text-amber-600"
                      : context.runner_running
                      ? "font-medium text-emerald-600"
                      : "text-zinc-400"
                  }
                >
                  {context.runner_error ? "异常停止" : context.freeze_remote_jobs ? "生产冻结" : context.runner_running ? "接单中" : "未启动"}
                </span>
              </div>
            </div>
          )}
        </div>
      </aside>

      {/* Main White Inset Workspace */}
      <main className="flex min-w-0 flex-1 flex-col overflow-hidden rounded-2xl border border-zinc-200/80 bg-white shadow-[0_2px_8px_rgba(24,24,27,0.03)]">
        <header className="flex shrink-0 items-center justify-between border-b border-zinc-100 px-6 py-3.5">
          <div className="flex min-w-0 items-center gap-3">
            <h1 className="whitespace-nowrap text-sm font-semibold text-zinc-900">
              {NAV_ITEMS.find((n) => n.key === activeNav)?.label}
            </h1>
            <span className="text-zinc-300">/</span>
            <span className="truncate text-xs text-zinc-500">{context.line_name}</span>
          </div>
          <div className="flex shrink-0 items-center gap-2">
            {restartError && <span className="text-[11px] text-rose-700">{restartError}</span>}
            {restarting && <span className="text-[11px] text-amber-700">正在重启…</span>}
            {context.freeze_remote_jobs && <Badge tone="warn">远端下发已冻结</Badge>}
            <Badge tone={context.daemon_running ? "success" : "neutral"}>
              {context.daemon_running === null ? "Daemon 状态未知" : context.daemon_running ? "Daemon 在线" : "Daemon 未启动"}
            </Badge>
            <button
              type="button"
              disabled={restarting}
              onClick={() => void restartEdge()}
              title="重启 AutoVision Edge 客户端（保留后台 Daemon 和宿主）"
              className="inline-flex items-center gap-1 rounded-lg border border-zinc-200 bg-white px-2 py-1 text-[11px] text-zinc-600 hover:bg-zinc-50 disabled:opacity-50"
            >
              <RotateCcw className="h-3 w-3" />
              重启客户端
            </button>
          </div>
        </header>

        <div className="flex-1 overflow-y-auto bg-[#FAFAFA] p-6">{children}</div>
      </main>
    </div>
  );
}
