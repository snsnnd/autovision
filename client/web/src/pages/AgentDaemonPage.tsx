import { useState } from "react";
import { Cpu, PauseCircle, Play, Radio, RefreshCw, Server, Square } from "lucide-react";
import { IpcContext, ipcPost } from "../core/api";
import { Badge, Button, Card, SectionTitle } from "../components/ui";

interface JobRow {
  job_id?: string;
  id?: string;
  kind?: string;
  argv?: string[];
  status?: string;
  duration_s?: number;
  finished_at?: string;
  created_at?: string;
}

export function AgentDaemonPage({
  context,
  refreshAgent,
}: {
  context: IpcContext & { daemon_jobs?: JobRow[]; recent_jobs?: JobRow[] };
  refreshAgent: () => void;
}) {
  const [msg, setMsg] = useState<string | null>(null);
  const daemonJobs = context.daemon_jobs ?? [];
  const runnerJobs = context.recent_jobs ?? [];
  const [busy, setBusy] = useState(false);
  const jobError = context.jobs_error || context.daemon_error;

  async function toggleDaemon() {
    setBusy(true);
    setMsg(null);
    const endpoint = context.daemon_running
      ? "/api/ipc/agent/daemon/stop"
      : "/api/ipc/agent/daemon/start";
    const res = await ipcPost(endpoint, {});
    setBusy(false);
    setMsg(
      res.ok
        ? context.daemon_running
          ? "已停止本机 Daemon 守护进程。"
          : "已启动本机 Daemon 守护进程。"
        : res.error || "Daemon 操作失败"
    );
    refreshAgent();
  }

  async function toggleRunner() {
    setBusy(true);
    setMsg(null);
    const endpoint = context.runner_running
      ? "/api/ipc/agent/runner/stop"
      : "/api/ipc/agent/runner/start";
    const res = await ipcPost(endpoint, {});
    setBusy(false);
    setMsg(res.data?.error || res.error || null);
    refreshAgent();
  }

  async function toggleFreeze() {
    setBusy(true);
    const next = !context.freeze_remote_jobs;
    const res = await ipcPost("/api/ipc/agent/freeze", { freeze: next });
    setBusy(false);
    setMsg(
      res.ok
        ? next
          ? "已开启产线生产冻结：自动暂停 Runner 并阻止远端下发任务。"
          : "已解除产线冻结，允许手动恢复 Runner 接单。"
        : res.error || "操作失败"
    );
    refreshAgent();
  }

  return (
    <div className="space-y-5">
      {msg && (
        <div className="rounded-2xl border border-zinc-200 bg-white px-4 py-3 text-xs font-medium text-zinc-800 shadow-sm">
          {msg}
        </div>
      )}

      {/* Production Freeze Guard */}
      <Card>
        <div className="flex flex-wrap items-center justify-between gap-4">
          <div>
            <div className="flex items-center gap-2">
              <span className="text-sm font-semibold text-zinc-900">产线生产冻结开关</span>
              <Badge tone={context.freeze_remote_jobs ? "warn" : "success"}>
                {context.freeze_remote_jobs ? "已冻结远端任务" : "允许自动化接单"}
              </Badge>
            </div>
            <p className="mt-1 text-xs text-zinc-500">
              关键排产时段可一键冻结，防止 Hub 服务端或远端工程师向本机下发测试、重启或部署任务。
            </p>
          </div>
          <Button
            variant={context.freeze_remote_jobs ? "primary" : "secondary"}
            size="sm"
            disabled={busy}
            onClick={toggleFreeze}
          >
            <PauseCircle className="h-3.5 w-3.5" />
            {context.freeze_remote_jobs ? "解除生产冻结" : "冻结远端下发"}
          </Button>
        </div>
      </Card>

      <div className="grid grid-cols-1 gap-5 lg:grid-cols-2">
        {/* Real Local Daemon Card */}
        <Card>
          <SectionTitle
            title="本机 Daemon 守护进程"
            subtitle="真实托管 vision_cli.daemon（心跳、事件流与本机任务队列）"
            right={
              <Badge tone={context.daemon_running ? "success" : "neutral"}>
                {context.daemon_running === null ? "状态未知" : context.daemon_running ? "运行中" : "未启动"}
              </Badge>
            }
          />
          <div className="space-y-2.5 rounded-xl border border-zinc-200/80 bg-[#FAFAFA] p-4 text-xs">
            <div className="flex items-center justify-between">
              <span className="text-zinc-500">监听端口</span>
              <span className="font-mono font-medium text-zinc-900">127.0.0.1:{context.daemon_port}</span>
            </div>
            <div className="flex items-center justify-between">
              <span className="text-zinc-500">进程 PID</span>
              <span className="font-mono text-zinc-700">{context.daemon_pid ?? "-"}</span>
            </div>
            <div className="flex items-center justify-between">
              <span className="text-zinc-500">健康接口</span>
              <span className="font-mono text-zinc-700">/v1/health · /v1/jobs</span>
            </div>
          </div>
          <div className="mt-4 flex justify-end gap-2">
            <Button variant="ghost" size="sm" onClick={refreshAgent}>
              <RefreshCw className="h-3.5 w-3.5" />
              刷新
            </Button>
            <Button
              variant={context.daemon_running ? "danger" : "primary"}
              size="sm"
              disabled={busy || context.daemon_running === null}
              onClick={toggleDaemon}
            >
              <Radio className="h-3.5 w-3.5" />
              {context.daemon_running ? "停止 Daemon" : "启动 Daemon"}
            </Button>
          </div>
        </Card>

        {/* Real Hub Runner Card */}
        <Card>
          <SectionTitle
            title="Hub Runner 接单代理"
            subtitle="接收服务端或工程师下发的自动化验证与诊断租约"
            right={
              <Badge tone={context.runner_running ? "success" : "neutral"}>
                {context.runner_error ? "异常停止" : context.runner_running ? "轮询接单中" : "未启动"}
              </Badge>
            }
          />
          <div className="space-y-2.5 rounded-xl border border-zinc-200/80 bg-[#FAFAFA] p-4 text-xs">
            <div className="flex items-center justify-between">
              <span className="text-zinc-500">绑定服务端</span>
              <span className="inline-flex items-center gap-1 font-mono text-zinc-900">
                <Server className="h-3 w-3 text-zinc-400" />
                {context.hub_server || "未配置"}
              </span>
            </div>
            <div className="flex items-center justify-between">
              <span className="text-zinc-500">Runner 凭证</span>
              <span className="text-zinc-700">
                {context.runner_configured ? "已绑定（脱敏隐藏）" : "未绑定"}
              </span>
            </div>
            {context.runner_identity?.name && (
              <>
                <div className="flex items-center justify-between">
                  <span className="text-zinc-500">服务端设备</span>
                  <span className="font-mono text-zinc-900">{context.runner_identity.name} · {context.runner_identity.platform || "-"}</span>
                </div>
                <div className="flex items-center justify-between">
                  <span className="text-zinc-500">节点状态</span>
                  <span className={context.runner_identity.status === "ready" ? "text-emerald-700" : "text-amber-700"}>
                    {context.runner_identity.status || "-"}
                    {context.runner_server_config?.poll_seconds ? ` · 轮询 ${context.runner_server_config.poll_seconds}s` : ""}
                  </span>
                </div>
                <div className="flex items-start justify-between gap-4">
                  <span className="shrink-0 text-zinc-500">设备标签</span>
                  <span className="break-all text-right font-mono text-zinc-700">
                    {Object.entries(context.runner_identity.labels || {}).map(([k, v]) => `${k}=${v}`).join(", ") || "-"}
                  </span>
                </div>
                {context.runner_identity.last_report_at && (
                  <div className="flex items-center justify-between">
                    <span className="text-zinc-500">最近上报</span>
                    <span className="font-mono text-zinc-700">{context.runner_identity.last_report_at}</span>
                  </div>
                )}
              </>
            )}
            <div className="flex items-center justify-between">
              <span className="text-zinc-500">接单方式</span>
              <span className="text-zinc-700">轮询 Hub 任务队列</span>
            </div>
          </div>
          {context.runner_configured && !context.runner_running && !context.freeze_remote_jobs && (
            <p className="mt-3 rounded-xl border border-amber-200 bg-amber-50 px-3 py-2 text-[11px] text-amber-900">
              设备凭据已保存，但当前尚未接单。点击下方「启动 Runner」开始轮询 Hub；若需下次启动客户端自动接单，请在本机设置中勾选自动运行 Runner 并保存。
            </p>
          )}
          <div className="mt-4 flex justify-end">
            <Button
              variant={context.runner_running ? "danger" : "primary"}
              size="sm"
              disabled={busy || context.freeze_remote_jobs}
              onClick={toggleRunner}
            >
              {context.runner_running ? (
                <>
                  <Square className="h-3.5 w-3.5" />
                  停止接单
                </>
              ) : (
                <>
                  <Play className="h-3.5 w-3.5" />
                  启动 Runner
                </>
              )}
            </Button>
          </div>
        </Card>
      </div>

      {/* Real Jobs Table */}
      <Card>
        <SectionTitle
          title="本机代理任务记录（只读）"
          subtitle="每 2 秒刷新 · Daemon 和 Runner 各显示最近 50 条"
          right={
            <span className="inline-flex items-center gap-1 text-xs text-zinc-500">
              <Cpu className="h-3.5 w-3.5" />
              Daemon {jobError ? "未知" : `${daemonJobs.length} 条`} · Runner {runnerJobs.length} 条
            </span>
          }
        />
        {jobError && <p className="text-xs text-rose-700">Daemon 任务读取失败：{jobError}</p>}
        {daemonJobs.length === 0 && runnerJobs.length === 0 ? jobError ? null : (
          <div className="rounded-xl border border-dashed border-zinc-200 bg-[#FAFAFA] py-8 text-center text-xs text-zinc-500">
            当前暂无正在执行或已完成的后台代理任务。
          </div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs">
              <thead>
                <tr className="border-b border-zinc-100 text-zinc-400">
                  <th className="py-2.5 font-medium">任务 ID</th>
                  <th className="py-2.5 font-medium">来源 / 指令</th>
                  <th className="py-2.5 font-medium">状态</th>
                  <th className="py-2.5 font-medium">时间</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-zinc-100">
                {[...runnerJobs, ...daemonJobs].map((j, idx) => (
                  <tr key={j.job_id || j.id || idx} className="text-zinc-700">
                    <td className="py-2.5 font-mono text-zinc-900">{j.job_id || j.id || "-"}</td>
                    <td className="py-2.5 font-mono">
                      {j.kind || (Array.isArray(j.argv) ? j.argv.join(" ") : "-")}
                    </td>
                    <td className="py-2.5">
                      <Badge tone={j.status === "failed" ? "danger" :
                        ["succeeded", "completed", "ok"].includes(j.status ?? "") ? "success" : "neutral"}>
                        {j.status || "unknown"}
                      </Badge>
                    </td>
                    <td className="py-2.5 font-mono text-zinc-500">
                      {j.finished_at || j.created_at || "-"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Card>
    </div>
  );
}
