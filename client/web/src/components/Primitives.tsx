import React, { useState } from "react";
import { AnimatePresence, motion } from "motion/react";
import { CaretDown, CaretRight, X } from "@phosphor-icons/react";

export const SPRING_CALM = {
  type: "spring" as const,
  stiffness: 520,
  damping: 40,
  mass: 0.72,
};

export const EASE_SMOOTH = [0.22, 1, 0.36, 1] as const;

export function CapsuleButton({
  children,
  onClick,
  variant = "secondary",
  disabled = false,
  className = "",
  type = "button",
}: {
  children: React.ReactNode;
  onClick?: () => void;
  variant?: "secondary" | "primary" | "danger" | "subtle";
  disabled?: boolean;
  className?: string;
  type?: "button" | "submit";
}) {
  const base =
    "inline-flex items-center justify-center gap-1.5 rounded-full text-[12.5px] font-medium transition-colors duration-150 cursor-pointer disabled:opacity-45 disabled:cursor-not-allowed whitespace-nowrap";
  const styles = {
    secondary:
      "bg-white text-[#18181B] border border-[#D4D7DD] hover:bg-[#F6F7F9] hover:border-[#C4C8D0] px-3.5 py-1.5 shadow-[0_1px_2px_rgba(15,23,42,0.03)]",
    primary:
      "bg-[#18181B] text-white border border-[#18181B] hover:bg-[#27272A] px-4 py-1.5 shadow-sm",
    danger:
      "bg-[#FEF2F2] text-[#B91C1C] border border-[#FECACA] hover:bg-[#FEE2E2] px-3.5 py-1.5",
    subtle:
      "bg-[#F3F4F6] text-[#374151] border border-transparent hover:bg-[#E7E9EE] px-3 py-1.5",
  };
  return (
    <motion.button
      type={type}
      disabled={disabled}
      onClick={onClick}
      whileTap={disabled ? undefined : { scale: 0.975 }}
      transition={{ duration: 0.1 }}
      className={`${base} ${styles[variant]} ${className}`}
    >
      {children}
    </motion.button>
  );
}

export function SegmentedPill<T extends string>({
  layoutId,
  value,
  onChange,
  options,
}: {
  layoutId: string;
  value: T;
  onChange: (val: T) => void;
  options: Array<{ value: T; label: string }>;
}) {
  return (
    <div className="inline-flex items-center rounded-full bg-[#F1F2F5] p-0.5 border border-[#E6E8EC]">
      {options.map((opt) => {
        const active = opt.value === value;
        return (
          <button
            key={opt.value}
            type="button"
            onClick={() => onChange(opt.value)}
            className={`relative px-3.5 py-1 rounded-full text-[12.5px] font-medium cursor-pointer transition-colors duration-150 whitespace-nowrap shrink-0 ${
              active ? "text-[#111827]" : "text-[#6B7280] hover:text-[#111827]"
            }`}
          >
            {active ? (
              <motion.span
                layoutId={layoutId}
                transition={SPRING_CALM}
                className="absolute inset-0 rounded-full bg-white shadow-[0_1px_2px_rgba(15,23,42,0.08)]"
              />
            ) : null}
            <span className="relative z-10">{opt.label}</span>
          </button>
        );
      })}
    </div>
  );
}

export function SelectableCard({
  selected,
  onClick,
  icon,
  title,
  description,
  badge,
}: {
  selected: boolean;
  onClick: () => void;
  icon: React.ReactNode;
  title: string;
  description: string;
  badge?: string;
}) {
  return (
    <motion.button
      type="button"
      onClick={onClick}
      whileTap={{ scale: 0.99 }}
      transition={SPRING_CALM}
      className={`w-full text-left rounded-[12px] p-3.5 cursor-pointer border transition-colors duration-150 ${
        selected
          ? "bg-[#EEF4FF] border-[#3B82F6] shadow-[0_1px_4px_rgba(37,99,235,0.08)]"
          : "bg-white border-[#E5E7EB] hover:border-[#CBD5E1] hover:bg-[#FAFBFD]"
      }`}
    >
      <div className="flex items-center justify-between mb-1.5">
        <span className={selected ? "text-[#2563EB]" : "text-[#4B5563]"}>{icon}</span>
        {badge ? (
          <span
            className={`text-[11px] font-medium px-2 py-0.5 rounded-full ${
              selected ? "bg-[#DBEAFE] text-[#1E40AF]" : "bg-[#F3F4F6] text-[#6B7280]"
            }`}
          >
            {badge}
          </span>
        ) : null}
      </div>
      <div className="text-[13.5px] font-semibold leading-snug text-[#111827]">{title}</div>
      <p className="text-[12px] text-[#6B7280] mt-1 leading-relaxed">{description}</p>
    </motion.button>
  );
}

