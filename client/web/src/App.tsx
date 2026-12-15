import { useCallback, useEffect, useState } from "react";
import { AnimatePresence, motion } from "motion/react";
import {
  CloudArrowUp,
  Code,
  Cpu,
  Cube,
  GearSix,
  MagnifyingGlass,
  Minus,
  Plus,
  SidebarSimple,
  Square,
  X,
} from "@phosphor-icons/react";
import { bridgeApi, initDesktopChannel } from "./api";
import type { BootstrapData, HubEnvironmentItem, HubRepoItem, HubRunnerItem } from "./types";
import { PreviewConfirmModal, SPRING_CALM } from "./components/Primitives";
import { ProjectsWorkbench } from "./components/ProjectsWorkbench";
import { AlgoScriptStudio } from "./components/AlgoScriptStudio";
import { RuntimeOpsStudio } from "./components/RuntimeOpsStudio";
import { CollabStudio } from "./components/CollabStudio";
import { SettingsModal } from "./components/SettingsModal";

type StudioTab = "workbench" | "algo_script" | "runtime" | "collab";

interface PendingPreview {
  title: string;
  subtitle: string;
  endpoint: string;
  body: Record<string, unknown>;
  previewData: unknown;
  onDone?: () => void;
}

export function App() {
  const [bootstrap, setBootstrap] = useState<BootstrapData | null>(null);
  const [selectedProject, setSelectedProject] = useState("");
  const [repos, setRepos] = useState<HubRepoItem[]>([]);
  const [envs, setEnvs] = useState<HubEnvironmentItem[]>([]);
  const [runners, setRunners] = useState<HubRunnerItem[]>([]);

  const [desktopReady, setDesktopReady] = useState(Boolean(window.__vcliDesktop || window.qt));
  const [tab, setTab] = useState<StudioTab>("workbench");
  const [sidebarOpen, setSidebarOpen] = useState(true);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [workspaceMode, setWorkspaceMode] = useState<"engineering" | "field">("engineering");
  const [externalScript, setExternalScript] = useState<{ script: string; project: string } | null>(null);

  const [preview, setPreview] = useState<PendingPreview | null>(null);
  const [previewBusy, setPreviewBusy] = useState(false);
  const [toast, setToast] = useState<{ msg: string; tone: "ok" | "error" } | null>(null);

  const notify = useCallback((msg: string, tone: "ok" | "error" = "ok") => {
    setToast({ msg, tone });
  }, []);

  useEffect(() => {
    if (!toast) return;
    const t = window.setTimeout(() => setToast(null), 3800);
    return () => window.clearTimeout(t);
  }, [toast]);

  useEffect(() => {
    initDesktopChannel(() => setDesktopReady(true));
  }, []);

  const refreshBootstrap = useCallback(async () => {
    const res = await bridgeApi.get<BootstrapData>("/api/bootstrap");
    if (res.ok) {
      setBootstrap(res.data);
      if (res.data.prefs?.workspace_mode === "field") setWorkspaceMode("field");
    }
  }, []);

  const refreshHub = useCallback(async () => {
    const res = await bridgeApi.get<{
      repositories?: HubRepoItem[];
      environments?: HubEnvironmentItem[];
      runners?: HubRunnerItem[];
    }>("/api/hub/overview?check=1");
    if (res.ok) {
      setRepos(res.data.repositories || []);
      setEnvs(res.data.environments || []);
      setRunners(res.data.runners || []);
    }
  }, []);

  const refreshAll = useCallback(() => {
    void refreshBootstrap();
    void refreshHub();
  }, [refreshBootstrap, refreshHub]);

  useEffect(() => {
    refreshAll();
  }, [refreshAll]);

  useEffect(() => {
    if (tab !== "collab" && !bootstrap?.runner.running) return;
    const timer = window.setInterval(() => {
      void refreshBootstrap();
    }, 3500);
    return () => window.clearInterval(timer);
  }, [tab, bootstrap?.runner.running, refreshBootstrap]);

  const handleModeChange = (mode: "engineering" | "field") => {
    setWorkspaceMode(mode);
    void bridgeApi.post("/api/settings/paths", { prefs: { workspace_mode: mode } });
    if (mode === "field" && tab === "algo_script") {
      setTab("workbench");
    }
  };

  const handleRequestPreview = async (
    title: string,
    subtitle: string,
    endpoint: string,
    body: Record<string, unknown>,
    onDone?: () => void
  ) => {
    const res = await bridgeApi.post<unknown>(endpoint, { ...body, apply: false });
    if (!res.ok) {
      notify(res.error || "生成变更预览失败", "error");
      return;
    }
    setPreview({
      title,
      subtitle,
      endpoint,
      body,
      previewData: res.data,
      onDone,
    });
  };

  const handleConfirmPreview = async () => {
    if (!preview) return;
    setPreviewBusy(true);
    try {
      const res = await bridgeApi.post<unknown>(preview.endpoint, { ...preview.body, apply: true });
      if (res.ok) {
        const done = preview.onDone;
        setPreview(null);
        done?.();
      } else {
        notify(res.error || "执行失败", "error");
      }
    } finally {
      setPreviewBusy(false);
    }
  };

  const navItems: Array<{ id: StudioTab; label: string; icon: React.ReactNode; showInField: boolean }> = [
    { id: "workbench", label: "工程画布", icon: <Cube size={16} />, showInField: true },
    { id: "algo_script", label: "算法与脚本", icon: <Code size={16} />, showInField: false },
    { id: "runtime", label: "运行与现场", icon: <Cpu size={16} />, showInField: true },
    { id: "collab", label: "协同与发布", icon: <CloudArrowUp size={16} />, showInField: true },
  ];

  const visibleNav = workspaceMode === "field" ? navItems.filter((n) => n.showInField) : navItems;

  return (
    <div className="h-screen w-screen flex flex-col bg-[#E9EAEE] text-[#111827] overflow-hidden border border-[#D8DBE2]">
      {/* 精简桌面标题栏：去掉了冗余文字菜单和重复设置入口 */}
      <header className="h-[38px] shrink-0 px-3 flex items-center justify-between border-b border-[#E0E2E7] bg-[#E9EAEE]">
        <div className="flex items-center gap-2.5">
          <div
            onMouseDown={() => window.__vcliDesktop?.startDrag()}
            onDoubleClick={() => window.__vcliDesktop?.toggleMaximize()}
            className="flex items-center gap-2 cursor-default"
          >
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" className="text-[#111827]">
              <path d="M12 3L20.5 19.5H16.6L12 10.4L7.4 19.5H3.5L12 3Z" fill="currentColor" />
              <circle cx="12" cy="17.2" r="2.1" fill="#2563EB" />
            </svg>
            <span className="text-[12.5px] font-semibold tracking-tight text-[#111827]">视觉通用工作台</span>
          </div>

          <button
            type="button"
            title="收起/展开侧栏"
            onClick={() => setSidebarOpen((v) => !v)}
            className="p-1 rounded hover:bg-[#DFE1E6] text-[#4B5563] hover:text-[#111827] cursor-pointer transition-colors"
          >
            <SidebarSimple size={15} />
          </button>

          <span className="px-2 py-0.5 rounded-full bg-white/70 border border-[#D7DAE0] text-[11px] text-[#4B5563]">
            引擎适配器：{bootstrap?.host.running ? "MVPlatform（在线）" : "MVPlatform（离线可编辑）"}
          </span>
        </div>

        {/* 拖拽与全局指令入口 */}
        <div
          onMouseDown={() => window.__vcliDesktop?.startDrag()}
          onDoubleClick={() => window.__vcliDesktop?.toggleMaximize()}
          className="flex-1 h-full flex items-center justify-center"
        >
          <button
            type="button"
            onClick={() => setTab("runtime")}
            className="flex items-center gap-2 px-3 py-0.5 rounded-full bg-white/65 hover:bg-white border border-[#D7DAE0] text-[11.5px] text-[#6B7280] hover:text-[#111827] cursor-pointer transition-colors"
          >
            <MagnifyingGlass size={12} />
            <span>运行全部 CLI 指令 · 检测设备 · 抓拍图像</span>
          </button>
        </div>

        {/* 右侧仅保留连接指示与原生窗口三按钮 */}
        <div className="flex items-center gap-2">
          <div className="flex items-center gap-1.5 px-2.5 py-0.5 rounded-full bg-white/75 border border-[#D7DAE0] text-[11.5px] text-[#374151]">
            <span
              className={`w-1.5 h-1.5 rounded-full ${bootstrap?.hub.configured ? "bg-[#10B981]" : "bg-[#9CA3AF]"}`}
            />
            <span>{bootstrap?.hub.configured ? bootstrap.hub.default_project_slug || "Hub 已连" : "纯本地"}</span>
          </div>

          {desktopReady ? (
            <div className="flex items-center">
              <button
                type="button"
                title="最小化"
                onClick={() => window.__vcliDesktop?.minimize()}
                className="w-8 h-7 flex items-center justify-center rounded hover:bg-[#DCE0E5] text-[#4B5563] cursor-pointer"
              >
                <Minus size={14} />
              </button>
              <button
                type="button"
                title="最大化"
                onClick={() => window.__vcliDesktop?.toggleMaximize()}
                className="w-8 h-7 flex items-center justify-center rounded hover:bg-[#DCE0E5] text-[#4B5563] cursor-pointer"
              >
                <Square size={12} />
              </button>
              <button
                type="button"
                title="关闭"
                onClick={() => window.__vcliDesktop?.close()}
                className="w-8 h-7 flex items-center justify-center rounded hover:bg-[#EF4444] hover:text-white text-[#4B5563] cursor-pointer"
              >
                <X size={14} />
              </button>
            </div>
          ) : null}
        </div>
      </header>

      {/* 工作台主体 */}
      <div className="flex-1 flex min-h-0 overflow-hidden">
        {/* 左侧精简导航栏（收起/展开平滑，唯一一个设置入口在左下角） */}
        {sidebarOpen ? (
          <aside className="w-[214px] shrink-0 bg-[#F6F7F9] border-r border-[#E4E6EB] flex flex-col justify-between p-3">
            <div className="space-y-4">
              <button
                type="button"
                onClick={() => setTab("workbench")}
                className="w-full flex items-center gap-2 px-3 py-2 rounded-[10px] bg-white border border-[#E4E6EB] text-[13px] font-medium text-[#111827] hover:bg-[#FAFBFD] shadow-[0_1px_2px_rgba(15,23,42,0.03)] cursor-pointer transition-colors"
              >
                <Plus size={15} />
                <span>打开工程画布</span>
              </button>

              <nav className="space-y-0.5">
                {visibleNav.map((item) => {
                  const active = item.id === tab;
                  return (
                    <button
                      key={item.id}
                      type="button"
                      onClick={() => setTab(item.id)}
                      className={`relative w-full flex items-center gap-2.5 px-3 py-2 rounded-[9px] text-[13px] transition-colors cursor-pointer ${
                        active ? "text-[#111827] font-medium" : "text-[#4B5563] hover:text-[#111827]"
                      }`}
                    >
                      {active ? (
                        <motion.span
                          layoutId="rail-active-pill"
                          transition={SPRING_CALM}
                          className="absolute inset-0 rounded-[9px] bg-[#E6E8EE]"
                        />
                      ) : null}
                      <span className={`relative z-10 ${active ? "text-[#111827]" : "text-[#6B7280]"}`}>
                        {item.icon}
                      </span>
                      <span className="relative z-10">{item.label}</span>
                    </button>
                  );
                })}
              </nav>

              <div className="px-2 pt-2 text-[11.5px] text-[#9CA3AF] leading-relaxed">
                工作模式：{workspaceMode === "field" ? "产线现场模式" : "研发工程模式"}
              </div>
            </div>

            {/* 唯一左下角设置入口 */}
            <div className="pt-3 border-t border-[#E6E8EC] space-y-1">
              <div className="px-2 py-1.5 flex items-center gap-2.5">
                <div className="w-7 h-7 rounded-full bg-[#F59E0B] text-white text-[12px] font-semibold flex items-center justify-center shrink-0">
                  {(bootstrap?.hub.username || "本").slice(0, 1).toUpperCase()}
                </div>
                <div className="min-w-0">
                  <div className="text-[12.5px] font-medium text-[#111827] truncate">
                    {bootstrap?.hub.username || "本地离线"}
                  </div>
                  <div className="text-[11px] text-[#6B7280] truncate">
                    {bootstrap?.hub.server_url || "尚未连接服务"}
                  </div>
                </div>
              </div>

              <button
                type="button"
                onClick={() => setSettingsOpen(true)}
                className="w-full flex items-center gap-2.5 px-2.5 py-2 rounded-[9px] text-[13px] text-[#4B5563] hover:bg-[#ECEEF2] hover:text-[#111827] cursor-pointer transition-colors"
              >
                <GearSix size={16} />
                <span>设置</span>
              </button>
            </div>
          </aside>
        ) : null}

        {/* 主工作区：保持常驻挂载，彻底消除切页闪白！ */}
        <main className="flex-1 p-3 min-w-0 overflow-hidden">
          <div className="surface-sheet h-full p-5 overflow-hidden relative">
            <div className={tab === "workbench" ? "h-full block" : "hidden"}>
              <ProjectsWorkbench
                bootstrap={bootstrap}
                selectedProject={selectedProject}
                onSelectProject={setSelectedProject}
                repos={repos}
                onRequestPreview={handleRequestPreview}
                onNotify={notify}
                onOpenScript={(script, project) => {
                  setExternalScript({ script, project });
                  setTab("algo_script");
                }}
              />
            </div>

            <div className={tab === "algo_script" ? "h-full block" : "hidden"}>
              <AlgoScriptStudio externalScript={externalScript} onNotify={notify} />
            </div>

            <div className={tab === "runtime" ? "h-full block" : "hidden"}>
              <RuntimeOpsStudio selectedProject={selectedProject} onNotify={notify} />
            </div>

            <div className={tab === "collab" ? "h-full block" : "hidden"}>
              <CollabStudio
                repos={repos}
                envs={envs}
                runners={runners}
                localRunner={bootstrap?.runner || null}
                onRefreshHub={() => void refreshHub()}
                onRefreshRunner={() => void refreshBootstrap()}
                onRequestPreview={handleRequestPreview}
                onNotify={notify}
              />
            </div>
          </div>
        </main>
      </div>

      {/* 设置弹窗 */}
      <SettingsModal
        open={settingsOpen}
        bootstrap={bootstrap}
        workspaceMode={workspaceMode}
        onChangeWorkspaceMode={handleModeChange}
        onClose={() => setSettingsOpen(false)}
        onRefreshAll={refreshAll}
        onRequestPreview={handleRequestPreview}
        onNotify={notify}
      />

      {/* 中文可读安全预览弹窗 */}
      <PreviewConfirmModal
        open={Boolean(preview)}
        title={preview?.title || ""}
        subtitle={preview?.subtitle}
        previewPayload={preview?.previewData}
        busy={previewBusy}
        onCancel={() => setPreview(null)}
        onConfirm={() => void handleConfirmPreview()}
      />

      {/* 轻量浮动提示 */}
      <AnimatePresence>
        {toast ? (
          <motion.div
            initial={{ opacity: 0, y: 8, scale: 0.97 }}
            animate={{ opacity: 1, y: 0, scale: 1 }}
            exit={{ opacity: 0, y: 6, scale: 0.97 }}
            transition={SPRING_CALM}
            className={`fixed bottom-5 right-5 z-50 rounded-full px-4 py-2 text-[12.5px] font-medium shadow-lg border ${
              toast.tone === "error"
                ? "bg-[#FEF2F2] text-[#991B1B] border-[#FECACA]"
                : "bg-[#18181B] text-white border-[#27272A]"
            }`}
          >
            {toast.msg}
          </motion.div>
        ) : null}
      </AnimatePresence>
    </div>
  );
}

export default App;
