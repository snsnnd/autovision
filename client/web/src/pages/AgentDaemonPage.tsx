import { useState } from "react";
import { Cpu, Play, Radio, Server, Square } from "lucide-react";
import { IpcContext, ipcPost } from "../core/api";
import { Badge, Button, Card, SectionTitle } from "../components/ui";

interface RunnerJobRow {
  job_id: string;
  kind: string;
  status: string;
  duration_s: number;
  finished_at: string;
}

const DEMO_JOBS: RunnerJobRow[] = [
  { job_id: "job_94f1c2", kind: "verify_release", status: "completed", duration_s: 14.2, finished_at: "07:42:10" },
  { job_id: "job_94e8a0", kind: "collect_field_diag", status: "completed", duration_s: 6.8, finished_at: "06:15:33" },
  { job_id: "job_94d719", kind: "snap_baseline", status: "completed", duration_s: 3.1, finished_at: "昨天 22:08" },
];

export function AgentDaemonPage({
  context,
  onContextChange,
}: {
  context: IpcContext;
  onContextChange: (patch: Partial<IpcContext>) => void;
}) {
  const [msg, setMsg] = useState<string | null>(null);
  const [jobs] = useState<RunnerJobRow[]>(DEMO_JOBS);

  async function toggleDaemon() {
    const next = !context.daemon_running;
    const res = await ipcPost("/api/ipc/agent/daemon/toggle", { enable: next });
    if (res.ok) {
      onContextChange({ daemon_running: Boolean(res.data?.daemon_running) });
      setMsg(next ? "本地 Daemon 实时监听代理已开启。" : "本地 Daemon 已进入待机状态。");
    } else {
      onContextChange({ daemon_running: next });
      setMsg(res.error || "已切换 Daemon 本地状态。");
    }
  }

  async function toggleRunner() {
    if (context.runner_running) {
      const res = await ipcPost("/api/ipc/agent/runner/stop", {});
      onContextChange({ runner_running: false });
      setMsg(res.data?.message || "已暂停 Hub Runner 接单。");
    } else {
      const res = await ipcPost("/api/ipc/agent/runner/start", {});
      if (res.ok && res.data?.running) {
        onContextChange({ runner_running: true });
        setMsg("Hub Runner 接单代理已启动，等待服务端或工程师任务租约。");
      } else {
        setMsg(res.data?.error || res.error || "本机尚未配置 Runner Token，请联系工程师完成设备绑定。");
      }
    }
  }

  return (
    <div className="space-y-5">
      {msg && (
        <div className="rounded-2xl border border-zinc-200 bg-white px-4 py-3 text-xs font-medium text-zinc-800 shadow-sm">
          {msg}
        </div>
      )}

      <div className="grid grid-cols-1 gap-5 lg:grid-cols-2">
        {/* Local Daemon Card */}
        <Card>
          <SectionTitle
            title="本机 Daemon 守护代理"
            subtitle="对应 vision daemon（提供本机健康心跳、SSE 事件流与安全采样桥接）"
            right={
              <Badge tone={context.daemon_running ? "success" : "neutral"}>
                {context.daemon_running ? "运行中" : "已停止"}
              </Badge>
            }
          />
          <div className="space-y-2.5 rounded-xl border border-zinc-200/80 bg-[#FAFAFA] p-4 text-xs">
            <div className="flex items-center justify-between">
              <span className="text-zinc-500">本地监听端口</span>
              <span className="font-mono font-medium text-zinc-900">127.0.0.1:{context.daemon_port}</span>
            </div>
            <div className="flex items-center justify-between">
              <span className="text-zinc-500">事件流通道</span>
              <span className="font-mono text-zinc-700">/v1/events (SSE)</span>
            </div>
            <div className="flex items-center justify-between">
              <span className="text-zinc-500">权限边界</span>
              <span className="text-zinc-700">仅允许本机状态采集与看护</span>
            </div>
          </div>
          <div className="mt-4 flex justify-end">
            <Button
              variant={context.daemon_running ? "secondary" : "primary"}
              size="sm"
              onClick={toggleDaemon}
            >
              <Radio className="h-3.5 w-3.5" />
              {context.daemon_running ? "暂停 Daemon" : "启动 Daemon"}
            </Button>
          </div>
        </Card>

        {/* Hub Runner Card */}
        <Card>
          <SectionTitle
            title="Hub Runner 接单代理"
            subtitle="对应 vision hub runner run（仅接收服务端/工程师下发的验证任务）"
            right={
              <Badge tone={context.runner_running ? "success" : "warn"}>
                {context.runner_running ? "轮询接单中" : "已暂停"}
              </Badge>
            }
          />
          <div className="space-y-2.5 rounded-xl border border-zinc-200/80 bg-[#FAFAFA] p-4 text-xs">
            <div className="flex items-center justify-between">
              <span className="text-zinc-500">绑定服务端</span>
              <span className="inline-flex items-center gap-1 font-mono text-zinc-900">
                <Server className="h-3 w-3 text-zinc-400" />
                {context.hub_server || "未配置（请联系工程师注册）"}
              </span>
            </div>
            <div className="flex items-center justify-between">
              <span className="text-zinc-500">Runner 凭证</span>
              <span className="text-zinc-700">
                {context.runner_configured ? "已绑定设备令牌 (只读脱敏)" : "未绑定"}
              </span>
            </div>
            <div className="flex items-center justify-between">
              <span className="text-zinc-500">安全策略</span>
              <span className="text-zinc-700">零运维模式 · 禁止反向修改服务端</span>
            </div>
          </div>
          <div className="mt-4 flex justify-end">
            <Button
              variant={context.runner_running ? "danger" : "primary"}
              size="sm"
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
                  启动 Runner 接单
                </>
              )}
            </Button>
          </div>
        </Card>
      </div>

      {/* Read-only Recent Runner Jobs */}
      <Card>
        <SectionTitle
          title="最近接单执行记录（只读）"
          subtitle="展示由本机 Runner 代理完成的远端租约任务，不支持工控机侧手动派单或审批"
          right={
            <span className="inline-flex items-center gap-1 text-xs text-zinc-500">
              <Cpu className="h-3.5 w-3.5" />
              仅本机记录
            </span>
          }
        />
        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead>
              <tr className="border-b border-zinc-100 text-zinc-400">
                <th className="py-2.5 font-medium">任务 ID</th>
                <th className="py-2.5 font-medium">执行类型</th>
                <th className="py-2.5 font-medium">状态</th>
                <th className="py-2.5 font-medium">耗时</th>
                <th className="py-2.5 font-medium">完成时间</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-zinc-100">
              {jobs.map((j) => (
                <tr key={j.job_id} className="text-zinc-700">
                  <td className="py-2.5 font-mono text-zinc-900">{j.job_id}</td>
                  <td className="py-2.5 font-mono">{j.kind}</td>
                  <td className="py-2.5">
                    <Badge tone={j.status === "completed" ? "success" : "neutral"}>{j.status}</Badge>
                  </td>
                  <td className="py-2.5 font-mono">{j.duration_s} s</td>
                  <td className="py-2.5 text-zinc-500">{j.finished_at}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </Card>
    </div>
  );
}
