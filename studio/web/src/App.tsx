import React, { useCallback, useEffect, useState } from "react";
import {
  AgentTracesData,
  CurrentProjectData,
  KnowledgeData,
  ProjectsManageData,
  ReleasesData,
  RemoteIpcData,
  StudioContext,
  studioGet,
  studioPost,
} from "./core/api";
import { AgentActivityDrawer } from "./components/AgentActivityDrawer";
import { StudioOnboardingWizard } from "./components/StudioOnboardingWizard";
import { StudioShell, StudioTab } from "./components/StudioShell";
import { CurrentProjectPage } from "./pages/CurrentProjectPage";
import { KnowledgeHubPage } from "./pages/KnowledgeHubPage";
import { ProjectsManagePage } from "./pages/ProjectsManagePage";
import { ReleasesPage } from "./pages/ReleasesPage";
import { RemoteIpcPage } from "./pages/RemoteIpcPage";

export default function App() {
  const [activeTab, setActiveTab] = useState<StudioTab>("projects");
  const [drawerOpen, setDrawerOpen] = useState(true);
  const [onboardingOpen, setOnboardingOpen] = useState(false);

  const [context, setContext] = useState<StudioContext | null>(null);
  const [projectsManage, setProjectsManage] = useState<ProjectsManageData | null>(null);
  const [currentProject, setCurrentProject] = useState<CurrentProjectData | null>(null);
  const [remoteIpc, setRemoteIpc] = useState<RemoteIpcData | null>(null);
  const [releases, setReleases] = useState<ReleasesData | null>(null);
  const [knowledge, setKnowledge] = useState<KnowledgeData | null>(null);
  const [traces, setTraces] = useState<AgentTracesData | null>(null);

  const [refreshing, setRefreshing] = useState(false);

  const loadScoped = useCallback(async (project: string, target: string) => {
    const pq = project ? `?project=${encodeURIComponent(project)}` : "";
    const rq = `?project=${encodeURIComponent(project)}&target=${encodeURIComponent(target)}`;
    const [curRes, ipcRes, relRes] = await Promise.all([
      studioGet<CurrentProjectData>(`/api/studio/projects/current${pq}`),
      studioGet<RemoteIpcData>(`/api/studio/remote/ipc${rq}`),
      studioGet<ReleasesData>(`/api/studio/releases${pq}`),
    ]);
    if (curRes.ok && curRes.data) setCurrentProject(curRes.data);
    if (ipcRes.ok && ipcRes.data) setRemoteIpc(ipcRes.data);
    if (relRes.ok && relRes.data) setReleases(relRes.data);
  }, []);

  const refreshAll = useCallback(async () => {
    setRefreshing(true);
    const [ctxRes, pmRes, knowRes, traceRes] = await Promise.all([
      studioGet<StudioContext>("/api/studio/context"),
      studioGet<ProjectsManageData>("/api/studio/projects/manage"),
      studioGet<KnowledgeData>("/api/studio/knowledge"),
      studioGet<AgentTracesData>("/api/studio/agent/traces?limit=60"),
    ]);

    if (ctxRes.ok && ctxRes.data) {
      setContext(ctxRes.data);
      if (ctxRes.data.first_run) {
        setOnboardingOpen(true);
      }
      await loadScoped(ctxRes.data.active_project, ctxRes.data.active_target);
    }
    if (pmRes.ok && pmRes.data) setProjectsManage(pmRes.data);
    if (knowRes.ok && knowRes.data) setKnowledge(knowRes.data);
    if (traceRes.ok && traceRes.data) setTraces(traceRes.data);
    setRefreshing(false);
  }, [loadScoped]);

  useEffect(() => {
    void refreshAll();
  }, [refreshAll]);

  const handleSelectProject = async (project: string) => {
    const res = await studioPost<StudioContext>("/api/studio/context/select", {
      active_project: project,
    });
    if (res.ok && res.data) {
      setContext(res.data);
      await loadScoped(res.data.active_project, res.data.active_target);
    }
  };

  const handleSelectTarget = async (target: string) => {
    const res = await studioPost<StudioContext>("/api/studio/context/select", {
      active_target: target,
    });
    if (res.ok && res.data) {
      setContext(res.data);
      await loadScoped(res.data.active_project, res.data.active_target);
    }
  };

  const refreshKnowledge = async () => {
    const res = await studioGet<KnowledgeData>("/api/studio/knowledge");
    if (res.ok && res.data) setKnowledge(res.data);
  };

  const refreshTraces = async () => {
    const res = await studioGet<AgentTracesData>("/api/studio/agent/traces?limit=60");
    if (res.ok && res.data) setTraces(res.data);
  };

  const activeProject = context?.active_project || "";

  return (
    <>
      <StudioShell
        activeTab={activeTab}
        onTabChange={setActiveTab}
        context={context}
        environments={releases?.environments || []}
        onSelectProject={handleSelectProject}
        onSelectTarget={handleSelectTarget}
        drawerOpen={drawerOpen}
        onToggleDrawer={() => setDrawerOpen((v) => !v)}
        traceCount={traces?.traces.length ?? 0}
        onOpenOnboarding={() => setOnboardingOpen(true)}
        onRefreshAll={refreshAll}
        refreshing={refreshing}
        drawer={
          <AgentActivityDrawer
            open={drawerOpen}
            onClose={() => setDrawerOpen(false)}
            traces={traces?.traces || []}
            loading={refreshing}
            onRefresh={refreshTraces}
            activeProject={activeProject}
            onMemoSaved={refreshKnowledge}
          />
        }
      >
        {activeTab === "projects" && (
          <ProjectsManagePage
            data={projectsManage}
            context={context}
            activeProject={activeProject}
            onSelectProject={handleSelectProject}
            onOpenProject={(proj) => {
              void handleSelectProject(proj);
              setActiveTab("current");
            }}
            onPublished={refreshAll}
          />
        )}
        {activeTab === "current" && (
          <CurrentProjectPage activeProject={activeProject} data={currentProject} />
        )}
        {activeTab === "remote_ipc" && (
          <RemoteIpcPage remoteIpc={remoteIpc} loading={refreshing} />
        )}
        {activeTab === "releases" && (
          <ReleasesPage releases={releases} context={context} />
        )}
        {activeTab === "knowledge" && (
          <KnowledgeHubPage
            knowledge={knowledge}
            onMemoSaved={refreshKnowledge}
          />
        )}
      </StudioShell>

      <StudioOnboardingWizard
        open={onboardingOpen}
        canClose={!context?.first_run}
        context={context}
        onClose={() => setOnboardingOpen(false)}
        onCompleted={(nextCtx) => {
          setContext(nextCtx);
          setOnboardingOpen(false);
          void refreshAll();
        }}
      />
    </>
  );
}
