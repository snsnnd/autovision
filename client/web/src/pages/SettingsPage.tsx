import { useEffect, useState } from "react";
import {
  CheckCircle2,
  FolderSearch,
  Rocket,
  Save,
  Sparkles,
  XCircle,
} from "lucide-react";
import { DesktopPreferences, PathProbe, RunnerIdentity, RunnerServerConfig, ipcGet, ipcPost } from "../core/api";
import { Badge, Button, Card, SectionTitle } from "../components/ui";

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
  platform: string;
  ssh_client_available: boolean;
  sshd_port_22_open: boolean;
  mvplatform_ready: boolean;
  daemon_running: boolean | null;
  install_script_exists: boolean;
  ssh_script_exists: boolean;
  offline_assets: string[];
  offline_ready: boolean;
  ssh_ca?: SshCaStatus;
}

export function SettingsPage({
  onSaved,
  onReopenWizard,
}: {
  onSaved: () => Promise<void>;
  onReopenWizard?: () => void;
}) {
  const [saveNotice, setSaveNotice] = useState<{ ok: boolean; text: string } | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [probeNotice, setProbeNotice] = useState<{ ok: boolean; text: string } | null>(null);
  const [bootNotice, setBootNotice] = useState<{ ok: boolean; text: string } | null>(null);
  const [activateNotice, setActivateNotice] = useState<{ ok: boolean; text: string } | null>(null);

  // Bootstrap state
  const [bootStatus, setBootStatus] = useState<BootstrapStatus | null>(null);
  const [optInstallSsh, setOptInstallSsh] = useState(true);
  const [optRegDaemon, setOptRegDaemon] = useState(true);
  const [bootBusy, setBootBusy] = useState(false);
  const [bootOutput, setBootOutput] = useState<string | null>(null);
  const [caPublicKey, setCaPublicKey] = useState("");
  const [caPrincipal, setCaPrincipal] = useState("vision");
  const [caBusy, setCaBusy] = useState(false);
  const [caOutput, setCaOutput] = useState<string | null>(null);
  const [caNotice, setCaNotice] = useState<{ ok: boolean; text: string } | null>(null);

  // Settings form state
  const [lineName, setLineName] = useState("");
  const [lockedProject, setLockedProject] = useState("");
  const [binDir, setBinDir] = useState("");
  const [projectDir, setProjectDir] = useState("");
  const [stateDir, setStateDir] = useState("");
  const [daemonPort, setDaemonPort] = useState("18790");
  const [hubServer, setHubServer] = useState("");
  const [runnerToken, setRunnerToken] = useState("");
  const [runnerConfigured, setRunnerConfigured] = useState(false);
  const [runnerAutostart, setRunnerAutostart] = useState(true);
  const [runnerRunning, setRunnerRunning] = useState(false);
  const [runnerError, setRunnerError] = useState("");
  const [activationCode, setActivationCode] = useState("");
  const [activating, setActivating] = useState(false);
  const [runnerDeviceId, setRunnerDeviceId] = useState("");
  const [runnerIdentity, setRunnerIdentity] = useState<Partial<RunnerIdentity> | null>(null);
  const [runnerServerConfig, setRunnerServerConfig] = useState<Partial<RunnerServerConfig> | null>(null);
  const [settingsFile, setSettingsFile] = useState("");
  const [desktop, setDesktop] = useState<DesktopPreferences | null>(null);
  const [probe, setProbe] = useState<PathProbe | null>(null);

  const [ready, setReady] = useState(false);
  async function loadAll() {
    setReady(false);
    const [sRes, bRes] = await Promise.all([
      ipcGet("/api/ipc/settings"),
      ipcGet<BootstrapStatus>("/api/ipc/bootstrap/status"),
    ]);
    if (sRes.ok && sRes.data) {
      setReady(true);
      setLineName(sRes.data.line_name || "");
      setLockedProject(sRes.data.locked_project || "");
      setDaemonPort(String(sRes.data.daemon_port || 18790));
      setHubServer(sRes.data.hub_server || "");
      setRunnerConfigured(Boolean(sRes.data.runner_configured));
      setRunnerAutostart(sRes.data.runner_configured ? Boolean(sRes.data.runner_autostart) : true);
      setRunnerRunning(Boolean(sRes.data.runner_running));
      setRunnerError(String(sRes.data.runner_error || ""));
      setRunnerDeviceId(sRes.data.runner_device_id || "");
      setRunnerIdentity(sRes.data.runner_identity && Object.keys(sRes.data.runner_identity).length ? sRes.data.runner_identity : null);
      setRunnerServerConfig(sRes.data.runner_server_config && Object.keys(sRes.data.runner_server_config).length ? sRes.data.runner_server_config : null);
      setSettingsFile(sRes.data.settings_file || "");
      setDesktop(sRes.data.desktop ?? null);
      if (sRes.data.paths) {
        setProbe(sRes.data.paths);
        setBinDir(sRes.data.paths.bin_dir || "");
        setProjectDir(sRes.data.paths.project_dir || "");
        setStateDir(sRes.data.paths.state_dir || "");
      }
    }
    if (!sRes.ok || !sRes.data) setLoadError(sRes.error || "读取设置失败");
    else setLoadError(null);
    if (bRes.ok && bRes.data) {
      setBootStatus(bRes.data);
    }
  }

  useEffect(() => {
    void loadAll();
  }, []);

  async function handleAutoDiscover() {
    setProbeNotice(null);
    const res = await ipcPost("/api/ipc/bootstrap/auto-discover", {});
    if (res.ok && res.data?.found) {
      setBinDir(res.data.bin_dir);
      setProjectDir(res.data.project_dir);
      await handleProbePaths(res.data.bin_dir, res.data.project_dir, `已自动定位 MVPlatform：${res.data.bin_dir}`);
    } else {
      setProbeNotice({ ok: false, text: res.data?.message || res.error || "未在常见盘符发现 MVPlatform.exe，请手动填写路径。" });
    }
  }

  async function handleProbePaths(bOverride?: string, pOverride?: string, prefix?: string) {
    setProbeNotice(null);
    const res = await ipcPost("/api/ipc/settings/probe", {
      bin_dir: bOverride ?? binDir,
      project_dir: pOverride ?? projectDir,
      state_dir: stateDir,
    });
    if (res.ok && res.data) {
      setProbe(res.data);
      const count = res.data.detected_projects?.length || 0;
      setProbeNotice({
        ok: true,
        text: prefix ? `${prefix}，发现 ${count} 个工程。` : `路径探测完成：目录状态已更新，发现 ${count} 个工程。`,
      });
    } else {
      setProbeNotice({ ok: false, text: res.error || "路径探测失败" });
    }
  }

  async function handleBootstrap(apply: boolean) {
    setBootBusy(true);
    setBootNotice(null);
    setBootOutput(null);
    const res = await ipcPost("/api/ipc/bootstrap/run", {
      apply,
      install_ssh_server: optInstallSsh,
      register_daemon: optRegDaemon,
    });
    setBootBusy(false);
    if (res.ok) {
      const txt =
        res.data?.message ||
        (typeof res.data?.output === "string"
          ? res.data.output
          : JSON.stringify(res.data?.output || res.data, null, 2));
      setBootOutput(txt);
      setBootNotice({ ok: true, text: apply ? "新机环境初始化流程已执行。" : "预演检查完成（未修改系统状态）。" });
      await loadAll();
    } else {
      setBootNotice({ ok: false, text: res.error || "初始化执行失败" });
    }
  }

  async function handleFetchSshCa() {
    setCaBusy(true);
    setCaNotice(null);
    setCaOutput(null);
    const res = await ipcPost("/api/ipc/bootstrap/ssh-ca/fetch", { hub_server: hubServer });
    setCaBusy(false);
    if (res.ok && res.data?.ca_public_key) {
      setCaPublicKey(res.data.ca_public_key);
      setCaNotice({ ok: true, text: `已从 ${res.data.source} 获取公钥，尚未写入信任。` });
    } else {
      setCaNotice({ ok: false, text: res.error || "未能获取 SSH CA 公钥，请手动粘贴。" });
    }
  }

  async function handleApplySshCa(dryRun: boolean) {
    setCaBusy(true);
    setCaNotice(null);
    setCaOutput(null);
    const res = await ipcPost("/api/ipc/bootstrap/ssh-ca/apply", {
      ca_public_key: caPublicKey,
      principal: caPrincipal || "vision",
      dry_run: dryRun,
    });
    setCaBusy(false);
    setCaOutput([res.data?.output, res.data?.stderr].filter(Boolean).join("\n"));
    if (res.data?.ssh_ca) {
      setBootStatus(prev => prev && { ...prev, ssh_ca: res.data.ssh_ca });
    }
    const verified = res.ok && (dryRun || res.data?.ssh_ca?.trusted);
    setCaNotice({
      ok: Boolean(verified),
      text: !res.ok ? res.error || "SSH CA 操作失败，请查看脚本输出。"
        : dryRun ? "预演通过，未写入 SSH 信任配置。"
        : verified ? "已检测到 SSH CA 信任配置。"
        : "脚本执行完毕，但未能读回信任配置。请检查 sshd 状态。",
    });
  }

  async function handleActivate() {
    setActivateNotice(null);
    setActivating(true);
    const res = await ipcPost("/api/ipc/hub/activate", {
      hub_server: hubServer,
      activation_code: activationCode.trim(),
      runner_autostart: runnerAutostart,
    });
    setActivating(false);
    if (!res.ok) {
      setActivateNotice({ ok: false, text: res.error || "设备激活失败" });
      return;
    }
    setActivationCode("");
    setRunnerToken("");
    const restarted = Boolean(res.data?.runner_restarted);
    setActivateNotice({
      ok: true,
      text: `设备已激活：${res.data?.runner?.name || ""}。${restarted ? "Runner 已自动启动并应用新凭据。" : "激活凭据已保存。"}${!restarted && runnerAutostart ? " 请到「代理与任务」点击「启动 Runner」开始接单。" : ""}`,
    });
    await loadAll();
    await onSaved();
  }

  async function handleSave() {
    setSaveNotice(null);
    setReady(false);
    const res = await ipcPost("/api/ipc/settings/save", {
      line_name: lineName,
      locked_project: lockedProject,
      bin_dir: binDir,
      project_dir: projectDir,
      state_dir: stateDir,
      daemon_port: Number(daemonPort) || 18790,
      hub_server: hubServer,
      runner_token: runnerToken || undefined,
      runner_autostart: runnerAutostart,
      desktop: desktop ?? undefined,
    });
    if (res.ok) {
      setRunnerToken("");
      setSaveNotice({
        ok: true,
        text: res.data?.runner_restarted
          ? "本机设置已保存，Runner 已自动重启并应用新配置。"
          : "本机设置已保存。",
      });
      await loadAll();
      await onSaved();
    } else {
      setReady(true);
      setSaveNotice({ ok: false, text: res.error || "保存失败" });
    }
  }

  const StatusDot = ({ ok, label }: { ok: boolean; label: string }) => (
    <span className="inline-flex items-center gap-1 text-[11px]">
      {ok ? (
        <CheckCircle2 className="h-3.5 w-3.5 text-emerald-600" />
      ) : (
        <XCircle className="h-3.5 w-3.5 text-rose-500" />
      )}
      <span className={ok ? "text-emerald-700" : "text-rose-600"}>{label}</span>
    </span>
  );

  return (
    <div className="space-y-5">
      <Card>
        <div className="flex flex-wrap items-center justify-between gap-4">
              <p className="mt-0.5 text-xs text-zinc-500">
                设置文件：<span className="font-mono">{settingsFile || "-"}</span>
              </p>
            <div className="flex items-center gap-2">
              <Button variant="secondary" size="sm" onClick={() => {
                setRunnerToken("");
                setActivationCode("");
                setSaveNotice(null);
                setProbeNotice(null);
                setBootNotice(null);
                setActivateNotice(null);
                void loadAll();
              }}>
                取消修改
              </Button>
              <Button variant="primary" size="sm" disabled={!ready} onClick={handleSave}>
                <Save className="h-3.5 w-3.5" />
                保存设置
              </Button>
            </div>
        </div>
        {loadError && <p role="alert" className="mt-2 text-xs text-rose-800">{loadError}</p>}
        {saveNotice && <p role={saveNotice.ok ? "status" : "alert"}
          className={`mt-2 text-xs ${saveNotice.ok ? "text-emerald-800" : "text-rose-800"}`}>
          {saveNotice.text}
        </p>}
      </Card>

      {desktop && (
        <Card>
          <SectionTitle title="性能与后台运行"
            subtitle="关闭窗口会释放界面，后台任务继续运行。双击托盘图标重新打开，右键可退出客户端。" />
          <fieldset className="grid gap-4 text-xs text-zinc-700 md:grid-cols-3 [&_select]:mt-2 [&_select]:w-full [&_select]:rounded-lg [&_select]:border [&_select]:border-zinc-200 [&_select]:bg-white [&_select]:p-2 disabled:[&_select]:bg-zinc-50">
            <label>渲染模式
              <select value={desktop.render_mode} onChange={e => setDesktop({...desktop, render_mode: e.target.value as DesktopPreferences["render_mode"]})}>
                <option value="auto">自动（推荐）</option>
                <option value="hardware">硬件优先 · Direct3D 11</option>
                <option value="software">软件渲染 · CPU</option>
              </select>
            </label>
            <label>波形交互刷新上限
              <select value={desktop.wave_fps} onChange={e => setDesktop({...desktop, wave_fps: Number(e.target.value) as 30 | 60})}>
                <option value="30">30 FPS</option>
                <option value="60">60 FPS</option>
              </select>
            </label>
            <label>最小化后释放界面
              <select value={desktop.release_seconds} onChange={e => setDesktop({...desktop, release_seconds: Number(e.target.value)})}>
                <option value="5">5 秒</option>
                <option value="30">30 秒</option>
                <option value="60">1 分钟</option>
                <option value="300">5 分钟</option>
                <option value="0">保留窗口</option>
              </select>
            </label>
            <label>无操作后退到托盘
              <select value={desktop.idle_seconds ?? 600} onChange={e => setDesktop({...desktop, idle_seconds: Number(e.target.value)})}>
                <option value="60">1 分钟</option>
                <option value="300">5 分钟</option>
                <option value="600">10 分钟（默认）</option>
                <option value="1800">30 分钟</option>
                <option value="3600">1 小时</option>
                <option value="0">从不</option>
              </select>
            </label>
            <label className="flex items-center gap-2 md:col-span-2">
              <input type="checkbox" className="accent-zinc-900" checked={desktop.login_start}
                onChange={e => setDesktop({...desktop, login_start: e.target.checked})} />
              Windows 登录后静默启动到托盘
            </label>
          </fieldset>
          <p className="mt-3 text-xs text-zinc-500">退到托盘后，后台任务继续运行。双击托盘图标可恢复。渲染模式在重新打开窗口后生效。</p>
        </Card>
      )}

      {/* Zero-Touch New Machine Bootstrap Card */}
      <Card>
        <SectionTitle
          title="新机一键环境初始化（Zero-Touch Bootstrap）"
          subtitle="复用内置 install_client.ps1 / ssh_bootstrap.ps1，支持内网离线安装包一键拉起 OpenSSH 与开机自启"
          right={
            <div className="flex items-center gap-2">
              {onReopenWizard && (
                <Button variant="ghost" size="sm" onClick={onReopenWizard}>
                  重新打开装机引导
                </Button>
              )}
              <Button
                variant="secondary"
                size="sm"
                disabled={bootBusy}
                onClick={() => handleBootstrap(false)}
              >
                预演检查 (-Preview)
              </Button>
              <Button
                variant="primary"
                size="sm"
                disabled={bootBusy}
                onClick={() => handleBootstrap(true)}
              >
                <Rocket className="h-3.5 w-3.5" />
                一键初始化 (-Apply)
              </Button>
            </div>
          }
        />

        <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
          <div className="rounded-xl border border-zinc-200/80 bg-[#FAFAFA] p-3">
            <div className="text-[11px] text-zinc-400">OpenSSH 远控</div>
            <div className="mt-1">
              <StatusDot
                ok={Boolean(bootStatus?.sshd_port_22_open)}
                label={bootStatus?.sshd_port_22_open ? "22 端口就绪" : "sshd 未监听"}
              />
            </div>
          </div>
          <div className="rounded-xl border border-zinc-200/80 bg-[#FAFAFA] p-3">
            <div className="text-[11px] text-zinc-400">MVPlatform 路径</div>
            <div className="mt-1">
              <StatusDot
                ok={Boolean(bootStatus?.mvplatform_ready)}
                label={bootStatus?.mvplatform_ready ? "已定位 exe" : "待配置路径"}
              />
            </div>
          </div>
          <div className="rounded-xl border border-zinc-200/80 bg-[#FAFAFA] p-3">
            <div className="text-[11px] text-zinc-400">本机 Daemon</div>
            <div className="mt-1">
              <StatusDot
                ok={Boolean(bootStatus?.daemon_running)}
                label={bootStatus?.daemon_running == null ? "状态未知" : bootStatus.daemon_running ? "运行中" : "未启动"}
              />
            </div>
          </div>
          <div className="rounded-xl border border-zinc-200/80 bg-[#FAFAFA] p-3">
            <div className="text-[11px] text-zinc-400">离线安装包</div>
            <div className="mt-1">
              <StatusDot
                ok={Boolean(bootStatus?.offline_ready)}
                label={
                  bootStatus?.offline_ready
                    ? `内置 ${bootStatus.offline_assets.length} 个离线包`
                    : "按需联网/手动"
                }
              />
            </div>
          </div>
        </div>

        <div className="mt-3 flex flex-wrap items-center gap-5 rounded-xl border border-zinc-200/80 bg-[#FAFAFA] px-4 py-2.5 text-xs text-zinc-700">
          <label className="inline-flex cursor-pointer items-center gap-2">
            <input
              type="checkbox"
              checked={optInstallSsh}
              onChange={(e) => setOptInstallSsh(e.target.checked)}
              className="rounded accent-zinc-900"
            />
            <span>安装 OpenSSH Server + 放行 22 端口（纯单机断网可取消勾选）</span>
          </label>
          <label className="inline-flex cursor-pointer items-center gap-2">
            <input
              type="checkbox"
              checked={optRegDaemon}
              onChange={(e) => setOptRegDaemon(e.target.checked)}
              className="rounded accent-zinc-900"
            />
            <span>注册 VisionCliDaemon 开机自启计划任务</span>
          </label>
        </div>

        {bootNotice && <p role={bootNotice.ok ? "status" : "alert"}
          className={`mt-3 rounded-xl px-3 py-2 text-xs ${bootNotice.ok ? "bg-emerald-50 text-emerald-900" : "bg-rose-50 text-rose-800"}`}>
          {bootNotice.text}
        </p>}
        {bootOutput && (
          <pre className="mt-3 max-h-36 overflow-auto rounded-xl bg-zinc-950 p-3 font-mono text-[11px] text-zinc-200">
            {bootOutput}
          </pre>
        )}
      </Card>

      {/* Hub SSH CA Trust Card */}
      <Card>
        <SectionTitle
          title="Hub SSH CA 信任与状态检测（短期证书免密登录）"
          subtitle="仅 SSH 证书登录需要此配置。写入需要管理员权限，会禁用 SSH 密码登录并重启 sshd。Runner 接单不受影响。"
          right={
            <div className="flex items-center gap-2">
              <Badge tone={bootStatus?.ssh_ca?.trusted ? "success" : "warn"}>
                {bootStatus?.ssh_ca?.trusted
                  ? `已信任 Hub CA (${bootStatus.ssh_ca.principal})`
                  : "未配置 SSH CA 信任"}
              </Badge>
              <Button variant="secondary" size="sm" disabled={caBusy} onClick={handleFetchSshCa}>
                从 Hub 拉取公钥
              </Button>
            </div>
          }
        />
        <div className="grid grid-cols-1 gap-3 md:grid-cols-3 text-xs mb-3">
          <div className="rounded-xl border border-zinc-200/80 bg-[#FAFAFA] p-3">
            <div className="text-[11px] text-zinc-400">CA 公钥文件 (hub_ca.pub)</div>
            <div className="mt-1">
              <StatusDot
                ok={Boolean(bootStatus?.ssh_ca?.ca_file_exists)}
                label={bootStatus?.ssh_ca?.ca_file_exists ? (bootStatus.ssh_ca.ca_key_preview || "已写入") : "未找到"}
              />
            </div>
          </div>
          <div className="rounded-xl border border-zinc-200/80 bg-[#FAFAFA] p-3">
            <div className="text-[11px] text-zinc-400">sshd_config 信任块</div>
            <div className="mt-1">
              <StatusDot
                ok={Boolean(bootStatus?.ssh_ca?.sshd_configured)}
                label={bootStatus?.ssh_ca?.sshd_configured ? "TrustedUserCAKeys 已启用" : "未写入配置"}
              />
            </div>
          </div>
          <div className="rounded-xl border border-zinc-200/80 bg-[#FAFAFA] p-3">
            <div className="text-[11px] text-zinc-400">允许证书主体 (Principal)</div>
            <div className="mt-1 font-mono font-semibold text-zinc-800">
              {bootStatus?.ssh_ca?.principal || "vision"}
            </div>
          </div>
        </div>
        <div className="grid grid-cols-1 gap-3 md:grid-cols-12">
          <input
            value={caPublicKey}
            onChange={(e) => { setCaPublicKey(e.target.value); setCaNotice(null); setCaOutput(null); }}
            disabled={caBusy}
            placeholder="粘贴 Hub SSH CA 公钥（如 ssh-ed25519 AAAA... hub-ssh-ca）"
            className="md:col-span-7 rounded-xl border border-zinc-200 bg-white px-3 py-2 font-mono text-xs"
          />
          <input
            value={caPrincipal}
            onChange={(e) => { setCaPrincipal(e.target.value); setCaNotice(null); setCaOutput(null); }}
            disabled={caBusy}
            placeholder="Principal（默认 vision）"
            className="md:col-span-2 rounded-xl border border-zinc-200 bg-white px-3 py-2 font-mono text-xs"
          />
          <div className="md:col-span-3 flex items-center justify-end gap-2">
            <Button
              variant="secondary"
              size="sm"
              disabled={caBusy || !caPublicKey.trim()}
              onClick={() => handleApplySshCa(true)}
            >
              预演
            </Button>
            <Button
              variant="primary"
              size="sm"
              disabled={caBusy || !caPublicKey.trim()}
              onClick={() => handleApplySshCa(false)}
            >
              写入信任
            </Button>
          </div>
        </div>
        {caBusy && <p role="status" className="mt-3 text-xs text-zinc-600">正在处理 SSH CA 配置…</p>}
        {caNotice && <p role={caNotice.ok ? "status" : "alert"}
          className={`mt-3 break-words rounded-xl px-3 py-2 text-xs ${caNotice.ok ? "bg-emerald-50 text-emerald-900" : "bg-rose-50 text-rose-800"}`}>
          {caNotice.text}
        </p>}
        {caOutput && <details className="mt-2 text-xs text-zinc-700">
          <summary className="cursor-pointer">查看脚本输出</summary>
          <pre className="mt-2 max-h-40 overflow-auto whitespace-pre-wrap break-all rounded-xl bg-zinc-950 p-3 font-mono text-zinc-200">{caOutput}</pre>
        </details>}
      </Card>

      {/* Station Name & Project Binding */}
      <Card>
        <SectionTitle
          title="1. 工位名称与锁定工程"
          subtitle="决定左侧栏与仪表盘展示的工位身份，以及哨兵/波形默认绑定的本机工程"
        />
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
          <div>
            <label className="mb-1.5 block text-xs font-medium text-zinc-700">产线 / 工位显示名称</label>
            <input
              value={lineName}
              onChange={(e) => setLineName(e.target.value)}
              placeholder="例如：3号贴片线 · AOI工位-02"
              className="w-full rounded-xl border border-zinc-200 bg-white px-3 py-2 text-xs disabled:bg-zinc-50 disabled:text-zinc-500"
            />
          </div>
          <div>
            <label className="mb-1.5 block text-xs font-medium text-zinc-700">本机锁定工程名</label>
            <div className="flex gap-2">
              <input
                value={lockedProject}
                onChange={(e) => setLockedProject(e.target.value)}
                placeholder="输入工程名或从右侧探测列表选择"
                className="flex-1 rounded-xl border border-zinc-200 bg-white px-3 py-2 font-mono text-xs disabled:bg-zinc-50 disabled:text-zinc-500"
              />
              {probe && probe.detected_projects.length > 0 && (
                <select
                  value={probe.detected_projects.includes(lockedProject) ? lockedProject : ""}
                  onChange={(e) => e.target.value && setLockedProject(e.target.value)}
                  className="rounded-xl border border-zinc-200 bg-white px-2.5 py-2 text-xs disabled:bg-zinc-50"
                >
                  <option value="">从本机目录选择...</option>
                  {probe.detected_projects.map((p) => (
                    <option key={p} value={p}>
                      {p}
                    </option>
                  ))}
                </select>
              )}
            </div>
          </div>
        </div>
      </Card>

      {/* Local Paths & Live Probe */}
      <Card>
        <SectionTitle
          title="2. MVPlatform 与本机目录路径"
          subtitle="直接对接 RuntimeConfig.load，支持一键自动扫描盘符与即时校验"
          right={
            <div className="flex items-center gap-2">
              <Button
                variant="secondary"
                size="sm"
                onClick={handleAutoDiscover}
              >
                <Sparkles className="h-3.5 w-3.5" />
                自动查找路径
              </Button>
              <Button variant="secondary" size="sm" onClick={() => handleProbePaths()}>
                <FolderSearch className="h-3.5 w-3.5" />
                探测校验路径
              </Button>
            </div>
          }
        />
        {probeNotice && <p role={probeNotice.ok ? "status" : "alert"}
          className={`mb-3 rounded-xl px-3 py-2 text-xs ${probeNotice.ok ? "bg-emerald-50 text-emerald-900" : "bg-rose-50 text-rose-800"}`}>
          {probeNotice.text}
        </p>}
        <div className="space-y-3.5">
          <div>
            <div className="mb-1 flex items-center justify-between">
              <label className="text-xs font-medium text-zinc-700">MVPlatform 安装目录 (bin_dir)</label>
              {probe && (
                <div className="flex items-center gap-3">
                  <StatusDot ok={probe.exe_exists} label="MVPlatform.exe" />
                  <StatusDot ok={probe.cfg_exists} label="MVPlatform.cfg" />
                </div>
              )}
            </div>
            <input
              value={binDir}
              onChange={(e) => setBinDir(e.target.value)}
              className="w-full rounded-xl border border-zinc-200 bg-white px-3 py-2 font-mono text-xs disabled:bg-zinc-50 disabled:text-zinc-500"
            />
          </div>

          <div>
            <div className="mb-1 flex items-center justify-between">
              <label className="text-xs font-medium text-zinc-700">视觉工程目录 (project_dir)</label>
              {probe && (
                <StatusDot
                  ok={probe.project_dir_exists}
                  label={
                    probe.project_dir_exists
                      ? `目录有效（发现 ${probe.detected_projects.length} 个工程）`
                      : "目录不存在"
                  }
                />
              )}
            </div>
            <input
              value={projectDir}
              onChange={(e) => setProjectDir(e.target.value)}
              className="w-full rounded-xl border border-zinc-200 bg-white px-3 py-2 font-mono text-xs disabled:bg-zinc-50 disabled:text-zinc-500"
            />
          </div>

          <div>
            <div className="mb-1 flex items-center justify-between">
              <label className="text-xs font-medium text-zinc-700">状态与快照目录 (state_dir)</label>
              {probe && (
                <StatusDot
                  ok={probe.state_dir_exists}
                  label={probe.state_dir_exists ? "目录存在" : "保存时自动创建"}
                />
              )}
            </div>
            <input
              value={stateDir}
              onChange={(e) => setStateDir(e.target.value)}
              className="w-full rounded-xl border border-zinc-200 bg-white px-3 py-2 font-mono text-xs disabled:bg-zinc-50 disabled:text-zinc-500"
            />
          </div>
        </div>
      </Card>

      {/* Agent & Hub Runner Binding */}
      <Card>
        <SectionTitle
          title="3. 后台代理与 Hub 接入配置"
          subtitle="推荐使用一次性激活码；设备名称、平台、标签与轮询配置由 Hub 下发，令牌不回显明文"
        />
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
          <div>
            <label className="mb-1.5 block text-xs font-medium text-zinc-700">本机 Daemon 端口</label>
            <input
              value={daemonPort}
              onChange={(e) => setDaemonPort(e.target.value)}
              className="w-full rounded-xl border border-zinc-200 bg-white px-3 py-2 font-mono text-xs disabled:bg-zinc-50 disabled:text-zinc-500"
            />
          </div>
          <div>
            <label className="mb-1.5 block text-xs font-medium text-zinc-700">Hub 服务器地址</label>
            <input
              value={hubServer}
              onChange={(e) => setHubServer(e.target.value)}
              placeholder="例如：http://192.168.10.5:8080"
              className="w-full rounded-xl border border-zinc-200 bg-white px-3 py-2 font-mono text-xs disabled:bg-zinc-50 disabled:text-zinc-500"
            />
          </div>
          <div className="md:col-span-2">
            <label className="mb-1.5 block text-xs font-medium text-zinc-700">
              一次性设备激活码 {runnerConfigured && <span className="text-emerald-600">（已绑定）</span>}
            </label>
            <div className="flex items-center gap-2">
              <input
                type="password"
                value={activationCode}
                onChange={(e) => setActivationCode(e.target.value)}
                placeholder="hub_activate_...（管理员在 Hub Runner 节点页签发，有效期默认 15 分钟）"
                className="min-w-0 flex-1 rounded-xl border border-zinc-200 bg-white px-3 py-2 font-mono text-xs disabled:bg-zinc-50 disabled:text-zinc-500"
              />
              <Button variant="secondary" size="sm" disabled={activating || !hubServer.trim() || !activationCode.trim()} onClick={handleActivate}>
                {activating ? "激活中…" : "验证并绑定"}
              </Button>
            </div>
            <p className="mt-1.5 text-[11px] text-zinc-500">重新激活会吊销该节点旧凭据；Runner 空闲时会自动重启应用新凭据，正在执行任务时会等待任务结束后重试。已绑定设备再次激活时需使用该节点新签发的激活码。</p>
            {activateNotice && <p role={activateNotice.ok ? "status" : "alert"}
              className={`mt-2 rounded-xl px-3 py-2 text-xs ${activateNotice.ok ? "bg-emerald-50 text-emerald-900" : "bg-rose-50 text-rose-800"}`}>
              {activateNotice.text}
            </p>}
          </div>
          <div className="md:col-span-2">
            <label className="mb-1.5 block text-xs font-medium text-zinc-700">
              兼容：已有 Runner 令牌 {runnerConfigured && !runnerIdentity && <span className="text-emerald-600">（已保存）</span>}
            </label>
            <input
              type="password"
              value={runnerToken}
              onChange={(e) => setRunnerToken(e.target.value)}
              placeholder={runnerConfigured ? "留空则保持当前凭据不变" : "旧版工程师分配的 Runner Token（可选）"}
              className="w-full rounded-xl border border-zinc-200 bg-white px-3 py-2 font-mono text-xs disabled:bg-zinc-50 disabled:text-zinc-500"
            />
          </div>
        </div>
        <label className="mt-4 flex items-start gap-2 rounded-xl border border-zinc-200 bg-[#FAFAFA] p-3 text-xs text-zinc-700">
          <input
            type="checkbox"
            className="mt-0.5 accent-zinc-900"
            checked={runnerAutostart}
            onChange={(e) => setRunnerAutostart(e.target.checked)}
          />
          <span>
            <span className="font-medium text-zinc-900">客户端启动时自动运行 Runner 并持续接单</span>
            <span className="mt-0.5 block text-[11px] text-zinc-500">
              当前接单状态：{runnerRunning ? "轮询接单中" : "未启动"}。关闭后仍可在「代理与任务」手动启动 Runner。
            </span>
          </span>
        </label>
        {runnerError && <p className="mt-2 text-xs text-rose-700">Runner：{runnerError}</p>}
        {(runnerIdentity || runnerServerConfig || runnerDeviceId) && (
          <div className="mt-4 rounded-xl border border-zinc-200/80 bg-[#FAFAFA] p-3 text-xs">
            <div className="mb-2 font-semibold text-zinc-800">服务端下发的设备信息</div>
            <div className="grid grid-cols-1 gap-x-4 gap-y-1.5 text-zinc-600 sm:grid-cols-2">
              {runnerIdentity?.name && <span>设备名称：<b className="text-zinc-900">{runnerIdentity.name}</b></span>}
              {runnerIdentity?.platform && <span>平台：<span className="font-mono">{runnerIdentity.platform}</span></span>}
              {runnerIdentity?.status && <span>状态：<span className="font-mono">{runnerIdentity.status}</span></span>}
              {runnerIdentity?.id && <span className="break-all">节点 ID：<span className="font-mono">{runnerIdentity.id}</span></span>}
              {(runnerDeviceId || runnerIdentity?.device_id) && <span className="break-all">设备标识：<span className="font-mono">{runnerDeviceId || runnerIdentity?.device_id}</span></span>}
              {runnerIdentity?.labels && <span className="break-all">标签：<span className="font-mono">{Object.entries(runnerIdentity.labels).map(([k, v]) => `${k}=${v}`).join(", ") || "-"}</span></span>}
              {runnerServerConfig?.poll_seconds && <span>轮询间隔：{runnerServerConfig.poll_seconds}s</span>}
              {runnerServerConfig?.report_interval_seconds && <span>上报间隔：{runnerServerConfig.report_interval_seconds}s</span>}
              {runnerIdentity?.last_report_at && <span>最近上报：{runnerIdentity.last_report_at}</span>}
              {runnerIdentity?.last_seen_at && <span>最近联系：{runnerIdentity.last_seen_at}</span>}
            </div>
          </div>
        )}
      </Card>
    </div>
  );
}
