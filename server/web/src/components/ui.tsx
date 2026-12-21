import { Check, Copy, AlertCircle, X } from "lucide-react";
import { useState, type ReactNode } from "react";

type ButtonVariant = "primary" | "secondary" | "ghost" | "danger";
type ButtonSize = "sm" | "md";

export function Button({
  children,
  onClick,
  variant = "secondary",
  size = "md",
  disabled,
  type = "button",
  className = "",
  title,
}: {
  children: ReactNode;
  onClick?: () => void;
  variant?: ButtonVariant;
  size?: ButtonSize;
  disabled?: boolean;
  type?: "button" | "submit";
  className?: string;
  title?: string;
}) {
  const base =
    "inline-flex items-center justify-center gap-1.5 font-medium transition-colors rounded-xl whitespace-nowrap shrink-0 disabled:opacity-45 disabled:cursor-not-allowed cursor-pointer";
  const sizes: Record<ButtonSize, string> = {
    sm: "text-[12px] px-2.5 py-1.5",
    md: "text-[13px] px-3.5 py-2",
  };
  const variants: Record<ButtonVariant, string> = {
    primary: "bg-[#111827] text-white hover:bg-[#1F2937] shadow-[0_1px_2px_rgba(0,0,0,0.08)]",
    secondary: "bg-white text-[#111827] border border-[#E2E2DC] hover:bg-[#F7F7F4]",
    ghost: "bg-transparent text-[#4B5563] hover:bg-[#EFEFEA] hover:text-[#111827]",
    danger: "bg-[#FEF2F2] text-[#B91C1C] border border-[#FECACA] hover:bg-[#FEE2E2]",
  };
  return (
    <button
      type={type}
      onClick={onClick}
      disabled={disabled}
      title={title}
      className={`${base} ${sizes[size]} ${variants[variant]} ${className}`}
    >
      {children}
    </button>
  );
}

export type BadgeTone = "neutral" | "ok" | "warn" | "error" | "info";

export function Badge({ children, tone = "neutral" }: { children: ReactNode; tone?: BadgeTone }) {
  const styles: Record<BadgeTone, string> = {
    neutral: "bg-[#F3F3F0] text-[#4B5563] border-[#E5E5E0]",
    ok: "bg-[#ECFDF5] text-[#047857] border-[#A7F3D0]",
    warn: "bg-[#FFFBEB] text-[#B45309] border-[#FDE68A]",
    error: "bg-[#FEF2F2] text-[#B91C1C] border-[#FECACA]",
    info: "bg-[#EFF6FF] text-[#1D4ED8] border-[#BFDBFE]",
  };
  return (
    <span
      className={`inline-flex items-center gap-1 px-2 py-0.5 text-[11px] font-medium rounded-full border whitespace-nowrap ${styles[tone]}`}
    >
      {children}
    </span>
  );
}

export function Card({
  children,
  className = "",
  title,
  subtitle,
  actions,
}: {
  children: ReactNode;
  className?: string;
  title?: string;
  subtitle?: string;
  actions?: ReactNode;
}) {
  return (
    <section className={`bg-white border border-[#E6E6E1] rounded-2xl ${className}`}>
      {(title || actions) && (
        <div className="px-4 py-3 border-b border-[#EFEFEA] flex items-center justify-between gap-3">
          <div className="min-w-0">
            {title && <h3 className="text-[13.5px] font-semibold text-[#111827] truncate">{title}</h3>}
            {subtitle && <p className="text-[12px] text-[#6B7280] truncate mt-0.5">{subtitle}</p>}
          </div>
          {actions && <div className="flex items-center gap-2 shrink-0">{actions}</div>}
        </div>
      )}
      <div className="p-4">{children}</div>
    </section>
  );
}

export function Modal({
  open,
  onClose,
  title,
  subtitle,
  children,
  footer,
  widthClass = "max-w-2xl",
}: {
  open: boolean;
  onClose: () => void;
  title: string;
  subtitle?: string;
  children: ReactNode;
  footer?: ReactNode;
  widthClass?: string;
}) {
  if (!open) return null;
  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/25 backdrop-blur-[2px] p-4">
      <div
        className={`w-full ${widthClass} bg-white border border-[#E2E2DC] rounded-2xl shadow-xl overflow-hidden flex flex-col max-h-[86vh]`}
      >
        <div className="px-5 py-3.5 border-b border-[#EFEFEA] flex items-center justify-between gap-3">
          <div className="min-w-0">
            <h3 className="text-[15px] font-semibold text-[#111827] truncate">{title}</h3>
            {subtitle && <p className="text-[12px] text-[#6B7280] mt-0.5 truncate">{subtitle}</p>}
          </div>
          <button
            type="button"
            onClick={onClose}
            className="p-1.5 rounded-lg text-[#6B7280] hover:bg-[#F3F3F0] hover:text-[#111827] cursor-pointer"
          >
            <X size={16} />
          </button>
        </div>
        <div className="p-5 overflow-y-auto flex-1">{children}</div>
        {footer && (
          <div className="px-5 py-3 border-t border-[#EFEFEA] bg-[#FAFAF8] flex items-center justify-end gap-2">
            {footer}
          </div>
        )}
      </div>
    </div>
  );
}

export function ErrorAlert({ message }: { message: string | null | undefined }) {
  if (!message) return null;
  return (
    <div className="flex items-start gap-2.5 px-3.5 py-2.5 rounded-xl bg-[#FEF2F2] border border-[#FECACA] text-[#991B1B] text-[12.5px]">
      <AlertCircle size={15} className="shrink-0 mt-0.5" />
      <span className="break-all">{message}</span>
    </div>
  );
}

export function EmptyState({
  title,
  description,
  action,
}: {
  title: string;
  description?: string;
  action?: ReactNode;
}) {
  return (
    <div className="h-full min-h-[220px] flex flex-col items-center justify-center text-center p-6 border border-dashed border-[#E2E2DC] rounded-2xl bg-[#FAFAF8]">
      <p className="text-[13.5px] font-medium text-[#111827]">{title}</p>
      {description && <p className="text-[12.5px] text-[#6B7280] mt-1 max-w-md">{description}</p>}
      {action && <div className="mt-3">{action}</div>}
    </div>
  );
}

export function CopyButton({ text, label = "复制" }: { text: string; label?: string }) {
  const [copied, setCopied] = useState(false);
  const handleCopy = () => {
    void navigator.clipboard.writeText(text);
    setCopied(true);
    setTimeout(() => setCopied(false), 1600);
  };
  return (
    <Button size="sm" variant="secondary" onClick={handleCopy}>
      {copied ? <Check size={13} className="text-[#047857]" /> : <Copy size={13} />}
      <span>{copied ? "已复制" : label}</span>
    </Button>
  );
}

export function SplitPane({
  left,
  right,
  leftWidth = "w-[300px]",
}: {
  left: ReactNode;
  right: ReactNode;
  leftWidth?: string;
}) {
  return (
    <div className="h-full flex flex-col lg:flex-row gap-3 min-h-0">
      <div
        className={`${leftWidth} shrink-0 border border-[#E6E6E1] rounded-2xl bg-[#FAFAF8] flex flex-col min-h-[220px] overflow-hidden`}
      >
        {left}
      </div>
      <div className="flex-1 min-w-0 min-h-0 flex flex-col overflow-y-auto pr-0.5">{right}</div>
    </div>
  );
}
