import { Bot, FileCode2, Paperclip, ScrollText, Shield, Users } from "lucide-react";
import type { ServerModule } from "../../core/moduleRegistry";
import { AuditSystemPage } from "./AuditSystemPage";
import { ProjectMembersPage } from "./ProjectMembersPage";
import { RepoAttachmentsPage } from "./RepoAttachmentsPage";
import { RepoBrowserPage } from "./RepoBrowserPage";
import { ServiceAccountsPage } from "./ServiceAccountsPage";
import { UsersTeamsPage } from "./UsersTeamsPage";

export const repoGovernanceModule: ServerModule = {
  id: "repo-governance",
  title: "仓库与成员治理",
  status: "active",
  routes: [
    {
      id: "gov-code",
      label: "代码与分支",
      icon: <FileCode2 size={16} />,
      render: (ctx) => <RepoBrowserPage ctx={ctx} />,
    },
    {
      id: "gov-attachments",
      label: "仓库附件",
      icon: <Paperclip size={16} />,
      render: (ctx) => <RepoAttachmentsPage ctx={ctx} />,
    },
    {
      id: "gov-members",
      label: "成员与权限",
      icon: <Shield size={16} />,
      render: (ctx) => <ProjectMembersPage ctx={ctx} />,
    },
  ],
};

export const platformAdminModule: ServerModule = {
  id: "platform-admin",
  title: "平台治理与审计",
  status: "active",
  routes: [
    {
      id: "admin-users",
      label: "用户与团队",
      icon: <Users size={16} />,
      render: (ctx) => <UsersTeamsPage ctx={ctx} />,
    },
    {
      id: "admin-sa",
      label: "Service Accounts",
      icon: <Bot size={16} />,
      render: (ctx) => <ServiceAccountsPage ctx={ctx} />,
    },
    {
      id: "admin-audit",
      label: "审计与 SSH CA",
      icon: <ScrollText size={16} />,
      render: (ctx) => <AuditSystemPage ctx={ctx} />,
    },
  ],
};
