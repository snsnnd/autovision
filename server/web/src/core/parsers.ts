export interface ParsedLogLine {
  index: number;
  ts?: string;
  level: "info" | "ok" | "warn" | "error";
  text: string;
}

export interface ParsedArtifact {
  path: string;
  sizeLabel: string;
  sha256?: string;
}

export interface ParsedJobDetail {
  id: string;
  kind: string;
  state: string;
  commitOid?: string;
  runnerId?: string;
  attempt?: number;
  createdAt?: string;
  finishedAt?: string;
  errorMsg?: string;
  logs: ParsedLogLine[];
  artifacts: ParsedArtifact[];
}

export function formatBytes(bytes: unknown): string {
  const n = Number(bytes);
  if (!Number.isFinite(n) || n < 0) return "-";
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(2)} MB`;
  return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

function detectLogLevel(line: string): ParsedLogLine["level"] {
  const lower = line.toLowerCase();
  if (lower.includes("error") || lower.includes("fail") || lower.includes("exception") || lower.includes("fatal")) {
    return "error";
  }
  if (lower.includes("warn")) return "warn";
  if (lower.includes(": ok") || lower.includes("succeeded") || lower.includes("passed") || lower.includes("done")) {
    return "ok";
  }
  return "info";
}

export function parseJobDetail(raw: Record<string, unknown>): ParsedJobDetail {
  const job = (raw.job && typeof raw.job === "object" ? raw.job : raw) as Record<string, unknown>;

  const rawLogs = Array.isArray(raw.logs)
    ? raw.logs
    : Array.isArray(job.logs)
    ? job.logs
    : typeof raw.logs === "string"
    ? raw.logs.split(/\r?\n/)
    : [];

  const logs: ParsedLogLine[] = rawLogs
    .map((entry, idx) => {
      if (typeof entry === "string") {
        const m = entry.match(/^\[([^\]]+)\]\s*(.*)$/);
        const ts = m ? m[1] : undefined;
        const text = m ? m[2] : entry;
        return { index: idx + 1, ts, level: detectLogLevel(text), text };
      }
      if (entry && typeof entry === "object") {
        const obj = entry as Record<string, unknown>;
        const ts = typeof obj.ts === "string" ? obj.ts : typeof obj.timestamp === "string" ? obj.timestamp : undefined;
        const text = String(obj.message ?? obj.line ?? obj.text ?? JSON.stringify(obj));
        const lvlRaw = String(obj.level || obj.stream || "").toLowerCase();
        const level: ParsedLogLine["level"] =
          lvlRaw === "stderr" || lvlRaw === "error"
            ? "error"
            : lvlRaw === "warn"
            ? "warn"
            : detectLogLevel(text);
        return { index: idx + 1, ts, level, text };
      }
      return { index: idx + 1, level: "info" as const, text: String(entry) };
    })
    .filter((l) => l.text.trim().length > 0);

  const rawArtifacts = Array.isArray(raw.artifacts)
    ? raw.artifacts
    : Array.isArray(job.artifacts)
    ? job.artifacts
    : [];

  const artifacts: ParsedArtifact[] = rawArtifacts
    .filter((a): a is Record<string, unknown> => Boolean(a && typeof a === "object"))
    .map((a) => ({
      path: String(a.path || a.name || "artifact"),
      sizeLabel: formatBytes(a.size ?? a.bytes),
      sha256: typeof a.sha256 === "string" ? a.sha256 : undefined,
    }));

  return {
    id: String(job.id || "-"),
    kind: String(job.kind || "build"),
    state: String(job.state || job.status || "queued"),
    commitOid: typeof job.commit_oid === "string" ? job.commit_oid : undefined,
    runnerId: typeof job.runner_id === "string" ? job.runner_id : undefined,
    attempt: typeof job.attempt === "number" ? job.attempt : undefined,
    createdAt: typeof job.created_at === "string" ? job.created_at : undefined,
    finishedAt: typeof job.finished_at === "string" ? job.finished_at : undefined,
    errorMsg: typeof job.error === "string" ? job.error : undefined,
    logs,
    artifacts,
  };
}

export interface PreviewSummaryMetric {
  label: string;
  value: string;
}

export interface ParsedApplyPreview {
  metrics: PreviewSummaryMetric[];
  items: Array<{ title: string; badge?: string; detail?: string }>;
  warnings: string[];
}

export function parseApplyPreview(raw: Record<string, unknown>): ParsedApplyPreview {
  const metrics: PreviewSummaryMetric[] = [];
  const items: Array<{ title: string; badge?: string; detail?: string }> = [];
  const warnings: string[] = [];

  const scalarKeys: Array<[string, string]> = [
    ["action", "操作类型"],
    ["effect_tier", "影响层级"],
    ["repo", "目标仓库"],
    ["project", "工程名称"],
    ["environment", "目标环境"],
    ["slug", "环境标识"],
    ["version_label", "版本标签"],
    ["release_id", "Release"],
    ["delivery_id", "交付 ID"],
    ["changed", "是否产生变更"],
  ];

  for (const [k, label] of scalarKeys) {
    if (raw[k] !== undefined && raw[k] !== null && raw[k] !== "") {
      metrics.push({ label, value: String(raw[k]) });
    }
  }

  const upload = raw.upload_summary as Record<string, unknown> | undefined;
  if (upload && typeof upload === "object") {
    if (upload.selected_files !== undefined) {
      metrics.push({ label: "选中文件", value: `${upload.selected_files} 个 (${formatBytes(upload.selected_bytes)})` });
    }
    if (upload.skipped_unchanged !== undefined) {
      metrics.push({ label: "跳过未变更", value: `${upload.skipped_unchanged} 个 (省 ${formatBytes(upload.bytes_saved)})` });
    }
    if (upload.uploaded_files !== undefined || upload.pending_upload_files !== undefined) {
      const cnt = upload.pending_upload_files ?? upload.uploaded_files;
      const b = upload.pending_upload_bytes ?? upload.uploaded_bytes;
      metrics.push({ label: "待上传内容", value: `${cnt} 个 (${formatBytes(b)})` });
    }
  }

  if (Array.isArray(raw.targets)) {
    for (const t of raw.targets) {
      if (t && typeof t === "object") {
        const obj = t as Record<string, unknown>;
        items.push({
          title: String(obj.name || obj.slug || obj.env_ref || obj.id || "目标环境"),
          badge: obj.platform ? String(obj.platform) : undefined,
          detail: obj.status ? String(obj.status) : undefined,
        });
      } else {
        items.push({ title: String(t) });
      }
    }
  }

  if (Array.isArray(raw.files)) {
    for (const f of raw.files.slice(0, 30)) {
      if (f && typeof f === "object") {
        const obj = f as Record<string, unknown>;
        items.push({
          title: String(obj.path || obj.name || "file"),
          badge: obj.action ? String(obj.action) : undefined,
          detail: obj.size !== undefined ? formatBytes(obj.size) : undefined,
        });
      }
    }
  }

  if (Array.isArray(raw.warnings)) {
    for (const w of raw.warnings) warnings.push(String(w));
  }

  // Fallback: if no known summary keys matched, extract top-level primitives cleanly
  if (metrics.length === 0 && items.length === 0) {
    for (const [k, v] of Object.entries(raw)) {
      if (v !== null && typeof v !== "object") {
        metrics.push({ label: k, value: String(v) });
      }
    }
  }

  return { metrics, items, warnings };
}
