import { useEffect, useState } from "react";
import {
  ArrowLeft,
  ArrowRight,
  CheckCircle2,
  FolderSearch,
  Rocket,
  Server,
  ShieldCheck,
  Sparkles,
  X,
  XCircle,
} from "lucide-react";
import { IpcContext, PathProbe, RunnerIdentity, ipcGet, ipcPost } from "../core/api";
import { Badge, Button } from "./ui";

interface SshCaStatus {
  trusted: boolean;
  ca_file_exists: boolean;
  ca_file_path: string;
  ca_key_preview: string;
  principal: string;
  sshd_configured: boolean;
  script_exists: boolean;
}

interface BootstrapStatus {
  sshd_port_22_open: boolean;
  mvplatform_ready: boolean;
  daemon_running: boolean | null;
  offline_ready: boolean;
  offline_assets: string[];
  ssh_ca?: SshCaStatus;
}

const STEPS = [
  { id: 1, title: "远程接入", desc: "配置 Hub 和工位身份" },
  { id: 2, title: "本机环境", desc: "检查端口与服务状态" },
  { id: 3, title: "工程位置", desc: "沿用本机工程或预留目录" },
  { id: 4, title: "确认配置", desc: "核对并保存本机设置" },
];

export function OnboardingWizard({
  context,
  onCompleted,
  onDismiss,
}: {
  context: IpcContext;
  onCompleted: () => Promise<void>;
  onDismiss: () => void;
}) {
  const [step, setStep] = useState(1);
  const [skipRemote, setSkipRemote] = useState(false);
  const [bootStatus, setBootStatus] = useState<BootstrapStatus | null>(null);
  const [bootRunning, setBootRunning] = useState(false);
  const [bootMsg, setBootMsg] = useState<string | null>(null);

  const [lineName, setLineName] = useState(
    context.line_name && !context.line_name.includes("未命名") ? context.line_name : ""
  );
  const [target, setTarget] = useState(context.paths?.bin_dir || "");
  const binDir = target.trim().replace(/\//g, "\\").replace(/\\+$/, "");
  const projectDir = `${binDir}\\Project`;
  const [stateDir, setStateDir] = useState(context.paths?.state_dir || "");
  const [probe, setProbe] = useState<PathProbe | null>(context.paths || null);
  const lockedProject = (context.paths?.bin_dir.toLowerCase() === binDir.toLowerCase() && context.project)
    || probe?.suggested_project || "";

  const [daemonPort, setDaemonPort] = useState(String(context.daemon_port || 18790));
  const [hubServer, setHubServer] = useState(context.hub_server || "");
  const [bindMode, setBindMode] = useState<"activation" | "token">("activation");
  const [activationCode, setActivationCode] = useState("");
  const [activating, setActivating] = useState(false);
  const [boundRunner, setBoundRunner] = useState<Partial<RunnerIdentity> | null>(
    context.runner_identity && Object.keys(context.runner_identity).length ? context.runner_identity : null);
  const [boundServer, setBoundServer] = useState(context.runner_configured ? context.hub_server : "");
  const [runnerToken, setRunnerToken] = useState("");
  const [autoRun, setAutoRun] = useState(Boolean(context.runner_autostart || (context.first_run && !context.runner_configured)));
  const [checking, setChecking] = useState(false);
  const [readyServer, setReadyServer] = useState("");
  const address = hubServer.trim().replace(/\/+$/, "");
  const existingBound = context.runner_configured && !boundRunner && address === context.hub_server;
  const canRun = Boolean(address && ((bindMode === "token" && runnerToken.trim()) || (boundRunner && boundServer === address) || existingBound));
  const startRunner = !skipRemote && canRun && autoRun && !context.freeze_remote_jobs;
  const [caPublicKey, setCaPublicKey] = useState("");
  const [caPrincipal, setCaPrincipal] = useState("vision");
  const [caBusy, setCaBusy] = useState(false);
  const [caMsg, setCaMsg] = useState<string | null>(null);

  const [saving, setSaving] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  useEffect(() => {
    if (step !== 1 && step !== 2) return;
    void (async () => {
      const bRes = await ipcGet<BootstrapStatus>("/api/ipc/bootstrap/status");
      if (bRes.ok && bRes.data) setBootStatus(bRes.data);
      else setBootMsg(bRes.error || "环境自检失败");
    })();
  }, [step]);

  async function checkHub() {
    setChecking(true);
    setErr(null);
    const res = await ipcPost("/api/ipc/hub/ready", { hub_server: address });
    setChecking(false);
    setReadyServer(res.ok ? address : "");
    if (!res.ok) setErr(res.error || "无法连接 Hub");
  }

  async function activateDevice() {
    setActivating(true);
    setErr(null);
    const res = await ipcPost("/api/ipc/hub/activate", {
      hub_server: address,
      activation_code: activationCode.trim(),
    });
    setActivating(false);
    if (!res.ok) {
      setErr(res.error || "设备激活失败");
      return;
    }
    setBoundRunner(res.data?.runner || null);
    setBoundServer(res.data?.server || address);
    if (res.data?.line_name) setLineName(res.data.line_name);
    setActivationCode("");
    setReadyServer(address);
  }

  async function autoDiscover() {
    setErr(null);
    const res = await ipcPost("/api/ipc/bootstrap/auto-discover", {});
    if (res.ok && res.data?.found) {
      setTarget(res.data.bin_dir);
      setProbe(null);
    } else {
      setErr(res.data?.message || "未在常见盘符发现 MVPlatform.exe，请手动填写路径。");
    }
  }

  async function probePaths() {
    setErr(null);
    if (!/^[a-z]:\\[^<>:"|?*]+$/i.test(binDir) || binDir.split("\\").some(part => part === ".." || part === ".")) {
      setErr("请填写完整的本机目标目录，例如 D:\\AutoVision\\MVP。");
      return false;
    }
    const res = await ipcPost("/api/ipc/settings/probe", {
      bin_dir: binDir,
      project_dir: projectDir,
      state_dir: stateDir,
    });
    if (res.ok && res.data) {
      setProbe(res.data);
      return true;
    }
    setErr(res.error || "路径检查失败");
    return false;
  }

  async function fetchHubSshCa() {
    setCaBusy(true);
    setCaMsg(null);
    const res = await ipcPost("/api/ipc/bootstrap/ssh-ca/fetch", { hub_server: hubServer });
    setCaBusy(false);
    if (res.ok && res.data?.ca_public_key) {
      setCaPublicKey(res.data.ca_public_key);
      setCaMsg(`已通过设备凭据获取 Hub SSH CA 公钥${res.data.fingerprint ? `（${res.data.fingerprint}）` : ""}`);
    } else {
      setCaMsg(res.error || "未能自动拉取 CA 公钥，请手动粘贴。");
    }
  }

  async function applySshCa(dryRun: boolean) {
    setCaBusy(true);
    setCaMsg(null);
    const res = await ipcPost("/api/ipc/bootstrap/ssh-ca/apply", {
      ca_public_key: caPublicKey,
      principal: caPrincipal || "vision",
      dry_run: dryRun,
    });
    setCaBusy(false);
    if (res.ok) {
      setCaMsg(dryRun ? "预演通过，未写入 SSH 信任配置。" : res.data?.ssh_ca?.trusted
        ? "已检测到 SSH CA 信任配置。" : "脚本执行完毕，但未能读回信任配置。");
      const bRes = await ipcGet<BootstrapStatus>("/api/ipc/bootstrap/status");
      if (bRes.ok && bRes.data) setBootStatus(bRes.data);
      else setBootMsg(bRes.error || "环境自检失败");
    } else {
      setCaMsg(res.error || "SSH CA 配置失败");
    }
  }

  async function runBootstrapPreview() {
    setBootRunning(true);
    setBootMsg(null);
    const res = await ipcPost("/api/ipc/bootstrap/run", {
      apply: false,
      install_ssh_server: true,
      register_daemon: true,
    });
    setBootRunning(false);
    setBootMsg(
      res.ok
        ? res.data?.message || "环境预演检查通过，OpenSSH Server 与 Daemon 自启脚本就绪。"
        : res.error || "环境预演失败"
    );
  }

  async function finishOnboarding() {
    setErr(null);
    setSaving(true);
    const res = await ipcPost(context.first_run ? "/api/ipc/onboarding/complete" : "/api/ipc/settings/save", {
      line_name: lineName.trim() || "未命名工位",
      locked_project: lockedProject,
      bin_dir: binDir,
      project_dir: projectDir,
      state_dir: stateDir,
      daemon_port: Number(daemonPort) || 18790,
      hub_server: skipRemote ? undefined : address,
      runner_token: skipRemote ? undefined : runnerToken.trim(),
      runner_autostart: skipRemote ? undefined : startRunner,
    });
    setSaving(false);
    if (res.ok) {
      await onCompleted();
    } else {
      setErr(res.error || "保存初始化配置失败");
    }
  }

  const Dot = ({ ok, label }: { ok: boolean; label: string }) => (
    <span className="inline-flex items-center gap-1.5 text-xs">
      {ok ? (
        <CheckCircle2 className="h-4 w-4 shrink-0 text-emerald-600" />
      ) : (
        <XCircle className="h-4 w-4 shrink-0 text-zinc-400" />
      )}
      <span className={ok ? "font-medium text-emerald-700" : "text-zinc-500"}>{label}</span>
    </span>
  );

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-zinc-950/45 p-4 backdrop-blur-[2px]">
      <div className="flex max-h-[95vh] w-full max-w-3xl flex-col overflow-hidden rounded-3xl border border-zinc-200 bg-white shadow-2xl">
        {/* Header */}
        <div className="flex items-center justify-between border-b border-zinc-100 bg-[#FAFAFA] px-6 py-4">
          <div className="flex items-center gap-3">
            <div className="flex h-9 w-9 items-center justify-center rounded-xl bg-zinc-900 text-xs font-semibold text-white">
              AV
            </div>
            <div>
              <div className="flex items-center gap-2">
                <h2 className="text-sm font-semibold text-zinc-900">
                  AutoVision Edge 配置向导
                </h2>
                <Badge tone="neutral">步骤 {step} / 4</Badge>
              </div>
              <p className="mt-0.5 text-xs text-zinc-500">
                先连接 Hub，再确认本机环境。无需提前安装 MVPlatform 或下载工程。
              </p>
            </div>
          </div>
          <button
            type="button"
            onClick={onDismiss}
            title="稍后配置（先进入只读界面）"
            className="rounded-xl p-1.5 text-zinc-400 transition-colors hover:bg-zinc-200/70 hover:text-zinc-900"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        {/* Stepper Bar */}
        <div className="grid grid-cols-4 gap-2 border-b border-zinc-100 px-6 py-3">
          {STEPS.map((s) => {
            const active = s.id === step;
            const done = s.id < step;
            return (
              <button
                key={s.id}
                type="button"
                disabled={s.id > step}
                onClick={() => { setErr(null); if (s.id === 1) setSkipRemote(false); setStep(s.id); }}
                className={`rounded-xl border px-3 py-2 text-left transition-all ${
                  active
                    ? "border-zinc-900 bg-zinc-900 text-white"
                    : done
                    ? "border-emerald-200 bg-emerald-50/60 text-emerald-900"
                    : "border-zinc-200/80 bg-[#FAFAFA] text-zinc-500 hover:border-zinc-300"
                }`}
              >
                <div className="font-mono text-[10px] opacity-75">STEP 0{s.id}</div>
                <div className="mt-0.5 truncate text-xs font-medium">{s.title}</div>
              </button>
            );
          })}
        </div>

        {/* Step Content */}
        <div key={step} className="min-h-0 space-y-4 overflow-y-auto px-6 py-5">
          {err && (
            <div className="rounded-xl border border-rose-200 bg-rose-50 px-3.5 py-2.5 text-xs text-rose-800">
              {err}
            </div>
          )}

          {step === 2 && (
            <div className="space-y-4">
              <div className="grid grid-cols-2 gap-3">
                <div>
                  <label className="mb-1 block text-xs font-medium text-zinc-700">本机 Daemon 端口</label>
                  <input
                    value={daemonPort}
                    onChange={(e) => setDaemonPort(e.target.value)}
                    className="w-full rounded-xl border border-zinc-200 px-3 py-2 font-mono text-xs"
                  />
                </div>
                <div>
                  <label className="mb-1 block text-xs font-medium text-zinc-700">运行数据目录 (state_dir)</label>
                  <input
                    value={stateDir}
                    onChange={(e) => setStateDir(e.target.value)}
                    placeholder="留空则使用默认 .state"
                    className="w-full rounded-xl border border-zinc-200 px-3 py-2 font-mono text-xs"
                  />
                </div>
              </div>
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div>
                  <div className="text-sm font-semibold text-zinc-900">本机服务自检</div>
                  <p className="mt-0.5 text-xs text-zinc-500">
                    以下是本机服务状态。预检不会更改设置。
                  </p>
                </div>
                <Button
                  variant="primary"
                  size="sm"
                  disabled={bootRunning}
                  onClick={runBootstrapPreview}
                >
                  <Rocket className="h-3.5 w-3.5" />
                  运行装机预检
                </Button>
              </div>

              <div className="grid grid-cols-2 gap-3">
                <div className="rounded-2xl border border-zinc-200/80 bg-[#FAFAFA] p-4">
                  <div className="text-[11px] text-zinc-400">OpenSSH 远控服务</div>
                  <div className="mt-2">
                    <Dot
                      ok={Boolean(bootStatus?.sshd_port_22_open)}
                      label={bootStatus?.sshd_port_22_open ? "22 端口已监听就绪" : "22 端口未监听"}
                    />
                  </div>
                </div>
                <div className="rounded-2xl border border-zinc-200/80 bg-[#FAFAFA] p-4">
                  <div className="text-[11px] text-zinc-400">MVPlatform 运行目录</div>
                  <div className="mt-2">
                    <Dot
                      ok={Boolean(bootStatus?.mvplatform_ready)}
                      label={bootStatus?.mvplatform_ready ? "已检测到 MVPlatform.exe" : "未检测到，可稍后部署"}
                    />
                  </div>
                </div>
                <div className="rounded-2xl border border-zinc-200/80 bg-[#FAFAFA] p-4">
                  <div className="text-[11px] text-zinc-400">本机 Daemon 守护</div>
                  <div className="mt-2">
                    <Dot
                      ok={Boolean(bootStatus?.daemon_running)}
                      label={bootStatus?.daemon_running == null ? "状态未知" : bootStatus.daemon_running ? "Daemon 在线" : "待启动 / 注册自启"}
                    />
                  </div>
                </div>
                <div className="col-span-2 rounded-2xl border border-zinc-200/80 bg-[#FAFAFA] p-4">
                  <div className="flex items-center justify-between">
                    <div className="text-[11px] text-zinc-400">Hub SSH CA 信任（免密短期证书）</div>
                    <Badge tone={bootStatus?.ssh_ca?.trusted ? "success" : "neutral"}>
                      {bootStatus?.ssh_ca?.trusted ? `已信任 · ${bootStatus.ssh_ca.principal}` : "待配置"}
                    </Badge>
                  </div>
                  <div className="mt-2">
                    <Dot
                      ok={Boolean(bootStatus?.ssh_ca?.trusted)}
                      label={
                        bootStatus?.ssh_ca?.trusted
                          ? `TrustedUserCAKeys 已生效 (${bootStatus.ssh_ca.ca_key_preview})`
                          : "如需 SSH 证书登录，可在远程接入或本机设置中配置"
                      }
                    />
                  </div>
                </div>
                <div className="col-span-2 rounded-2xl border border-zinc-200/80 bg-[#FAFAFA] p-4">
                  <div className="text-[11px] text-zinc-400">离线安装包缓存</div>
                  <div className="mt-2">
                    <Dot
                      ok={Boolean(bootStatus?.offline_ready)}
                      label={
                        bootStatus?.offline_ready
                          ? `已内置 ${bootStatus.offline_assets.length} 个离线包`
                          : "未内置离线包（将使用系统源）"
                      }
                    />
                  </div>
                </div>
              </div>

              {bootMsg && (
                <div className="rounded-xl border border-zinc-200 bg-zinc-50 px-3.5 py-2.5 text-xs text-zinc-700">
                  {bootMsg}
                </div>
              )}
            </div>
          )}

          {step === 3 && (
            <div className="space-y-4">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div>
                  <div className="text-sm font-semibold text-zinc-900">确认工程存放位置</div>
                  <p className="mt-0.5 text-xs text-zinc-500">
                    已有工程可直接沿用。新机保留默认目录即可，保存时不会下载或覆盖工程。
                  </p>
                </div>
                <div className="flex items-center gap-2">
                  <Button variant="primary" size="sm" onClick={autoDiscover}>
                    <Sparkles className="h-3.5 w-3.5" />
                    自动扫描盘符
                  </Button>
                  <Button variant="secondary" size="sm" onClick={() => probePaths()}>
                    <FolderSearch className="h-3.5 w-3.5" />
                    校验路径
                  </Button>
                </div>
              </div>

              <div className="space-y-2.5">
                <div>
                  <div className="mb-1 flex items-center justify-between">
                    <label htmlFor="station-folder" className="text-xs font-medium text-zinc-700">目标目录（已有 MVPlatform 时选其安装目录）</label>
                  </div>
                  <input
                    id="station-folder"
                    value={target}
                    onChange={(e) => { setTarget(e.target.value); setProbe(null); setErr(null); }}
                    placeholder="D:\MVPlatform\Bin"
                    className="w-full rounded-xl border border-zinc-200 px-3 py-2 font-mono text-xs"
                  />
                </div>
                <p className="break-all text-xs text-zinc-600" role="status">
                  {binDir && <>本地工程及后续部署位置：{projectDir}。<br /></>}
                  {probe && (lockedProject ? `已识别：${lockedProject}` : probe.exe_exists ? "暂无明确的启动工程，可稍后绑定。" : "未安装 MVPlatform，可继续。")}
                </p>
              </div>
            </div>
          )}

          {step === 1 && (
            <div className="space-y-4">
              <div className="flex items-center gap-2">
                <Server className="h-4 w-4 text-zinc-700" />
                <span className="text-sm font-semibold text-zinc-900">配置工位与 Hub 服务器</span>
              </div>

              <div className="grid grid-cols-1 gap-3.5">
                <label className="text-xs font-medium text-zinc-700">工位名称
                  <input id="station-name" value={lineName} onChange={e => setLineName(e.target.value)}
                    disabled={Boolean(boundRunner && boundServer === address)}
                    placeholder="激活后由服务端下发" className="mt-1 w-full rounded-xl border border-zinc-200 px-3 py-2 text-xs disabled:bg-zinc-50" />
                </label>
                <div>
                  <label htmlFor="hub-address" className="mb-1 block text-xs font-medium text-zinc-700">Hub 服务器地址</label>
                  <div className="flex items-center gap-2">
                  <input
                    id="hub-address"
                    value={hubServer}
                    onChange={(e) => { setHubServer(e.target.value); setRunnerToken(""); setActivationCode(""); setBoundRunner(null); setErr(null); setReadyServer(""); }}
                    placeholder="https://hub.example.com"
                    className="min-w-0 flex-1 rounded-xl border border-zinc-200 px-3 py-2 font-mono text-xs"
                  />
                  <Button variant="secondary" size="sm" disabled={checking || !address} onClick={checkHub}>
                    {checking ? "检测中…" : "测试连接"}
                  </Button>
                  </div>
                  {address && readyServer === address && <p role="status" className="mt-1 text-xs text-emerald-700">Hub 已就绪。设备是否授权以下方绑定结果为准。</p>}
                </div>
                <div className="space-y-2">
                  <div className="flex items-center justify-between">
                    <span className="text-xs font-medium text-zinc-700">设备绑定</span>
                    <div className="flex items-center gap-1 text-[11px]">
                      <button type="button" onClick={() => { setBindMode("activation"); setErr(null); }}
                        className={`rounded-lg px-2 py-1 ${bindMode === "activation" ? "bg-zinc-900 text-white" : "text-zinc-600 hover:bg-zinc-100"}`}>
                        一次性激活码
                      </button>
                      <button type="button" onClick={() => { setBindMode("token"); setErr(null); }}
                        className={`rounded-lg px-2 py-1 ${bindMode === "token" ? "bg-zinc-900 text-white" : "text-zinc-600 hover:bg-zinc-100"}`}>
                        已有 Runner 令牌
                      </button>
                    </div>
                  </div>
                  {bindMode === "activation" ? (
                    <div>
                      <div className="flex items-center gap-2">
                        <input
                          id="activation-code"
                          type="password"
                          value={activationCode}
                          onChange={(e) => { setActivationCode(e.target.value); setErr(null); }}
                          placeholder="hub_activate_...（由管理员在 Hub 节点页生成）"
                          disabled={activating}
                          className="min-w-0 flex-1 rounded-xl border border-zinc-200 px-3 py-2 font-mono text-xs"
                        />
                        <Button variant="secondary" size="sm" disabled={activating || !address || !activationCode.trim()} onClick={activateDevice}>
                          {activating ? "激活中…" : "验证并绑定设备"}
                        </Button>
                      </div>
                      <p className="mt-1 text-[11px] text-zinc-500">激活码一次性使用；绑定后设备名称、平台与标签由 Hub 管理。已有绑定可直接保留。</p>
                    </div>
                  ) : (
                    <div>
                      <input
                        id="runner-token"
                        type="password"
                        value={runnerToken}
                        onChange={(e) => { setRunnerToken(e.target.value); setErr(null); }}
                        placeholder={context.runner_configured && address === context.hub_server ? "已绑定，留空保留原令牌" : "粘贴工程师分配的 Runner Token"}
                        className="w-full rounded-xl border border-zinc-200 px-3 py-2 font-mono text-xs"
                      />
                    </div>
                  )}
                  {boundRunner && boundServer === address && (
                    <div className="rounded-xl border border-emerald-200 bg-emerald-50/60 p-3 text-[11px] text-emerald-950">
                      <div className="font-semibold">设备已绑定：{boundRunner.name}</div>
                      <div className="mt-1 grid grid-cols-2 gap-y-1">
                        <span>平台：{boundRunner.platform || "-"}</span>
                        <span>状态：{boundRunner.status || "-"}</span>
                        <span className="col-span-2 break-all">标签：{Object.entries(boundRunner.labels || {}).map(([k, v]) => `${k}=${v}`).join(", ") || "-"}</span>
                      </div>
                    </div>
                  )}
                  {existingBound && (
                    <div className="rounded-xl border border-zinc-200 bg-zinc-50 p-3 text-[11px] text-zinc-700">
                      当前已保存设备凭据，可留空保持绑定。如需提升为设备绑定身份，请管理员重新签发该节点激活码。
                    </div>
                  )}
                </div>
                {canRun && !context.freeze_remote_jobs && (
                  <label className="flex items-center gap-2 text-xs text-zinc-700">
                    <input type="checkbox" checked={autoRun} onChange={e => setAutoRun(e.target.checked)} />
                    保存后启动 Runner，后续打开客户端时自动接单
                  </label>
                )}
              </div>


              <details className="rounded-2xl border border-zinc-200/80 bg-[#FAFAFA] p-3.5 space-y-2.5">
                <summary className="cursor-pointer text-xs font-medium text-zinc-700">SSH 证书登录（可选）</summary>
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex items-center gap-2">
                    <ShieldCheck className="h-4 w-4 text-zinc-700" />
                    <span className="text-xs font-semibold text-zinc-900">Hub SSH CA 信任自动配置</span>
                    <Badge tone={bootStatus?.ssh_ca?.trusted ? "success" : "neutral"}>
                      {bootStatus?.ssh_ca?.trusted ? "已信任" : "未信任"}
                    </Badge>
                  </div>
                  <Button variant="secondary" size="sm" disabled={caBusy} onClick={fetchHubSshCa}>
                    从 Hub 拉取 CA 公钥
                  </Button>
                </div>
                <div className="grid grid-cols-1 gap-2 sm:grid-cols-4">
                  <input
                    value={caPublicKey}
                    onChange={(e) => setCaPublicKey(e.target.value)}
                    placeholder="ssh-ed25519 AAAA... hub-ssh-ca"
                    className="sm:col-span-3 rounded-xl border border-zinc-200 bg-white px-3 py-1.5 font-mono text-xs"
                  />
                  <input
                    value={caPrincipal}
                    onChange={(e) => setCaPrincipal(e.target.value)}
                    placeholder="Principal (vision)"
                    className="rounded-xl border border-zinc-200 bg-white px-3 py-1.5 font-mono text-xs"
                  />
                </div>
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="text-[11px] text-zinc-500">
                    写入需管理员权限，会禁用 SSH 密码登录并重启 sshd。Runner 无需此步骤。
                  </span>
                  <div className="flex items-center gap-2">
                    <Button variant="secondary" size="sm" disabled={caBusy || !caPublicKey.trim()} onClick={() => applySshCa(true)}>
                      预演 (-DryRun)
                    </Button>
                    <Button variant="primary" size="sm" disabled={caBusy || !caPublicKey.trim()} onClick={() => applySshCa(false)}>
                      一键写入 CA 信任
                    </Button>
                  </div>
                </div>
                {caMsg && (
                  <div className="rounded-xl border border-zinc-200 bg-white px-3 py-1.5 text-[11px] text-zinc-700">
                    {caMsg}
                  </div>
                )}
              </details>
            </div>
          )}

          {step === 4 && (
            <div className="space-y-4">
              <div className="rounded-2xl border border-zinc-200/80 bg-[#FAFAFA] p-4 text-xs">
                <div className="mb-2 flex items-center gap-1.5 font-semibold text-zinc-800">
                  <ShieldCheck className="h-4 w-4 text-emerald-600" />
                  装机配置确认清单
                </div>
                <div className="grid grid-cols-2 gap-y-1.5 text-zinc-600">
                  <span className="col-span-2 break-all">Hub 地址：{(skipRemote ? context.hub_server : address) || "待后续补填"}</span>
                  <span className="col-span-2">设备绑定：{skipRemote ? "保留当前设置" : boundRunner && boundServer === address
                    ? `${boundRunner.name} [${boundRunner.platform}] ${Object.entries(boundRunner.labels || {}).map(([k, v]) => `${k}=${v}`).join(", ")}`
                    : canRun ? "沿用现有凭据" : "未绑定"}</span>
                  <span className="col-span-2">远程接单：{skipRemote ? "保留当前设置" : startRunner ? "保存后启动" : "不自动启动"}</span>
                  <span className="col-span-2 break-all">MVPlatform：{binDir || "默认路径"}</span>
                  <span className="col-span-2 break-all">工程目录：{projectDir || "默认路径"}</span>
                  <span className="col-span-2 break-all">运行数据：{stateDir || "默认路径"}</span>
                  <span>工位名称：{lineName || "未命名工位"}</span>
                  <span className="font-mono">锁定工程：{lockedProject || "暂未绑定"}</span>
                  <span className="font-mono">Daemon 端口：{daemonPort}</span>
                </div>
              </div>
            </div>
          )}
        </div>

        {/* Footer Actions */}
        <div className="flex items-center justify-between border-t border-zinc-100 bg-[#FAFAFA] px-6 py-3.5">
          <button
            type="button"
            onClick={onDismiss}
            className="text-xs text-zinc-500 hover:text-zinc-900"
          >
            稍后在「本机设置」中配置
          </button>
          <div className="flex items-center gap-2">
            {step > 1 && (
              <Button variant="secondary" size="sm" onClick={() => {
                setErr(null);
                setStep(step - 1);
                if (step === 2) setSkipRemote(false);
              }}>
                <ArrowLeft className="h-3.5 w-3.5" />
                上一步
              </Button>
            )}
            {step === 1 && (
              <Button variant="secondary" size="sm" onClick={() => { setErr(null); setSkipRemote(true); setStep(2); }}>稍后接入</Button>
            )}
            {step < 4 ? (
              <Button variant="primary" size="sm" disabled={checking || activating} onClick={async () => {
                if (step === 1 && (address || runnerToken || activationCode) && !/^https?:\/\/[^/]+/i.test(address)) {
                  setErr("请输入完整的 Hub 地址，或选择稍后接入。");
                  return;
                }
                if (step === 1 && bindMode === "activation" && activationCode.trim() && !(boundRunner && boundServer === address)) {
                  setErr("请先点击「验证并绑定设备」完成激活，或清空激活码后继续。");
                  return;
                }
                if (step === 3 && !(await probePaths())) return;
                setErr(null);
                setStep(step + 1);
              }}>
                下一步
                <ArrowRight className="h-3.5 w-3.5" />
              </Button>
            ) : (
              <Button variant="primary" size="sm" disabled={saving} onClick={finishOnboarding}>
                <CheckCircle2 className="h-3.5 w-3.5" />
                {saving ? "保存中..." : "保存配置"}
              </Button>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
