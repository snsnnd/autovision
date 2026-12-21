import { useCallback, useEffect, useMemo, useState } from "react";
import { ApplyPreviewModal, type PendingApplyPreview } from "./components/ApplyPreviewModal";
import { HubAuthModal } from "./components/HubAuthModal";
import { ServerShell } from "./components/ServerShell";
import { apiGet, apiPost } from "./core/api";
import {
  createModuleRegistry,
  type HubConnectionSummary,
  type HubProjectItem,
  type PreviewActionRequest,
  type ServerShellContext,
} from "./core/moduleRegistry";
import { hubModule } from "./modules/hub";
import { platformAdminModule, repoGovernanceModule } from "./modules/governance";

const MODULES = createModuleRegistry([hubModule, repoGovernanceModule, platformAdminModule]);

export function App() {
  const [activeRouteId, setActiveRouteId] = useState("hub-overview");
  const [routeParams, setRouteParams] = useState<Record<string, string>>({});
  const [hubStatus, setHubStatus] = useState<HubConnectionSummary | null>(null);
  const [projects, setProjects] = useState<HubProjectItem[]>([]);
  const [selectedProject, setSelectedProject] = useState<string>(() => {
    try {
      return localStorage.getItem("autovision.server.selectedProject") || "";
    } catch {
      return "";
    }
  });
  const [authModalOpen, setAuthModalOpen] = useState(false);

  const [pendingPreview, setPendingPreview] = useState<PendingApplyPreview | null>(null);
  const [applyBusy, setApplyBusy] = useState(false);
  const [toast, setToast] = useState<{ msg: string; tone: "ok" | "error" } | null>(null);

  const notify = useCallback((msg: string, tone: "ok" | "error" = "ok") => {
    setToast({ msg, tone });
  }, []);

  useEffect(() => {
    if (!toast) return;
    const t = window.setTimeout(() => setToast(null), 3600);
    return () => window.clearTimeout(t);
  }, [toast]);

  const handleSetSelectedProject = useCallback((slug: string) => {
    setSelectedProject(slug);
    try {
      localStorage.setItem("autovision.server.selectedProject", slug);
    } catch {
      // ignore
    }
  }, []);

  const refreshProjects = useCallback(async () => {
    const res = await apiGet<{ projects?: HubProjectItem[] }>("/api/hub/projects");
    if (res.ok && res.data) {
      const list = res.data.projects || [];
      setProjects(list);
    }
  }, []);

  const refreshHubStatus = useCallback(async () => {
    const res = await apiGet<Record<string, unknown>>("/api/hub/status?check=1");
    if (res.ok && res.data) {
      setHubStatus({
        configured: Boolean(res.data.configured ?? res.data.server),
        server: typeof res.data.server === "string" ? res.data.server : undefined,
        username: typeof res.data.username === "string" ? res.data.username : undefined,
        default_project: typeof res.data.default_project === "string" ? res.data.default_project : undefined,
        deps_repo: typeof res.data.deps_repo === "string" ? res.data.deps_repo : undefined,
        healthy: Boolean((res.data.health as Record<string, unknown> | undefined)?.ready),
      });
    } else {
      setHubStatus({ configured: false });
    }
  }, []);

  useEffect(() => {
    void refreshHubStatus();
    void refreshProjects();
  }, [refreshHubStatus, refreshProjects]);

  const navigate = useCallback((routeId: string, params: Record<string, string> = {}) => {
    setActiveRouteId(routeId);
    setRouteParams(params);
  }, []);

  const requestPreviewAndApply = useCallback(
    async (req: PreviewActionRequest) => {
      const res = await apiPost<Record<string, unknown>>(req.endpoint, { ...req.body, apply: false });
      if (!res.ok) {
        notify(res.error || "生成 Dry-run 预览失败", "error");
        return;
      }
      setPendingPreview({
        title: req.title,
        subtitle: req.subtitle,
        endpoint: req.endpoint,
        body: req.body,
        previewData: res.data,
        onApplied: req.onApplied,
      });
    },
    [notify]
  );

  const handleConfirmApply = async () => {
    if (!pendingPreview) return;
    setApplyBusy(true);
    try {
      const res = await apiPost<Record<string, unknown>>(pendingPreview.endpoint, {
        ...pendingPreview.body,
        apply: true,
      });
      if (res.ok) {
        const cb = pendingPreview.onApplied;
        setPendingPreview(null);
        cb?.(res.data);
      } else {
        notify(res.error || "执行失败", "error");
      }
    } finally {
      setApplyBusy(false);
    }
  };

  const ctx: ServerShellContext = useMemo(
    () => ({
      activeRouteId,
      navigate,
      routeParams,
      notify,
      requestPreviewAndApply,
      openHubAuthModal: () => setAuthModalOpen(true),
      hubStatus,
      refreshHubStatus,
      projects,
      selectedProject,
      setSelectedProject: handleSetSelectedProject,
      refreshProjects,
    }),
    [
      activeRouteId,
      navigate,
      routeParams,
      notify,
      requestPreviewAndApply,
      hubStatus,
      refreshHubStatus,
      projects,
      selectedProject,
      handleSetSelectedProject,
      refreshProjects,
    ]
  );

  const activeRoute = useMemo(() => {
    for (const m of MODULES) {
      const found = m.routes.find((r) => r.id === activeRouteId);
      if (found) return found;
    }
    return MODULES[0].routes[0];
  }, [activeRouteId]);

  return (
    <>
      <ServerShell modules={MODULES} ctx={ctx}>
        {activeRoute.render(ctx)}
      </ServerShell>

      <ApplyPreviewModal
        pending={pendingPreview}
        busy={applyBusy}
        onClose={() => setPendingPreview(null)}
        onConfirm={() => void handleConfirmApply()}
      />

      <HubAuthModal open={authModalOpen} onClose={() => setAuthModalOpen(false)} ctx={ctx} />

      {toast && (
        <div
          className={`fixed bottom-4 right-4 z-50 px-4 py-2.5 rounded-xl text-[12.5px] font-medium shadow-lg border ${
            toast.tone === "error"
              ? "bg-[#FEF2F2] text-[#991B1B] border-[#FECACA]"
              : "bg-[#111827] text-white border-[#111827]"
          }`}
        >
          {toast.msg}
        </div>
      )}
    </>
  );
}
