import { useEffect, useState } from "react";
import { IpcContext, ipcGet } from "./core/api";
import { IpcNavKey, IpcShell } from "./components/IpcShell";
import { LineGuardPage } from "./pages/LineGuardPage";
import { HardwareCheckPage } from "./pages/HardwareCheckPage";
import { EmergencyVaultPage } from "./pages/EmergencyVaultPage";
import { AgentDaemonPage } from "./pages/AgentDaemonPage";

const DEFAULT_CONTEXT: IpcContext = {
  project: "SMT-Line3-AOI",
  line_name: "3号贴片线 · AOI工位-02",
  mode: "ipc_zero_ops",
  hub_server: "https://hub.autovision.local",
  runner_configured: true,
  daemon_running: true,
  daemon_port: 18790,
  runner_running: true,
};

export function App() {
  const [activeNav, setActiveNav] = useState<IpcNavKey>("guard");
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const [context, setContext] = useState<IpcContext>(DEFAULT_CONTEXT);

  useEffect(() => {
    void (async () => {
      const res = await ipcGet<IpcContext>("/api/ipc/context");
      if (res.ok && res.data) {
        setContext(res.data);
      }
    })();
  }, []);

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

  function patchContext(patch: Partial<IpcContext>) {
    setContext((prev) => ({ ...prev, ...patch }));
  }

  return (
    <IpcShell
      activeNav={activeNav}
      onNavChange={setActiveNav}
      context={context}
      sidebarCollapsed={sidebarCollapsed}
      onToggleSidebar={() => setSidebarCollapsed((v) => !v)}
    >
      {activeNav === "guard" && <LineGuardPage context={context} />}
      {activeNav === "hardware" && <HardwareCheckPage />}
      {activeNav === "vault" && <EmergencyVaultPage />}
      {activeNav === "agent" && (
        <AgentDaemonPage context={context} onContextChange={patchContext} />
      )}
    </IpcShell>
  );
}

export default App;
