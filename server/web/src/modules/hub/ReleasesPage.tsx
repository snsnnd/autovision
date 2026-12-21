import { useCallback, useEffect, useState } from "react";
import { PackageCheck, RefreshCw, Rocket, RotateCcw } from "lucide-react";
import { apiGet } from "../../core/api";
import type { ServerShellContext } from "../../core/moduleRegistry";
import { Badge, Button, Card, EmptyState, ErrorAlert, SplitPane } from "../../components/ui";

interface RepoItem {
  id: string;
  name?: string;
  slug?: string;
}

interface ReleaseItem {
  id: string;
  version_label?: string;
  build_job_id?: string;
  commit_oid?: string;
  created_at?: string;
}

interface DeploymentItem {
  id: string;
  release_id?: string;
  state?: string;
  status?: string;
  version?: number;
  created_at?: string;
}

export function ReleasesPage({ ctx }: { ctx: ServerShellContext }) {
  const [repos, setRepos] = useState<RepoItem[]>([]);
  const [selectedRepo, setSelectedRepo] = useState("");
  const [releases, setReleases] = useState<ReleaseItem[]>([]);
  const [deployments, setDeployments] = useState<DeploymentItem[]>([]);
  const [envRef, setEnvRef] = useState(ctx.routeParams.env || "");
  const [tab, setTab] = useState<"releases" | "rollout" | "deployments">(
    ctx.routeParams.env ? "deployments" : "releases"
  );
  const [err, setErr] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  const [buildJobId, setBuildJobId] = useState("");
  const [versionLabel, setVersionLabel] = useState("");
  const [selectedReleaseId, setSelectedReleaseId] = useState("");
  const [rolloutPlatform, setRolloutPlatform] = useState("windows-x64");
  const [rolloutLabels, setRolloutLabels] = useState("");

  const loadRepos = useCallback(async () => {
    setLoading(true);
    setErr(null);
    try {
      const res = await apiGet<{ repositories?: RepoItem[] }>(`/api/hub/repos${ctx.selectedProject ? `?project_hub=${encodeURIComponent(ctx.selectedProject)}` : ""}`);
      if (res.ok) {
        const list = res.data.repositories || [];
        setRepos(list);
        if (list.length > 0 && !selectedRepo) {
          setSelectedRepo(String(list[0].slug || list[0].name || list[0].id));
        }
      } else {
        setErr(res.error || "加载仓库列表失败");
      }
    } finally {
      setLoading(false);
    }
  }, [selectedRepo, ctx.selectedProject]);

  const loadRepoReleases = useCallback(async (repo: string) => {
    if (!repo) return;
    const res = await apiGet<{ releases?: ReleaseItem[] }>(`/api/hub/releases?repo=${encodeURIComponent(repo)}${ctx.selectedProject ? `&project_hub=${encodeURIComponent(ctx.selectedProject)}` : ""}`);
    if (res.ok) {
      const list = res.data.releases || [];
      setReleases(list);
      if (list.length > 0) setSelectedReleaseId(list[0].id);
    }
  }, []);

  const loadEnvDeployments = useCallback(async (env: string) => {
    if (!env.trim()) return;
    const res = await apiGet<{ deployments?: DeploymentItem[] }>(
      `/api/hub/deployments?env_ref=${encodeURIComponent(env.trim())}${ctx.selectedProject ? `&project_hub=${encodeURIComponent(ctx.selectedProject)}` : ""}`
    );
    if (res.ok) {
      setDeployments(res.data.deployments || []);
    } else if (res.error) {
      setErr(res.error);
    }
  }, []);

  useEffect(() => {
    void loadRepos();
  }, [loadRepos]);

  useEffect(() => {
    if (selectedRepo) void loadRepoReleases(selectedRepo);
  }, [selectedRepo, loadRepoReleases]);

  useEffect(() => {
    if (envRef) void loadEnvDeployments(envRef);
  }, [envRef, loadEnvDeployments]);

  const handlePublishRelease = async () => {
    await ctx.requestPreviewAndApply({
      title: `创建不可变 Release (${versionLabel})`,
      subtitle: `仓库 ${selectedRepo} · 基于构建 Job ${buildJobId} 锁定制品 SHA-256`,
      endpoint: "/api/hub/releases/publish",
      body: { repo: selectedRepo, build_job_id: buildJobId.trim(), version_label: versionLabel.trim() },
      onApplied: () => {
        ctx.notify(`Release ${versionLabel} 已发布`);
        void loadRepoReleases(selectedRepo);
      },
    });
  };

  const handleRollout = async () => {
    await ctx.requestPreviewAndApply({
      title: "批量灰度部署 Release",
      subtitle: `Release ${selectedReleaseId} → 按平台/标签筛选环境执行 .hub/deploy.json`,
      endpoint: "/api/hub/deployments/rollout",
      body: {
        release_id: selectedReleaseId,
        env_refs: envRef.trim() ? [envRef.trim()] : undefined,
        platform: rolloutPlatform.trim() || undefined,
        labels: rolloutLabels
          .split(",")
          .map((s) => s.trim())
          .filter(Boolean),
      },
      onApplied: () => {
        ctx.notify("灰度部署已入队");
        if (envRef.trim()) void loadEnvDeployments(envRef);
      },
    });
  };

  return (
    <div className="h-full flex flex-col gap-3 min-h-0">
      <div className="flex flex-wrap items-center justify-between gap-2 shrink-0">
        <div>
          <h1 className="text-[16px] font-semibold text-[#111827]">发布与灰度部署</h1>
          <p className="text-[12px] text-[#6B7280]">
            从成功 Build 创建不可变 Release 快照，按环境标签批量投产、回滚或对账收口
          </p>
        </div>
        <Button size="sm" onClick={() => void loadRepos()} disabled={loading}>
          <RefreshCw size={13} className={loading ? "animate-spin" : ""} />
          <span>刷新</span>
        </Button>
      </div>

      <ErrorAlert message={err} />

      <SplitPane
        leftWidth="w-[260px]"
        left={
          <>
            <div className="px-3.5 py-2.5 border-b border-[#EFEFEA] text-[12px] font-semibold text-[#4B5563]">
              视觉工程仓库
            </div>
            <div className="flex-1 overflow-y-auto p-2 space-y-1">
              {repos.map((r) => {
                const key = String(r.slug || r.name || r.id);
                const active = selectedRepo === key;
                return (
                  <button
                    key={r.id}
                    type="button"
                    onClick={() => setSelectedRepo(key)}
                    className={`w-full text-left px-3 py-2 rounded-xl text-[13px] cursor-pointer border ${
                      active
                        ? "bg-white border-[#D6D6D0] font-medium text-[#111827] shadow-xs"
                        : "border-transparent text-[#4B5563] hover:bg-[#EFEFEA]"
                    }`}
                  >
                    {r.name || r.slug}
                  </button>
                );
              })}
            </div>
          </>
        }
        right={
          <div className="space-y-3">
            <div className="flex items-center gap-1.5 border-b border-[#EFEFEA] pb-2">
              {[
                { id: "releases", label: "Release 快照与创建" },
                { id: "rollout", label: "灰度与单机部署" },
                { id: "deployments", label: "部署历史与处置" },
              ].map((item) => (
                <button
                  key={item.id}
                  type="button"
                  onClick={() => setTab(item.id as typeof tab)}
                  className={`px-3 py-1.5 text-[12.5px] rounded-xl cursor-pointer transition-colors ${
                    tab === item.id
                      ? "bg-[#111827] text-white font-medium"
                      : "bg-[#F3F3F0] text-[#4B5563] hover:text-[#111827]"
                  }`}
                >
                  {item.label}
                </button>
              ))}
            </div>

            {tab === "releases" && (
              <div className="space-y-3">
                <Card title="发布新 Release" subtitle="仅允许从同仓库 succeeded 状态的 build Job 生成不可变快照">
                  <div className="grid grid-cols-1 md:grid-cols-3 gap-3 items-end">
                    <label className="block space-y-1">
                      <span className="text-[12px] font-medium text-[#374151]">Build Job ID</span>
                      <input
                        value={buildJobId}
                        onChange={(e) => setBuildJobId(e.target.value)}
                        placeholder="job-uuid..."
                        className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]"
                      />
                    </label>
                    <label className="block space-y-1">
                      <span className="text-[12px] font-medium text-[#374151]">版本标签</span>
                      <input
                        value={versionLabel}
                        onChange={(e) => setVersionLabel(e.target.value)}
                        placeholder="v1.2.0"
                        className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]"
                      />
                    </label>
                    <Button
                      variant="primary"
                      onClick={() => void handlePublishRelease()}
                      disabled={!selectedRepo || !buildJobId.trim() || !versionLabel.trim()}
                    >
                      <PackageCheck size={14} />
                      <span>预览并发布 Release</span>
                    </Button>
                  </div>
                </Card>

                <Card title={`仓库 Release 列表 (${releases.length})`}>
                  {releases.length === 0 ? (
                    <EmptyState title="暂无 Release" description="请先在当前仓库完成一次构建校验 Job 并生成 Release。" />
                  ) : (
                    <div className="space-y-2">
                      {releases.map((rel) => (
                        <div
                          key={rel.id}
                          className="flex flex-wrap items-center justify-between gap-2 px-3.5 py-2.5 rounded-xl bg-[#FAFAF8] border border-[#EFEFEA]"
                        >
                          <div className="min-w-0">
                            <div className="flex items-center gap-2">
                              <span className="text-[13px] font-semibold text-[#111827]">
                                {rel.version_label || rel.id.slice(0, 8)}
                              </span>
                              <Badge tone="info">{rel.id.slice(0, 8)}</Badge>
                            </div>
                            <div className="text-[11.5px] text-[#6B7280] font-mono mt-0.5">
                              commit: {rel.commit_oid?.slice(0, 10) || "-"} · job: {rel.build_job_id?.slice(0, 8) || "-"}
                            </div>
                          </div>
                          <Button
                            size="sm"
                            onClick={() => {
                              setSelectedReleaseId(rel.id);
                              setTab("rollout");
                            }}
                          >
                            <Rocket size={13} />
                            <span>去部署</span>
                          </Button>
                        </div>
                      ))}
                    </div>
                  )}
                </Card>
              </div>
            )}

            {tab === "rollout" && (
              <Card title="按环境或标签批量投产 (Rollout)" subtitle="执行 .hub/deploy.json 的 argv 步骤与 health_check">
                <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
                  <label className="block space-y-1">
                    <span className="text-[12px] font-medium text-[#374151]">目标 Release</span>
                    <select
                      value={selectedReleaseId}
                      onChange={(e) => setSelectedReleaseId(e.target.value)}
                      className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC] bg-white"
                    >
                      <option value="">请选择 Release</option>
                      {releases.map((r) => (
                        <option key={r.id} value={r.id}>
                          {r.version_label || r.id} ({r.id.slice(0, 8)})
                        </option>
                      ))}
                    </select>
                  </label>
                  <label className="block space-y-1">
                    <span className="text-[12px] font-medium text-[#374151]">指定环境 Slug（留空则按标签批量）</span>
                    <input
                      value={envRef}
                      onChange={(e) => setEnvRef(e.target.value)}
                      placeholder="line-17-ipc"
                      className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]"
                    />
                  </label>
                  <label className="block space-y-1">
                    <span className="text-[12px] font-medium text-[#374151]">筛选 Platform</span>
                    <input
                      value={rolloutPlatform}
                      onChange={(e) => setRolloutPlatform(e.target.value)}
                      className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]"
                    />
                  </label>
                  <label className="block space-y-1">
                    <span className="text-[12px] font-medium text-[#374151]">筛选 Labels (k=v, 逗号分隔)</span>
                    <input
                      value={rolloutLabels}
                      onChange={(e) => setRolloutLabels(e.target.value)}
                      placeholder="vision=mvp,line=17"
                      className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]"
                    />
                  </label>
                </div>
                <div className="mt-4 flex justify-end">
                  <Button variant="primary" onClick={() => void handleRollout()} disabled={!selectedReleaseId}>
                    <Rocket size={14} />
                    <span>预览命中的环境并投产</span>
                  </Button>
                </div>
              </Card>
            )}

            {tab === "deployments" && (
              <Card
                title="环境部署历史与异常处置"
                actions={
                  <div className="flex items-center gap-2">
                    <input
                      value={envRef}
                      onChange={(e) => setEnvRef(e.target.value)}
                      placeholder="输入环境 slug"
                      className="px-3 py-1.5 text-[12.5px] rounded-xl border border-[#E2E2DC]"
                    />
                    <Button size="sm" onClick={() => void loadEnvDeployments(envRef)}>
                      查询
                    </Button>
                  </div>
                }
              >
                {deployments.length === 0 ? (
                  <EmptyState title="输入环境标识查看部署历史" description="支持对已成功部署一键回滚，或对 unknown 状态人工对账。" />
                ) : (
                  <div className="space-y-2">
                    {deployments.map((d) => {
                      const st = String(d.state || d.status || "");
                      return (
                        <div
                          key={d.id}
                          className="flex flex-wrap items-center justify-between gap-2 px-3.5 py-2.5 rounded-xl bg-[#FAFAF8] border border-[#EFEFEA]"
                        >
                          <div>
                            <div className="flex items-center gap-2">
                              <span className="font-mono text-[12.5px] font-semibold text-[#111827]">
                                {d.id.slice(0, 10)}
                              </span>
                              <Badge
                                tone={
                                  st === "succeeded"
                                    ? "ok"
                                    : st === "unknown" || st.includes("fail")
                                    ? "error"
                                    : "info"
                                }
                              >
                                {st}
                              </Badge>
                            </div>
                            <div className="text-[11.5px] text-[#6B7280] mt-0.5">
                              Release: {d.release_id?.slice(0, 10) || "-"} · {d.created_at || ""}
                            </div>
                          </div>
                          <div className="flex items-center gap-1.5">
                            {st === "succeeded" && (
                              <Button
                                size="sm"
                                onClick={() =>
                                  void ctx.requestPreviewAndApply({
                                    title: `回滚部署 ${d.id.slice(0, 8)}`,
                                    subtitle: "回退到该环境上一稳定 Release 版本",
                                    endpoint: "/api/hub/deployments/rollback",
                                    body: { deployment_id: d.id, version: d.version },
                                    onApplied: () => {
                                      ctx.notify("回滚任务已入队");
                                      void loadEnvDeployments(envRef);
                                    },
                                  })
                                }
                              >
                                <RotateCcw size={13} />
                                <span>回滚</span>
                              </Button>
                            )}
                            {st === "unknown" && (
                              <Button
                                size="sm"
                                variant="danger"
                                onClick={() =>
                                  void ctx.requestPreviewAndApply({
                                    title: `人工对账收口 ${d.id.slice(0, 8)}`,
                                    subtitle: "将租约过期的 unknown 部署标记为 failed 以解除环境锁定",
                                    endpoint: "/api/hub/deployments/reconcile",
                                    body: { deployment_id: d.id, observed: "failed", version: d.version },
                                    onApplied: () => {
                                      ctx.notify("环境已对账解锁");
                                      void loadEnvDeployments(envRef);
                                    },
                                  })
                                }
                              >
                                <span>人工对账</span>
                              </Button>
                            )}
                          </div>
                        </div>
                      );
                    })}
                  </div>
                )}
              </Card>
            )}
          </div>
        }
      />
    </div>
  );
}
