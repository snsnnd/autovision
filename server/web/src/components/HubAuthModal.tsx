import { useEffect, useState } from "react";
import { apiGet, apiPost } from "../core/api";
import type { ServerShellContext } from "../core/moduleRegistry";
import { Badge, Button, ErrorAlert, Modal } from "./ui";

export function HubAuthModal({
  open,
  onClose,
  ctx,
}: {
  open: boolean;
  onClose: () => void;
  ctx: ServerShellContext;
}) {
  const [server, setServer] = useState("");
  const [username, setUsername] = useState("");
  const [token, setToken] = useState("");
  const [defaultProject, setDefaultProject] = useState("");
  const [depsRepo, setDepsRepo] = useState("");
  const [probeMsg, setProbeMsg] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (!open) return;
    setErr(null);
    setProbeMsg(null);
    void apiGet<Record<string, unknown>>("/api/hub/status").then((res) => {
      if (res.ok && res.data) {
        setServer(String(res.data.server || ""));
        setUsername(String(res.data.username || ""));
        setDefaultProject(String(res.data.default_project || ""));
        setDepsRepo(String(res.data.deps_repo || ""));
      }
    });
  }, [open]);

  const handleProbe = async () => {
    setBusy(true);
    setErr(null);
    setProbeMsg(null);
    try {
      const res = await apiGet<Record<string, unknown>>("/api/hub/status?check=1");
      if (res.ok) {
        const health = (res.data.health as Record<string, unknown> | undefined)?.ready;
        const me = (res.data.me as Record<string, unknown> | undefined)?.username;
        setProbeMsg(`探测成功 · 健康状态: ${health ? "ready" : "ok"} · 身份: ${String(me || username || "已认证")}`);
        await ctx.refreshHubStatus();
      } else {
        setErr(res.error || "健康探测失败");
      }
    } finally {
      setBusy(false);
    }
  };

  const handleSave = async () => {
    onClose();
    await ctx.requestPreviewAndApply({
      title: "保存 Hub 连接与认证配置",
      subtitle: "写入本地 .state/hub/config.json 并绑定默认工程/依赖仓库",
      endpoint: "/api/hub/auth",
      body: {
        server,
        username,
        token: token || undefined,
        default_project: defaultProject || undefined,
        deps_repo: depsRepo || undefined,
      },
      onApplied: () => {
        ctx.notify("Hub 连接配置已更新");
        void ctx.refreshHubStatus();
      },
    });
  };

  return (
    <Modal
      open={open}
      onClose={onClose}
      title="Hub 中心连接与认证"
      subtitle="配置私有 Hub 服务地址、会话/Agent 令牌与默认工程绑定"
      footer={
        <>
          <Button variant="secondary" onClick={handleProbe} disabled={busy}>
            探测连接 (--check)
          </Button>
          <Button variant="primary" onClick={handleSave} disabled={busy || !server.trim()}>
            预览并保存
          </Button>
        </>
      }
    >
      <div className="space-y-3.5">
        <ErrorAlert message={err} />
        {probeMsg && (
          <div className="px-3 py-2 rounded-xl bg-[#ECFDF5] border border-[#A7F3D0] text-[12.5px] text-[#047857]">
            {probeMsg}
          </div>
        )}
        <div className="flex items-center gap-2 text-[12px] text-[#6B7280]">
          <span>当前状态：</span>
          {ctx.hubStatus?.configured ? (
            <Badge tone={ctx.hubStatus.healthy ? "ok" : "neutral"}>
              {ctx.hubStatus.healthy ? "在线就绪" : "已配置"}
            </Badge>
          ) : (
            <Badge tone="warn">未配置</Badge>
          )}
        </div>
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
          <label className="block space-y-1">
            <span className="text-[12px] font-medium text-[#374151]">Hub 服务地址</span>
            <input
              value={server}
              onChange={(e) => setServer(e.target.value)}
              placeholder="http://127.0.0.1:8080"
              className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC] bg-white focus:outline-none focus:border-[#111827]"
            />
          </label>
          <label className="block space-y-1">
            <span className="text-[12px] font-medium text-[#374151]">用户名</span>
            <input
              value={username}
              onChange={(e) => setUsername(e.target.value)}
              placeholder="admin"
              className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC] bg-white focus:outline-none focus:border-[#111827]"
            />
          </label>
          <label className="block space-y-1 sm:col-span-2">
            <span className="text-[12px] font-medium text-[#374151]">访问令牌（Token，留空保留当前）</span>
            <input
              type="password"
              value={token}
              onChange={(e) => setToken(e.target.value)}
              placeholder="hub_agent_... 或会话令牌"
              className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC] bg-white focus:outline-none focus:border-[#111827]"
            />
          </label>
          <label className="block space-y-1">
            <span className="text-[12px] font-medium text-[#374151]">默认 Hub 工程</span>
            <input
              value={defaultProject}
              onChange={(e) => setDefaultProject(e.target.value)}
              placeholder="vision-demo"
              className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC] bg-white focus:outline-none focus:border-[#111827]"
            />
          </label>
          <label className="block space-y-1">
            <span className="text-[12px] font-medium text-[#374151]">公共依赖仓库 (deps_repo)</span>
            <input
              value={depsRepo}
              onChange={(e) => setDepsRepo(e.target.value)}
              placeholder="common-com-dll"
              className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC] bg-white focus:outline-none focus:border-[#111827]"
            />
          </label>
        </div>
        <div className="pt-1 flex justify-end">
          <Button
            size="sm"
            variant="ghost"
            onClick={() => {
              void apiPost("/api/hub/auth", { clear: true, apply: true }).then(() => {
                ctx.notify("已清除本地 Hub 凭据");
                void ctx.refreshHubStatus();
                onClose();
              });
            }}
          >
            清除本地凭据
          </Button>
        </div>
      </div>
    </Modal>
  );
}
