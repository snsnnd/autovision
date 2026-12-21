import { useMemo, useState } from "react";
import { ChevronDown, ChevronRight, ShieldCheck } from "lucide-react";
import { parseApplyPreview } from "../core/parsers";
import { Badge, Button, Modal } from "./ui";

export interface PendingApplyPreview {
  title: string;
  subtitle: string;
  endpoint: string;
  body: Record<string, unknown>;
  previewData: Record<string, unknown>;
  onApplied?: (data: Record<string, unknown>) => void;
}

export function ApplyPreviewModal({
  pending,
  busy,
  onClose,
  onConfirm,
}: {
  pending: PendingApplyPreview | null;
  busy: boolean;
  onClose: () => void;
  onConfirm: () => void;
}) {
  const [showRaw, setShowRaw] = useState(false);
  const parsed = useMemo(
    () => (pending ? parseApplyPreview(pending.previewData) : null),
    [pending]
  );

  return (
    <Modal
      open={Boolean(pending)}
      onClose={onClose}
      title={pending?.title || "操作影响预览"}
      subtitle={pending?.subtitle || "以下为 Dry-run 预演结果，确认后才会真正写入或入队 (--apply)"}
      footer={
        <>
          <Button variant="secondary" onClick={onClose} disabled={busy}>
            取消
          </Button>
          <Button variant="primary" onClick={onConfirm} disabled={busy}>
            <ShieldCheck size={14} />
            <span>{busy ? "正在执行..." : "确认执行 (--apply)"}</span>
          </Button>
        </>
      }
    >
      {pending && parsed && (
        <div className="space-y-3">
          <div className="px-3 py-2 rounded-xl bg-[#FFFBEB] border border-[#FDE68A] text-[12px] text-[#92400E]">
            当前处于安全预演状态（未修改远端或本地磁盘）。请核对下方变更摘要后确认执行。
          </div>

          {parsed.warnings.length > 0 && (
            <div className="px-3 py-2 rounded-xl bg-[#FEF2F2] border border-[#FECACA] text-[12px] text-[#991B1B] space-y-1">
              {parsed.warnings.map((w, i) => (
                <div key={i}>• {w}</div>
              ))}
            </div>
          )}

          {parsed.metrics.length > 0 && (
            <div className="grid grid-cols-2 sm:grid-cols-3 gap-2">
              {parsed.metrics.map((m, i) => (
                <div key={i} className="p-2.5 rounded-xl bg-[#FAFAF8] border border-[#EFEFEA]">
                  <div className="text-[11px] text-[#6B7280]">{m.label}</div>
                  <div className="text-[12.5px] font-medium text-[#111827] mt-0.5 break-all">{m.value}</div>
                </div>
              ))}
            </div>
          )}

          {parsed.items.length > 0 && (
            <div className="rounded-xl border border-[#E6E6E1] divide-y divide-[#EFEFEA] max-h-48 overflow-y-auto">
              {parsed.items.map((it, i) => (
                <div key={i} className="px-3 py-2 flex items-center justify-between gap-2 text-[12px]">
                  <span className="font-mono text-[#111827] truncate">{it.title}</span>
                  <div className="flex items-center gap-2 shrink-0">
                    {it.detail && <span className="text-[#6B7280]">{it.detail}</span>}
                    {it.badge && <Badge>{it.badge}</Badge>}
                  </div>
                </div>
              ))}
            </div>
          )}

          <div>
            <button
              type="button"
              onClick={() => setShowRaw((v) => !v)}
              className="inline-flex items-center gap-1 text-[11.5px] text-[#6B7280] hover:text-[#111827] cursor-pointer"
            >
              {showRaw ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
              <span>查看技术明细 JSON</span>
            </button>
            {showRaw && (
              <pre className="mt-2 p-3 rounded-xl bg-[#FAFAF8] border border-[#E6E6E1] text-[11.5px] text-[#1F2937] font-mono overflow-x-auto max-h-48">
                {JSON.stringify(pending.previewData, null, 2)}
              </pre>
            )}
          </div>
        </div>
      )}
    </Modal>
  );
}