export function SectionRow({
  title,
  subtitle,
  children,
  borderTop = true,
}: {
  title: string;
  subtitle?: string;
  children: React.ReactNode;
  borderTop?: boolean;
}) {
  return (
    <div className={`flex items-center justify-between gap-5 py-3.5 ${borderTop ? "border-t border-[#F1F2F5]" : ""}`}>
      <div className="min-w-0 flex-1">
        <div className="text-[13.5px] font-medium text-[#111827]">{title}</div>
        {subtitle ? <div className="text-[12px] text-[#6B7280] mt-0.5 leading-relaxed">{subtitle}</div> : null}
      </div>
      <div className="shrink-0 flex items-center gap-2">{children}</div>
    </div>
  );
}

export function StatusPill({
  status,
  label,
}: {
  status: "ok" | "warn" | "error" | "info" | "neutral";
  label: string;
}) {
  const palette = {
    ok: "bg-[#ECFDF5] text-[#047857] border-[#D1FAE5]",
    warn: "bg-[#FFFBEB] text-[#B45309] border-[#FEF3C7]",
    error: "bg-[#FEF2F2] text-[#B91C1C] border-[#FEE2E2]",
    info: "bg-[#EFF6FF] text-[#1D4ED8] border-[#DBEAFE]",
    neutral: "bg-[#F3F4F6] text-[#4B5563] border-[#E5E7EB]",
  };
  const dot = {
    ok: "bg-[#10B981]",
    warn: "bg-[#F59E0B]",
    error: "bg-[#EF4444]",
    info: "bg-[#3B82F6]",
    neutral: "bg-[#9CA3AF]",
  };
  return (
    <span
      className={`inline-flex items-center gap-1.5 px-2.5 py-0.5 rounded-full text-[11.5px] font-medium border whitespace-nowrap shrink-0 ${palette[status]}`}
    >
      <span className={`w-1.5 h-1.5 rounded-full ${dot[status]}`} />
      {label}
    </span>
  );
}

export function translateState(state: string | undefined | null): string {
  const s = String(state || "").toLowerCase();
  const map: Record<string, string> = {
    succeeded: "已完成",
    active: "运行中",
    online: "在线",
    idle: "空闲待命",
    healthy: "健康",
    ready: "就绪",
    queued: "排队中",
    running: "执行中",
    claimed: "已认领",
    deploying: "部署中",
    unknown: "状态未知",
    draining: "暂停接单",
    canceled: "已取消",
    cancelled: "已取消",
    failed: "失败",
    offline: "离线",
    error: "异常",
    health_check_failed: "健康检查失败",
    deploy: "部署",
    rollback: "回滚",
    build: "构建",
  };
  return map[s] || String(state || "未知");
}

export function stateToTone(state: string | undefined | null): "ok" | "warn" | "error" | "info" | "neutral" {
  const s = String(state || "").toLowerCase();
  if (["succeeded", "active", "online", "idle", "healthy", "ready"].includes(s)) return "ok";
  if (["queued", "running", "claimed", "deploying"].includes(s)) return "info";
  if (["unknown", "draining", "canceled", "cancelled"].includes(s)) return "warn";
  if (["failed", "offline", "error", "health_check_failed"].includes(s)) return "error";
  return "neutral";
}

function summarizePayload(raw: unknown): Array<{ label: string; value: string }> {
  if (!raw || typeof raw !== "object") return [];
  const obj = raw as Record<string, unknown>;
  const labels: Array<[string, string]> = [
    ["project", "本地工程"],
    ["repository", "目标仓库"],
    ["environment", "部署环境"],
    ["release", "发布版本"],
    ["deployment_id", "部署编号"],
    ["build_job_id", "构建任务"],
    ["version_label", "版本号"],
    ["slug", "环境标识"],
    ["name", "名称"],
    ["target_platform", "目标平台"],
    ["target_labels", "产线标签"],
    ["labels", "节点标签"],
    ["commit_oid", "提交摘要"],
    ["config_path", "配置落盘位置"],
    ["runner_config_path", "节点凭证路径"],
    ["server_url", "服务地址"],
    ["pipeline", "流水线路径"],
    ["observed", "对账结果"],
  ];
  const rows: Array<{ label: string; value: string }> = [];
  for (const [key, zh] of labels) {
    if (obj[key] === undefined || obj[key] === null || obj[key] === "") continue;
    const v = obj[key];
    let text = "";
    if (typeof v === "object") {
      const rec = v as Record<string, unknown>;
      if (rec.slug) text = String(rec.slug);
      else if (rec.version_label) text = String(rec.version_label);
      else if (rec.name) text = String(rec.name);
      else text = JSON.stringify(v);
    } else {
      text = String(v);
    }
    rows.push({ label: zh, value: text });
  }
  if (Array.isArray(obj.actions) && obj.actions.length > 0) {
    rows.push({ label: "变更项数量", value: `${obj.actions.length} 项` });
  }
  if (Array.isArray(obj.files) && obj.files.length > 0) {
    rows.push({ label: "同步文件数", value: `${obj.files.length} 个文件` });
  }
  return rows;
}

