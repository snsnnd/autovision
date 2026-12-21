import React, { useState } from "react";
import {
  CheckCircle2,
  CloudUpload,
  FolderKanban,
  HardDrive,
  Server,
  UploadCloud,
} from "lucide-react";
import { ProjectsManageData, StudioContext, studioPost } from "../core/api";
import { Badge, Button, Card, EmptyState, SectionTitle } from "../components/ui";

export function ProjectsManagePage({
  data,
  context,
  activeProject,
  onSelectProject,
  onOpenProject,
  onPublished,
}: {
  data: ProjectsManageData | null;
  context: StudioContext | null;
  activeProject: string;
  onSelectProject: (proj: string) => void;
  onOpenProject: (proj: string) => void;
  onPublished: () => void;
}) {
  const projects = data?.projects || [];
  const hubError = data?.hub_error || "";

  const [publishNote, setPublishNote] = useState("");
  const [repository, setRepository] = useState("");
  const [publishing, setPublishing] = useState(false);
  const [publishMsg, setPublishMsg] = useState("");

  const handlePublish = async (apply: boolean) => {
    if (!activeProject) return;
    setPublishing(true);
    setPublishMsg("");
    const res = await studioPost("/api/studio/projects/publish", {
      project: activeProject,
      repo: repository.trim() || activeProject,
      apply,
      note: publishNote.trim(),
    });
    setPublishing(false);
    if (res.ok && !apply) {
      setPublishMsg(`预览：${res.data?.changes_count ?? 0} 项变更，尚未推送`);
    } else if (res.ok && res.data?.applied === true) {
      setPublishNote("");
      setPublishMsg(res.data.changes_count === 0 ? "内容一致，无需推送" : `Hub 已接收 ${res.data.changes_count} 项变更`);
      onPublished();
    } else {
      setPublishMsg(res.error || "未能确认 Hub 发布结果");
    }
  };

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold tracking-tight text-zinc-900">
            项目管理（对接 Hub 服务端）
          </h1>
          <p className="mt-1 text-xs text-zinc-500">
            统一管理服务端与本地的视觉工程、查看同步版本与绑定工控机，选择任一工程进入当前项目工作台
          </p>
        </div>
        <div className="flex items-center gap-2">
          <Badge tone={context?.hub_configured ? "success" : "warn"}>
            <Server className="h-3 w-3" />
            {context?.hub_configured
              ? `Hub: ${context.hub_server}`
              : "未连接 Hub（仅管理本地工程）"}
          </Badge>
          <Badge tone="neutral">共 {projects.length} 个工程</Badge>
        </div>
      </div>

      {/* Quick Publish Active Project to Hub */}
      <Card>
        <SectionTitle
          title={`推送当前工程至服务端 · ${activeProject || "未选择"}`}
          subtitle="默认使用与工程同名的 Hub 仓库，可先预览文件变更。"
          right={
            <Badge tone="dark">
              <CloudUpload className="h-3 w-3" />
              Hub 同步
            </Badge>
          }
        />
        <div className="flex flex-wrap items-center gap-3">
          <input value={repository} onChange={(e) => setRepository(e.target.value)}
            placeholder={activeProject || "Hub 仓库"} aria-label="Hub 仓库"
            className="rounded-xl border border-zinc-200 px-3 py-2 text-xs" />
          <input
            value={publishNote}
            onChange={(e) => setPublishNote(e.target.value)}
            placeholder="输入本次版本改动说明（例如：优化反光金属件二值化阈值，降低误报率）"
            className="min-w-[260px] flex-1 rounded-xl border border-zinc-200 bg-white px-3.5 py-2 text-xs focus:border-zinc-900 focus:outline-none"
          />
          <Button size="sm" disabled={publishing || !activeProject} onClick={() => handlePublish(false)}>预览</Button>
          <Button
            variant="primary"
            size="sm"
            disabled={publishing || !activeProject}
            onClick={() => handlePublish(true)}
          >
            <UploadCloud className="h-3.5 w-3.5" />
            {publishing ? "推送中..." : "推送新版本到 Hub"}
          </Button>
        </div>
        {publishMsg && (
          <p className="mt-2.5 text-xs font-medium text-emerald-700">{publishMsg}</p>
        )}
      </Card>

      {/* Unified Project Registry */}
      <Card>
        <SectionTitle
          title="服务端与本地工程清单"
          subtitle="点击「进入工程」即可聚焦该项目的调优、远程看护与版本发布"
          right={
            <Badge tone="neutral">
              <FolderKanban className="h-3 w-3" />
              Hub + Local
            </Badge>
          }
        />

        {hubError && (
          <div className="mb-4 rounded-xl border border-amber-200 bg-amber-50 px-3.5 py-2 text-xs text-amber-800">
            Hub 暂不可达：{hubError}（当前展示本地扫描到的工程）
          </div>
        )}

        {projects.length === 0 ? (
          <EmptyState
            title="暂无可管理的工程"
            description="请在左下角配置本地工程目录（project_dir）或连接 AutoVision Hub 服务端以同步项目列表。"
          />
        ) : (
          <div className="space-y-2.5">
            {projects.map((p) => {
              const isActive = p.name === activeProject;
              return (
                <div
                  key={p.name}
                  className={`flex flex-wrap items-center justify-between gap-3 rounded-2xl border p-3.5 transition-colors ${
                    isActive
                      ? "border-zinc-900/20 bg-zinc-50"
                      : "border-zinc-200/80 bg-white hover:bg-zinc-50/70"
                  }`}
                >
                  <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="font-mono text-sm font-semibold text-zinc-900">
                        {p.name}
                      </span>
                      {isActive && <Badge tone="dark">当前工作项</Badge>}
                      {p.hub_synced ? (
                        <Badge tone="success">
                          <CheckCircle2 className="h-3 w-3" />
                          Hub {p.latest_version}
                        </Badge>
                      ) : (
                        <Badge tone="neutral">
                          <HardDrive className="h-3 w-3" />
                          仅本地
                        </Badge>
                      )}
                      {!p.local_exists && <Badge tone="info">未拉取到本地</Badge>}
                    </div>
                    {p.description && (
                      <p className="mt-1 text-xs text-zinc-600">{p.description}</p>
                    )}
                    <div className="mt-1.5 flex flex-wrap items-center gap-2 text-[11px] text-zinc-400">
                      <span>负责人：{p.owner}</span>
                      <span>·</span>
                      <span>更新：{p.mtime}</span>
                      {p.bound_ipcs.length > 0 && (
                        <>
                          <span>·</span>
                          <span className="text-zinc-600">
                            工控机：{p.bound_ipcs.join(" / ")}
                          </span>
                        </>
                      )}
                    </div>
                  </div>
                  <div className="flex shrink-0 items-center gap-2">
                    {!isActive && (
                      <Button
                        size="sm"
                        variant="secondary"
                        onClick={() => onSelectProject(p.name)}
                      >
                        设为当前
                      </Button>
                    )}
                    <Button
                      size="sm"
                      variant={isActive ? "primary" : "secondary"}
                      onClick={() => onOpenProject(p.name)}
                    >
                      进入工程
                    </Button>
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </Card>
    </div>
  );
}
