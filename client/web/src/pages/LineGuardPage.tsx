import { useEffect, useState } from "react";
import {
  Camera,
  CheckCircle2,
  Pin,
  Play,
  RefreshCw,
  ShieldCheck,
  Square,
  Terminal,
} from "lucide-react";
import { IpcContext, ipcGet, ipcPost } from "../core/api";
import { Badge, Button, Card, SectionTitle } from "../components/ui";

interface BufferItem {
  capture_id: string;
  camera_id: string;
  status: "NG" | "OK";
  score: number;
  defect: string;
  ts: string;
  pinned: boolean;
}

const DEMO_BUFFER: BufferItem[] = [
  { capture_id: "cap_08491", camera_id: "Cam-Top-01", status: "NG", score: 0.42, defect: "焊锡偏移 · U14", ts: "07:56:18", pinned: true },
  { capture_id: "cap_08489", camera_id: "Cam-Side-02", status: "NG", score: 0.51, defect: "立碑嫌疑 · R208", ts: "07:55:42", pinned: false },
  { capture_id: "cap_08486", camera_id: "Cam-Top-01", status: "NG", score: 0.48, defect: "少锡 · C112", ts: "07:54:09", pinned: false },
  { capture_id: "cap_08484", camera_id: "Cam-Top-01", status: "OK", score: 0.98, defect: "正常放行", ts: "07:53:51", pinned: false },
  { capture_id: "cap_08482", camera_id: "Cam-Side-02", status: "OK", score: 0.99, defect: "正常放行", ts: "07:53:14", pinned: false },
  { capture_id: "cap_08479", camera_id: "Cam-Top-01", status: "NG", score: 0.39, defect: "异物遮挡 · J3", ts: "07:52:03", pinned: false },
];

const DEMO_LOGS = [
  "[07:56:18.412] [INFO] Frame #8491 grabbed (Cam-Top-01, 14.2ms)",
  "[07:56:18.458] [WARN] Defect detected at U14 (offset=0.42mm > tol=0.30mm) -> NG pulse sent",
  "[07:56:18.462] [INFO] RingBuffer saved cap_08491 (pinned=true)",
  "[07:56:21.104] [INFO] Frame #8492 grabbed -> OK (38.6ms total cycle)",
  "[07:56:23.890] [INFO] PLC Heartbeat ACK (Modbus TCP 192.168.10.20:502)",
];

