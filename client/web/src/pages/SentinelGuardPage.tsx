import { useState } from "react";
import { useLive } from "../core/useLive";
import {
  Archive,
  Cable,
  Camera,
  Download,
  Eye,
  FileDiff,
  History,
  Network,
  RefreshCw,
  RotateCcw,
  Save,
  Send,
} from "lucide-react";
import { AutoWatchStatus, HistoryEvent, IpcContext, WatchEvent, ipcGet, ipcPost } from "../core/api";
import { Badge, Button, Card, SectionTitle } from "../components/ui";

export function SentinelGuardPage({ context }: { context: IpcContext }) {
  const [msg, setMsg] = useState<string | null>(null);

  const watch = useLive("/api/ipc/watch/status?limit=50", 5000, context.project);
  const history = useLive("/api/ipc/history?limit=40", 5000, context.project);
  const snapshots = useLive("/api/ipc/checkpoints", 5000, context.project);
  const watchMeta = watch.data ?? {};
  const auto = (watchMeta.auto_watch ?? {}) as AutoWatchStatus;
  const autoInterval = Math.max(1, Math.round(auto.interval ?? 5));
  const watchEvents: WatchEvent[] = watchMeta.recent_events ?? [];
  const historyEvents: HistoryEvent[] = history.data?.events ?? [];
  const checkpoints: Record<string, any>[] = snapshots.data?.checkpoints ?? snapshots.data?.items ?? [];
  function refreshSentinel() {
    watch.refresh();
    history.refresh();
    snapshots.refresh();
  }

  // Hardware real probe
  const [cams, setCams] = useState<Array<Record<string, any>>>([]);
  const [nics, setNics] = useState<Array<Record<string, any>>>([]);
  const [serials, setSerials] = useState<Array<Record<string, any>>>([]);
  const [tcpHost, setTcpHost] = useState("127.0.0.1");
  const [tcpPort, setTcpPort] = useState("502");
  const [tcpSend, setTcpSend] = useState("");
  const [commResult, setCommResult] = useState<string | null>(null);

  async function scanHardware() {
    const [camRes, nicRes, serRes] = await Promise.all([
      ipcGet("/api/ipc/cam/scan"),
      ipcGet("/api/ipc/nic/list"),
      ipcGet("/api/ipc/comm/serial-list"),
    ]);
    if (camRes.ok && camRes.data) {
      setCams(camRes.data.cameras || camRes.data.devices || []);
    }
    if (nicRes.ok && nicRes.data) {
      setNics(nicRes.data.nics || nicRes.data.interfaces || []);
    }
    if (serRes.ok && serRes.data) {
      setSerials(serRes.data.ports || []);
    }
    const errors = [camRes, nicRes, serRes].map((r, i) =>
      r.ok ? "" : `${["相机", "网卡", "串口"][i]}：${r.error || "读取失败"}`
    ).filter(Boolean);
    setMsg(errors.join("；") || "已完成本机相机、网卡与串口扫描。");
  }


  async function runWatchScan() {
    const res = await ipcPost("/api/ipc/watch/scan", {});
    setMsg(res.ok ? res.data?.text || "哨兵扫描完成。" : res.error || "扫描失败");
    await refreshSentinel();
  }

  async function saveCheckpoint() {
    const label = `ipc_${new Date().toTimeString().slice(0, 5).replace(":", "")}`;
    const res = await ipcPost("/api/ipc/checkpoints/save", { targets: ["*"], name: label });
    setMsg(res.ok ? `已创建运行态快照 ${label}。` : res.error || "快照创建失败");
    await refreshSentinel();
  }

  async function rollbackCheckpoint(id: string) {
    const res = await ipcPost("/api/ipc/checkpoints/rollback", { checkpoint: id });
    setMsg(res.ok ? `已严格回滚至快照 ${id}。` : res.error || "回滚失败");
    await refreshSentinel();
  }

  async function exportDiagnose() {
    const res = await ipcPost("/api/ipc/diagnose/export", { out_dir: "diag_report", live: false });
    setMsg(res.ok ? "已导出离线现场诊断包。" : res.error || "导出失败");
  }

  async function testTcp() {
    const res = await ipcPost("/api/ipc/comm/tcp-test", {
      host: tcpHost,
      port: Number(tcpPort) || 502,
      send: tcpSend || undefined,
    });
    setCommResult(
      res.ok ? `TCP ${tcpHost}:${tcpPort} 连通成功` : res.error || `TCP ${tcpHost}:${tcpPort} 探测失败`
    );
  }

  return (
    <div className="space-y-5">
      {msg && (
        <div className="rounded-2xl border border-zinc-200 bg-white px-4 py-3 text-xs font-medium text-zinc-800 shadow-sm">
          {msg}
        </div>
      )}

      {/* 1. Sentinel Change Log Timeline */}
      <Card>
        <SectionTitle
          title="哨兵变更记录（外部改动追踪）"
          subtitle={`后台每 ${autoInterval} 秒自动扫描绑定工程 · 页面每 5 秒刷新记录 · 也可点击立即扫描`}
          right={
            <div className="flex items-center gap-2">
              <Badge tone={watch.error || auto.error || watchEvents.length > 0 ? "warn" : "success"}>
                {watch.error ? "状态未知" : watch.loading ? "检测中" : watchMeta.unconfigured
                  ? "未绑定工程"
                  : auto.running
                  ? `自动监控中 · ${watchMeta.file_count ?? 0} 个文件`
                  : watchMeta.initialized
                  ? `已监控 ${watchMeta.file_count ?? 0} 个文件`
                  : "未初始化基线"}
              </Badge>
              <Button variant="primary" size="sm" onClick={runWatchScan}>
                <Eye className="h-3.5 w-3.5" />
                立即扫描变更
              </Button>
            </div>
          }
        />

        {auto.error && !watch.error && (
          <p className="mb-2 text-xs text-amber-800">后台自动监控：{auto.error}</p>
        )}
        {watch.error ? <p className="text-xs text-rose-700">{watch.error}</p> : watch.loading ? "读取中…" : watchEvents.length === 0 ? (
          <div className="rounded-xl border border-dashed border-zinc-200 bg-[#FAFAFA] py-7 text-center text-xs text-zinc-500">
            {watchMeta.unconfigured
              ? "请先在「本机设置」中绑定锁定工程，再启用哨兵基线扫描。"
              : "暂无外部文件或参数变更记录（后台会自动初始化并比对基线，也可点击「立即扫描变更」）。"}
          </div>
        ) : (
          <div className="divide-y divide-zinc-100 rounded-xl border border-zinc-200/80 bg-[#FAFAFA]">
            {watchEvents.map((ev, idx) => (
              <div key={ev.event_id || idx} className="flex flex-wrap items-start justify-between gap-3 px-4 py-3">
                <div className="flex items-start gap-3">
                  <div className="mt-0.5 flex h-7 w-7 shrink-0 items-center justify-center rounded-lg bg-amber-50 text-amber-700 ring-1 ring-amber-200/80">
                    <FileDiff className="h-3.5 w-3.5" />
                  </div>
                  <div>
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="font-mono text-xs font-semibold text-zinc-900">
                        {ev.event_id || `event_${idx}`}
                      </span>
                      <Badge tone="warn">
                        {(ev.changed_files || []).length} 个文件 · {ev.parameter_diff_count ?? 0} 处参数变动
                      </Badge>
                    </div>
                    <div className="mt-1 font-mono text-[11px] text-zinc-600">
                      {(ev.changed_files || []).join(", ") || "无文件明细"}
                    </div>
                  </div>
                </div>
                <div className="font-mono text-[11px] text-zinc-400">{ev.ts || "-"}</div>
              </div>
            ))}
          </div>
        )}
      </Card>

      {/* 2. Local Operation Audit Trail + Checkpoints */}
      <div className="grid grid-cols-1 gap-5 lg:grid-cols-2">
        <Card>
          <SectionTitle
            title="本机操作变动流水"
            subtitle="读取 history/events.jsonl 真实写入与运维记录"
            right={
              <Button variant="ghost" size="sm" onClick={refreshSentinel}>
                <RefreshCw className="h-3.5 w-3.5" />
                刷新
              </Button>
            }
          />
          {history.error ? <p className="text-xs text-rose-700">{history.error}</p> : history.loading ? "读取中…" : historyEvents.length === 0 ? (
            <div className="rounded-xl border border-dashed border-zinc-200 bg-[#FAFAFA] py-6 text-center text-xs text-zinc-500">
              暂无本机 CLI / 代理操作历史记录。
            </div>
          ) : (
            <div className="max-h-60 divide-y divide-zinc-100 overflow-y-auto rounded-xl border border-zinc-200/80 bg-[#FAFAFA]">
              {historyEvents.map((ev, idx) => (
                <div key={ev.event_id || idx} className="flex items-center justify-between gap-2 px-3.5 py-2.5 text-xs">
                  <div className="min-w-0">
                    <div className="flex items-center gap-2">
                      <span className="font-mono font-medium text-zinc-900">{ev.op || "-"}</span>
                      <Badge tone={ev.ok === false ? "danger" : "success"}>
                        {ev.ok === false ? "失败" : "成功"}
                      </Badge>
                    </div>
                    {ev.summary && <div className="mt-0.5 truncate text-[11px] text-zinc-500">{ev.summary}</div>}
                  </div>
                  <span className="shrink-0 font-mono text-[10px] text-zinc-400">
                    {(ev.ts || "").slice(0, 19)}
                  </span>
                </div>
              ))}
            </div>
          )}
        </Card>

        <Card>
          <SectionTitle
            title="运行态快照与严格回滚"
            subtitle="对应 vision attr checkpoint / rollback"
            right={
              <Button variant="primary" size="sm" onClick={saveCheckpoint}>
                <Save className="h-3.5 w-3.5" />
                留存快照
              </Button>
            }
          />
          {snapshots.error ? <p className="text-xs text-rose-700">{snapshots.error}</p> : snapshots.loading ? "读取中…" : checkpoints.length === 0 ? (
            <div className="rounded-xl border border-dashed border-zinc-200 bg-[#FAFAFA] py-6 text-center text-xs text-zinc-500">
              暂无已保存的参数快照（点击右上角「留存快照」创建）。
            </div>
          ) : (
            <div className="max-h-60 divide-y divide-zinc-100 overflow-y-auto rounded-xl border border-zinc-200/80 bg-[#FAFAFA]">
              {checkpoints.map((cp, idx) => {
                const cpId = String(cp.id || cp.checkpoint_id || cp.name || idx);
                return (
                  <div key={cpId} className="flex items-center justify-between gap-2 px-3.5 py-2.5">
                    <div className="flex min-w-0 items-center gap-2.5">
                      <History className="h-3.5 w-3.5 shrink-0 text-zinc-400" />
                      <div className="min-w-0">
                        <div className="truncate text-xs font-medium text-zinc-900">
                          {cp.name || cpId}
                        </div>
                        <div className="font-mono text-[10px] text-zinc-400">
                          {cp.created_at || cp.ts || cpId}
                        </div>
                      </div>
                    </div>
                    <Button variant="secondary" size="sm" onClick={() => rollbackCheckpoint(cpId)}>
                      <RotateCcw className="h-3 w-3" />
                      回滚
                    </Button>
                  </div>
                );
              })}
            </div>
          )}
        </Card>
      </div>

      {/* 3. Real Hardware Check & Field Diagnose Export */}
      <div className="grid grid-cols-1 gap-5 lg:grid-cols-12">
        <Card className="lg:col-span-7">
          <SectionTitle
            title="本机硬件与通讯点检（按需扫描）"
            subtitle="直接调用 cam scan / nic list / serial list / tcp test"
            right={
              <Button variant="secondary" size="sm" onClick={scanHardware}>
                <RefreshCw className="h-3.5 w-3.5" />
                扫描本机硬件
              </Button>
            }
          />
          <div className="grid grid-cols-3 gap-2.5 text-xs">
            <div className="rounded-xl border border-zinc-200/80 bg-[#FAFAFA] p-3">
              <div className="flex items-center gap-1.5 text-zinc-500">
                <Camera className="h-3.5 w-3.5" />
                在线相机
              </div>
              <div className="mt-1 font-mono text-base font-semibold text-zinc-900">{cams.length}</div>
            </div>
            <div className="rounded-xl border border-zinc-200/80 bg-[#FAFAFA] p-3">
              <div className="flex items-center gap-1.5 text-zinc-500">
                <Network className="h-3.5 w-3.5" />
                检测网卡
              </div>
              <div className="mt-1 font-mono text-base font-semibold text-zinc-900">{nics.length}</div>
            </div>
            <div className="rounded-xl border border-zinc-200/80 bg-[#FAFAFA] p-3">
              <div className="flex items-center gap-1.5 text-zinc-500">
                <Cable className="h-3.5 w-3.5" />
                本机串口
              </div>
              <div className="mt-1 font-mono text-base font-semibold text-zinc-900">{serials.length}</div>
            </div>
          </div>

          <div className="mt-3 flex flex-wrap items-center gap-2 rounded-xl border border-zinc-200/80 bg-[#FAFAFA] p-3">
            <input
              value={tcpHost}
              onChange={(e) => setTcpHost(e.target.value)}
              className="w-32 rounded-xl border border-zinc-200 bg-white px-2.5 py-1.5 font-mono text-xs"
              placeholder="PLC IP"
            />
            <input
              value={tcpPort}
              onChange={(e) => setTcpPort(e.target.value)}
              className="w-20 rounded-xl border border-zinc-200 bg-white px-2.5 py-1.5 font-mono text-xs"
              placeholder="端口"
            />
            <input
              value={tcpSend}
              onChange={(e) => setTcpSend(e.target.value)}
              className="min-w-[100px] flex-1 rounded-xl border border-zinc-200 bg-white px-2.5 py-1.5 font-mono text-xs"
              placeholder="可选测试报文"
            />
            <Button variant="primary" size="sm" onClick={testTcp}>
              <Send className="h-3 w-3" />
              TCP 探测
            </Button>
          </div>
          {commResult && (
            <div className="mt-2 text-xs text-zinc-600">{commResult}</div>
          )}
        </Card>

        <Card className="lg:col-span-5">
          <SectionTitle
            title="一键现场诊断包"
            subtitle="离线打包交由远程工程师定位"
            right={
              <Button variant="primary" size="sm" onClick={exportDiagnose}>
                <Download className="h-3.5 w-3.5" />
                导出诊断包
              </Button>
            }
          />
          <div className="flex items-start gap-3 rounded-xl border border-zinc-200/80 bg-[#FAFAFA] p-4 text-xs leading-relaxed text-zinc-600">
            <Archive className="mt-0.5 h-4 w-4 shrink-0 text-zinc-500" />
            <div>
              自动汇总本机 <strong>MVPlatform 日志</strong>、<strong>哨兵变更基线</strong>、
              <strong>硬件网卡参数</strong> 与 <strong>运行态快照</strong>，输出完整诊断目录，现场无需懂命令行即可交付排查。
            </div>
          </div>
        </Card>
      </div>
    </div>
  );
}
