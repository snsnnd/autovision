import { useCallback, useEffect, useMemo, useState } from "react";
import { AlertTriangle, ArrowRight, FolderGit2, RefreshCw, Rocket, Server } from "lucide-react";
import { apiGet } from "../../core/api";
import type { ServerShellContext } from "../../core/moduleRegistry";
import { Badge, Button, Card, EmptyState } from "../../components/ui";

interface SummaryData {
  repositories?: Array<{ id: string; slug?: string; name?: string; default_branch?: string }>;
  environments?: Array<{
    id: string;
    slug?: string;
    name?: string;
    state?: string;
    status?: string;
    target_platform?: string;
    current_release_id?: string;
  }>;
  runners?: Array<{ id: string; name?: string; status?: string; platform?: string }>;
}

export function ProjectOverviewPage({ ctx }: { ctx: ServerShellContext }) {
  const [data, setData] = useState<SummaryData>({});
  const [loading, setLoading] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const q = ctx.selectedProject ? `?project_hub=${encodeURIComponent(ctx.selectedProject)}` : "";
      const res = await apiGet<SummaryData>(`/api/hub/project-summary${q}`);
      if (res.ok && res.data) {
        setData(res.data);
      }
    } finally {
      setLoading(false);
    }
  }, [ctx.selectedProject]);

  useEffect(() => {
    void load();
  }, [load]);

  const repos = data.repositories || [];
  const envs = data.environments || [];
  const runners = data.runners || [];
  const abnormalEnvs = useMemo(
    () =>
      envs.filter((e) => {
        const s = String(e.state || e.status || "").toLowerCase();
        return s.includes("unknown") || s.includes("fail") || s.includes("offline");
      }),
    [envs]
  );
  const onlineRunners = runners.filter((r) => r.status === "online");

  return (
    <div className="h-full overflow-y-auto space-y-4 pr-1">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h1 className="text-[16px] font-semibold text-[#111827]">
            {ctx.selectedProject ? `项目总览 · ${ctx.selectedProject}` : "全局项目运维总览"}
          </h1>
          <p className="text-[12px] text-[#6B7280]">
            集中查看当前项目的视觉仓库、产线部署环境健康度、在线 Runner 与异常告警
          </p>
        </div>
        <div className="flex items-center gap-2">
          <Button size="sm" onClick={() => void load()} disabled={loading}>
            <RefreshCw size={13} className={loading ? "animate-spin" : ""} />
            <span>刷新态势</span>
          </Button>
          <Button size="sm" variant="primary" onClick={() => ctx.navigate("hub-releases")}>
            <Rocket size={13} />
            <span>去发布部署</span>
          </Button>
        </div>
      </div>

      {/* KPI Strip */}
      <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
        <div className="p-3.5 rounded-2xl bg-[#FAFAF8] border border-[#E6E6E1]">
          <div className="text-[11.5px] text-[#6B7280]">工程仓库</div>
          <div className="text-[22px] font-semibold text-[#111827] mt-1">{repos.length}</div>
        </div>
        <div className="p-3.5 rounded-2xl bg-[#FAFAF8] border border-[#E6E6E1]">
          <div className="text-[11.5px] text-[#6B7280]">产线部署环境</div>
          <div className="text-[22px] font-semibold text-[#111827] mt-1">{envs.length}</div>
        </div>
        <div className="p-3.5 rounded-2xl bg-[#FAFAF8] border border-[#E6E6E1]">
          <div className="text-[11.5px] text-[#6B7280]">需关注 / 异常环境</div>
          <div className={`text-[22px] font-semibold mt-1 ${abnormalEnvs.length > 0 ? "text-[#B91C1C]" : "text-[#047857]"}`}>
            {abnormalEnvs.length}
          </div>
        </div>
        <div className="p-3.5 rounded-2xl bg-[#FAFAF8] border border-[#E6E6E1]">
          <div className="text-[11.5px] text-[#6B7280]">在线 Runner 节点</div>
          <div className="text-[22px] font-semibold text-[#111827] mt-1">
            {onlineRunners.length} / {runners.length}
          </div>
        </div>
      </div>

      {/* Abnormal Alert Strip */}
      {abnormalEnvs.length > 0 && (
        <div className="p-3.5 rounded-2xl bg-[#FEF2F2] border border-[#FECACA] flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2.5 text-[#991B1B]">
            <AlertTriangle size={16} className="shrink-0" />
            <div className="text-[13px]">
              <span className="font-semibold">{abnormalEnvs.length} 台产线环境处于异常或对账状态：</span>
              <span>{abnormalEnvs.map((e) => e.name || e.slug).join("、")}</span>
            </div>
          </div>
          <Button size="sm" variant="danger" onClick={() => ctx.navigate("hub-envs")}>
            <span>前往处置</span>
            <ArrowRight size={13} />
          </Button>
        </div>
      )}

      <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
        <Card
          title="项目下属视觉仓库"
          subtitle="包含工程 XML 快照、知识库与流水线定义"
          actions={
            <Button size="sm" variant="ghost" onClick={() => ctx.navigate("hub-assets")}>
              资产收发
            </Button>
          }
        >
          {repos.length === 0 ? (
            <EmptyState title="当前项目暂无仓库" description="可通过「工程与运行时资产」发布本地视觉工程并自动建仓。" />
          ) : (
            <div className="space-y-2">
              {repos.map((r) => (
                <div
                  key={r.id}
                  className="flex items-center justify-between px-3 py-2.5 rounded-xl bg-[#FAFAF8] border border-[#EFEFEA]"
                >
                  <div className="flex items-center gap-2 min-w-0">
                    <FolderGit2 size={15} className="text-[#4B5563] shrink-0" />
                    <span className="text-[13px] font-medium text-[#111827] truncate">{r.name || r.slug}</span>
                  </div>
                  <div className="flex items-center gap-2">
                    <Badge>{r.default_branch || "main"}</Badge>
                    <Button size="sm" onClick={() => ctx.navigate("hub-jobs", { repo: String(r.slug || r.name || r.id) })}>
                      任务
                    </Button>
                  </div>
                </div>
              ))}
            </div>
          )}
        </Card>

        <Card
          title="产线部署环境状态"
          subtitle="显示当前线上 Release 与健康状态"
          actions={
            <Button size="sm" variant="ghost" onClick={() => ctx.navigate("hub-envs")}>
              全部环境
            </Button>
          }
        >
          {envs.length === 0 ? (
            <EmptyState title="暂无部署环境" description="在「环境与机台总览」中新建环境并绑定 Runner 标签。" />
          ) : (
            <div className="space-y-2">
              {envs.map((e) => {
                const st = String(e.state || e.status || "ready");
                const bad = st.includes("unknown") || st.includes("fail");
                return (
                  <div
                    key={e.id}
                    className="flex items-center justify-between px-3 py-2.5 rounded-xl bg-[#FAFAF8] border border-[#EFEFEA]"
                  >
                    <div className="flex items-center gap-2 min-w-0">
                      <Server size={15} className="text-[#4B5563] shrink-0" />
                      <div className="min-w-0">
                        <div className="text-[13px] font-medium text-[#111827] truncate">{e.name || e.slug}</div>
                        <div className="text-[11px] text-[#6B7280] font-mono truncate">
                          {e.target_platform || "windows-x64"} · {e.current_release_id || "未部署"}
                        </div>
                      </div>
                    </div>
                    <Badge tone={bad ? "error" : "ok"}>{st}</Badge>
                  </div>
                );
              })}
            </div>
          )}
        </Card>
      </div>
    </div>
  );
}
