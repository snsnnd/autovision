import React, { useState } from "react";
import {
  Activity,
  AlertTriangle,
  BookMarked,
  CheckCircle2,
  ChevronRight,
  RefreshCw,
  RotateCcw,
  ShieldAlert,
  Sparkles,
  X,
} from "lucide-react";
import { AgentTraceEvent, AgentTraceGroup, studioPost } from "../core/api";
import { Badge, BadgeTone, Button } from "./ui";

const WRITE_SEMANTICS_MAP: Record<string, { label: string; tone: BadgeTone }> = {
  unchanged: { label: "unchanged", tone: "neutral" },
  applied: { label: "applied · 未落盘", tone: "warn" },
  persisted: { label: "persisted · 已落盘", tone: "success" },
  rolled_back: { label: "rolled_back · 已回滚", tone: "info" },
  mismatch: { label: "mismatch · 校验不一致", tone: "danger" },
};

function writeStateBadge(state?: string) {
  if (!state) return null;
  const spec = WRITE_SEMANTICS_MAP[state] ?? { label: state, tone: "neutral" as BadgeTone };
  return <Badge tone={spec.tone}>{spec.label}</Badge>;
}

export function AgentActivityDrawer({
  open,
  onClose,
  traces,
  loading,
  onRefresh,
  activeProject,
  onMemoSaved,
}: {
  open: boolean;
  onClose: () => void;
  traces: AgentTraceGroup[];
  loading: boolean;
  onRefresh: () => void;
  activeProject: string;
  onMemoSaved?: () => void;
}) {
  const [expandedTrace, setExpandedTrace] = useState<string | null>(null);
  const [capturingStep, setCapturingStep] = useState<AgentTraceEvent | null>(null);
  const [memoKey, setMemoKey] = useState("");
  const [memoValue, setMemoValue] = useState("");
  const [savingMemo, setSavingMemo] = useState(false);
  const [memoNotice, setMemoNotice] = useState("");

  if (!open) return null;

  const openCapture = (step: AgentTraceEvent) => {
    const cmd = step.command || step.action || "agent_action";
    setCapturingStep(step);
    setMemoKey(`${activeProject || "global"}.${cmd.replace(/\s+/g, "_")}`);
    setMemoValue(
      step.summary ||
        `Agent 动作 ${cmd}（状态：${step.write_state || (step.ok === false ? "失败" : "完成")}）经验总结：`
    );
    setMemoNotice("");
  };

  const handleSaveMemo = async () => {
    if (!memoKey.trim() || !memoValue.trim()) return;
    setSavingMemo(true);
    setMemoNotice("");
    const res = await studioPost("/api/studio/knowledge/memo", {
      key: memoKey.trim(),
      value: memoValue.trim(),
    });
    setSavingMemo(false);
    if (res.ok) {
      setMemoNotice("已沉淀至 Agent 记忆库");
      setCapturingStep(null);
      onMemoSaved?.();
    } else {
      setMemoNotice(res.error || "写入失败");
    }
  };

  return (
    <aside className="flex h-full w-[380px] shrink-0 flex-col border-l border-zinc-200/80 bg-[#FAF9F6]">
      <div className="flex items-center justify-between border-b border-zinc-200/80 px-4 py-3.5">
        <div className="flex items-center gap-2 min-w-0">
          <div className="flex h-7 w-7 shrink-0 items-center justify-center rounded-lg bg-zinc-900 text-white">
            <Sparkles className="h-3.5 w-3.5" />
          </div>
          <div className="min-w-0">
            <h3 className="truncate text-sm font-semibold text-zinc-900">Agent 动作实时追踪</h3>
            <p className="truncate text-[11px] text-zinc-500">
              trace_id 链路 · 5态写回执 · 错码归属
            </p>
          </div>
        </div>
        <div className="flex items-center gap-1">
          <button
            type="button"
            onClick={onRefresh}
            className="rounded-lg p-1.5 text-zinc-500 hover:bg-zinc-200/70 hover:text-zinc-900"
            title="刷新 Agent 轨迹"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${loading ? "animate-spin" : ""}`} />
          </button>
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg p-1.5 text-zinc-500 hover:bg-zinc-200/70 hover:text-zinc-900"
            title="收起抽屉"
          >
            <X className="h-4 w-4" />
          </button>
        </div>
      </div>

      {/* Write-semantics legend strip */}
      <div className="flex flex-wrap items-center gap-1.5 border-b border-zinc-200/60 bg-white/70 px-4 py-2">
        <span className="text-[11px] font-medium text-zinc-500">写回执：</span>
        <span className="rounded bg-emerald-50 px-1.5 py-0.5 text-[10px] font-medium text-emerald-700">
          persisted
        </span>
        <span className="rounded bg-amber-50 px-1.5 py-0.5 text-[10px] font-medium text-amber-700">
          applied
        </span>
        <span className="rounded bg-sky-50 px-1.5 py-0.5 text-[10px] font-medium text-sky-700">
          rolled_back
        </span>
        <span className="rounded bg-rose-50 px-1.5 py-0.5 text-[10px] font-medium text-rose-700">
          mismatch
        </span>
      </div>

      {memoNotice && (
        <div className="mx-4 mt-3 rounded-xl border border-emerald-200 bg-emerald-50 px-3 py-2 text-xs text-emerald-800">
          {memoNotice}
        </div>
      )}

      {capturingStep && (
        <div className="mx-4 mt-3 rounded-xl border border-zinc-200 bg-white p-3 shadow-sm">
          <div className="mb-2 flex items-center justify-between">
            <span className="text-xs font-semibold text-zinc-900">沉淀为 Agent 经验 (Memo)</span>
            <button
              type="button"
              onClick={() => setCapturingStep(null)}
              className="text-xs text-zinc-400 hover:text-zinc-700"
            >
              取消
            </button>
          </div>
          <input
            value={memoKey}
            onChange={(e) => setMemoKey(e.target.value)}
            placeholder="经验键名，如 proj.exposure_rule"
            className="mb-2 w-full rounded-lg border border-zinc-200 px-2.5 py-1.5 text-xs focus:border-zinc-900 focus:outline-none"
          />
          <textarea
            rows={3}
            value={memoValue}
            onChange={(e) => setMemoValue(e.target.value)}
            placeholder="写下给 Agent 下次执行时遵循的约束或排障结论..."
            className="mb-2 w-full rounded-lg border border-zinc-200 px-2.5 py-1.5 text-xs focus:border-zinc-900 focus:outline-none"
          />
          <div className="flex justify-end">
            <Button size="sm" variant="primary" disabled={savingMemo} onClick={handleSaveMemo}>
              <BookMarked className="h-3.5 w-3.5" />
              {savingMemo ? "保存中..." : "写入经验库"}
            </Button>
          </div>
        </div>
      )}

      <div className="flex-1 space-y-3 overflow-y-auto p-4">
        {traces.length === 0 ? (
          <div className="rounded-2xl border border-dashed border-zinc-300 bg-white/70 p-6 text-center">
            <Activity className="mx-auto h-6 w-6 text-zinc-400" />
            <p className="mt-2 text-xs font-medium text-zinc-700">暂无 Agent 执行轨迹</p>
            <p className="mt-1 text-[11px] text-zinc-500">
              当本地或远端 Agent 执行调参、脚本验证、工程变更或发布任务时，所有步骤与 5 态写回执将实时展示在此。
            </p>
          </div>
        ) : (
          traces.map((group) => {
            const isExpanded = expandedTrace === group.trace_id || traces.length <= 3;
            return (
              <div
                key={group.trace_id}
                className="rounded-2xl border border-zinc-200/80 bg-white p-3.5 shadow-[0_1px_2px_rgba(24,24,27,0.03)]"
              >
                <button
                  type="button"
                  onClick={() =>
                    setExpandedTrace(
                      expandedTrace === group.trace_id ? null : group.trace_id
                    )
                  }
                  className="flex w-full items-center justify-between gap-2 text-left"
                >
                  <div className="flex items-center gap-2 min-w-0">
                    {group.ok ? (
                      <CheckCircle2 className="h-4 w-4 shrink-0 text-emerald-600" />
                    ) : (
                      <AlertTriangle className="h-4 w-4 shrink-0 text-rose-600" />
                    )}
                    <span className="truncate font-mono text-xs font-semibold text-zinc-900">
                      {group.trace_id}
                    </span>
                  </div>
                  <div className="flex shrink-0 items-center gap-1.5">
                    <Badge tone={group.ok ? "success" : "danger"}>
                      {group.steps.length} 步
                    </Badge>
                    <ChevronRight
                      className={`h-3.5 w-3.5 text-zinc-400 transition-transform ${
                        isExpanded ? "rotate-90" : ""
                      }`}
                    />
                  </div>
                </button>
                <p className="mt-1 text-[11px] text-zinc-400">
                  最近动作：{group.latest_at || "-"}
                </p>

                {isExpanded && (
                  <div className="mt-3 space-y-2 border-t border-zinc-100 pt-2.5">
                    {group.steps.map((step, idx) => (
                      <div
                        key={step.event_id || `${group.trace_id}-${idx}`}
                        className="rounded-xl border border-zinc-100 bg-zinc-50/70 p-2.5"
                      >
                        <div className="flex items-start justify-between gap-2">
                          <span className="font-mono text-xs font-medium text-zinc-800 break-all">
                            {step.command || step.action || "agent.step"}
                          </span>
                          <button
                            type="button"
                            onClick={() => openCapture(step)}
                            className="shrink-0 rounded-md px-1.5 py-0.5 text-[10px] font-medium text-zinc-500 hover:bg-zinc-200/70 hover:text-zinc-900"
                            title="将此步经验沉淀给 Agent"
                          >
                            沉淀经验
                          </button>
                        </div>

                        {step.summary && (
                          <p className="mt-1 text-xs leading-relaxed text-zinc-600">
                            {step.summary}
                          </p>
                        )}

                        <div className="mt-2 flex flex-wrap items-center gap-1.5">
                          {writeStateBadge(step.write_state)}
                          {step.target && <Badge tone="neutral">{step.target}</Badge>}
                          {step.error_code && (
                            <Badge tone="danger">
                              <ShieldAlert className="h-3 w-3" />
                              {step.error_code}
                              {step.error_owner ? ` · ${step.error_owner}` : ""}
                            </Badge>
                          )}
                          {step.retryable && (
                            <Badge tone="info">
                              <RotateCcw className="h-3 w-3" />
                              可重试
                            </Badge>
                          )}
                        </div>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            );
          })
        )}
      </div>
    </aside>
  );
}
