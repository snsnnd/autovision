import { useEffect, useState } from "react";
import { IpcContext } from "./core/api";
import { useLive } from "./core/useLive";
import { IpcNavKey, IpcShell } from "./components/IpcShell";
import { OnboardingWizard } from "./components/OnboardingWizard";
import { DashboardPage } from "./pages/DashboardPage";
import { MonitorPage } from "./pages/MonitorPage";
import { AgentDaemonPage } from "./pages/AgentDaemonPage";
import { SentinelGuardPage } from "./pages/SentinelGuardPage";
import { ToolsPage } from "./pages/ToolsPage";
import { PluginWindowPage } from "./pages/PluginWindowPage";
import { SettingsPage } from "./pages/SettingsPage";
import { InstanceSettings } from "./components/InstanceSettings";

const INITIAL_CONTEXT: IpcContext = {
  project: "",
  line_name: "加载本机配置中...",
  mode: "ipc_zero_ops",
  hub_server: "",
  runner_configured: false,
  daemon_running: null,
  daemon_port: 18790,
  runner_running: false,
  freeze_remote_jobs: false,
  first_run: false,
};

function currentPage(): IpcNavKey {
  const key = location.hash.slice(1) || localStorage.getItem("edge.page");
  return key === "monitor" || key === "agent" || key === "sentinel" || key === "tools" || key === "settings" ? key : "dashboard";
}

function MainApp() {
  const [activeNav, setActiveNav] = useState<IpcNavKey>(currentPage);
  const [sidebarCollapsed, setSidebarCollapsed] = useState(() => localStorage.getItem("edge.collapsed") === "1");
  const [context, setContext] = useState<IpcContext>(INITIAL_CONTEXT);
  const [showWizard, setShowWizard] = useState(false);
  const [wizardChecked, setWizardChecked] = useState(false);

  const idleSeconds = context.desktop?.idle_seconds ?? 600;
  const preserveForm = showWizard || activeNav === "settings" || activeNav === "monitor" || activeNav === "tools";
  useEffect(() => {
    if (!("edgeTrayAvailable" in window) || !idleSeconds || !wizardChecked) return;
    let timer: number;
    const reset = () => {
      window.clearTimeout(timer);
      if (document.hidden) return;
      timer = window.setTimeout(() => {
        if (!document.hidden) location.assign(preserveForm ? "/__edge_idle?preserve" : "/__edge_idle");
      }, idleSeconds * 1000);
    };
    const activity = (event: Event) => { if (event.isTrusted) reset(); };
    const events = ["pointerdown", "pointermove", "keydown", "wheel", "input"];
    events.forEach(name => window.addEventListener(name, activity, true));
    document.addEventListener("visibilitychange", reset);
    window.addEventListener("edge-restored", reset);
    reset();
    return () => {
      window.clearTimeout(timer);
      events.forEach(name => window.removeEventListener(name, activity, true));
      document.removeEventListener("visibilitychange", reset);
      window.removeEventListener("edge-restored", reset);
    };
  }, [idleSeconds, preserveForm, wizardChecked]);

  useEffect(() => {
    localStorage.setItem("edge.page", activeNav);
    localStorage.setItem("edge.collapsed", sidebarCollapsed ? "1" : "0");
    history.replaceState(null, "", location.pathname + location.search);
  }, [activeNav, sidebarCollapsed]);

  useEffect(() => {
    const onHash = () => setActiveNav(currentPage());
    window.addEventListener("hashchange", onHash);
    return () => window.removeEventListener("hashchange", onHash);
  }, []);

  const live = useLive<IpcContext>(activeNav === "agent" ? "/api/ipc/agent/status" : "/api/ipc/context", 2000);
  useEffect(() => {
    if (!live.data) return;
    setContext(live.data);
    if (!wizardChecked) {
      setWizardChecked(true);
      setShowWizard(Boolean(live.data.first_run));
    }
  }, [live.data, wizardChecked]);

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "b") {
        e.preventDefault();
        setSidebarCollapsed((v) => !v);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);

  return (
    <>
      <IpcShell
        activeNav={activeNav}
        onNavChange={setActiveNav}
        context={context}
        sidebarCollapsed={sidebarCollapsed}
        onToggleSidebar={() => setSidebarCollapsed((v) => !v)}
      >
        {live.error && <p role="alert" className="mb-3 text-sm text-rose-700">无法刷新后台状态：{live.error} <a href="/">返回主实例</a></p>}
        {context.daemon_error && <p className="mb-3 text-xs text-rose-700">Daemon：{context.daemon_error}</p>}
        {context.runner_error && <p role="alert" className="mb-3 text-xs text-rose-700">Runner 异常停止：{context.runner_error}</p>}
        {activeNav === "dashboard" && wizardChecked && !showWizard && (
          <DashboardPage
            context={context}
            onOpenSettings={() => setActiveNav("settings")}
            onOpenTools={() => setActiveNav("tools")}
          />
        )}
        {activeNav === "monitor" && wizardChecked && !showWizard && (
          <MonitorPage key={context.project + context.paths?.state_dir} context={context} navigate={setActiveNav} />
        )}
        {activeNav === "agent" && live.data && (
          <AgentDaemonPage context={live.data} refreshAgent={live.refresh} />
        )}
        {activeNav === "sentinel" && wizardChecked && !showWizard && <SentinelGuardPage context={context} />}
        {activeNav === "tools" && wizardChecked && !showWizard && <ToolsPage context={context} />}
        {activeNav === "settings" && !showWizard && wizardChecked && (
          <>
            <InstanceSettings context={context} refresh={live.refresh} />
            {context.instance_id === "main" && <SettingsPage
              onSaved={async () => live.refresh()}
              onReopenWizard={() => setShowWizard(true)}
            />}
          </>
        )}
      </IpcShell>

      {showWizard && (
        <OnboardingWizard
          context={context}
          onCompleted={async () => {
            setShowWizard(false);
            live.refresh();
          }}
          onDismiss={() => setShowWizard(false)}
        />
      )}
    </>
  );
}

export function App() {
  if (window.location.pathname === "/plugin-window") {
    return <PluginWindowPage />;
  }
  return <MainApp />;
}

export default App;
