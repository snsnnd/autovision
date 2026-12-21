import { useCallback, useEffect, useState } from "react";
import { RefreshCw, ScrollText, ShieldCheck } from "lucide-react";
import { hubV1 } from "../../core/api";
import type { ServerShellContext } from "../../core/moduleRegistry";
import { Badge, Button, Card, CopyButton, EmptyState, ErrorAlert } from "../../components/ui";

interface AuditEventItem {
  sequence?: number;
  id?: string;
  request_id?: string;
  actor_id?: string;
  action?: string;
  outcome?: string;
  target?: string;
  occurred_at?: string;
}

export function AuditSystemPage({ ctx }: { ctx: ServerShellContext }) {
  const [events, setEvents] = useState<AuditEventItem[]>([]);
  const [actionFilter, setActionFilter] = useState("");
  const [outcomeFilter, setOutcomeFilter] = useState("");
  const [sshCa, setSshCa] = useState<string>("");
  const [err, setErr] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    setErr(null);
    try {
      const qs = new URLSearchParams();
      qs.set("limit", "50");
      if (actionFilter.trim()) qs.set("action", actionFilter.trim());
      if (outcomeFilter.trim()) qs.set("outcome", outcomeFilter.trim());

      const [auditRes, caRes] = await Promise.all([
        hubV1<{ events?: AuditEventItem[]; items?: AuditEventItem[] }>("GET", `/audit?${qs.toString()}`),
        hubV1<{ public_key?: string }>("GET", "/ssh/ca"),
      ]);
      if (auditRes.ok) {
        setEvents(auditRes.data.events || auditRes.data.items || []);
      } else {
        setErr(auditRes.error || "加载审计日志失败（需管理员权限）");
      }
      if (caRes.ok && caRes.data.public_key) {
        setSshCa(caRes.data.public_key);
      }
    } finally {
      setLoading(false);
    }
  }, [actionFilter, outcomeFilter]);

  useEffect(() => {
    void load();
  }, [load]);

  return (
    <div className="h-full overflow-y-auto space-y-3 pr-1">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h1 className="text-[16px] font-semibold text-[#111827]">
            安全审计与系统基线 {ctx.selectedProject ? `· ${ctx.selectedProject}` : ""}
          </h1>
          <p className="text-[12px] text-[#6B7280]">
            Append-only 不可篡改审计流（含 X-Request-Id 全链路关联）与 Hub SSH CA 公钥
          </p>
        </div>
        <Button size="sm" onClick={() => void load()} disabled={loading}>
          <RefreshCw size={13} className={loading ? "animate-spin" : ""} />
          <span>刷新</span>
        </Button>
      </div>

      <ErrorAlert message={err} />

      {sshCa && (
        <Card
          title="Hub Ed25519 SSH CA 公钥"
          subtitle="工控机 /etc/ssh/trusted_ca.pub 信任此公钥即可免密验证短期证书"
          actions={<CopyButton text={sshCa} label="复制公钥" />}
        >
          <div className="p-2.5 rounded-xl bg-[#FAFAF8] border border-[#EFEFEA] font-mono text-[11.5px] text-[#374151] break-all flex items-center gap-2">
            <ShieldCheck size={15} className="text-[#047857] shrink-0" />
            <span>{sshCa}</span>
          </div>
        </Card>
      )}

      <Card
        title={`审计事件流 (${events.length})`}
        actions={
          <div className="flex items-center gap-2">
            <input
              value={actionFilter}
              onChange={(e) => setActionFilter(e.target.value)}
              placeholder="筛选 action..."
              className="px-2.5 py-1 text-[12px] rounded-xl border border-[#E2E2DC] w-36"
            />
            <select
              value={outcomeFilter}
              onChange={(e) => setOutcomeFilter(e.target.value)}
              className="px-2.5 py-1 text-[12px] rounded-xl border border-[#E2E2DC] bg-white"
            >
              <option value="">全部结果</option>
              <option value="success">success</option>
              <option value="denied">denied</option>
              <option value="failure">failure</option>
            </select>
            <Button size="sm" onClick={() => void load()}>
              查询
            </Button>
          </div>
        }
      >
        {events.length === 0 ? (
          <EmptyState title="暂无匹配的审计事件" />
        ) : (
          <div className="divide-y divide-[#EFEFEA] border border-[#E6E6E1] rounded-xl overflow-hidden">
            {events.map((ev, idx) => {
              const out = String(ev.outcome || "success");
              return (
                <div key={ev.id || idx} className="px-3.5 py-2.5 bg-white flex flex-wrap items-center justify-between gap-2 text-[12.5px]">
                  <div className="flex items-center gap-2.5 min-w-0">
                    <ScrollText size={14} className="text-[#6B7280] shrink-0" />
                    <div className="min-w-0">
                      <div className="font-medium text-[#111827] truncate">
                        {ev.action || "-"} <span className="text-[#6B7280] font-normal">→ {ev.target || "-"}</span>
                      </div>
                      <div className="text-[11px] text-[#6B7280] font-mono truncate">
                        actor: {ev.actor_id || "-"} · req: {ev.request_id || "-"} · {ev.occurred_at || ""}
                      </div>
                    </div>
                  </div>
                  <Badge tone={out === "success" ? "ok" : out === "denied" ? "warn" : "error"}>{out}</Badge>
                </div>
              );
            })}
          </div>
        )}
      </Card>
    </div>
  );
}
