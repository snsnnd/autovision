import { useState } from "react";
import { useLive } from "../core/useLive";
import {
  CheckCircle2,
  Cpu,
  Image as ImageIcon,
  Play,
  RefreshCw,
  Server,
  ShieldCheck,
  Square,
  Terminal,
  X,
} from "lucide-react";
import { IpcContext, WaveformPoint, ipcPost, mediaUrl } from "../core/api";
import { InteractiveWaveform } from "../components/InteractiveWaveform";
import { MonitorPlots } from "../components/MonitorPlots";
import { PluginQuickTools } from "../components/PluginQuickTools";
import { Config } from "../core/monitor";
import { Badge, Button, Card, SectionTitle } from "../components/ui";

export function DashboardPage({
  context,
  onOpenSettings,
  onOpenTools,
}: {
  context: IpcContext;
  onOpenSettings: () => void;
  onOpenTools?: () => void;
}) {
  const host = useLive("/api/ipc/host/state", 2000, context.project);
  const monitor = useLive<Config>(context.project ? "/api/ipc/monitor/config" : "", 30000, context.project);
  const configured = !!monitor.data?.groups.length;
  const wave = useLive(configured ? "" : "/api/ipc/waveform?limit=240", 1000, context.project);
  const [rawLogs, setRawLogs] = useState(false);
  const log = useLive(
    `/api/ipc/host/logs?tail=40${rawLogs ? "&include_noise=1" : ""}`,
    2000,
    context.project,
  );
  const hostRunning = typeof host.data?.running === "boolean" ? host.data.running : null;
  const hostErr = host.error || (!host.loading && hostRunning === null ? "宿主状态格式错误" : "");
  const unknown = host.loading ? "检测中" : "状态未知";
  const hostPid = host.data?.pids?.join(", ") || host.data?.pid;
  const hostProject = String(host.data?.project ?? "").trim();
  const hostWork = String(host.data?.work_state ?? "").trim();
  const projectKey = (value: string) =>
    value.replace(/\\/g, "/").split("/").pop()!.replace(/\.xml$/i, "").toLowerCase();
  const hostProjectMatches =
    !!hostProject && !!context.project && projectKey(hostProject) === projectKey(context.project);
  const hostWorkRunning = ["2", "working", "正在运行"].includes(hostWork.toLowerCase());
  const hostReady = !!hostRunning && hostProjectMatches && hostWorkRunning;
  const logs: string[] = log.data?.lines ?? [];
  const filteredLogs = Number(log.data?.filtered_noise_count || 0);
  const logErr = log.error || (log.loading ? "读取中…" : "");
  function refreshAll() {
    host.refresh();
    wave.refresh();
    log.refresh();
  }
  const [actionMsg, setActionMsg] = useState<string | null>(null);
  const [detector, setDetector] = useState("");
  const [image, setImage] = useState("");
  const detectors: string[] = host.data?.detectors ?? [];
  const selected = detectors.includes(detector) ? detector : detectors[0];
  async function readImage() {
    setBusy("image");
    setImage("");
    setActionMsg(null);
    const res = await ipcPost("/api/ipc/host/image", { key: `${selected}.输出图像` });
    setBusy(null);
    if (res.ok) {
      setImage(res.data.src || "");
      if (!res.data.src) setActionMsg(res.data.message || "暂无图像");
    } else setActionMsg(res.error || "暂无图像");
  }

  const [inspectedPoint, setInspectedPoint] = useState<WaveformPoint | null>(null);


  const [busy, setBusy] = useState<string | null>(null);
  async function handleHostAction(kind: "start" | "stop" | "verify" | "preflight") {
    if (busy) return;
    setBusy(kind);
    setActionMsg(null);
    const res = await ipcPost(`/api/ipc/host/${kind}`, kind === "start" ? { run: true } : {})
      .finally(() => setBusy(null));
    const data = res.data as Record<string, any> | undefined;
    if (res.ok) {
      setActionMsg(
        kind === "start"
          ? (data?.already_running
              ? `已复用运行中的宿主并${data?.opened ? "打开" : ""}启动工程：`
              : "宿主已启动：") +
            `${data?.host_state?.project || context.project}，工作状态已确认。` +
            (data?.host_state?.components_count === 0 ? "未发现运行组件，请按需检查服务。" : "")
          : kind === "stop"
          ? "已发送安全停机指令。"
          : kind === "preflight"
          ? (data?.warnings_count
              ? `工程诊断：${data.warnings_count} 项提示，不阻止启动。${data.warnings.join("；")}`
              : "工程诊断完成，未发现启动障碍。")
          : `运行检查通过：${data?.project}，通信正常，读取到 ${data?.components?.length ?? 0} 个组件。`
      );
      void refreshAll();
      return;
    }
    if (kind === "preflight") {
      const errors = Array.isArray(data?.errors) ? data!.errors : [];
      const missing = Array.isArray(data?.missing_resources) ? data!.missing_resources : [];
      const detail = [
        ...errors.map((x: any) => String(x)),
        ...missing.map((x: any) => `缺少资源：${String(x)}`),
      ].join("；");
      setActionMsg(`工程诊断未通过${detail ? "：" + detail : ""}${res.error && !detail ? "：" + res.error : ""}`);
      return;
    }
    if (kind === "verify") {
      const checks = Array.isArray(data?.checks) ? data!.checks : [];
      const processCheck = checks.find((item: any) => item?.name === "process");
      if (processCheck && !processCheck.ok) {
        setActionMsg(
          "宿主尚未启动，请先点击「启动宿主」。"
        );
        return;
      }
      const labels: Record<string, string> = {
        process: "宿主进程",
        target_project: "目标工程",
        project_identity: "当前工程",
        runtime_transport: "运行传输",
        component_tree: "组件树",
      };
      const failed = checks.filter((item: any) => !item.ok && item.required !== false);
      const detail = failed
        .map((item: any) => `${labels[item.name] || item.name}：${item.detail || "未通过"}`)
        .join("；");
      setActionMsg(`运行检查未通过${detail ? "：" + detail : ""}${res.error && !detail ? "：" + res.error : ""}`);
      return;
    }
    if (kind === "start") {
      const errors = Array.isArray(data?.errors) ? data!.errors : [];
      const missing = Array.isArray(data?.missing_resources) ? data!.missing_resources : [];
      const detail = [
        ...errors.map((x: any) => String(x)),
        ...missing.map((x: any) => `缺少资源：${String(x)}`),
      ].join("；");
      setActionMsg(`${res.error || "启动失败"}${detail ? "：" + detail : ""}`);
      return;
    }
    setActionMsg(res.error || "操作失败");
  }

  const exeReady = Boolean(context.paths?.exe_exists);

  return (
    <div className="space-y-5">
      <PluginQuickTools onOpenTools={onOpenTools} />
      {/* Unconfigured Path Banner */}
      {(!exeReady || !context.project) && (
        <div className="flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-amber-200 bg-amber-50/80 px-4 py-3 text-xs text-amber-900">
          <div>
            <strong>本机环境尚未完成绑定：</strong>
            {!exeReady && "未在当前 bin_dir 检测到 MVPlatform.exe；"}
            {!context.project && "尚未绑定本机锁定工程。"}
          </div>
          <Button variant="secondary" size="sm" onClick={onOpenSettings}>
            前往本机设置
          </Button>
        </div>
      )}

      {/* Top 3-State Health Dashboard + Host Control */}
      <Card>
        <div className="flex flex-wrap items-center justify-between gap-4">
          <div className="flex items-center gap-3">
            <div className="flex h-10 w-10 shrink-0 items-center justify-center rounded-xl bg-zinc-900 text-white">
              <ShieldCheck className="h-5 w-5" />
            </div>
            <div>
              <div className="flex items-center gap-2">
                <span className="text-base font-semibold text-zinc-900">
                  {context.project || "未绑定工程"}
                </span>
                <Badge tone={hostRunning ? "success" : "neutral"}>
                  {hostRunning === null ? unknown : hostRunning ? "MVPlatform 运行中" : "MVPlatform 未运行"}
                </Badge>
              </div>
              <p className="mt-0.5 text-xs text-zinc-500">
                配合本机 MVP/QApp 视觉端运行的自动化代理仪表盘 · 实时监控健康状态与波形趋势
              </p>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <Button variant="primary" size="sm" disabled={!!busy || !!hostReady || !context.project} onClick={() => handleHostAction("start")}>
              <Play className="h-3.5 w-3.5" />
              {busy === "start" ? "正在启动…" : hostRunning && !hostReady ? "打开并运行工程" : "启动宿主"}
            </Button>
            <Button variant="secondary" size="sm" disabled={!!busy || !context.project} onClick={() => handleHostAction("preflight")}>
              <CheckCircle2 className="h-3.5 w-3.5" />
              工程诊断
            </Button>
            <Button
              variant="secondary"
              size="sm"
              disabled={!hostRunning || !!busy}
              onClick={() => handleHostAction("verify")}
            >
              <CheckCircle2 className="h-3.5 w-3.5" />
              运行检查
            </Button>
            <Button variant="danger" size="sm" disabled={!!busy || hostRunning === false} onClick={() => handleHostAction("stop")}>
              <Square className="h-3.5 w-3.5" />
              安全停机
            </Button>
            <Button variant="ghost" size="sm" onClick={refreshAll}>
              <RefreshCw className="h-3.5 w-3.5" />
              刷新
            </Button>
          </div>
        </div>

        {hostRunning && selected && context.project && <div className="mt-3">
          <div className="flex items-center gap-2">
            <select aria-label="图像来源" className="rounded-lg border border-zinc-200 bg-white p-2 text-xs"
              value={selected} disabled={!!busy} onChange={e => { setDetector(e.target.value); setImage(""); }}>
              {detectors.map(d => <option key={d}>{d}</option>)}
            </select>
            <Button variant="secondary" size="sm" disabled={!!busy} onClick={readImage}>读取图像</Button>
            {image && <Button variant="ghost" size="sm" onClick={() => setImage("")}>收起</Button>}
          </div>
          {image && <img className="mt-2 max-h-96 max-w-full rounded-lg" src={image} alt="检测器快照" />}
        </div>}
        {!hostRunning && !host.loading && (
          <p className="mt-3 rounded-xl border border-amber-200 bg-amber-50 px-3.5 py-2 text-xs leading-relaxed text-amber-900">
            {context.project ? "可直接启动宿主。相机按工程配置运行，连线和资源提示可在「工程诊断」中查看。" : "请先在「本机设置」中绑定工程。"}
          </p>
        )}
        {actionMsg && (
          <div className="mt-3 rounded-xl border border-zinc-200 bg-zinc-50 px-3.5 py-2 text-xs leading-relaxed text-zinc-700">
            {actionMsg}
          </div>
        )}

        <div className="mt-5 grid grid-cols-1 gap-3 md:grid-cols-3">
          <div className="flex items-center justify-between rounded-xl border border-zinc-200/80 bg-[#FAFAFA] px-4 py-3">
            <div>
              <div className="text-[11px] font-medium text-zinc-400">MVPLATFORM HOST</div>
              <div className="mt-0.5 text-xs font-semibold text-zinc-900">
                {hostRunning === null ? unknown : hostRunning ? `运行中 (PID ${hostPid ?? "-"})` : "未运行"}
              </div>
              <div className="mt-0.5 truncate text-[11px] text-zinc-500">
                {hostErr || (exeReady ? "MVPlatform.exe 路径有效" : "待配置 bin_dir")}
              </div>
              {hostRunning && (
                <div className="mt-0.5 truncate text-[11px] text-zinc-500">
                  工程：{hostProject || "未加载"} · 工作状态：{hostWork || "未知"}
                  {!hostReady && <span className="ml-1 text-amber-700">（工程未运行）</span>}
                </div>
              )}
            </div>
            <span className={`h-2.5 w-2.5 rounded-full ${hostRunning ? "bg-emerald-500" : "bg-zinc-300"}`} />
          </div>

          <div className="flex items-center justify-between rounded-xl border border-zinc-200/80 bg-[#FAFAFA] px-4 py-3">
            <div>
              <div className="flex items-center gap-1 text-[11px] font-medium text-zinc-400">
                <Cpu className="h-3 w-3" />
                LOCAL DAEMON
              </div>
              <div className="mt-0.5 text-xs font-semibold text-zinc-900">
                {context.daemon_running === null ? "状态未知" : context.daemon_running ? `在线 · 127.0.0.1:${context.daemon_port}` : "未启动"}
              </div>
              <div className="mt-0.5 text-[11px] text-zinc-500">
                {context.daemon_pid ? `PID ${context.daemon_pid}` : "在「代理与任务」中启停"}
              </div>
            </div>
            <span className={`h-2.5 w-2.5 rounded-full ${context.daemon_running ? "bg-emerald-500" : "bg-zinc-300"}`} />
          </div>

          <div className="flex items-center justify-between rounded-xl border border-zinc-200/80 bg-[#FAFAFA] px-4 py-3">
            <div>
              <div className="flex items-center gap-1 text-[11px] font-medium text-zinc-400">
                <Server className="h-3 w-3" />
                HUB RUNNER
              </div>
              <div className="mt-0.5 text-xs font-semibold text-zinc-900">
                {context.runner_error ? "异常停止" : context.freeze_remote_jobs
                  ? "生产冻结（禁止接单）"
                  : context.runner_running
                  ? "轮询接单中"
                  : "未启动"}
              </div>
              <div className="mt-0.5 truncate text-[11px] text-zinc-500">
                {context.hub_server || "未绑定 Hub 地址"}
              </div>
            </div>
            <span
              className={`h-2.5 w-2.5 rounded-full ${
                context.freeze_remote_jobs
                  ? "bg-amber-500"
                  : context.runner_running
                  ? "bg-emerald-500"
                  : "bg-zinc-300"
              }`}
            />
          </div>
        </div>
      </Card>

      {/* Full-Width Interactive Pannable Waveform Card */}
      {configured && monitor.data ? <MonitorPlots key={context.project} project={context.project} config={monitor.data}
        history={false} fps={context.desktop?.wave_fps ?? 60}/> : <Card>
        <SectionTitle
          title="缓存样本预览"
          subtitle="固定步距时间轴 · 左右拖拽浏览不同时间段 · 悬停查看数值 · 双击任意点查看对应图像"
          right={
            <Button variant="ghost" size="sm" onClick={refreshAll}>
              <RefreshCw className="h-3.5 w-3.5" />
              同步数据
            </Button>
          }
        />
        <p className="mb-3 text-xs text-zinc-600">此处自动选取样本数值。请在「数据监测」指定属性和波形组。</p>
        {monitor.error || wave.error ? <p className="text-xs text-rose-700">{monitor.error || wave.error}</p> : <InteractiveWaveform
          fps={context.desktop?.wave_fps ?? 60}
          points={wave.data?.points ?? []}
          unit={wave.data?.unit ?? "ms"}
          loading={wave.loading}
          onInspectPoint={setInspectedPoint}
        />}
      </Card>}

      {/* Host Log Tail */}
      <Card>
        <SectionTitle
          title="宿主运行日志流（只读）"
          subtitle="直接读取本地 MVPlatform 日志尾部"
          right={
            <span className="inline-flex flex-wrap items-center gap-2 text-xs text-zinc-500">
              <Terminal className="h-3.5 w-3.5" />
              <span>最近 {logs.length} 行</span>
              {!rawLogs && filteredLogs > 0 && (
                <span className="rounded-full bg-zinc-100 px-2 py-0.5 text-[10px] text-zinc-600">
                  已过滤 {filteredLogs} 条例行日志
                </span>
              )}
              <button
                type="button"
                className="rounded-lg border border-zinc-200 bg-white px-2 py-1 text-[10px] text-zinc-600 hover:bg-zinc-50"
                onClick={() => setRawLogs((v) => !v)}
              >
                {rawLogs ? "过滤例行请求" : "显示原始日志"}
              </button>
            </span>
          }
        />
        <div className="max-h-52 overflow-y-auto rounded-xl bg-zinc-950 p-4 font-mono text-xs leading-relaxed text-zinc-200">
          {logs.length === 0 ? (
            <div className="text-zinc-500">
              {logErr || "暂无日志输出（未检测到本机 MVPlatform 日志文件）"}
            </div>
          ) : (
            logs.map((line, i) => (
              <div
                key={i}
                className={
                  line.includes("ERROR") || line.includes("WARN")
                    ? "text-amber-300"
                    : "text-zinc-300"
                }
              >
                {line}
              </div>
            ))
          )}
        </div>
      </Card>

      {/* Double-Click Point Image Inspector Modal */}
      {inspectedPoint && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4 backdrop-blur-xs"
          onClick={() => setInspectedPoint(null)}
        >
          <div
            className="w-full max-w-2xl rounded-2xl border border-zinc-200 bg-white p-5 shadow-xl"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="mb-3 flex items-center justify-between">
              <div className="flex items-center gap-2">
                <ImageIcon className="h-4 w-4 text-zinc-600" />
                <span className="font-mono text-sm font-semibold text-zinc-900">
                  {inspectedPoint.capture_id}
                </span>
                <Badge tone={inspectedPoint.status === "NG" ? "danger" : "success"}>
                  {inspectedPoint.status}
                </Badge>
              </div>
              <button
                type="button"
                onClick={() => setInspectedPoint(null)}
                className="rounded-lg p-1 text-zinc-400 hover:bg-zinc-100 hover:text-zinc-900"
              >
                <X className="h-4 w-4" />
              </button>
            </div>

            <div className="mb-3 grid grid-cols-3 gap-2 rounded-xl bg-zinc-50 p-3 text-xs">
              <div>
                <div className="text-[11px] text-zinc-400">采样数值</div>
                <div className="font-mono font-semibold text-zinc-900">
                  {inspectedPoint.value} {inspectedPoint.unit}
                </div>
              </div>
              <div>
                <div className="text-[11px] text-zinc-400">采样时间</div>
                <div className="font-mono text-zinc-800">{inspectedPoint.ts || "-"}</div>
              </div>
              <div>
                <div className="text-[11px] text-zinc-400">相机通道</div>
                <div className="font-mono text-zinc-800">{inspectedPoint.camera_id}</div>
              </div>
            </div>

            <div className="flex min-h-[280px] items-center justify-center overflow-hidden rounded-xl border border-zinc-200 bg-zinc-950">
              {inspectedPoint.image_path ? (
                <img
                  src={mediaUrl(inspectedPoint.image_path)}
                  alt={inspectedPoint.capture_id}
                  className="max-h-[420px] w-auto object-contain"
                />
              ) : (
                <div className="px-6 text-center text-xs text-zinc-400">
                  该采样点未记录关联图像文件路径（仅包含数值指标）。
                </div>
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
