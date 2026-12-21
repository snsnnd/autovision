import {
  Activity,
  BookOpen,
  FolderGit2,
  GitCompare,
  LayoutDashboard,
  Rocket,
  Server,
} from "lucide-react";
import type { ServerModule } from "../../core/moduleRegistry";
import { AssetsPage } from "./AssetsPage";
import { DiffPage } from "./DiffPage";
import { EnvironmentsPage } from "./EnvironmentsPage";
import { JobsPage } from "./JobsPage";
import { KnowledgePage } from "./KnowledgePage";
import { ProjectOverviewPage } from "./ProjectOverviewPage";
import { ReleasesPage } from "./ReleasesPage";

export const hubModule: ServerModule = {
  id: "hub",
  title: "项目运维与交付",
  status: "active",
  description: "按项目组织的视觉工程资产、发布灰度、版本对比与远端任务控制",
  routes: [
    {
      id: "hub-overview",
      label: "项目总览",
      icon: <LayoutDashboard size={16} />,
      render: (ctx) => <ProjectOverviewPage ctx={ctx} />,
    },
    {
      id: "hub-envs",
      label: "环境与机台",
      icon: <Server size={16} />,
      render: (ctx) => <EnvironmentsPage ctx={ctx} />,
    },
    {
      id: "hub-releases",
      label: "发布与灰度",
      icon: <Rocket size={16} />,
      render: (ctx) => <ReleasesPage ctx={ctx} />,
    },
    {
      id: "hub-assets",
      label: "工程与资产",
      icon: <FolderGit2 size={16} />,
      render: (ctx) => <AssetsPage ctx={ctx} />,
    },
    {
      id: "hub-jobs",
      label: "任务与诊断",
      icon: <Activity size={16} />,
      render: (ctx) => <JobsPage ctx={ctx} />,
    },
    {
      id: "hub-diff",
      label: "版本对比 Diff",
      icon: <GitCompare size={16} />,
      render: (ctx) => <DiffPage ctx={ctx} />,
    },
    {
      id: "hub-knowledge",
      label: "项目知识库",
      icon: <BookOpen size={16} />,
      render: (ctx) => <KnowledgePage ctx={ctx} />,
    },
  ],
};
