import React, { useState } from "react";
import {
  Activity,
  Camera,
  CheckCircle2,
  Cpu,
  HardDrive,
  History,
  Lock,
  MonitorPlay,
  ShieldAlert,
  Unlock,
  X,
} from "lucide-react";
import { RemoteIpcData, WaveformPoint, studioMediaUrl } from "../core/api";
import { InteractiveWaveform } from "../components/InteractiveWaveform";
import { Badge, Card, EmptyState, SectionTitle } from "../components/ui";

export function RemoteIpcPage({
  remoteIpc,
  loading,
}: {
  remoteIpc: RemoteIpcData | null;
  loading: boolean;
}) {
  const [inspectPt, setInspectPt] = useState<WaveformPoint | null>(null);

  const targetName = remoteIpc?.target || "未选择工控机";
  const frozen = Boolean(remoteIpc?.production_freeze);
  const online = remoteIpc?.online;
  const hw = remoteIpc?.hardware;
  const sentinelLogs = remoteIpc?.sentinel_logs || [];

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <div className="flex items-center gap-2.5">
            <h1 className="text-xl font-semibold tracking-tight text-zinc-900">
              远程工控机看护 · {targetName}
            </h1>
            <Badge tone={online == null ? "neutral" : online ? "success" : "danger"}>
              {online == null ? "未连接" : online ? "本机在线" : "本机 Daemon 离线"}
            </Badge>
            <Badge tone={frozen ? "warn" : "neutral"}>
              {remoteIpc?.production_freeze == null ? "冻结状态未知" : frozen ? (
                <>
                  <Lock className="h-3 w-3" />
                  生产冻结中（只读看护）
                </>
              ) : (
                <>
                  <Unlock className="h-3 w-3" />
                  允许远程调试
                </>
              )}
            </Badge>
          </div>
          <p className="mt-1 text-xs text-zinc-500">
            {targetName === "local" ? "显示本机工程的采集缓存与操作记录" : "当前未连接该工控机的遥测服务"}
          </p>
        </div>
        <div className="flex items-center gap-2">
          <Badge tone="info">
            <MonitorPlay className="h-3 w-3" />
            QAPP {remoteIpc?.qapp_running == null ? "未知" : remoteIpc.qapp_running ? "运行中" : "未启动"}
          </Badge>
          <Badge tone="neutral">Daemon :{remoteIpc?.daemon_port || "--"}</Badge>
        </div>
      </div>

      {/* Hardware & Runtime Health Strip (same as IPC Edge Client) */}
      <div className="grid grid-cols-2 gap-4 lg:grid-cols-4">
        <Card className="p-4">
          <div className="flex items-center justify-between text-xs text-zinc-500">
            <span>工控机 CPU</span>
            <Cpu className="h-3.5 w-3.5 text-zinc-400" />
          </div>
          <div className="mt-1.5 text-xl font-semibold text-zinc-900">
            {hw?.cpu_pct != null ? `${hw.cpu_pct}%` : "--"}
          </div>
        </Card>
        <Card className="p-4">
          <div className="flex items-center justify-between text-xs text-zinc-500">
            <span>内存占用</span>
            <Activity className="h-3.5 w-3.5 text-zinc-400" />
          </div>
          <div className="mt-1.5 text-xl font-semibold text-zinc-900">
            {hw?.mem_pct != null ? `${hw.mem_pct}%` : "--"}
          </div>
        </Card>
        <Card className="p-4">
          <div className="flex items-center justify-between text-xs text-zinc-500">
            <span>磁盘剩余</span>
            <HardDrive className="h-3.5 w-3.5 text-zinc-400" />
          </div>
          <div className="mt-1.5 text-xl font-semibold text-zinc-900">
            {hw?.disk_free_gb != null ? `${hw.disk_free_gb} GB` : "--"}
          </div>
        </Card>
        <Card className="p-4">
          <div className="flex items-center justify-between text-xs text-zinc-500">
            <span>在线相机</span>
            <Camera className="h-3.5 w-3.5 text-zinc-400" />
          </div>
          <div className="mt-1.5 text-xl font-semibold text-zinc-900">
            {hw?.cameras_online != null ? `${hw.cameras_online} 台` : "--"}
          </div>
        </Card>
      </div>

      {/* Embedded IPC Edge Waveform Dashboard */}
      <Card>
        <SectionTitle
          title={`远程产线实时波形 · ${remoteIpc?.project || "当前工程"}`}
          subtitle="与工控机端一致的固定比例可拖动波形：按住左右平移查看历史时段，悬停读数，双击任意点远程拉取工控机实拍图"
        />
        <InteractiveWaveform
          points={remoteIpc?.waveform.points || []}
          unit={remoteIpc?.waveform.unit || "ms"}
          loading={loading}
          onInspectPoint={(pt) => setInspectPt(pt)}
        />
      </Card>

      {/* Embedded IPC Sentinel Change Log */}
      <Card>
        <SectionTitle
          title="远程哨兵变更记录 (Sentinel Timeline)"
          subtitle="实时同步该工控机上的参数变动、工程切换、Agent 操作与异常拦截记录"
          right={
            <Badge tone="neutral">
              <History className="h-3 w-3" />
              最近 {sentinelLogs.length} 条变动
            </Badge>
          }
        />
        {sentinelLogs.length === 0 ? (
          <EmptyState
            title="暂无哨兵变动记录"
            description="当目标工控机发生参数修改、版本切换或外部改动时，哨兵会第一时间记录并同步至此。"
          />
        ) : (
          <div className="space-y-2">
            {sentinelLogs.map((log, i) => (
              <div
                key={i}
                className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-zinc-200/80 bg-zinc-50/70 px-3.5 py-2.5"
              >
                <div className="flex items-center gap-2.5 min-w-0">
                  {log.ok ? (
                    <CheckCircle2 className="h-4 w-4 shrink-0 text-emerald-600" />
                  ) : (
                    <ShieldAlert className="h-4 w-4 shrink-0 text-rose-600" />
                  )}
                  <div className="min-w-0">
                    <div className="flex items-center gap-2">
                      <span className="font-mono text-xs font-semibold text-zinc-900">
                        {log.kind}
                      </span>
                      {log.write_state && (
                        <Badge tone={log.write_state === "persisted" ? "success" : "neutral"}>
                          {log.write_state}
                        </Badge>
                      )}
                    </div>
                    <p className="mt-0.5 truncate text-xs text-zinc-600">{log.summary}</p>
                  </div>
                </div>
                <span className="shrink-0 font-mono text-[11px] text-zinc-400">
                  {log.ts || "-"}
                </span>
              </div>
            ))}
          </div>
        )}
      </Card>

      {/* Double-click Remote Image Lightbox */}
      {inspectPt && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-zinc-950/60 p-6 backdrop-blur-sm"
          onClick={() => setInspectPt(null)}
        >
          <div
            className="w-full max-w-3xl overflow-hidden rounded-3xl border border-zinc-200 bg-white shadow-2xl"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between border-b border-zinc-200 px-5 py-3.5">
              <div className="flex items-center gap-2">
                <span className="font-mono text-sm font-semibold text-zinc-900">
                  {inspectPt.capture_id}
                </span>
                <Badge tone={inspectPt.status === "NG" ? "danger" : "success"}>
                  {inspectPt.status}
                </Badge>
                <span className="text-xs text-zinc-500">
                  {inspectPt.value} {inspectPt.unit} · {inspectPt.ts}
                </span>
              </div>
              <button
                type="button"
                onClick={() => setInspectPt(null)}
                className="rounded-lg p-1.5 text-zinc-400 hover:bg-zinc-100 hover:text-zinc-900"
              >
                <X className="h-4 w-4" />
              </button>
            </div>
            <div className="flex min-h-[320px] items-center justify-center bg-zinc-950 p-4">
              {inspectPt.image_path ? (
                <img
                  src={studioMediaUrl(inspectPt.image_path)}
                  alt={inspectPt.capture_id}
                  className="max-h-[65vh] max-w-full rounded-xl object-contain"
                />
              ) : (
                <div className="text-xs text-zinc-400">
                  该样本点未附带图像路径（image_path 为空）
                </div>
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
