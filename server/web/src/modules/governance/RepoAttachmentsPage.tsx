import { useCallback, useEffect, useState } from "react";
import { Paperclip, RefreshCw, Trash2, Upload } from "lucide-react";
import { apiGet, hubV1 } from "../../core/api";
import type { ServerShellContext } from "../../core/moduleRegistry";
import { formatBytes } from "../../core/parsers";
import { Badge, Button, Card, CopyButton, EmptyState, ErrorAlert, SplitPane } from "../../components/ui";

interface RepoItem {
  id: string;
  name?: string;
  slug?: string;
}

interface AttachmentItem {
  id: string;
  filename?: string;
  name?: string;
  size_bytes?: number;
  size?: number;
  sha256?: string;
  created_at?: string;
}

export function RepoAttachmentsPage({ ctx }: { ctx: ServerShellContext }) {
  const [repos, setRepos] = useState<RepoItem[]>([]);
  const [selectedRepoId, setSelectedRepoId] = useState("");
  const [items, setItems] = useState<AttachmentItem[]>([]);
  const [uploading, setUploading] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  const loadRepos = useCallback(async () => {
    const q = ctx.selectedProject ? `?project_hub=${encodeURIComponent(ctx.selectedProject)}` : "";
    const res = await apiGet<{ repositories?: RepoItem[] }>(`/api/hub/repos${q}`);
    if (res.ok) {
      const list = res.data.repositories || [];
      setRepos(list);
      if (list.length > 0 && !selectedRepoId) setSelectedRepoId(list[0].id);
    }
  }, [ctx.selectedProject, selectedRepoId]);

  const loadAttachments = useCallback(async (repoId: string) => {
    if (!repoId) return;
    setErr(null);
    const res = await hubV1<{ attachments?: AttachmentItem[]; items?: AttachmentItem[] }>(
      "GET",
      `/repositories/${encodeURIComponent(repoId)}/attachments`
    );
    if (res.ok) {
      setItems(res.data.attachments || res.data.items || []);
    } else {
      setErr(res.error || "加载附件列表失败");
    }
  }, []);

  useEffect(() => {
    void loadRepos();
  }, [loadRepos]);

  useEffect(() => {
    if (selectedRepoId) void loadAttachments(selectedRepoId);
  }, [selectedRepoId, loadAttachments]);

  const handleUpload = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file || !selectedRepoId) return;
    setUploading(true);
    try {
      const fd = new FormData();
      fd.append("file", file);
      const res = await hubV1("POST", `/repositories/${encodeURIComponent(selectedRepoId)}/attachments`, fd);
      if (res.ok) {
        ctx.notify(`已上传附件 ${file.name}`);
        void loadAttachments(selectedRepoId);
      } else {
        ctx.notify(res.error || "上传失败", "error");
      }
    } finally {
      setUploading(false);
      e.target.value = "";
    }
  };

  const handleDelete = async (att: AttachmentItem) => {
    const res = await hubV1("DELETE", `/attachments/${encodeURIComponent(att.id)}`);
    if (res.ok) {
      ctx.notify("附件已移入回收站（保留7天）");
      void loadAttachments(selectedRepoId);
    } else {
      ctx.notify(res.error || "删除附件失败", "error");
    }
  };

  return (
    <div className="h-full flex flex-col gap-3 min-h-0">
      <div className="flex flex-wrap items-center justify-between gap-2 shrink-0">
        <div>
          <h1 className="text-[16px] font-semibold text-[#111827]">仓库附件与制品对象</h1>
          <p className="text-[12px] text-[#6B7280]">管理 Com_dll 公共组件、环境运行时分块与项目附件（SHA-256 校验）</p>
        </div>
        <div className="flex items-center gap-2">
          <Button size="sm" onClick={() => void loadAttachments(selectedRepoId)}>
            <RefreshCw size={13} />
            <span>刷新</span>
          </Button>
          <label className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-xl bg-[#111827] text-white text-[12px] font-medium cursor-pointer hover:bg-[#1F2937]">
            <Upload size={13} />
            <span>{uploading ? "上传中..." : "上传附件"}</span>
            <input type="file" className="hidden" onChange={(e) => void handleUpload(e)} disabled={!selectedRepoId || uploading} />
          </label>
        </div>
      </div>

      <ErrorAlert message={err} />

      <SplitPane
        leftWidth="w-[240px]"
        left={
          <>
            <div className="px-3.5 py-2.5 border-b border-[#EFEFEA] text-[12px] font-semibold text-[#4B5563]">
              选择仓库
            </div>
            <div className="flex-1 overflow-y-auto p-2 space-y-1">
              {repos.map((r) => (
                <button
                  key={r.id}
                  type="button"
                  onClick={() => setSelectedRepoId(r.id)}
                  className={`w-full text-left px-3 py-2 rounded-xl text-[13px] cursor-pointer border ${
                    selectedRepoId === r.id
                      ? "bg-white border-[#D6D6D0] font-medium text-[#111827] shadow-xs"
                      : "border-transparent text-[#4B5563] hover:bg-[#EFEFEA]"
                  }`}
                >
                  {r.name || r.slug}
                </button>
              ))}
            </div>
          </>
        }
        right={
          <Card title={`附件列表 (${items.length})`}>
            {items.length === 0 ? (
              <EmptyState title="当前仓库暂无附件" description="可通过右上角直接上传或使用「工程与资产」增量同步。" />
            ) : (
              <div className="space-y-2">
                {items.map((a) => (
                  <div
                    key={a.id}
                    className="flex flex-wrap items-center justify-between gap-2 px-3.5 py-2.5 rounded-xl bg-[#FAFAF8] border border-[#EFEFEA]"
                  >
                    <div className="flex items-center gap-2 min-w-0">
                      <Paperclip size={14} className="text-[#4B5563] shrink-0" />
                      <div className="min-w-0">
                        <div className="text-[13px] font-medium text-[#111827] truncate">{a.filename || a.name}</div>
                        <div className="text-[11px] text-[#6B7280] font-mono">
                          {formatBytes(a.size_bytes ?? a.size)} · {a.sha256 ? `${a.sha256.slice(0, 12)}...` : ""}
                        </div>
                      </div>
                    </div>
                    <div className="flex items-center gap-1.5">
                      <Badge>{formatBytes(a.size_bytes ?? a.size)}</Badge>
                      {a.sha256 && <CopyButton text={a.sha256} label="哈希" />}
                      <Button size="sm" variant="danger" onClick={() => void handleDelete(a)}>
                        <Trash2 size={13} />
                        <span>删除</span>
                      </Button>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </Card>
        }
      />
    </div>
  );
}
