import { useEffect, useState } from "react";
import { ArrowCounterClockwise, CloudArrowDown, MagnifyingGlass, Plus, RocketLaunch, Tag } from "@phosphor-icons/react";
import { bridgeApi } from "../api";
import type {
  HubDeploymentItem,
  HubEnvironmentItem,
  HubJobItem,
  HubReleaseItem,
  HubRepoItem,
  HubSearchHit,
} from "../types";
import { CapsuleButton, SegmentedPill, StatusPill, stateToTone, translateState } from "./Primitives";

export function HubWorkspaceView({
  repos,
  envs,
  onRefreshHub,
  onRequestPreview,
  onNotify,
}: {
  repos: HubRepoItem[];
  envs: HubEnvironmentItem[];
  onRefreshHub: () => void;
  onRequestPreview: (title: string, subtitle: string, endpoint: string, body: Record<string, unknown>, onDone?: () => void) => void;
  onNotify: (msg: string, tone?: "ok" | "error") => void;
}) {
  const [subTab, setSubTab] = useState<"knowledge" | "release">("knowledge");
  const [selectedRepo, setSelectedRepo] = useState("");
  const [selectedEnv, setSelectedEnv] = useState("");

  // 知识检索与文档
  const [query, setQuery] = useState("");
  const [hits, setHits] = useState<HubSearchHit[] | null>(null);
  const [searching, setSearching] = useState(false);
  const [treeItems, setTreeItems] = useState<Array<{ path: string }>>([]);
  const [activeDoc, setActiveDoc] = useState("");
  const [docContent, setDocContent] = useState("");

  // 版本与部署
  const [releases, setReleases] = useState<HubReleaseItem[]>([]);
  const [jobs, setJobs] = useState<HubJobItem[]>([]);
  const [deployments, setDeployments] = useState<HubDeploymentItem[]>([]);
  const [versionLabel, setVersionLabel] = useState("v1.0.0");
  const [buildJobId, setBuildJobId] = useState("");
  const [showNewEnv, setShowNewEnv] = useState(false);
  const [envSlug, setEnvSlug] = useState("line-17-prod");
  const [envName, setEnvName] = useState("产线 17 生产环境");
  const [envPlatform, setEnvPlatform] = useState("windows-x64");
  const [envLabels, setEnvLabels] = useState("line=line-17");

  useEffect(() => {
    if (!selectedRepo && repos.length > 0) setSelectedRepo(repos[0].slug);
  }, [repos, selectedRepo]);

  useEffect(() => {
    if (!selectedEnv && envs.length > 0) setSelectedEnv(envs[0].slug);
  }, [envs, selectedEnv]);

  const loadRepoData = async (slug: string) => {
    if (!slug) return;
    if (subTab === "knowledge") {
      const tRes = await bridgeApi.get<{ items?: Array<{ path: string }> }>(
        `/api/hub/knowledge/tree?repo=${encodeURIComponent(slug)}`
      );
      if (tRes.ok) {
        const items = tRes.data.items || [];
        setTreeItems(items);
        if (items.length > 0) {
          void loadDoc(slug, items[0].path);
        } else {
          setActiveDoc("");
          setDocContent("");
        }
      }
    } else {
      const [rRes, jRes] = await Promise.all([
        bridgeApi.get<{ releases?: HubReleaseItem[] }>(`/api/hub/releases?repo=${encodeURIComponent(slug)}`),
        bridgeApi.get<{ jobs?: HubJobItem[] }>(`/api/hub/jobs?repo=${encodeURIComponent(slug)}`),
      ]);
      if (rRes.ok) setReleases(rRes.data.releases || []);
      if (jRes.ok) {
        const list = jRes.data.jobs || [];
        setJobs(list);
        const okBuild = list.find((j) => j.state === "succeeded" && (j.kind || "build") === "build");
        if (okBuild && !buildJobId) setBuildJobId(okBuild.id);
      }
    }
  };

  const loadDoc = async (slug: string, docPath: string) => {
    setActiveDoc(docPath);
    const pRes = await bridgeApi.get<{ content?: string }>(
      `/api/hub/knowledge/page?repo=${encodeURIComponent(slug)}&path=${encodeURIComponent(docPath)}`
    );
    setDocContent(pRes.ok ? String(pRes.data.content || "") : `读取失败: ${pRes.error}`);
  };

  const loadDeployments = async (envSlugVal: string) => {
    if (!envSlugVal) return;
    const dRes = await bridgeApi.get<{ deployments?: HubDeploymentItem[] }>(
      `/api/hub/deployments?env=${encodeURIComponent(envSlugVal)}`
    );
    if (dRes.ok) setDeployments(dRes.data.deployments || []);
  };

  useEffect(() => {
    if (selectedRepo) void loadRepoData(selectedRepo);
  }, [selectedRepo, subTab]);

  useEffect(() => {
    if (subTab === "release" && selectedEnv) void loadDeployments(selectedEnv);
  }, [selectedEnv, subTab]);

  const handleSearch = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!query.trim()) return;
    setSearching(true);
    try {
      const res = await bridgeApi.get<{ hits?: HubSearchHit[] }>(`/api/hub/search?q=${encodeURIComponent(query.trim())}`);
      if (res.ok) setHits(res.data.hits || []);
      else onNotify(res.error || "检索失败", "error");
    } finally {
      setSearching(false);
    }
  };

  const activeEnvObj = envs.find((e) => e.slug === selectedEnv);
  const succeededBuilds = jobs.filter((j) => j.state === "succeeded" && (j.kind || "build") === "build");

  return (
    <div className="h-full flex flex-col gap-4 overflow-hidden">
      {/* 顶部栏：切换知识库与版本发布 */}
      <div className="flex flex-wrap items-center justify-between gap-3 pb-2 border-b border-[#EFF0F4] shrink-0">
        <div className="flex items-center gap-3">
          <SegmentedPill
            layoutId="hub-subtab-pill"
            value={subTab}
            onChange={setSubTab}
            options={[
              { value: "knowledge", label: "知识检索与文档" },
              { value: "release", label: "版本发布与回滚" },
            ]}
          />
          <select
            value={selectedRepo}
            onChange={(e) => setSelectedRepo(e.target.value)}
            className="rounded-full border border-[#D7DAE0] bg-white px-3.5 py-1 text-[12.5px] text-[#111827] outline-none"
          >
            {repos.length === 0 ? <option value="">暂无仓库</option> : null}
            {repos.map((r) => (
              <option key={r.id} value={r.slug}>
                仓库：{r.slug}
              </option>
            ))}
          </select>
        </div>

        <div className="flex items-center gap-2">
          {subTab === "knowledge" ? (
            <CapsuleButton
              variant="secondary"
              disabled={!selectedRepo}
              onClick={() =>
                onRequestPreview(
                  `拉取工程快照：${selectedRepo}`,
                  "下载工程文件、校验哈希并自动补齐缺失的扩展插件",
                  "/api/hub/pull",
                  { repo: selectedRepo, with_deps: true },
                  () => onNotify(`已拉取「${selectedRepo}」到本地目录`, "ok")
                )
              }
            >
              <CloudArrowDown size={14} /> 拉取到本地
            </CapsuleButton>
          ) : (
            <CapsuleButton variant="secondary" onClick={() => setShowNewEnv((v) => !v)}>
              <Plus size={14} /> 新建环境
            </CapsuleButton>
          )}
          <CapsuleButton
            variant="subtle"
            onClick={() => {
              onRefreshHub();
              if (selectedRepo) void loadRepoData(selectedRepo);
              if (selectedEnv) void loadDeployments(selectedEnv);
            }}
          >
            刷新
          </CapsuleButton>
        </div>
      </div>

      {subTab === "knowledge" ? (
        <div className="flex-1 flex flex-col gap-3 min-h-0 overflow-hidden">
          <form onSubmit={(e) => void handleSearch(e)} className="flex items-center gap-2.5 shrink-0">
            <div className="flex-1 flex items-center gap-2 rounded-full border border-[#D7DAE0] bg-[#FAFBFD] px-3.5 py-1.5">
              <MagnifyingGlass size={15} className="text-[#6B7280] shrink-0" />
              <input
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                placeholder="搜索全部仓库的工艺说明、参数笔记与异常排查文档..."
                className="flex-1 bg-transparent text-[13px] outline-none"
              />
            </div>
            <CapsuleButton type="submit" variant="primary" disabled={searching || !query.trim()}>
              {searching ? "检索中..." : "全局搜索"}
            </CapsuleButton>
          </form>

          {hits !== null ? (
            <div className="rounded-[12px] border border-[#E7E9EE] bg-[#FAFBFD] px-4 py-3 max-h-[150px] overflow-y-auto shrink-0">
              <div className="flex items-center justify-between mb-1.5">
                <span className="text-[12px] font-medium text-[#111827]">检索结果（{hits.length} 条）</span>
                <button
                  type="button"
                  onClick={() => setHits(null)}
                  className="text-[12px] text-[#6B7280] hover:text-[#111827] cursor-pointer"
                >
                  关闭
                </button>
              </div>
              {hits.length === 0 ? (
                <div className="text-[12px] text-[#9CA3AF]">未检索到相关知识内容。</div>
              ) : (
                <div className="space-y-1">
                  {hits.map((h, idx) => (
                    <button
                      key={`${h.path}-${idx}`}
                      type="button"
                      onClick={() => {
                        const slug = h.repository_slug || selectedRepo;
                        if (h.repository_slug) setSelectedRepo(h.repository_slug);
                        void loadDoc(slug, h.path);
                      }}
                      className="w-full text-left px-2.5 py-1.5 rounded-[8px] hover:bg-white text-[12px] cursor-pointer flex items-center gap-2"
                    >
                      <span className="text-[#2563EB] font-medium">{h.repository_slug || selectedRepo}</span>
                      <span className="font-mono-code text-[#6B7280]">{h.path}</span>
                    </button>
                  ))}
                </div>
              )}
            </div>
          ) : null}

          <div className="flex-1 flex gap-5 min-h-0 overflow-hidden">
            <div className="w-[210px] shrink-0 border-r border-[#EFF0F4] pr-3 overflow-y-auto space-y-1">
              <div className="text-[12px] font-medium text-[#9CA3AF] px-2 pb-1">知识文档</div>
              {treeItems.length === 0 ? (
                <div className="px-2 py-4 text-[12px] text-[#9CA3AF]">当前仓库暂无文档</div>
              ) : (
                treeItems.map((it) => (
                  <button
                    key={it.path}
                    type="button"
                    onClick={() => void loadDoc(selectedRepo, it.path)}
                    className={`w-full text-left px-2.5 py-1.5 rounded-[8px] text-[12.5px] truncate cursor-pointer ${
                      it.path === activeDoc ? "bg-[#EEF4FF] text-[#1E3A8A] font-medium" : "text-[#4B5563] hover:bg-[#F5F6F8]"
                    }`}
                  >
                    {it.path.replace(".hub/knowledge/", "")}
                  </button>
                ))
              )}
            </div>
            <div className="flex-1 overflow-y-auto pr-2">
              {docContent ? (
                <pre className="whitespace-pre-wrap text-[13px] leading-relaxed text-[#1F2937] font-sans selectable-text max-w-[740px]">
                  {docContent}
                </pre>
              ) : (
                <div className="py-12 text-center text-[13px] text-[#9CA3AF]">选择左侧文档阅读工程知识说明。</div>
              )}
            </div>
          </div>
        </div>
      ) : (
        <div className="flex-1 overflow-y-auto pr-1 space-y-5">
          {showNewEnv ? (
            <div className="rounded-[12px] border border-[#E7E9EE] bg-[#FAFBFD] p-4 space-y-3">
              <div className="text-[13px] font-semibold text-[#111827]">新建部署环境</div>
              <div className="grid grid-cols-4 gap-2.5">
                <input
                  value={envSlug}
                  onChange={(e) => setEnvSlug(e.target.value)}
                  placeholder="环境标识"
                  className="rounded-[8px] border border-[#D7DAE0] bg-white px-2.5 py-1.5 text-[12.5px]"
                />
                <input
                  value={envName}
                  onChange={(e) => setEnvName(e.target.value)}
                  placeholder="环境名称"
                  className="rounded-[8px] border border-[#D7DAE0] bg-white px-2.5 py-1.5 text-[12.5px]"
                />
                <input
                  value={envPlatform}
                  onChange={(e) => setEnvPlatform(e.target.value)}
                  placeholder="运行平台"
                  className="rounded-[8px] border border-[#D7DAE0] bg-white px-2.5 py-1.5 text-[12.5px] font-mono-code"
                />
                <input
                  value={envLabels}
                  onChange={(e) => setEnvLabels(e.target.value)}
                  placeholder="产线标签 line=..."
                  className="rounded-[8px] border border-[#D7DAE0] bg-white px-2.5 py-1.5 text-[12.5px] font-mono-code"
                />
              </div>
              <div className="flex justify-end">
                <CapsuleButton
                  variant="primary"
                  onClick={() =>
                    onRequestPreview(
                      `创建部署环境：${envSlug}`,
                      "环境将限定匹配指定平台与产线标签的 Runner 节点",
                      "/api/hub/env-create",
                      {
                        slug: envSlug.trim(),
                        name: envName.trim(),
                        platform: envPlatform.trim(),
                        labels: envLabels.split(",").map((x) => x.trim()).filter(Boolean),
                      },
                      () => {
                        setShowNewEnv(false);
                        onRefreshHub();
                        setSelectedEnv(envSlug.trim());
                        onNotify(`环境「${envSlug}」已创建`, "ok");
                      }
                    )
                  }
                >
                  预览创建
                </CapsuleButton>
              </div>
            </div>
          ) : null}

          {/* 环境状态条 */}
          <div className="flex flex-wrap items-center justify-between gap-3 py-2 border-b border-[#F1F2F5]">
            <div className="flex items-center gap-3">
              <span className="text-[13px] font-medium text-[#111827]">目标环境</span>
              <select
                value={selectedEnv}
                onChange={(e) => setSelectedEnv(e.target.value)}
                className="rounded-[8px] border border-[#D7DAE0] bg-white px-2.5 py-1 text-[12.5px] outline-none"
              >
                {envs.length === 0 ? <option value="">暂无环境</option> : null}
                {envs.map((ev) => (
                  <option key={ev.id} value={ev.slug}>
                    {ev.name} ({ev.slug})
                  </option>
                ))}
              </select>
              {activeEnvObj ? <StatusPill status={stateToTone(activeEnvObj.state)} label={translateState(activeEnvObj.state)} /> : null}
            </div>
            {activeEnvObj ? (
              <span className="font-mono-code text-[12px] text-[#6B7280]">
                当前版本：{activeEnvObj.current_release_id ? activeEnvObj.current_release_id.slice(0, 10) : "未部署"} · 上一版：
                {activeEnvObj.previous_release_id ? activeEnvObj.previous_release_id.slice(0, 10) : "-"}
              </span>
            ) : null}
          </div>

          {/* 精简两栏：不可变版本 | 部署与回滚 */}
          <div className="grid grid-cols-2 gap-6">
            <div className="space-y-3">
              <div className="text-[13.5px] font-semibold text-[#111827]">不可变版本快照</div>
              <div className="flex items-center gap-2">
                <select
                  value={buildJobId}
                  onChange={(e) => setBuildJobId(e.target.value)}
                  className="flex-1 rounded-[8px] border border-[#D7DAE0] bg-white px-2.5 py-1.5 text-[12px] font-mono-code"
                >
                  <option value="">选择已完成构建任务...</option>
                  {succeededBuilds.map((j) => (
                    <option key={j.id} value={j.id}>
                      {j.id.slice(0, 8)} · {j.commit_oid.slice(0, 8)}
                    </option>
                  ))}
                </select>
                <input
                  value={versionLabel}
                  onChange={(e) => setVersionLabel(e.target.value)}
                  placeholder="v1.0.0"
                  className="w-[82px] rounded-[8px] border border-[#D7DAE0] bg-white px-2.5 py-1.5 text-[12.5px]"
                />
                <CapsuleButton
                  variant="primary"
                  disabled={!selectedRepo || !buildJobId}
                  onClick={() =>
                    onRequestPreview(
                      `封版发布 ${versionLabel}`,
                      `固化构建任务 ${buildJobId.slice(0, 8)} 的制品哈希`,
                      "/api/hub/release-publish",
                      { repo: selectedRepo, build_job_id: buildJobId, version_label: versionLabel.trim() },
                      () => {
                        void loadRepoData(selectedRepo);
                        onNotify(`版本 ${versionLabel} 已发布`, "ok");
                      }
                    )
                  }
                >
                  <Tag size={13} /> 封版
                </CapsuleButton>
              </div>

              <div className="border-t border-[#F1F2F5] divide-y divide-[#F5F6F8]">
                {releases.length === 0 ? (
                  <div className="py-6 text-[12.5px] text-[#9CA3AF]">当前仓库暂无发布版本。</div>
                ) : (
                  releases.map((rel) => {
                    const isLive = activeEnvObj?.current_release_id === rel.id;
                    return (
                      <div key={rel.id} className="py-3 flex items-center justify-between gap-2">
                        <div className="min-w-0">
                          <div className="flex items-center gap-2">
                            <span className="text-[13.5px] font-semibold text-[#111827]">{rel.version_label}</span>
                            {isLive ? <StatusPill status="info" label="当前线上" /> : null}
                          </div>
                          <div className="font-mono-code text-[11.5px] text-[#9CA3AF] mt-0.5">
                            {rel.commit_oid.slice(0, 8)} · {(rel.artifacts || []).length} 个制品
                          </div>
                        </div>
                        <CapsuleButton
                          variant="secondary"
                          disabled={!selectedEnv}
                          onClick={() =>
                            onRequestPreview(
                              `部署 ${rel.version_label} 至 ${selectedEnv}`,
                              "将下发部署清单并在完成后执行严格健康检查",
                              "/api/hub/release-deploy",
                              { env: selectedEnv, release_id: rel.id },
                              () => {
                                void loadDeployments(selectedEnv);
                                onRefreshHub();
                                onNotify(`已下发部署任务至 ${selectedEnv}`, "ok");
                              }
                            )
                          }
                        >
                          <RocketLaunch size={13} /> 部署
                        </CapsuleButton>
                      </div>
                    );
                  })
                )}
              </div>
            </div>

            <div className="space-y-3">
              <div className="text-[13.5px] font-semibold text-[#111827]">部署记录与安全回滚</div>
              <div className="border-t border-[#F1F2F5] divide-y divide-[#F5F6F8]">
                {deployments.length === 0 ? (
                  <div className="py-6 text-[12.5px] text-[#9CA3AF]">当前环境暂无部署记录。</div>
                ) : (
                  deployments.map((dep) => (
                    <div key={dep.id} className="py-3 flex items-center justify-between gap-2">
                      <div className="min-w-0">
                        <div className="flex items-center gap-2">
                          <StatusPill status={stateToTone(dep.state)} label={translateState(dep.state)} />
                          <span className="text-[12.5px] font-medium text-[#111827]">
                            {translateState(dep.action)}
                          </span>
                          <span className="font-mono-code text-[11.5px] text-[#9CA3AF]">{dep.id.slice(0, 8)}</span>
                        </div>
                        <div className="font-mono-code text-[11.5px] text-[#6B7280] mt-0.5">
                          版本：{dep.release_id.slice(0, 10)} {dep.error_code ? `· ${translateState(dep.error_code)}` : ""}
                        </div>
                      </div>
                      {dep.state === "succeeded" ? (
                        <CapsuleButton
                          variant="secondary"
                          onClick={() =>
                            onRequestPreview(
                              `安全回滚部署 ${dep.id.slice(0, 8)}`,
                              "将恢复环境指针到上一个稳定版本",
                              "/api/hub/deployment-rollback",
                              { deployment_id: dep.id },
                              () => {
                                void loadDeployments(selectedEnv);
                                onRefreshHub();
                                onNotify("回滚任务已下发", "ok");
                              }
                            )
                          }
                        >
                          <ArrowCounterClockwise size={13} /> 回滚
                        </CapsuleButton>
                      ) : dep.state === "unknown" ? (
                        <CapsuleButton
                          variant="danger"
                          onClick={() =>
                            onRequestPreview(
                              `人工对账未知部署 ${dep.id.slice(0, 8)}`,
                              "确认现场实况后将状态收口为失败并解除锁定",
                              "/api/hub/deployment-reconcile",
                              { deployment_id: dep.id, observed: "failed" },
                              () => {
                                void loadDeployments(selectedEnv);
                                onRefreshHub();
                              }
                            )
                          }
                        >
                          人工对账
                        </CapsuleButton>
                      ) : null}
                    </div>
                  ))
                )}
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
