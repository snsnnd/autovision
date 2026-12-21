import { useState } from "react";
import { ChevronDown, ChevronRight, GitCompare } from "lucide-react";
import { apiPost } from "../../core/api";
import type { ServerShellContext } from "../../core/moduleRegistry";
import { Badge, Button, Card, EmptyState, ErrorAlert } from "../../components/ui";

export function DiffPage({ ctx }: { ctx: ServerShellContext }) {
  const [projA, setProjA] = useState("");
  const [projB, setProjB] = useState("");
  const [loading, setLoading] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [diffData, setDiffData] = useState<Record<string, unknown> | null>(null);
  const [showRaw, setShowRaw] = useState(false);

  const runDiff = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!projA.trim() || !projB.trim()) return;
    setLoading(true);
    setErr(null);
    try {
      const res = await apiPost<Record<string, unknown>>("/api/hub/compare/diff", {
        project_a: projA.trim(),
        project_b: projB.trim(),
      });
      if (res.ok) {
        setDiffData(res.data);
      } else {
        setErr(res.error || "执行工程对比失败");
      }
    } finally {
      setLoading(false);
    }
  };

  const changes = Array.isArray(diffData?.changes) ? (diffData.changes as Array<Record<string, unknown>>) : [];
  const summary = (diffData?.summary && typeof diffData.summary === "object"
    ? diffData.summary
    : null) as Record<string, unknown> | null;

  return (
    <div className="h-full overflow-y-auto space-y-3 pr-1">
      <div>
        <h1 className="text-[16px] font-semibold text-[#111827]">
          版本与机台结构化对比 {ctx.selectedProject ? `· ${ctx.selectedProject}` : ""}
        </h1>
        <p className="text-[12px] text-[#6B7280]">
          调用底层 project diff 对比两个工程快照或本地拉取目录的组件、连线与参数阈值差异
        </p>
      </div>

      <Card title="选择对比基线 (A vs B)">
        <form onSubmit={(e) => void runDiff(e)} className="grid grid-cols-1 md:grid-cols-3 gap-3 items-end">
          <label className="block space-y-1">
            <span className="text-[12px] font-medium text-[#374151]">基线工程 A（如当前稳定版）</span>
            <input
              value={projA}
              onChange={(e) => setProjA(e.target.value)}
              placeholder="PinPitch_v114 或路径"
              className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]"
            />
          </label>
          <label className="block space-y-1">
            <span className="text-[12px] font-medium text-[#374151]">目标工程 B（如待上线新版）</span>
            <input
              value={projB}
              onChange={(e) => setProjB(e.target.value)}
              placeholder="PinPitch_v120 或路径"
              className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]"
            />
          </label>
          <Button type="submit" variant="primary" disabled={loading || !projA.trim() || !projB.trim()}>
            <GitCompare size={14} />
            <span>{loading ? "正在比对..." : "开始结构化对比"}</span>
          </Button>
        </form>
      </Card>

      <ErrorAlert message={err} />

      {diffData ? (
        <div className="space-y-3">
          {summary && (
            <div className="grid grid-cols-2 sm:grid-cols-4 gap-2.5">
              {Object.entries(summary).map(([k, v]) => (
                <div key={k} className="p-3 rounded-xl bg-[#FAFAF8] border border-[#EFEFEA]">
                  <div className="text-[11px] text-[#6B7280]">{k}</div>
                  <div className="text-[16px] font-semibold text-[#111827] mt-0.5">{String(v)}</div>
                </div>
              ))}
            </div>
          )}

          <Card title={`差异明细 (${changes.length})`}>
            {changes.length === 0 ? (
              <div className="text-[12.5px] text-[#047857] py-4 text-center">两个工程结构与参数完全一致，无差异项。</div>
            ) : (
              <div className="divide-y divide-[#EFEFEA] border border-[#E6E6E1] rounded-xl overflow-hidden">
                {changes.map((c, idx) => {
                  const kind = String(c.kind || c.change || "modified");
                  return (
                    <div key={idx} className="px-3.5 py-2.5 bg-white flex flex-wrap items-center justify-between gap-2 text-[12.5px]">
                      <div className="min-w-0">
                        <div className="font-medium text-[#111827] truncate">
                          {String(c.path || c.target || c.component || `差异项 #${idx + 1}`)}
                        </div>
                        {(c.before !== undefined || c.after !== undefined) && (
                          <div className="font-mono text-[11.5px] text-[#6B7280] mt-0.5">
                            {String(c.before ?? "-")} → {String(c.after ?? "-")}
                          </div>
                        )}
                      </div>
                      <Badge tone={kind.includes("add") ? "ok" : kind.includes("rem") || kind.includes("del") ? "error" : "warn"}>
                        {kind}
                      </Badge>
                    </div>
                  );
                })}
              </div>
            )}
          </Card>

          <div>
            <button
              type="button"
              onClick={() => setShowRaw((v) => !v)}
              className="inline-flex items-center gap-1 text-[11.5px] text-[#6B7280] hover:text-[#111827] cursor-pointer"
            >
              {showRaw ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
              <span>查看原始对比 JSON</span>
            </button>
            {showRaw && (
              <pre className="mt-2 p-3 rounded-xl bg-[#FAFAF8] border border-[#E6E6E1] text-[11.5px] font-mono overflow-x-auto max-h-64">
                {JSON.stringify(diffData, null, 2)}
              </pre>
            )}
          </div>
        </div>
      ) : (
        <EmptyState
          title="输入两个工程名称或本地路径开始对比"
          description="常用于上线前核验阈值变动、组件增删与路由变更，或排查两台机台工程不一致问题。"
        />
      )}
    </div>
  );
}
