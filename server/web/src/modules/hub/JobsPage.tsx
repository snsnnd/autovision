import { useCallback, useEffect, useMemo, useState } from "react";
import { Activity, Ban, ChevronDown, ChevronRight, FileBox, Play, RefreshCw, Search, Stethoscope } from "lucide-react";
import { apiGet } from "../../core/api";
import type { ServerShellContext } from "../../core/moduleRegistry";
import { parseJobDetail } from "../../core/parsers";
import { Badge, Button, Card, CopyButton, EmptyState, ErrorAlert, SplitPane } from "../../components/ui";

interface RepoItem {
  id: string;
  name?: string;
  slug?: string;
}

interface JobItem {
  id: string;
  kind?: string;
  state?: string;
  status?: string;
  commit_oid?: string;
  created_at?: string;
}

export function JobsPage({ ctx }: { ctx: ServerShellContext }) {
  const [repos, setRepos] = useState<RepoItem[]>([]);
  const [selectedRepo, setSelectedRepo] = useState("");
  const [jobs, setJobs] = useState<JobItem[]>([]);
  const [selectedJobId, setSelectedJobId] = useState("");
  const [jobDetail, setJobDetail] = useState<Record<string, unknown> | null>(null);
  const [logFilter, setLogFilter] = useState("");
  const [showRawJson, setShowRawJson] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  const loadRepos = useCallback(async () => {
    const res = await apiGet<{ repositories?: RepoItem[] }>(`/api/hub/repos${ctx.selectedProject ? `?project_hub=${encodeURIComponent(ctx.selectedProject)}` : ""}`);
    if (res.ok) {
      const list = res.data.repositories || [];
      setRepos(list);
      if (list.length > 0 && !selectedRepo) {
        setSelectedRepo(String(list[0].slug || list[0].name || list[0].id));
      }
    }
  }, [selectedRepo, ctx.selectedProject]);

  const loadJobs = useCallback(
    async (repo: string) => {
      if (!repo) return;
      setLoading(true);
      setErr(null);
      try {
        const res = await apiGet<{ jobs?: JobItem[] }>(`/api/hub/jobs?repo=${encodeURIComponent(repo)}${ctx.selectedProject ? `&project_hub=${encodeURIComponent(ctx.selectedProject)}` : ""}`);
        if (res.ok) {
          const list = res.data.jobs || [];
          setJobs(list);
          if (list.length > 0 && !selectedJobId) {
            setSelectedJobId(list[0].id);
          }
        } else {
          setErr(res.error || "获取任务列表失败");
        }
      } finally {
        setLoading(false);
      }
    },
    [selectedJobId]
  );

  const loadJobDetail = useCallback(async (jobId: string) => {
    if (!jobId) return;
    const res = await apiGet<Record<string, unknown>>(`/api/hub/job?id=${encodeURIComponent(jobId)}&logs=1`);
    if (res.ok) {
      setJobDetail(res.data);
    }
  }, []);

  useEffect(() => {
    void loadRepos();
  }, [loadRepos]);

  useEffect(() => {
    if (selectedRepo) void loadJobs(selectedRepo);
  }, [selectedRepo, loadJobs]);

  useEffect(() => {
    if (selectedJobId) void loadJobDetail(selectedJobId);
  }, [selectedJobId, loadJobDetail]);

  const parsed = useMemo(() => (jobDetail ? parseJobDetail(jobDetail) : null), [jobDetail]);

  const filteredLogs = useMemo(() => {
    if (!parsed) return [];
    const q = logFilter.trim().toLowerCase();
    if (!q) return parsed.logs;
    return parsed.logs.filter((l) => l.text.toLowerCase().includes(q) || (l.ts && l.ts.includes(q)));
  }, [parsed, logFilter]);

  return (
    <div className="h-full flex flex-col gap-3 min-h-0">
      <div className="flex flex-wrap items-center justify-between gap-2 shrink-0">
        <div>
          <h1 className="text-[16px] font-semibold text-[#111827]">远端任务与现场诊断</h1>
          <p className="text-[12px] text-[#6B7280]">
            结构化解析 Build / Deploy / Diagnose 步骤日志与制品清单，支持派发远端诊断
          </p>
        </div>
        <div className="flex items-center gap-2">
          <select
            value={selectedRepo}
            onChange={(e) => {
              setSelectedRepo(e.target.value);
              setSelectedJobId("");
              setJobDetail(null);
            }}
            className="px-3 py-1.5 text-[12.5px] rounded-xl border border-[#E2E2DC] bg-white"
          >
            {repos.map((r) => (
              <option key={r.id} value={String(r.slug || r.name || r.id)}>
                {r.name || r.slug}
              </option>
            ))}
          </select>
          <Button
            size="sm"
            disabled={!selectedRepo}
            onClick={() =>
              void ctx.requestPreviewAndApply({
                title: `触发远端现场诊断 (${selectedRepo})`,
                subtitle: "执行 .hub/pipelines/diagnose.json 采集现场健康与 NG 拼图摘要",
                endpoint: "/api/hub/jobs/remote-diagnose",
                body: { repo: selectedRepo },
                onApplied: () => {
                  ctx.notify("远端诊断任务已入队");
                  void loadJobs(selectedRepo);
                },
              })
            }
          >
            <Stethoscope size={13} />
            <span>远端诊断</span>
          </Button>
          <Button
            size="sm"
            variant="primary"
            disabled={!selectedRepo}
            onClick={() =>
              void ctx.requestPreviewAndApply({
                title: `触发远端部署 Job (${selectedRepo})`,
                subtitle: "执行 .hub/pipelines/deploy.json",
                endpoint: "/api/hub/jobs/deploy",
                body: { repo: selectedRepo },
                onApplied: () => {
                  ctx.notify("远端部署 Job 已入队");
                  void loadJobs(selectedRepo);
                },
              })
            }
          >
            <Play size={13} />
            <span>触发部署 Job</span>
          </Button>
          <Button size="sm" onClick={() => void loadJobs(selectedRepo)} disabled={loading}>
            <RefreshCw size={13} className={loading ? "animate-spin" : ""} />
          </Button>
        </div>
      </div>

      <ErrorAlert message={err} />

      <SplitPane
        left={
          <>
            <div className="px-3.5 py-2.5 border-b border-[#EFEFEA] text-[12px] font-semibold text-[#4B5563]">
              任务队列 ({jobs.length})
            </div>
            <div className="flex-1 overflow-y-auto p-2 space-y-1">
              {jobs.length === 0 ? (
                <div className="p-4 text-center text-[12px] text-[#6B7280]">当前仓库暂无任务记录</div>
              ) : (
                jobs.map((j) => {
                  const st = String(j.state || j.status || "queued");
                  const active = selectedJobId === j.id;
                  return (
                    <button
                      key={j.id}
                      type="button"
                      onClick={() => setSelectedJobId(j.id)}
                      className={`w-full text-left px-3 py-2.5 rounded-xl border transition-all cursor-pointer ${
                        active ? "bg-white border-[#D6D6D0] shadow-xs" : "border-transparent hover:bg-[#EFEFEA]"
                      }`}
                    >
                      <div className="flex items-center justify-between gap-2">
                        <span className="font-mono text-[12px] font-medium text-[#111827] truncate">
                          {j.id.slice(0, 12)}
                        </span>
                        <Badge
                          tone={
                            st === "succeeded"
                              ? "ok"
                              : st === "failed" || st === "canceled"
                              ? "error"
                              : st === "running"
                              ? "info"
                              : "neutral"
                          }
                        >
                          {st}
                        </Badge>
                      </div>
                      <div className="mt-1 text-[11px] text-[#6B7280] flex items-center gap-2">
                        <span>{j.kind || "build"}</span>
                        <span>· {j.commit_oid?.slice(0, 8) || "-"}</span>
                      </div>
                    </button>
                  );
                })
              )}
            </div>
          </>
        }
        right={
          parsed ? (
            <div className="space-y-3">
              {/* Structured Summary Card */}
              <Card
                title={`任务 ${parsed.id}`}
                subtitle={`类型: ${parsed.kind} · Commit: ${parsed.commitOid?.slice(0, 10) || "-"}`}
                actions={
                  <>
                    <Badge
                      tone={
                        parsed.state === "succeeded"
                          ? "ok"
                          : parsed.state === "failed" || parsed.state === "canceled"
                          ? "error"
                          : parsed.state === "running"
                          ? "info"
                          : "neutral"
                      }
                    >
                      {parsed.state}
                    </Badge>
                    <Button size="sm" onClick={() => void loadJobDetail(selectedJobId)}>
                      <Activity size={13} />
                      <span>刷新</span>
                    </Button>
                    {(parsed.state === "queued" || parsed.state === "running") && (
                      <Button
                        size="sm"
                        variant="danger"
                        onClick={() =>
                          void ctx.requestPreviewAndApply({
                            title: `取消 Job ${selectedJobId.slice(0, 8)}`,
                            subtitle: "Runner 心跳捕获后将终止正在执行的步骤进程树",
                            endpoint: "/api/hub/jobs/cancel",
                            body: { job_id: selectedJobId },
                            onApplied: () => {
                              ctx.notify("已请求取消任务");
                              void loadJobDetail(selectedJobId);
                            },
                          })
                        }
                      >
                        <Ban size={13} />
                        <span>取消</span>
                      </Button>
                    )}
                  </>
                }
              >
                <div className="grid grid-cols-2 md:grid-cols-4 gap-2.5 text-[12px]">
                  <div className="p-2.5 rounded-xl bg-[#FAFAF8] border border-[#EFEFEA]">
                    <div className="text-[#6B7280] text-[11px]">任务类型</div>
                    <div className="font-medium text-[#111827] mt-0.5">{parsed.kind}</div>
                  </div>
                  <div className="p-2.5 rounded-xl bg-[#FAFAF8] border border-[#EFEFEA]">
                    <div className="text-[#6B7280] text-[11px]">锁定 Commit</div>
                    <div className="font-mono text-[#111827] mt-0.5 truncate">{parsed.commitOid || "-"}</div>
                  </div>
                  <div className="p-2.5 rounded-xl bg-[#FAFAF8] border border-[#EFEFEA]">
                    <div className="text-[#6B7280] text-[11px]">日志行数</div>
                    <div className="font-medium text-[#111827] mt-0.5">{parsed.logs.length} 行</div>
                  </div>
                  <div className="p-2.5 rounded-xl bg-[#FAFAF8] border border-[#EFEFEA]">
                    <div className="text-[#6B7280] text-[11px]">产出制品</div>
                    <div className="font-medium text-[#111827] mt-0.5">{parsed.artifacts.length} 个</div>
                  </div>
                </div>
                {parsed.errorMsg && (
                  <div className="mt-3">
                    <ErrorAlert message={parsed.errorMsg} />
                  </div>
                )}
              </Card>

              {/* Structured Step Logs */}
              <Card
                title="执行步骤日志"
                actions={
                  <div className="flex items-center gap-2">
                    <div className="relative">
                      <Search size={12} className="absolute left-2.5 top-1/2 -translate-y-1/2 text-[#9CA3AF]" />
                      <input
                        value={logFilter}
                        onChange={(e) => setLogFilter(e.target.value)}
                        placeholder="过滤日志..."
                        className="pl-7 pr-2.5 py-1 text-[12px] rounded-xl border border-[#E2E2DC] bg-white w-36"
                      />
                    </div>
                    <CopyButton
                      text={parsed.logs.map((l) => (l.ts ? `[${l.ts}] ${l.text}` : l.text)).join("\n")}
                      label="复制日志"
                    />
                  </div>
                }
              >
                {filteredLogs.length === 0 ? (
                  <div className="text-[12px] text-[#6B7280] py-4 text-center">暂无匹配的日志输出</div>
                ) : (
                  <div className="rounded-xl border border-[#E6E6E1] bg-[#FAFAF8] divide-y divide-[#EFEFEA] max-h-[280px] overflow-y-auto font-mono text-[12px]">
                    {filteredLogs.map((l) => (
                      <div key={l.index} className="px-3 py-1.5 flex items-start gap-2.5 hover:bg-white">
                        <span className="text-[#9CA3AF] select-none w-6 text-right shrink-0">{l.index}</span>
                        {l.ts && <span className="text-[#6B7280] shrink-0">{l.ts}</span>}
                        <span
                          className={`break-all ${
                            l.level === "error"
                              ? "text-[#B91C1C] font-medium"
                              : l.level === "ok"
                              ? "text-[#047857]"
                              : l.level === "warn"
                              ? "text-[#B45309]"
                              : "text-[#1F2937]"
                          }`}
                        >
                          {l.text}
                        </span>
                      </div>
                    ))}
                  </div>
                )}
              </Card>

              {/* Artifacts Table */}
              {parsed.artifacts.length > 0 && (
                <Card title="构建与诊断制品 (Artifacts)">
                  <div className="space-y-2">
                    {parsed.artifacts.map((a) => (
                      <div
                        key={a.path}
                        className="flex flex-wrap items-center justify-between gap-2 px-3 py-2 rounded-xl bg-[#FAFAF8] border border-[#EFEFEA]"
                      >
                        <div className="flex items-center gap-2 min-w-0">
                          <FileBox size={15} className="text-[#4B5563] shrink-0" />
                          <span className="font-mono text-[12.5px] text-[#111827] truncate">{a.path}</span>
                          <Badge>{a.sizeLabel}</Badge>
                        </div>
                        {a.sha256 && (
                          <div className="flex items-center gap-2">
                            <span className="font-mono text-[11px] text-[#6B7280]">
                              SHA256: {a.sha256.slice(0, 12)}...
                            </span>
                            <CopyButton text={a.sha256} label="复制哈希" />
                          </div>
                        )}
                      </div>
                    ))}
                  </div>
                </Card>
              )}

              {/* Collapsible Raw JSON */}
              <div className="px-1">
                <button
                  type="button"
                  onClick={() => setShowRawJson((v) => !v)}
                  className="inline-flex items-center gap-1 text-[11.5px] text-[#6B7280] hover:text-[#111827] cursor-pointer"
                >
                  {showRawJson ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
                  <span>查看原始报文 JSON</span>
                </button>
                {showRawJson && (
                  <pre className="mt-2 p-3 rounded-xl bg-[#FAFAF8] border border-[#E6E6E1] text-[11.5px] font-mono text-[#374151] overflow-x-auto max-h-60">
                    {JSON.stringify(jobDetail, null, 2)}
                  </pre>
                )}
              </div>
            </div>
          ) : (
            <EmptyState title="选择左侧 Job 查看结构化日志与制品" description="支持日志关键字过滤、制品哈希复制及触发远端现场诊断。" />
          )
        }
      />
    </div>
  );
}
