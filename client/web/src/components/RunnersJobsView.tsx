import { useEffect, useState } from "react";
import { DownloadSimple, FirstAidKit, Play, Rocket, Stop, TerminalWindow } from "@phosphor-icons/react";
import { bridgeApi, mediaUrl } from "../api";
import type { HubJobItem, HubRepoItem, HubRunnerItem, RunnerStatusData } from "../types";
import { CapsuleButton, SelectableCard, StatusPill, stateToTone, translateState } from "./Primitives";

export function RunnersJobsView({
  repos,
  runners,
  localRunner,
  onRefreshRunner,
  onRefreshHub,
  onRequestPreview,
  onNotify,
}: {
  repos: HubRepoItem[];
  runners: HubRunnerItem[];
  localRunner: RunnerStatusData | null;
  onRefreshRunner: () => void;
  onRefreshHub: () => void;
  onRequestPreview: (title: string, subtitle: string, endpoint: string, body: Record<string, unknown>, onDone?: () => void) => void;
  onNotify: (msg: string, tone?: "ok" | "error") => void;
}) {
  const [selectedRepo, setSelectedRepo] = useState("");
  const [jobs, setJobs] = useState<HubJobItem[]>([]);
  const [activeJobId, setActiveJobId] = useState("");
  const [jobDetail, setJobDetail] = useState<{
    job?: HubJobItem;
    logs?: Array<{ sequence: number; stream: string; text: string }>;
  } | null>(null);
  const [downloadedFiles, setDownloadedFiles] = useState<Array<{ rel_path: string; path: string; size: number }>>([]);
  const [runnerMode, setRunnerMode] = useState<"daemon" | "once">("daemon");

  useEffect(() => {
    if (!selectedRepo && repos.length > 0) setSelectedRepo(repos[0].slug);
  }, [repos, selectedRepo]);

  const loadJobs = async (repoSlug: string) => {
    if (!repoSlug) return;
    const res = await bridgeApi.get<{ jobs?: HubJobItem[] }>(`/api/hub/jobs?repo=${encodeURIComponent(repoSlug)}`);
    if (res.ok) {
      const list = res.data.jobs || [];
      setJobs(list);
      if (!activeJobId && list.length > 0) void inspectJob(list[0].id);
    }
  };

  const inspectJob = async (jobId: string) => {
    setActiveJobId(jobId);
    setDownloadedFiles([]);
    const res = await bridgeApi.get<{
      job?: HubJobItem;
      logs?: Array<{ sequence: number; stream: string; text: string }>;
    }>(`/api/hub/job?id=${encodeURIComponent(jobId)}&logs=1`);
    if (res.ok) setJobDetail(res.data);
  };

  useEffect(() => {
    if (selectedRepo) void loadJobs(selectedRepo);
  }, [selectedRepo]);

  const handleToggleRunner = async () => {
    if (runnerMode === "once") {
      const res = await bridgeApi.post<Record<string, unknown>>("/api/runner/once", {});
      onRefreshRunner();
      if (selectedRepo) void loadJobs(selectedRepo);
      if (res.ok) {
        onNotify(res.data.claimed ? `单步执行完成：${translateState(String(res.data.state || ""))}` : "暂无待执行任务", "ok");
      } else {
        onNotify(res.error || "执行失败", "error");
      }
      return;
    }
    const isRunning = Boolean(localRunner?.running);
    const res = await bridgeApi.post(isRunning ? "/api/runner/stop" : "/api/runner/start", {});
    onRefreshRunner();
    if (res.ok) {
      onNotify(isRunning ? "已停止本机常驻轮询" : "已启动本机常驻轮询", "ok");
    } else {
      onNotify(res.error || "操作失败", "error");
    }
  };

  const handleDownloadArtifacts = async () => {
    if (!activeJobId) return;
    const res = await bridgeApi.post<{
      files?: Array<{ rel_path: string; path: string; size: number }>;
    }>("/api/hub/job-download-artifacts", { job_id: activeJobId });
    if (res.ok) {
      const files = res.data.files || [];
      setDownloadedFiles(files);
      onNotify(`已拉取 ${files.length} 个产物文件`, "ok");
    } else {
      onNotify(res.error || "下载产物失败", "error");
    }
  };

  const collageImg = downloadedFiles.find((f) => f.rel_path.toLowerCase().endsWith(".png"));

  return (
    <div className="h-full flex flex-col gap-5 overflow-hidden">
      {/* 上半区：本机执行器控制（整洁双选卡） */}
      <div className="shrink-0 space-y-3 pb-4 border-b border-[#EFF0F4]">
        <div className="flex items-center justify-between gap-4">
          <div>
            <div className="flex items-center gap-2.5">
              <h2 className="text-[16px] font-semibold text-[#111827]">本机执行器</h2>
              <StatusPill
                status={localRunner?.running ? "ok" : localRunner?.config.configured ? "info" : "neutral"}
                label={localRunner?.running ? "轮询运行中" : localRunner?.config.configured ? "已注册待命" : "未注册"}
              />
              <span className="text-[12px] text-[#9CA3AF]">云端在线节点 {runners.length} 个</span>
            </div>
            <p className="text-[12.5px] text-[#6B7280] mt-0.5 font-mono-code">
              {localRunner?.config.configured
                ? `${localRunner.config.name} · ${localRunner.config.platform || "windows-x64"} · 标签 ${JSON.stringify(
                    localRunner.config.labels || {}
                  )}`
                : "请先在「设置 -> 本机执行器」注册节点凭据"}
            </p>
          </div>
          <div className="flex items-center gap-2">
            <CapsuleButton variant="subtle" onClick={onRefreshHub}>
              刷新节点
            </CapsuleButton>
            <CapsuleButton
              variant={localRunner?.running && runnerMode === "daemon" ? "danger" : "primary"}
              disabled={!localRunner?.config.configured}
              onClick={() => void handleToggleRunner()}
            >
              {runnerMode === "once" ? (
                <>
                  <Play size={14} weight="fill" /> 单步探测一次
                </>
              ) : localRunner?.running ? (
                <>
                  <Stop size={14} weight="fill" /> 停止轮询
                </>
              ) : (
                <>
                  <Play size={14} weight="fill" /> 启动常驻轮询
                </>
              )}
            </CapsuleButton>
          </div>
        </div>

        <div className="grid grid-cols-2 gap-3.5 max-w-[760px]">
          <SelectableCard
            selected={runnerMode === "daemon"}
            onClick={() => setRunnerMode("daemon")}
            icon={<TerminalWindow size={18} />}
            title="后台常驻轮询"
            description="持续监听任务队列，命中产线标签后自动隔离执行。"
            badge={`已执行 ${localRunner?.executed ?? 0}`}
          />
          <SelectableCard
            selected={runnerMode === "once"}
            onClick={() => setRunnerMode("once")}
            icon={<Play size={18} />}
            title="单步探测模式"
            description="仅认领并执行当前排队中的一个匹配任务后立即返回。"
          />
        </div>
      </div>

      {/* 下半区：任务列表与实时日志 */}
      <div className="flex-1 flex gap-6 min-h-0 overflow-hidden">
        <div className="w-[340px] shrink-0 flex flex-col border-r border-[#EFF0F4] pr-4 overflow-hidden">
          <div className="flex items-center justify-between gap-2 pb-3">
            <select
              value={selectedRepo}
              onChange={(e) => setSelectedRepo(e.target.value)}
              className="rounded-full border border-[#D7DAE0] bg-white px-3 py-1 text-[12px] outline-none max-w-[140px]"
            >
              {repos.length === 0 ? <option value="">暂无仓库</option> : null}
              {repos.map((r) => (
                <option key={r.id} value={r.slug}>
                  {r.slug}
                </option>
              ))}
            </select>
            <div className="flex items-center gap-1.5">
              <CapsuleButton
                variant="secondary"
                disabled={!selectedRepo}
                onClick={() =>
                  onRequestPreview(
                    `发起远程诊断：${selectedRepo}`,
                    "向目标产线下发诊断流水线并采集最新异常拼图",
                    "/api/hub/remote-diagnose",
                    { repo: selectedRepo },
                    () => {
                      void loadJobs(selectedRepo);
                      onNotify("远程诊断任务已入队", "ok");
                    }
                  )
                }
              >
                <FirstAidKit size={13} /> 诊断
              </CapsuleButton>
              <CapsuleButton
                variant="primary"
                disabled={!selectedRepo}
                onClick={() =>
                  onRequestPreview(
                    `发起构建校验：${selectedRepo}`,
                    "执行结构校验流水线以生成可封版的构建任务",
                    "/api/hub/deploy",
                    { repo: selectedRepo, pipeline: ".hub/pipeline.json" },
                    () => {
                      void loadJobs(selectedRepo);
                      onNotify("构建任务已入队", "ok");
                    }
                  )
                }
              >
                <Rocket size={13} /> 构建
              </CapsuleButton>
            </div>
          </div>

          <div className="flex-1 overflow-y-auto space-y-1">
            {jobs.length === 0 ? (
              <div className="py-10 text-center text-[12.5px] text-[#9CA3AF]">当前仓库暂无任务。</div>
            ) : (
              jobs.map((j) => {
                const active = j.id === activeJobId;
                return (
                  <button
                    key={j.id}
                    type="button"
                    onClick={() => void inspectJob(j.id)}
                    className={`w-full text-left px-3 py-2.5 rounded-[9px] cursor-pointer transition-colors ${
                      active ? "bg-[#EEF4FF]" : "hover:bg-[#F5F6F8]"
                    }`}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="font-mono-code text-[12px] font-medium text-[#111827] truncate">
                        {j.pipeline_path}
                      </span>
                      <StatusPill status={stateToTone(j.state)} label={translateState(j.state)} />
                    </div>
                    <div className="font-mono-code text-[11px] text-[#9CA3AF] mt-1">
                      {j.id.slice(0, 8)} · {translateState(j.kind || "build")} · {j.commit_oid.slice(0, 8)}
                    </div>
                  </button>
                );
              })
            )}
          </div>
        </div>

        {/* 右侧日志与产物 */}
        <div className="flex-1 flex flex-col min-w-0 overflow-hidden">
          <div className="flex items-center justify-between pb-3 border-b border-[#F1F2F5]">
            <div className="flex items-center gap-2">
              <span className="text-[13.5px] font-semibold text-[#111827]">执行日志与产线产物</span>
              {jobDetail?.job ? (
                <StatusPill status={stateToTone(jobDetail.job.state)} label={translateState(jobDetail.job.state)} />
              ) : null}
            </div>
            {activeJobId ? (
              <div className="flex items-center gap-2">
                <CapsuleButton variant="subtle" onClick={() => void inspectJob(activeJobId)}>
                  刷新
                </CapsuleButton>
                <CapsuleButton variant="secondary" onClick={() => void handleDownloadArtifacts()}>
                  <DownloadSimple size={14} /> 拉取产物
                </CapsuleButton>
              </div>
            ) : null}
          </div>

          <div className="flex-1 overflow-y-auto pt-3 space-y-3">
            {collageImg ? (
              <div className="rounded-[12px] border border-[#E7E9EE] bg-[#F8F9FB] p-3">
                <div className="text-[12px] font-medium text-[#111827] mb-2">远端异常拼图：{collageImg.rel_path}</div>
                <img
                  src={mediaUrl(collageImg.path)}
                  alt="远端诊断拼图"
                  className="max-h-[240px] rounded-[8px] mx-auto object-contain"
                />
              </div>
            ) : null}

            {(jobDetail?.logs || []).length > 0 ? (
              <pre className="font-mono-code text-[11.5px] leading-relaxed text-[#374151] whitespace-pre-wrap break-all selectable-text bg-[#FAFBFD] border border-[#EFF0F4] rounded-[10px] p-4">
                {(jobDetail?.logs || []).map((l) => l.text).join("")}
              </pre>
            ) : (
              <div className="py-12 text-center text-[12.5px] text-[#9CA3AF]">
                {activeJobId ? "该任务暂无日志输出" : "从左侧选择一条任务查看执行日志与远端诊断图片。"}
              </div>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
