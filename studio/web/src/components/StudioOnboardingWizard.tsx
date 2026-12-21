import React, { useEffect, useState } from "react";
import {
  CheckCircle2,
  Cpu,
  FolderSearch,
  Server,
  Sparkles,
  UserCheck,
  X,
} from "lucide-react";
import { StudioContext, WorkspaceProbe, studioPost } from "../core/api";
import { Badge, Button } from "./ui";

export function StudioOnboardingWizard({
  open,
  canClose,
  context,
  onClose,
  onCompleted,
}: {
  open: boolean;
  canClose: boolean;
  context: StudioContext | null;
  onClose: () => void;
  onCompleted: (nextCtx: StudioContext) => void;
}) {
  const [step, setStep] = useState<1 | 2 | 3>(1);
  const [engineerName, setEngineerName] = useState("");
  const [binDir, setBinDir] = useState("");
  const [projectDir, setProjectDir] = useState("");
  const [stateDir, setStateDir] = useState("");
  const [hubServer, setHubServer] = useState("");
  const [hubToken, setHubToken] = useState("");
  const [probe, setProbe] = useState<WorkspaceProbe | null>(null);
  const [probing, setProbing] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    if (!open || !context) return;
    setEngineerName(
      context.engineer_name === "未设置工程师姓名" ? "" : context.engineer_name
    );
    setBinDir(context.workspace.bin_dir || "");
    setProjectDir(context.workspace.project_dir || "");
    setStateDir(context.workspace.state_dir || "");
    setHubServer(context.hub_server || "");
    setProbe(context.workspace);
    setError("");
  }, [open, context]);

  if (!open) return null;

  const handleProbe = async () => {
    setProbing(true);
    setError("");
    const res = await studioPost<WorkspaceProbe>("/api/studio/workspace/probe", {
      bin_dir: binDir,
      project_dir: projectDir,
      state_dir: stateDir,
    });
    setProbing(false);
    if (res.ok && res.data) {
      setProbe(res.data);
    } else {
      setError(res.error || "目录探测失败");
    }
  };

  const handleComplete = async () => {
    setSaving(true);
    setError("");
    const res = await studioPost<{ saved_to: string; context: StudioContext }>(
      "/api/studio/onboarding/complete",
      {
        engineer_name: engineerName.trim() || "视觉工程师",
        bin_dir: binDir.trim(),
        project_dir: projectDir.trim(),
        state_dir: stateDir.trim(),
        hub_server: hubServer.trim(),
        hub_token: hubToken.trim(),
      }
    );
    setSaving(false);
    if (res.ok && res.data?.context) {
      onCompleted(res.data.context);
    } else {
      setError(res.error || "保存配置失败");
    }
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-zinc-950/45 p-4 backdrop-blur-sm">
      <div className="w-full max-w-2xl overflow-hidden rounded-3xl border border-zinc-200 bg-[#FAF9F6] shadow-2xl">
        {/* Top Banner */}
        <div className="flex items-center justify-between border-b border-zinc-200/80 bg-white px-6 py-5">
          <div className="flex items-center gap-3">
            <div className="flex h-10 w-10 items-center justify-center rounded-2xl bg-zinc-900 text-white">
              <Cpu className="h-5 w-5" />
            </div>
            <div>
              <div className="flex items-center gap-2">
                <h2 className="text-base font-semibold text-zinc-900">
                  初始化 AutoVision Engineer Studio
                </h2>
                <Badge tone="dark">首次启动引导</Badge>
              </div>
              <p className="mt-0.5 text-xs text-zinc-500">
                配置本地工程目录、工程师身份与可选 Hub 服务端连接（写入 studio_client.json）
              </p>
            </div>
          </div>
          {canClose && (
            <button
              type="button"
              onClick={onClose}
              className="rounded-xl p-1.5 text-zinc-400 hover:bg-zinc-100 hover:text-zinc-800"
            >
              <X className="h-4 w-4" />
            </button>
          )}
        </div>

        {/* Step Indicator */}
        <div className="grid grid-cols-3 border-b border-zinc-200/70 bg-zinc-50/80 px-6 py-3">
          {[
            { n: 1 as const, label: "1. 工程师身份", icon: UserCheck },
            { n: 2 as const, label: "2. 本地工作区探测", icon: FolderSearch },
            { n: 3 as const, label: "3. Hub / 工控机接入", icon: Server },
          ].map((s) => {
            const Icon = s.icon;
            const active = step === s.n;
            const done = step > s.n;
            return (
              <button
                key={s.n}
                type="button"
                onClick={() => setStep(s.n)}
                className={`flex items-center gap-2 rounded-xl px-3 py-2 text-xs font-medium transition-colors ${
                  active
                    ? "bg-white text-zinc-900 shadow-sm"
                    : done
                    ? "text-emerald-700"
                    : "text-zinc-500 hover:text-zinc-800"
                }`}
              >
                {done ? (
                  <CheckCircle2 className="h-4 w-4 text-emerald-600" />
                ) : (
                  <Icon className="h-4 w-4" />
                )}
                <span>{s.label}</span>
              </button>
            );
          })}
        </div>

        {/* Step Body */}
        <div className="min-h-[270px] space-y-4 px-6 py-5">
          {step === 1 && (
            <div className="space-y-4">
              <div>
                <label className="block text-xs font-semibold text-zinc-800">
                  工程师姓名 / 代号
                </label>
                <p className="mt-0.5 text-[11px] text-zinc-500">
                  用于标注 Agent 操作审计、经验沉淀（Memo）作者以及产线发布记录。
                </p>
                <input
                  value={engineerName}
                  onChange={(e) => setEngineerName(e.target.value)}
                  placeholder="例如：张工 / Vision-RD-01"
                  className="mt-2 w-full rounded-xl border border-zinc-200 bg-white px-3.5 py-2.5 text-sm focus:border-zinc-900 focus:outline-none"
                />
              </div>
              <div className="rounded-2xl border border-zinc-200/80 bg-white p-4">
                <div className="flex items-center gap-2 text-xs font-semibold text-zinc-800">
                  <Sparkles className="h-4 w-4 text-zinc-700" />
                  为什么需要这一步？
                </div>
                <p className="mt-1.5 text-xs leading-relaxed text-zinc-600">
                  Engineer Studio 默认采用“配置文件驱动首次引导”：当本地不存在{" "}
                  <code className="rounded bg-zinc-100 px-1 py-0.5 font-mono text-[11px]">
                    studio_client.json
                  </code>{" "}
                  时自动弹出此向导；保存后下次启动直接进入工作台。
                </p>
              </div>
            </div>
          )}

          {step === 2 && (
            <div className="space-y-3.5">
              <div className="grid grid-cols-1 gap-3">
                <div>
                  <label className="block text-xs font-semibold text-zinc-800">
                    MVPlatform 工程目录 (project_dir)
                  </label>
                  <input
                    value={projectDir}
                    onChange={(e) => setProjectDir(e.target.value)}
                    placeholder="例如：D:\MVPlatform\Projects"
                    className="mt-1.5 w-full rounded-xl border border-zinc-200 bg-white px-3 py-2 font-mono text-xs focus:border-zinc-900 focus:outline-none"
                  />
                </div>
                <div className="grid grid-cols-2 gap-3">
                  <div>
                    <label className="block text-xs font-semibold text-zinc-800">
                      MVPlatform 程序目录 (bin_dir)
                    </label>
                    <input
                      value={binDir}
                      onChange={(e) => setBinDir(e.target.value)}
                      placeholder="例如：C:\MVPlatform\bin"
                      className="mt-1.5 w-full rounded-xl border border-zinc-200 bg-white px-3 py-2 font-mono text-xs focus:border-zinc-900 focus:outline-none"
                    />
                  </div>
                  <div>
                    <label className="block text-xs font-semibold text-zinc-800">
                      本地状态与记忆目录 (state_dir)
                    </label>
                    <input
                      value={stateDir}
                      onChange={(e) => setStateDir(e.target.value)}
                      placeholder="留空使用默认 .autovision"
                      className="mt-1.5 w-full rounded-xl border border-zinc-200 bg-white px-3 py-2 font-mono text-xs focus:border-zinc-900 focus:outline-none"
                    />
                  </div>
                </div>
              </div>

              <div className="flex items-center justify-between rounded-2xl border border-zinc-200 bg-white px-4 py-3">
                <div className="flex flex-wrap items-center gap-2">
                  <Badge tone={probe?.project_dir_exists ? "success" : "warn"}>
                    工程目录：{probe?.project_dir_exists ? "已就绪" : "待确认"}
                  </Badge>
                  <Badge tone={probe?.exe_exists ? "success" : "neutral"}>
                    可执行程序：{probe?.exe_exists ? "已检出" : "纯离线分析"}
                  </Badge>
                  <Badge tone="info">
                    扫描到 {probe?.local_projects.length ?? 0} 个工程
                  </Badge>
                </div>
                <Button size="sm" variant="secondary" disabled={probing} onClick={handleProbe}>
                  {probing ? "探测中..." : "重新探测"}
                </Button>
              </div>
            </div>
          )}

          {step === 3 && (
            <div className="space-y-4">
              <div>
                <label className="block text-xs font-semibold text-zinc-800">
                  AutoVision Hub 服务端地址（可选，离线调试可留空）
                </label>
                <input
                  value={hubServer}
                  onChange={(e) => setHubServer(e.target.value)}
                  placeholder="例如：http://10.10.20.100:8080"
                  className="mt-1.5 w-full rounded-xl border border-zinc-200 bg-white px-3.5 py-2 font-mono text-xs focus:border-zinc-900 focus:outline-none"
                />
              </div>
              <div>
                <label className="block text-xs font-semibold text-zinc-800">
                  API Token（可选）
                </label>
                <input
                  type="password"
                  value={hubToken}
                  onChange={(e) => setHubToken(e.target.value)}
                  placeholder="留空则继续沿用本地已保存的 Hub 凭据"
                  className="mt-1.5 w-full rounded-xl border border-zinc-200 bg-white px-3.5 py-2 font-mono text-xs focus:border-zinc-900 focus:outline-none"
                />
              </div>
              <div className="rounded-2xl border border-zinc-200/80 bg-white p-3.5 text-xs text-zinc-600">
                <span className="font-semibold text-zinc-800">协议解耦说明：</span>
                支持 Hub Runner 租约、内网 Daemon 直连与 SSH 隧道三种工控机控制通道，后续服务端或工控机升级协议时自动通过能力协商适配。
              </div>
            </div>
          )}

          {error && (
            <div className="rounded-xl border border-rose-200 bg-rose-50 px-3.5 py-2 text-xs text-rose-700">
              {error}
            </div>
          )}
        </div>

        {/* Footer */}
        <div className="flex items-center justify-between border-t border-zinc-200/80 bg-white px-6 py-4">
          <div className="text-[11px] text-zinc-400">
            步骤 {step} / 3 · 配置保存后可随时在左下角重新打开
          </div>
          <div className="flex items-center gap-2">
            {step > 1 && (
              <Button variant="secondary" onClick={() => setStep((step - 1) as 1 | 2)}>
                上一步
              </Button>
            )}
            {step < 3 ? (
              <Button variant="primary" onClick={() => setStep((step + 1) as 2 | 3)}>
                下一步
              </Button>
            ) : (
              <Button variant="primary" disabled={saving} onClick={handleComplete}>
                {saving ? "保存配置..." : "完成初始化并进入工作台"}
              </Button>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