export function PreviewConfirmModal({
  open,
  title,
  subtitle,
  previewPayload,
  confirmLabel = "确认执行",
  busy = false,
  onCancel,
  onConfirm,
}: {
  open: boolean;
  title: string;
  subtitle?: string;
  previewPayload: unknown;
  confirmLabel?: string;
  busy?: boolean;
  onCancel: () => void;
  onConfirm: () => void;
}) {
  const [showRaw, setShowRaw] = useState(false);
  const summaryRows = summarizePayload(previewPayload);

  return (
    <AnimatePresence>
      {open ? (
        <div className="fixed inset-0 z-50 flex items-center justify-center p-6">
          <motion.div
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0 }}
            transition={{ duration: 0.12, ease: EASE_SMOOTH }}
            onClick={onCancel}
            className="fixed inset-0 bg-[#111827]/24"
          />
          <motion.div
            initial={{ scale: 0.97, y: 6 }}
            animate={{ scale: 1, y: 0 }}
            exit={{ scale: 0.975, y: 4, opacity: 0 }}
            transition={SPRING_CALM}
            className="surface-sheet relative z-10 w-full max-w-[540px] overflow-hidden bg-white"
          >
            <div className="flex items-start justify-between px-6 pt-5 pb-4 border-b border-[#F1F2F5]">
              <div>
                <div className="flex items-center gap-2">
                  <StatusPill status="info" label="安全预览" />
                  <h3 className="text-[15.5px] font-semibold text-[#111827]">{title}</h3>
                </div>
                {subtitle ? <p className="text-[12.5px] text-[#6B7280] mt-1">{subtitle}</p> : null}
              </div>
              <button
                type="button"
                onClick={onCancel}
                className="p-1.5 rounded-full text-[#6B7280] hover:bg-[#F3F4F6] hover:text-[#111827] cursor-pointer"
              >
                <X size={16} weight="bold" />
              </button>
            </div>

            {/* 人类可读的中文变更清单（不再直接堆一坨英文 JSON） */}
            <div className="px-6 py-4 space-y-3 max-h-[360px] overflow-y-auto">
              {summaryRows.length > 0 ? (
                <div className="rounded-[10px] border border-[#EFF0F4] bg-[#FAFBFD] divide-y divide-[#F1F2F5]">
                  {summaryRows.map((row) => (
                    <div key={row.label} className="px-3.5 py-2.5 flex items-center justify-between gap-4 text-[12.5px]">
                      <span className="text-[#6B7280] shrink-0">{row.label}</span>
                      <span className="text-[#111827] font-medium font-mono-code truncate selectable-text">
                        {row.value}
                      </span>
                    </div>
                  ))}
                </div>
              ) : (
                <div className="text-[12.5px] text-[#4B5563]">请核对当前操作范围，确认无误后继续执行。</div>
              )}

              <div>
                <button
                  type="button"
                  onClick={() => setShowRaw((v) => !v)}
                  className="inline-flex items-center gap-1 text-[12px] text-[#6B7280] hover:text-[#111827] cursor-pointer"
                >
                  {showRaw ? <CaretDown size={13} /> : <CaretRight size={13} />}
                  查看底层预览报文
                </button>
                {showRaw ? (
                  <pre className="mt-2 rounded-[10px] border border-[#E7E9EE] bg-[#F8F9FB] p-3 font-mono-code text-[11.5px] leading-relaxed text-[#374151] whitespace-pre-wrap break-all selectable-text">
                    {JSON.stringify(previewPayload, null, 2)}
                  </pre>
                ) : null}
              </div>
            </div>

            <div className="flex items-center justify-end gap-2.5 px-6 py-4 border-t border-[#F1F2F5] bg-white">
              <CapsuleButton variant="secondary" onClick={onCancel} disabled={busy}>
                取消
              </CapsuleButton>
              <CapsuleButton variant="primary" onClick={onConfirm} disabled={busy}>
                {busy ? "执行中..." : confirmLabel}
              </CapsuleButton>
            </div>
          </motion.div>
        </div>
      ) : null}
    </AnimatePresence>
  );
}
