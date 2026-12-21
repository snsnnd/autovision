import { useCallback, useEffect, useMemo, useState } from "react";
import { Plus, RefreshCw, Server, Terminal, Trash2 } from "lucide-react";
import { apiGet, apiPost } from "../../core/api";
import type { ServerShellContext } from "../../core/moduleRegistry";
import { Badge, Button, Card, CopyButton, EmptyState, ErrorAlert, Modal, SplitPane } from "../../components/ui";

interface EnvItem {
  id: string;
  slug?: string;
  name?: string;
  description?: string;
  platform?: string;
  target_platform?: string;
  labels?: Record<string, string>;
  target_labels?: Record<string, string>;
  state?: string;
  status?: string;
  current_release_id?: string | null;
  previous_release_id?: string | null;
  version?: number;
}

interface RunnerItem {
  id: string;
  name?: string;
  platform?: string;
  labels?: Record<string, string>;
  status?: string;
  last_seen_at?: string;
}

function isEnvAbnormal(e: EnvItem): boolean {
  const s = String(e.state || e.status || "").toLowerCase();
  return s.includes("unknown") || s.includes("fail") || s.includes("offline");
}

function formatLabels(labels?: Record<string, string>): string[] {
  if (!labels || typeof labels !== "object") return [];
  return Object.entries(labels).map(([k, v]) => `${k}=${v}`);
}

