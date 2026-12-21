import { useCallback, useEffect, useState } from "react";
import { Bot, KeyRound, Plus, RefreshCw, Trash2 } from "lucide-react";
import { hubV1 } from "../../core/api";
import type { ServerShellContext } from "../../core/moduleRegistry";
import { Badge, Button, Card, CopyButton, EmptyState, ErrorAlert, Modal, SplitPane } from "../../components/ui";

interface ServiceAccountItem {
  id: string;
  name: string;
  description?: string;
  active?: boolean;
}

interface AgentTokenItem {
  id: string;
  name?: string;
  scopes?: string[];
  expires_at?: string;
  revoked_at?: string | null;
}

export function ServiceAccountsPage({ ctx }: { ctx: ServerShellContext }) {
  const [accounts, setAccounts] = useState<ServiceAccountItem[]>([]);
  const [selectedId, setSelectedId] = useState("");
  const [tokens, setTokens] = useState<AgentTokenItem[]>([]);
  const [err, setErr] = useState<string | null>(null);

  const [createOpen, setCreateOpen] = useState(false);
  const [saName, setSaName] = useState("");
  const [saDesc, setSaDesc] = useState("");

  const [tokenOpen, setTokenOpen] = useState(false);
  const [tokName, setTokName] = useState("ci-agent");
  const [tokScopes, setTokScopes] = useState("project.read,repository.read,repository.write");
  const [createdPlainToken, setCreatedPlainToken] = useState<string | null>(null);

  const loadAccounts = useCallback(async () => {
    setErr(null);
    const res = await hubV1<{ service_accounts?: ServiceAccountItem[]; items?: ServiceAccountItem[] }>(
      "GET",
      "/service-accounts"
    );
    if (res.ok) {
      const list = res.data.service_accounts || res.data.items || [];
      setAccounts(list);
      if (list.length > 0 && !selectedId) setSelectedId(list[0].id);
    } else {
      setErr(res.error || "加载 Service Accounts 失败");
    }
  }, [selectedId]);

  const loadTokens = useCallback(async (saId: string) => {
    if (!saId) return;
    const res = await hubV1<{ tokens?: AgentTokenItem[]; items?: AgentTokenItem[] }>(
      "GET",
      `/service-accounts/${encodeURIComponent(saId)}/tokens`
    );
    if (res.ok) setTokens(res.data.tokens || res.data.items || []);
  }, []);

  useEffect(() => {
    void loadAccounts();
  }, [loadAccounts]);

  useEffect(() => {
    if (selectedId) void loadTokens(selectedId);
  }, [selectedId, loadTokens]);

  const handleCreateSA = async () => {
    const res = await hubV1("POST", "/service-accounts", {
      name: saName.trim(),
      description: saDesc.trim(),
    });
    if (res.ok) {
      ctx.notify(`Service Account ${saName} 已创建`);
      setCreateOpen(false);
      setSaName("");
      setSaDesc("");
      void loadAccounts();
    } else {
      ctx.notify(res.error || "创建失败", "error");
    }
  };

  const handleIssueToken = async () => {
    if (!selectedId) return;
    const res = await hubV1<{ token?: string; plaintext_token?: string }>(
      "POST",
      `/service-accounts/${encodeURIComponent(selectedId)}/tokens`,
      {
        name: tokName.trim(),
        scopes: tokScopes
          .split(",")
          .map((s) => s.trim())
          .filter(Boolean),
      }
    );
    if (res.ok) {
      setCreatedPlainToken(String(res.data.token || res.data.plaintext_token || ""));
      setTokenOpen(false);
      void loadTokens(selectedId);
    } else {
      ctx.notify(res.error || "签发令牌失败", "error");
    }
  };

  const handleRevoke = async (tokId: string) => {
    const res = await hubV1("DELETE", `/tokens/${encodeURIComponent(tokId)}`);
    if (res.ok) {
      ctx.notify("令牌已即时撤销");
      void loadTokens(selectedId);
    } else {
      ctx.notify(res.error || "撤销失败", "error");
    }
  };

  return (
    <div className="h-full flex flex-col gap-3 min-h-0">
      <div className="flex flex-wrap items-center justify-between gap-2 shrink-0">
        <div>
          <h1 className="text-[16px] font-semibold text-[#111827]">Service Accounts 与 Agent 令牌</h1>
          <p className="text-[12px] text-[#6B7280]">
            为自动化工具、CI 或 AI Agent 签发受限 hub_agent_* 令牌（仅显式展示一次明文，库内只存 SHA-256）
          </p>
        </div>
        <div className="flex items-center gap-2">
          <Button size="sm" onClick={() => void loadAccounts()}>
            <RefreshCw size={13} />
            <span>刷新</span>
          </Button>
          <Button size="sm" variant="primary" onClick={() => setCreateOpen(true)}>
            <Plus size={13} />
            <span>新建服务账号</span>
          </Button>
        </div>
      </div>

      <ErrorAlert message={err} />

      {createdPlainToken && (
        <div className="p-3.5 rounded-2xl bg-[#ECFDF5] border border-[#A7F3D0] flex flex-wrap items-center justify-between gap-3">
          <div className="min-w-0">
            <div className="text-[12.5px] font-semibold text-[#065F46]">新 Agent 令牌已签发（请立即复制，关闭后不再显示明文）</div>
            <div className="font-mono text-[12px] text-[#047857] mt-0.5 break-all">{createdPlainToken}</div>
          </div>
          <div className="flex items-center gap-2">
            <CopyButton text={createdPlainToken} label="复制令牌" />
            <Button size="sm" onClick={() => setCreatedPlainToken(null)}>
              关闭提示
            </Button>
          </div>
        </div>
      )}

      <SplitPane
        leftWidth="w-[260px]"
        left={
          <>
            <div className="px-3.5 py-2.5 border-b border-[#EFEFEA] text-[12px] font-semibold text-[#4B5563]">
              服务账号 ({accounts.length})
            </div>
            <div className="flex-1 overflow-y-auto p-2 space-y-1">
              {accounts.map((a) => (
                <button
                  key={a.id}
                  type="button"
                  onClick={() => setSelectedId(a.id)}
                  className={`w-full text-left px-3 py-2.5 rounded-xl border cursor-pointer ${
                    selectedId === a.id
                      ? "bg-white border-[#D6D6D0] shadow-xs"
                      : "border-transparent hover:bg-[#EFEFEA]"
                  }`}
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="flex items-center gap-1.5 text-[13px] font-medium text-[#111827] truncate">
                      <Bot size={14} className="shrink-0" />
                      {a.name}
                    </span>
                    <Badge tone={(a.active ?? true) ? "ok" : "neutral"}>{(a.active ?? true) ? "启用" : "停用"}</Badge>
                  </div>
                  {a.description && <div className="text-[11px] text-[#6B7280] mt-0.5 truncate">{a.description}</div>}
                </button>
              ))}
            </div>
          </>
        }
        right={
          selectedId ? (
            <Card
              title="已签发令牌列表"
              actions={
                <Button size="sm" variant="primary" onClick={() => setTokenOpen(true)}>
                  <KeyRound size={13} />
                  <span>签发新令牌</span>
                </Button>
              }
            >
              {tokens.length === 0 ? (
                <EmptyState title="暂无令牌" description="点击右上角「签发新令牌」配置细粒度 Scope。" />
              ) : (
                <div className="space-y-2">
                  {tokens.map((t) => (
                    <div
                      key={t.id}
                      className="flex flex-wrap items-center justify-between gap-2 px-3.5 py-2.5 rounded-xl bg-[#FAFAF8] border border-[#EFEFEA]"
                    >
                      <div>
                        <div className="flex items-center gap-2">
                          <span className="text-[13px] font-medium text-[#111827]">{t.name || t.id.slice(0, 8)}</span>
                          <Badge tone={t.revoked_at ? "error" : "ok"}>{t.revoked_at ? "已撤销" : "有效"}</Badge>
                        </div>
                        <div className="flex flex-wrap gap-1 mt-1">
                          {(t.scopes || []).map((s) => (
                            <Badge key={s} tone="info">
                              {s}
                            </Badge>
                          ))}
                        </div>
                      </div>
                      {!t.revoked_at && (
                        <Button size="sm" variant="danger" onClick={() => void handleRevoke(t.id)}>
                          <Trash2 size={13} />
                          <span>撤销</span>
                        </Button>
                      )}
                    </div>
                  ))}
                </div>
              )}
            </Card>
          ) : (
            <EmptyState title="选择左侧服务账号管理 Agent 令牌" />
          )
        }
      />

      <Modal
        open={createOpen}
        onClose={() => setCreateOpen(false)}
        title="新建 Service Account"
        footer={
          <>
            <Button onClick={() => setCreateOpen(false)}>取消</Button>
            <Button variant="primary" onClick={() => void handleCreateSA()} disabled={!saName.trim()}>
              创建
            </Button>
          </>
        }
      >
        <div className="space-y-3">
          <label className="block space-y-1">
            <span className="text-[12px] font-medium text-[#374151]">账号名称</span>
            <input value={saName} onChange={(e) => setSaName(e.target.value)} placeholder="auto-tune-agent" className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]" />
          </label>
          <label className="block space-y-1">
            <span className="text-[12px] font-medium text-[#374151]">说明</span>
            <input value={saDesc} onChange={(e) => setSaDesc(e.target.value)} placeholder="用于自动推送工程快照与知识库" className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]" />
          </label>
        </div>
      </Modal>

      <Modal
        open={tokenOpen}
        onClose={() => setTokenOpen(false)}
        title="签发 hub_agent_* 令牌"
        footer={
          <>
            <Button onClick={() => setTokenOpen(false)}>取消</Button>
            <Button variant="primary" onClick={() => void handleIssueToken()} disabled={!tokName.trim()}>
              签发令牌
            </Button>
          </>
        }
      >
        <div className="space-y-3">
          <label className="block space-y-1">
            <span className="text-[12px] font-medium text-[#374151]">令牌备注名</span>
            <input value={tokName} onChange={(e) => setTokName(e.target.value)} className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]" />
          </label>
          <label className="block space-y-1">
            <span className="text-[12px] font-medium text-[#374151]">权限 Scopes（逗号分隔）</span>
            <input value={tokScopes} onChange={(e) => setTokScopes(e.target.value)} className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]" />
          </label>
        </div>
      </Modal>
    </div>
  );
}