export function LineGuardPage({ context }: { context: IpcContext }) {
  const [hostState, setHostState] = useState<"running" | "stopped" | "checking">("running");
  const [actionMsg, setActionMsg] = useState<string | null>(null);
  const [bufferItems, setBufferItems] = useState<BufferItem[]>(DEMO_BUFFER);
  const [logs, setLogs] = useState<string[]>(DEMO_LOGS);
  const [snapInfo, setSnapInfo] = useState({
    camera: "Cam-Top-01 (2448×2048)",
    cycleMs: "38.6 ms",
    lastTs: "07:56:23",
    result: "OK",
  });

  async function refreshAll() {
    const [stRes, logRes, bufRes] = await Promise.all([
      ipcGet("/api/ipc/host/state"),
      ipcGet("/api/ipc/host/logs?tail=30"),
      ipcGet("/api/ipc/buffer/list?limit=12"),
    ]);
    if (stRes.ok && stRes.data?.running !== undefined) {
      setHostState(stRes.data.running ? "running" : "stopped");
    }
    if (logRes.ok && Array.isArray(logRes.data?.lines)) {
      setLogs(logRes.data.lines);
    }
    if (bufRes.ok && Array.isArray(bufRes.data?.items) && bufRes.data.items.length > 0) {
      setBufferItems(bufRes.data.items);
    }
  }

  useEffect(() => {
    void refreshAll();
  }, []);

  async function handleHostAction(kind: "start" | "stop" | "verify") {
    setActionMsg(null);
    const res = await ipcPost(`/api/ipc/host/${kind}`, kind === "start" ? { run: true } : {});
    if (res.ok) {
      if (kind === "start") setHostState("running");
      if (kind === "stop") setHostState("stopped");
      setActionMsg(
        kind === "start"
          ? "MVPlatform 宿主已启动并进入自动运行态。"
          : kind === "stop"
          ? "MVPlatform 宿主已安全停止。"
          : "宿主工程校验通过，流程与相机节点就绪。"
      );
    } else {
      setActionMsg(res.error || "操作未完成（当前处于离线演示态）");
    }
  }

  async function handleSnap() {
    const res = await ipcPost("/api/ipc/runtime/snap", { comp: "Camera1" });
    setSnapInfo((prev) => ({
      ...prev,
      lastTs: new Date().toTimeString().slice(0, 8),
      result: res.ok ? "OK (Live Snap)" : "OK (本地缓存帧)",
    }));
    setActionMsg(res.ok ? "已完成一次实时抓拍。" : "已刷新本地最新缓冲帧（MVPlatform 未连接）。");
  }

  async function togglePin(item: BufferItem) {
    const nextPinned = !item.pinned;
    setBufferItems((prev) =>
      prev.map((x) => (x.capture_id === item.capture_id ? { ...x, pinned: nextPinned } : x))
    );
    await ipcPost("/api/ipc/buffer/pin", {
      capture_id: item.capture_id,
      pinned: nextPinned,
      note: nextPinned ? "产线现场钉选保留" : "",
    });
  }

  const stages = [
    { name: "MVPlatform 宿主", detail: hostState === "running" ? "运行中 · PID 4182" : "已停止", ok: hostState === "running" },
    { name: "图像采集 (Grab)", detail: "2 台 GigE 相机在线", ok: true },
    { name: "算法推理 (Infer)", detail: "平均 24.1 ms / 帧", ok: true },
    { name: "PLC / IO 输出", detail: "192.168.10.20:502 心跳正常", ok: true },
  ];

  return (
    <div className="space-y-5">
      {/* Top Action & KPI Bar */}
      <Card>
        <div className="flex flex-wrap items-center justify-between gap-4">
          <div className="flex items-center gap-3">
            <div className="flex h-10 w-10 items-center justify-center rounded-xl bg-zinc-900 text-white">
              <ShieldCheck className="h-5 w-5" />
            </div>
            <div>
              <div className="flex items-center gap-2">
                <span className="text-base font-semibold text-zinc-900">{context.project}</span>
                <Badge tone={hostState === "running" ? "success" : "danger"}>
                  {hostState === "running" ? "产线运行中" : "宿主已停止"}
                </Badge>
              </div>
              <p className="mt-0.5 text-xs text-zinc-500">
                仅操作本机当前工位 · 禁止切换工程或修改部署配置
              </p>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <Button variant="primary" size="sm" onClick={() => handleHostAction("start")}>
              <Play className="h-3.5 w-3.5" />
              启动运行
            </Button>
            <Button variant="secondary" size="sm" onClick={() => handleHostAction("verify")}>
              <CheckCircle2 className="h-3.5 w-3.5" />
              工程自检
            </Button>
            <Button variant="danger" size="sm" onClick={() => handleHostAction("stop")}>
              <Square className="h-3.5 w-3.5" />
              安全停机
            </Button>
            <Button variant="ghost" size="sm" onClick={refreshAll}>
              <RefreshCw className="h-3.5 w-3.5" />
              刷新
            </Button>
          </div>
        </div>

        {actionMsg && (
          <div className="mt-3 rounded-xl border border-zinc-200 bg-zinc-50 px-3.5 py-2 text-xs text-zinc-700">
            {actionMsg}
          </div>
        )}

        {/* 4-Stage Pipeline Health Strip */}
        <div className="mt-5 grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
          {stages.map((s, idx) => (
            <div
              key={s.name}
              className="flex items-center justify-between rounded-xl border border-zinc-200/80 bg-[#FAFAFA] px-3.5 py-2.5"
            >
              <div>
                <div className="text-[11px] font-medium text-zinc-400">STAGE 0{idx + 1}</div>
                <div className="mt-0.5 text-xs font-semibold text-zinc-900">{s.name}</div>
                <div className="mt-0.5 text-[11px] text-zinc-500">{s.detail}</div>
              </div>
              <span
                className={`h-2.5 w-2.5 rounded-full ${
                  s.ok ? "bg-emerald-500" : "bg-rose-500"
                }`}
              />
            </div>
          ))}
        </div>
      </Card>

      {/* Middle Split: Live Snap + NG Collage Wall */}
      <div className="grid grid-cols-1 gap-5 lg:grid-cols-12">
        {/* Live Snap Card */}
        <Card className="lg:col-span-5">
          <SectionTitle
            title="实时抓拍观测"
            subtitle="单帧触发观测（不改写工程参数）"
            right={
              <Button variant="secondary" size="sm" onClick={handleSnap}>
                <Camera className="h-3.5 w-3.5" />
                立即抓拍
              </Button>
            }
          />
          <div className="relative flex aspect-[4/3] items-center justify-center overflow-hidden rounded-xl border border-zinc-200 bg-zinc-950 text-zinc-400">
            {/* Simulated industrial AOI inspection reticle */}
            <div className="absolute inset-4 rounded-lg border border-emerald-400/40" />
            <div className="absolute left-6 top-6 rounded-full bg-black/60 px-2.5 py-1 font-mono text-[11px] text-emerald-400">
              {snapInfo.camera} · {snapInfo.lastTs}
            </div>
            <div className="text-center">
              <div className="mx-auto mb-2 flex h-12 w-12 items-center justify-center rounded-2xl border border-zinc-800 bg-zinc-900">
                <Camera className="h-5 w-5 text-zinc-400" />
              </div>
              <div className="text-xs font-medium text-zinc-300">AOI 工位实时图像帧</div>
              <div className="mt-1 font-mono text-[11px] text-zinc-500">
                节拍 {snapInfo.cycleMs} · 判定 {snapInfo.result}
              </div>
            </div>
          </div>

          <div className="mt-4 grid grid-cols-3 gap-2 text-center">
            <div className="rounded-xl bg-zinc-50 p-2.5">
              <div className="text-[11px] text-zinc-500">本班 OK</div>
              <div className="mt-0.5 font-mono text-base font-semibold text-zinc-900">12,480</div>
            </div>
            <div className="rounded-xl bg-rose-50/60 p-2.5">
              <div className="text-[11px] text-rose-600">本班 NG</div>
              <div className="mt-0.5 font-mono text-base font-semibold text-rose-700">37</div>
            </div>
            <div className="rounded-xl bg-emerald-50/60 p-2.5">
              <div className="text-[11px] text-emerald-700">直通良率</div>
              <div className="mt-0.5 font-mono text-base font-semibold text-emerald-800">99.70%</div>
            </div>
          </div>
        </Card>

        {/* NG Buffer Collage */}
        <Card className="lg:col-span-7">
          <SectionTitle
            title="环形缓冲与 NG 拼图墙"
            subtitle="异常帧自动留存，支持现场一键钉选防覆盖（buffer pin）"
            right={<Badge tone="neutral">最近 {bufferItems.length} 帧</Badge>}
          />
          <div className="grid grid-cols-2 gap-3 sm:grid-cols-3">
            {bufferItems.map((item) => (
              <div
                key={item.capture_id}
                className="group relative flex flex-col justify-between rounded-xl border border-zinc-200/80 bg-[#FAFAFA] p-3 transition-colors hover:border-zinc-300"
              >
                <div className="flex items-center justify-between">
                  <Badge tone={item.status === "NG" ? "danger" : "success"}>{item.status}</Badge>
                  <button
                    type="button"
                    onClick={() => togglePin(item)}
                    title={item.pinned ? "取消钉选" : "钉选保留"}
                    className={`rounded-lg p-1 transition-colors ${
                      item.pinned
                        ? "bg-zinc-900 text-white"
                        : "text-zinc-400 hover:bg-zinc-200 hover:text-zinc-700"
                    }`}
                  >
                    <Pin className="h-3.5 w-3.5" />
                  </button>
                </div>
                <div className="my-3 flex h-16 items-center justify-center rounded-lg border border-dashed border-zinc-200 bg-white font-mono text-[11px] text-zinc-400">
                  {item.capture_id}
                </div>
                <div>
                  <div className="truncate text-xs font-medium text-zinc-900">{item.defect}</div>
                  <div className="mt-0.5 flex items-center justify-between font-mono text-[11px] text-zinc-500">
                    <span>{item.camera_id}</span>
                    <span>{item.ts}</span>
                  </div>
                </div>
              </div>
            ))}
          </div>
        </Card>
      </div>

      {/* Bottom: Host Logs */}
      <Card>
        <SectionTitle
          title="宿主运行日志尾部"
          subtitle="对应 vision host logs（只读看护）"
          right={
            <span className="inline-flex items-center gap-1 text-xs text-zinc-500">
              <Terminal className="h-3.5 w-3.5" />
              自动保留最近 40 行
            </span>
          }
        />
        <div className="max-h-48 overflow-y-auto rounded-xl bg-zinc-950 p-4 font-mono text-xs leading-relaxed text-zinc-200">
          {logs.map((line, i) => (
            <div
              key={i}
              className={
                line.includes("[WARN]") || line.includes("[ERROR]")
                  ? "text-amber-300"
                  : "text-zinc-300"
              }
            >
              {line}
            </div>
          ))}
        </div>
      </Card>
    </div>
  );
}