export function EnvironmentsPage({ ctx }: { ctx: ServerShellContext }) {
  const [viewMode, setViewMode] = useState<"envs" | "runners">("envs");
  const [envs, setEnvs] = useState<EnvItem[]>([]);
  const [runners, setRunners] = useState<RunnerItem[]>([]);
  const [selectedId, setSelectedId] = useState("");
  const [loading, setLoading] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  const [createOpen, setCreateOpen] = useState(false);
  const [newSlug, setNewSlug] = useState("");
  const [newName, setNewName] = useState("");
  const [newPlatform, setNewPlatform] = useState("windows-x64");
  const [newLabels, setNewLabels] = useState("vision=mvp");

  const [runnerOpen, setRunnerOpen] = useState(false);
  const [runnerName, setRunnerName] = useState("");
  const [runnerPlatform, setRunnerPlatform] = useState("windows-x64");
  const [runnerLabels, setRunnerLabels] = useState("vision=mvp");

  const [sshOpen, setSshOpen] = useState(false);
  const [sshUser, setSshUser] = useState("");
  const [sshTtl, setSshTtl] = useState("600");
  const [sshResult, setSshResult] = useState<Record<string, unknown> | null>(null);

  const loadAll = useCallback(async () => {
    setLoading(true);
    setErr(null);
    try {
      const [envRes, runRes] = await Promise.all([
        apiGet<{ environments?: EnvItem[] }>(`/api/hub/envs${ctx.selectedProject ? `?project_hub=${encodeURIComponent(ctx.selectedProject)}` : ""}`),
        apiGet<{ runners?: RunnerItem[] }>("/api/hub/runners"),
      ]);
      if (envRes.ok) {
        const list = (envRes.data.environments || []) as EnvItem[];
        list.sort((a, b) => Number(isEnvAbnormal(b)) - Number(isEnvAbnormal(a)));
        setEnvs(list);
        if (list.length > 0 && !selectedId) {
          setSelectedId(String(list[0].id || list[0].slug || ""));
        }
      } else if (envRes.error) {
        setErr(envRes.error);
      }
      if (runRes.ok) {
        setRunners((runRes.data.runners || []) as RunnerItem[]);
      }
    } finally {
      setLoading(false);
    }
  }, [selectedId, ctx.selectedProject]);

  useEffect(() => {
    void loadAll();
  }, [loadAll]);

  const selectedEnv = useMemo(
    () => envs.find((e) => e.id === selectedId || e.slug === selectedId) || null,
    [envs, selectedId]
  );

  const handleCreateEnv = async () => {
    setCreateOpen(false);
    await ctx.requestPreviewAndApply({
      title: `创建部署环境 ${newSlug}`,
      subtitle: "绑定目标 platform 与 labels，后续可用于定向发布与灰度部署",
      endpoint: "/api/hub/envs/create",
      body: {
        project_hub: ctx.selectedProject || undefined,
        slug: newSlug.trim(),
        name: newName.trim() || newSlug.trim(),
        platform: newPlatform.trim(),
        labels: newLabels
          .split(",")
          .map((s) => s.trim())
          .filter(Boolean),
      },
      onApplied: () => {
        ctx.notify(`环境 ${newSlug} 已创建`);
        void loadAll();
      },
    });
  };

  const handleRegisterRunner = async () => {
    setRunnerOpen(false);
    await ctx.requestPreviewAndApply({
      title: `注册现场 Runner: ${runnerName}`,
      subtitle: "签发 hub_runner_* 凭据用于领取匹配 platform/labels 的构建与部署任务",
      endpoint: "/api/hub/runners/register",
      body: {
        name: runnerName.trim(),
        platform: runnerPlatform.trim(),
        labels: runnerLabels
          .split(",")
          .map((s) => s.trim())
          .filter(Boolean),
        save: false,
      },
      onApplied: () => {
        ctx.notify(`Runner ${runnerName} 已注册`);
        void loadAll();
      },
    });
  };

  const handleDeleteEnv = async (env: EnvItem) => {
    await ctx.requestPreviewAndApply({
      title: `删除部署环境 ${env.name || env.slug}`,
      subtitle: "将带版本 CAS 校验删除该环境记录",
      endpoint: "/api/hub/envs/delete",
      body: {
        project_hub: ctx.selectedProject || undefined,
        env_ref: env.slug || env.id,
        version: env.version,
      },
      onApplied: () => {
        ctx.notify("环境已删除");
        setSelectedId("");
        void loadAll();
      },
    });
  };

  const handlePlanSsh = async () => {
    if (!selectedEnv) return;
    setSshResult(null);
    const res = await apiPost<Record<string, unknown>>("/api/hub/ssh/plan", {
      environment: selectedEnv.slug || selectedEnv.id,
      ttl: Number(sshTtl) || 600,
      user: sshUser.trim() || undefined,
      print_command: true,
      dry_run: true,
    });
    if (res.ok) {
      setSshResult(res.data);
    } else {
      ctx.notify(res.error || "生成 SSH 计划失败", "error");
    }
  };

  return (
    <div className="h-full flex flex-col gap-3 min-h-0">
      <div className="flex flex-wrap items-center justify-between gap-2 shrink-0">
        <div>
          <h1 className="text-[16px] font-semibold text-[#111827]">环境与机台总览</h1>
          <p className="text-[12px] text-[#6B7280]">
            集中管理产线部署环境（platform/labels）、在线 Runner 与短期 SSH 应急通道
          </p>
        </div>
        <div className="flex items-center gap-2">
          <div className="inline-flex p-0.5 rounded-xl bg-[#F3F3F0] border border-[#E5E5E0]">
            <button
              type="button"
              onClick={() => setViewMode("envs")}
              className={`px-3 py-1 text-[12px] rounded-lg cursor-pointer transition-colors ${
                viewMode === "envs" ? "bg-white text-[#111827] font-medium shadow-xs" : "text-[#6B7280]"
              }`}
            >
              环境 ({envs.length})
            </button>
            <button
              type="button"
              onClick={() => setViewMode("runners")}
              className={`px-3 py-1 text-[12px] rounded-lg cursor-pointer transition-colors ${
                viewMode === "runners" ? "bg-white text-[#111827] font-medium shadow-xs" : "text-[#6B7280]"
              }`}
            >
              Runners ({runners.length})
            </button>
          </div>
          <Button size="sm" onClick={() => void loadAll()} disabled={loading}>
            <RefreshCw size={13} className={loading ? "animate-spin" : ""} />
            <span>刷新</span>
          </Button>
          {viewMode === "envs" ? (
            <Button size="sm" variant="primary" onClick={() => setCreateOpen(true)}>
              <Plus size={13} />
              <span>新建环境</span>
            </Button>
          ) : (
            <Button size="sm" variant="primary" onClick={() => setRunnerOpen(true)}>
              <Plus size={13} />
              <span>注册 Runner</span>
            </Button>
          )}
        </div>
      </div>

      <ErrorAlert message={err} />

      {viewMode === "runners" ? (
        <Card title="已注册 Hub Runner 节点" subtitle="按 platform 与 labels 匹配领取 Build / Deploy 任务" className="flex-1 overflow-y-auto">
          {runners.length === 0 ? (
            <EmptyState title="暂无已注册 Runner" description="点击右上角「注册 Runner」或在现场工控机运行 hub runner-register。" />
          ) : (
            <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-3">
              {runners.map((r) => (
                <div key={r.id} className="p-3.5 rounded-xl border border-[#E6E6E1] bg-[#FAFAF8] space-y-2">
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-[13.5px] font-semibold text-[#111827] truncate">{r.name || r.id}</span>
                    <Badge tone={r.status === "online" ? "ok" : r.status === "draining" ? "warn" : "neutral"}>
                      {r.status || "unknown"}
                    </Badge>
                  </div>
                  <div className="text-[12px] text-[#4B5563]">平台: {r.platform || "通用"}</div>
                  <div className="flex flex-wrap gap-1">
                    {formatLabels(r.labels).map((lb) => (
                      <Badge key={lb}>{lb}</Badge>
                    ))}
                  </div>
                </div>
              ))}
            </div>
          )}
        </Card>
      ) : (
        <SplitPane
          left={
            <>
              <div className="px-3.5 py-2.5 border-b border-[#EFEFEA] text-[12px] font-semibold text-[#4B5563]">
                产线环境清单（异常置顶）
              </div>
              <div className="flex-1 overflow-y-auto p-2 space-y-1">
                {envs.length === 0 ? (
                  <div className="p-4 text-center text-[12px] text-[#6B7280]">
                    {ctx.hubStatus?.configured ? "暂无部署环境" : "请先在左下角连接 Hub"}
                  </div>
                ) : (
                  envs.map((env) => {
                    const key = String(env.id || env.slug);
                    const active = selectedEnv && (selectedEnv.id === env.id || selectedEnv.slug === env.slug);
                    const abnormal = isEnvAbnormal(env);
                    return (
                      <button
                        key={key}
                        type="button"
                        onClick={() => setSelectedId(key)}
                        className={`w-full text-left px-3 py-2.5 rounded-xl transition-all cursor-pointer border ${
                          active
                            ? "bg-white border-[#D6D6D0] shadow-[0_1px_2px_rgba(0,0,0,0.04)]"
                            : "bg-transparent border-transparent hover:bg-[#EFEFEA]"
                        }`}
                      >
                        <div className="flex items-center justify-between gap-2">
                          <span className="text-[13px] font-medium text-[#111827] truncate">
                            {env.name || env.slug}
                          </span>
                          <Badge tone={abnormal ? "error" : "ok"}>{env.state || env.status || "ready"}</Badge>
                        </div>
                        <div className="mt-1 flex items-center gap-2 text-[11px] text-[#6B7280] truncate">
                          <span>{env.target_platform || env.platform || "未指定平台"}</span>
                          {env.current_release_id && <span>· {env.current_release_id.slice(0, 8)}</span>}
                        </div>
                      </button>
                    );
                  })
                )}
              </div>
            </>
          }
          right={
            selectedEnv ? (
              <div className="space-y-3">
                <Card
                  title={selectedEnv.name || selectedEnv.slug}
                  subtitle={selectedEnv.description || `Slug: ${selectedEnv.slug || selectedEnv.id}`}
                  actions={
                    <>
                      <Button size="sm" onClick={() => setSshOpen(true)}>
                        <Terminal size={13} />
                        <span>短期 SSH</span>
                      </Button>
                      <Button
                        size="sm"
                        variant="primary"
                        onClick={() =>
                          ctx.navigate("hub-releases", { env: String(selectedEnv.slug || selectedEnv.id) })
                        }
                      >
                        <Server size={13} />
                        <span>发布与回滚</span>
                      </Button>
                      <Button size="sm" variant="danger" onClick={() => void handleDeleteEnv(selectedEnv)}>
                        <Trash2 size={13} />
                        <span>删除</span>
                      </Button>
                    </>
                  }
                >
                  <div className="grid grid-cols-1 md:grid-cols-3 gap-3 text-[12.5px]">
                    <div className="p-3 rounded-xl bg-[#FAFAF8] border border-[#EFEFEA]">
                      <div className="text-[#6B7280] text-[11.5px]">目标平台</div>
                      <div className="font-medium text-[#111827] mt-0.5">
                        {selectedEnv.target_platform || selectedEnv.platform || "未约束"}
                      </div>
                    </div>
                    <div className="p-3 rounded-xl bg-[#FAFAF8] border border-[#EFEFEA]">
                      <div className="text-[#6B7280] text-[11.5px]">当前线上 Release</div>
                      <div className="font-mono text-[12px] text-[#111827] mt-0.5 truncate">
                        {selectedEnv.current_release_id || "尚未部署"}
                      </div>
                    </div>
                    <div className="p-3 rounded-xl bg-[#FAFAF8] border border-[#EFEFEA]">
                      <div className="text-[#6B7280] text-[11.5px]">上一稳定 Release（回滚点）</div>
                      <div className="font-mono text-[12px] text-[#111827] mt-0.5 truncate">
                        {selectedEnv.previous_release_id || "无"}
                      </div>
                    </div>
                  </div>
                  <div className="mt-3 flex flex-wrap items-center gap-1.5">
                    <span className="text-[12px] text-[#6B7280] mr-1">匹配标签:</span>
                    {formatLabels(selectedEnv.target_labels || selectedEnv.labels).length > 0 ? (
                      formatLabels(selectedEnv.target_labels || selectedEnv.labels).map((lb) => (
                        <Badge key={lb} tone="info">
                          {lb}
                        </Badge>
                      ))
                    ) : (
                      <span className="text-[12px] text-[#9CA3AF]">无额外标签约束</span>
                    )}
                  </div>
                </Card>

                <Card title="匹配此环境的 Runner 节点" subtitle="实时依据 platform 与 labels 过滤">
                  <div className="space-y-2">
                    {runners
                      .filter((r) => {
                        const ep = selectedEnv.target_platform || selectedEnv.platform;
                        return !ep || r.platform === ep;
                      })
                      .map((r) => (
                        <div
                          key={r.id}
                          className="flex items-center justify-between px-3 py-2 rounded-xl bg-[#FAFAF8] border border-[#EFEFEA]"
                        >
                          <div className="flex items-center gap-2 min-w-0">
                            <span className="text-[13px] font-medium text-[#111827] truncate">{r.name || r.id}</span>
                            <Badge>{r.platform || "any"}</Badge>
                          </div>
                          <Badge tone={r.status === "online" ? "ok" : "neutral"}>{r.status || "idle"}</Badge>
                        </div>
                      ))}
                  </div>
                </Card>
              </div>
            ) : (
              <EmptyState
                title="选择左侧部署环境查看详情"
                description="或点击右上角「新建环境」绑定产线工控机平台与标签。"
              />
            )
          }
        />
      )}

      {/* Create Env Modal */}
      <Modal
        open={createOpen}
        onClose={() => setCreateOpen(false)}
        title="新建 Hub 部署环境"
        footer={
          <>
            <Button onClick={() => setCreateOpen(false)}>取消</Button>
            <Button variant="primary" onClick={() => void handleCreateEnv()} disabled={!newSlug.trim()}>
              预览创建
            </Button>
          </>
        }
      >
        <div className="space-y-3">
          <label className="block space-y-1">
            <span className="text-[12px] font-medium text-[#374151]">环境标识 (slug)</span>
            <input
              value={newSlug}
              onChange={(e) => setNewSlug(e.target.value)}
              placeholder="line-17-ipc"
              className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]"
            />
          </label>
          <label className="block space-y-1">
            <span className="text-[12px] font-medium text-[#374151]">显示名称</span>
            <input
              value={newName}
              onChange={(e) => setNewName(e.target.value)}
              placeholder="17号产线工控机"
              className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]"
            />
          </label>
          <div className="grid grid-cols-2 gap-3">
            <label className="block space-y-1">
              <span className="text-[12px] font-medium text-[#374151]">目标平台</span>
              <input
                value={newPlatform}
                onChange={(e) => setNewPlatform(e.target.value)}
                className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]"
              />
            </label>
            <label className="block space-y-1">
              <span className="text-[12px] font-medium text-[#374151]">目标标签 (逗号分隔 k=v)</span>
              <input
                value={newLabels}
                onChange={(e) => setNewLabels(e.target.value)}
                className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]"
              />
            </label>
          </div>
        </div>
      </Modal>

      {/* Register Runner Modal */}
      <Modal
        open={runnerOpen}
        onClose={() => setRunnerOpen(false)}
        title="注册现场 Runner"
        footer={
          <>
            <Button onClick={() => setRunnerOpen(false)}>取消</Button>
            <Button variant="primary" onClick={() => void handleRegisterRunner()} disabled={!runnerName.trim()}>
              预览注册
            </Button>
          </>
        }
      >
        <div className="space-y-3">
          <label className="block space-y-1">
            <span className="text-[12px] font-medium text-[#374151]">Runner 名称</span>
            <input
              value={runnerName}
              onChange={(e) => setRunnerName(e.target.value)}
              placeholder="ipc-line17-win"
              className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]"
            />
          </label>
          <div className="grid grid-cols-2 gap-3">
            <label className="block space-y-1">
              <span className="text-[12px] font-medium text-[#374151]">Platform</span>
              <input
                value={runnerPlatform}
                onChange={(e) => setRunnerPlatform(e.target.value)}
                className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]"
              />
            </label>
            <label className="block space-y-1">
              <span className="text-[12px] font-medium text-[#374151]">Labels (逗号分隔 k=v)</span>
              <input
                value={runnerLabels}
                onChange={(e) => setRunnerLabels(e.target.value)}
                className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]"
              />
            </label>
          </div>
        </div>
      </Modal>

      {/* Short-lived SSH Modal */}
      <Modal
        open={sshOpen}
        onClose={() => setSshOpen(false)}
        title={`短期 Ed25519 SSH 证书 · ${selectedEnv?.name || selectedEnv?.slug || ""}`}
        subtitle="Hub CA 签发 1–1800 秒临时证书，仅含 permit-pty 权限"
        footer={
          <>
            <Button onClick={() => setSshOpen(false)}>关闭</Button>
            <Button variant="primary" onClick={() => void handlePlanSsh()}>
              生成连接计划与命令
            </Button>
          </>
        }
      >
        <div className="space-y-3">
          <div className="grid grid-cols-2 gap-3">
            <label className="block space-y-1">
              <span className="text-[12px] font-medium text-[#374151]">目标用户名（可选）</span>
              <input
                value={sshUser}
                onChange={(e) => setSshUser(e.target.value)}
                placeholder="operator"
                className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]"
              />
            </label>
            <label className="block space-y-1">
              <span className="text-[12px] font-medium text-[#374151]">证书有效期 (秒)</span>
              <input
                value={sshTtl}
                onChange={(e) => setSshTtl(e.target.value)}
                className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]"
              />
            </label>
          </div>
          {sshResult && (
            <div className="p-3 rounded-xl bg-[#FAFAF8] border border-[#E6E6E1] space-y-2">
              <div className="flex items-center justify-between">
                <span className="text-[12px] font-medium text-[#111827]">SSH 命令预览</span>
                {typeof sshResult.command_text === "string" && <CopyButton text={sshResult.command_text} />}
              </div>
              <pre className="text-[11.5px] font-mono text-[#1F2937] overflow-x-auto">
                {JSON.stringify(sshResult, null, 2)}
              </pre>
            </div>
          )}
        </div>
      </Modal>
    </div>
  );
}
