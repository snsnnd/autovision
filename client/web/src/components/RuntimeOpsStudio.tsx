import { useEffect, useState } from "react";
import { Cpu, HardDrives, Image as ImageIcon, Terminal } from "@phosphor-icons/react";
import { bridgeApi, mediaUrl } from "../api";
import { CapsuleButton, SectionRow, SegmentedPill, StatusPill } from "./Primitives";

interface AdapterItem {
  id: string;
  name: string;
  kind: string;
  description: string;
  capabilities: string[];
  healthy: boolean;
}

export function RuntimeOpsStudio({
  selectedProject,
  onNotify,
}: {
  selectedProject: string;
  onNotify: (msg: string, tone?: "ok" | "error") => void;
}) {
  const [subTab, setSubTab] = useState<"adapters" | "devices" | "snap" | "cli">("adapters");

  const [adapters, setAdapters] = useState<AdapterItem[]>([]);
  const [runtimeState, setRuntimeState] = useState<{
    doctor?: { ok?: boolean; checks?: Array<{ name: string; ok: boolean; detail: string }> };
    host?: { running?: boolean; pid?: number };
    daemon?: { running?: boolean };
    history?: { events?: Array<{ ts: string; op: string; ok: boolean; duration_ms: number }> };
    flows?: { flows?: Array<{ name: string; description?: string; steps_count?: number }> };
  } | null>(null);

  // 硬件扫描
  const [devicesData, setDevicesData] = useState<{
    nics?: { nics?: Array<{ interface: string; ip: string; prefix: number; origin: string }> };
    cameras?: { cameras?: Array<Record<string, unknown>>; error?: string };
    serials?: { ports?: Array<Record<string, unknown>>; error?: string };
  } | null>(null);
  const [scanningDevices, setScanningDevices] = useState(false);

  // 抓拍与图像
  const [snapComp, setSnapComp] = useState("图像检测器-1");
  const [snapResult, setSnapResult] = useState<{ path?: string; text?: string } | null>(null);

  // 全能指令台
  const [cliCmd, setCliCmd] = useState("doctor");
  const [cliResult, setCliResult] = useState<string>("");
  const [cliRunning, setCliRunning] = useState(false);

  const loadRuntime = async () => {
    const [adpRes, rtRes] = await Promise.all([
      bridgeApi.get<{ adapters?: AdapterItem[] }>("/api/workbench/adapters"),
      bridgeApi.get<typeof runtimeState>("/api/runtime/state"),
    ]);
    if (adpRes.ok) setAdapters(adpRes.data.adapters || []);
    if (rtRes.ok) setRuntimeState(rtRes.data);
  };

  useEffect(() => {
    void loadRuntime();
  }, []);

  const handleScanDevices = async () => {
    setScanningDevices(true);
    try {
      const res = await bridgeApi.get<typeof devicesData>("/api/devices/scan");
      if (res.ok) {
        setDevicesData(res.data);
        onNotify("已完成本机网卡、相机与串口扫描", "ok");
      }
    } finally {
      setScanningDevices(false);
    }
  };

  const handleSnap = async () => {
    const res = await bridgeApi.post<{ image?: { path?: string } }>("/api/runtime/snap", {
      comp: snapComp.trim(),
      project: selectedProject || undefined,
    });
    if (res.ok) {
      setSnapResult({
        path: res.data.image?.path,
        text: res.text || JSON.stringify(res.data, null, 2),
      });
      onNotify("抓拍取图成功", "ok");
    } else {
      setSnapResult({ text: res.error || "取图失败（请确认视觉宿主在线）" });
      onNotify(res.error || "取图失败", "error");
    }
  };

  const runCustomCli = async (cmdOverride?: string) => {
    const cmdText = (cmdOverride ?? cliCmd).trim();
    if (!cmdText) return;
    setCliCmd(cmdText);
    setCliRunning(true);
    try {
      const res = await bridgeApi.post<unknown>("/api/cli/exec", { command: cmdText });
      setCliResult(JSON.stringify(res, null, 2));
    } finally {
      setCliRunning(false);
    }
  };

  return (
    <div className="h-full flex flex-col gap-4 overflow-hidden">
      <div className="flex items-center justify-between pb-2.5 border-b border-[#EFF0F4] shrink-0">
        <SegmentedPill
          layoutId="runtime-ops-subtab"
          value={subTab}
          onChange={setSubTab}
          options={[
            { value: "adapters", label: "引擎与环境" },
            { value: "devices", label: "相机与通讯" },
            { value: "snap", label: "实时抓拍" },
            { value: "cli", label: "全能指令台" },
          ]}
        />
        <CapsuleButton variant="subtle" onClick={() => void loadRuntime()}>
          刷新状态
        </CapsuleButton>
      </div>

      {subTab === "adapters" ? (
        <div className="flex-1 overflow-y-auto pr-1">
          <div className="max-w-[780px] space-y-6">
            <section>
              <div className="text-[13.5px] font-semibold text-[#111827] mb-1">引擎适配器架构（版本解耦）</div>
              <p className="text-[12px] text-[#6B7280] mb-3">
                工作台通过统一抽象对接视觉引擎，后续新增 ACP 或自研内核仅需追加适配器，界面无需重写。
              </p>
              <div className="grid grid-cols-2 gap-3">
                {adapters.map((a) => (
                  <div
                    key={a.id}
                    className={`rounded-[12px] border p-4 ${
                      a.kind === "active" ? "bg-[#EEF4FF] border-[#93C5FD]" : "bg-[#FAFBFD] border-[#E7E9EE]"
                    }`}
                  >
                    <div className="flex items-center justify-between mb-1.5">
                      <span className="text-[13.5px] font-semibold text-[#111827]">{a.name}</span>
                      <StatusPill
                        status={a.kind === "active" ? (a.healthy ? "ok" : "warn") : "neutral"}
                        label={a.kind === "active" ? (a.healthy ? "运行可用" : "部分就绪") : "预留扩展"}
                      />
                    </div>
                    <p className="text-[12px] text-[#6B7280] leading-relaxed">{a.description}</p>
                  </div>
                ))}
              </div>
            </section>

            <section>
              <div className="text-[13.5px] font-semibold text-[#111827] mb-1">环境体检与守护状态</div>
              <SectionRow
                title="视觉宿主进程"
                subtitle={runtimeState?.host?.running ? `在线 · PID ${runtimeState.host.pid}` : "当前离线"}
                borderTop={false}
              >
                <StatusPill
                  status={runtimeState?.host?.running ? "ok" : "neutral"}
                  label={runtimeState?.host?.running ? "在线" : "离线"}
                />
              </SectionRow>
              <SectionRow
                title="常驻后台服务（Daemon）"
                subtitle={runtimeState?.daemon?.running ? "常驻内存服务运行中" : "未启动，按需直连执行"}
              >
                <StatusPill
                  status={runtimeState?.daemon?.running ? "ok" : "neutral"}
                  label={runtimeState?.daemon?.running ? "运行中" : "未启动"}
                />
              </SectionRow>
              <SectionRow
                title="本地流程宏（Flows）"
                subtitle={`已保存 ${(runtimeState?.flows?.flows || []).length} 个自动化宏`}
              >
                <span className="text-[12.5px] text-[#6B7280]">
                  最近审计记录 {(runtimeState?.history?.events || []).length} 条
                </span>
              </SectionRow>
            </section>
          </div>
        </div>
      ) : null}

      {subTab === "devices" ? (
        <div className="flex-1 overflow-y-auto pr-1 space-y-5">
          <div className="max-w-[780px] space-y-4">
            <div className="flex items-center justify-between">
              <div>
                <h2 className="text-[15px] font-semibold text-[#111827]">现场网卡、MVS 相机与串口探测</h2>
                <p className="text-[12px] text-[#6B7280]">快速排查现场网段、GigE 相机连接和通讯端口</p>
              </div>
              <CapsuleButton variant="primary" disabled={scanningDevices} onClick={() => void handleScanDevices()}>
                <HardDrives size={14} /> {scanningDevices ? "扫描中..." : "立即扫描硬件"}
              </CapsuleButton>
            </div>

            {devicesData ? (
              <div className="space-y-4">
                <div className="border-t border-[#F1F2F5] pt-3">
                  <div className="text-[13px] font-semibold text-[#111827] mb-2">
                    本机 IPv4 网卡 ({(devicesData.nics?.nics || []).length})
                  </div>
                  <div className="divide-y divide-[#F5F6F8]">
                    {(devicesData.nics?.nics || []).map((n) => (
                      <div key={`${n.interface}-${n.ip}`} className="py-2 flex items-center justify-between text-[12.5px]">
                        <span className="text-[#111827]">{n.interface}</span>
                        <span className="font-mono-code text-[#4B5563]">
                          {n.ip}/{n.prefix} ({n.origin})
                        </span>
                      </div>
                    ))}
                  </div>
                </div>

                <div className="border-t border-[#F1F2F5] pt-3">
                  <div className="text-[13px] font-semibold text-[#111827] mb-1">MVS GigE 相机</div>
                  <div className="text-[12px] text-[#6B7280]">
                    {devicesData.cameras?.error || `发现 ${(devicesData.cameras?.cameras || []).length} 台设备`}
                  </div>
                </div>
              </div>
            ) : (
              <div className="py-12 text-center text-[13px] text-[#9CA3AF]">
                <Cpu size={24} className="mx-auto mb-2 opacity-60" />
                点击右上角「立即扫描硬件」检测本机工业网卡与相机
              </div>
            )}
          </div>
        </div>
      ) : null}

      {subTab === "snap" ? (
        <div className="flex-1 flex flex-col gap-3 overflow-hidden">
          <div className="flex items-center gap-2 shrink-0">
            <input
              value={snapComp}
              onChange={(e) => setSnapComp(e.target.value)}
              placeholder="输入运行中组件名，如 图像检测器-1"
              className="w-[260px] rounded-full border border-[#D7DAE0] bg-white px-4 py-1.5 text-[12.5px] outline-none"
            />
            <CapsuleButton variant="primary" onClick={() => void handleSnap()}>
              <ImageIcon size={14} /> 抓取运行帧
            </CapsuleButton>
          </div>
          <div className="flex-1 rounded-[12px] border border-[#E7E9EE] bg-[#FAFBFD] p-4 overflow-auto flex items-center justify-center">
            {snapResult?.path ? (
              <img src={mediaUrl(snapResult.path)} alt="实时抓拍帧" className="max-h-full rounded-[8px] object-contain" />
            ) : (
              <pre className="text-[12px] text-[#6B7280] font-mono-code whitespace-pre-wrap">
                {snapResult?.text || "宿主在线时可直接采集组件实时画面并叠加矢量 Shape"}
              </pre>
            )}
          </div>
        </div>
      ) : null}

      {subTab === "cli" ? (
        <div className="flex-1 flex flex-col gap-3 min-h-0 overflow-hidden">
          <div className="flex items-center gap-2 shrink-0 flex-wrap">
            {["doctor", "onboard --lite", "project list", "catalog list --summary", "history stats", "state status"].map(
              (preset) => (
                <CapsuleButton key={preset} variant="subtle" onClick={() => void runCustomCli(preset)}>
                  {preset}
                </CapsuleButton>
              )
            )}
          </div>

          <form
            onSubmit={(e) => {
              e.preventDefault();
              void runCustomCli();
            }}
            className="flex items-center gap-2 shrink-0"
          >
            <div className="flex-1 flex items-center gap-2 rounded-full border border-[#D7DAE0] bg-[#FAFBFD] px-3.5 py-1.5">
              <Terminal size={15} className="text-[#6B7280]" />
              <input
                value={cliCmd}
                onChange={(e) => setCliCmd(e.target.value)}
                placeholder="输入任意 vcli 子命令（例如 project info Demo 或 algo list --category locate）"
                className="flex-1 bg-transparent font-mono-code text-[12.5px] outline-none"
              />
            </div>
            <CapsuleButton type="submit" variant="primary" disabled={cliRunning}>
              {cliRunning ? "执行中..." : "执行指令"}
            </CapsuleButton>
          </form>

          <pre className="flex-1 overflow-auto rounded-[12px] border border-[#E7E9EE] bg-[#FAFBFD] p-4 font-mono-code text-[11.5px] leading-relaxed text-[#1F2937] selectable-text">
            {cliResult || "支持全部 26 个核心命令行能力；点击上方快捷预设或直接输入命令执行。"}
          </pre>
        </div>
      ) : null}
    </div>
  );
}
