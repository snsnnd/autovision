import type { ReactNode } from "react";

export interface PreviewActionRequest {
  title: string;
  subtitle: string;
  endpoint: string;
  body: Record<string, unknown>;
  onApplied?: (data: Record<string, unknown>) => void;
}

export interface HubProjectItem {
  id: string;
  slug?: string;
  name?: string;
  description?: string;
}

export interface HubConnectionSummary {
  configured: boolean;
  server?: string;
  username?: string;
  default_project?: string;
  deps_repo?: string;
  healthy?: boolean;
  identity?: string;
}

export interface ServerShellContext {
  activeRouteId: string;
  navigate: (routeId: string, params?: Record<string, string>) => void;
  routeParams: Record<string, string>;
  notify: (message: string, tone?: "ok" | "error") => void;
  requestPreviewAndApply: (req: PreviewActionRequest) => Promise<void>;
  openHubAuthModal: () => void;
  hubStatus: HubConnectionSummary | null;
  refreshHubStatus: () => Promise<void>;
  projects: HubProjectItem[];
  selectedProject: string;
  setSelectedProject: (slug: string) => void;
  refreshProjects: () => Promise<void>;
}

export interface ServerRouteItem {
  id: string;
  label: string;
  shortLabel?: string;
  icon: ReactNode;
  badge?: string | number;
  render: (ctx: ServerShellContext) => ReactNode;
}

export interface ServerModule {
  id: string;
  title: string;
  status: "active" | "reserved";
  description?: string;
  routes: ServerRouteItem[];
}

export function createModuleRegistry(modules: ServerModule[]): ServerModule[] {
  return modules;
}
