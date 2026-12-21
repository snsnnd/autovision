import { useCallback, useEffect, useState } from "react";
import { FileCode2, Folder, GitBranch, GitCommit, Plus, RefreshCw, Trash2 } from "lucide-react";
import { apiGet, hubV1 } from "../../core/api";
import type { ServerShellContext } from "../../core/moduleRegistry";
import { Badge, Button, Card, EmptyState, ErrorAlert, Modal, SplitPane } from "../../components/ui";

interface RepoItem {
  id: string;
  name?: string;
  slug?: string;
  default_branch?: string;
}

interface TreeEntry {
  name: string;
  path?: string;
  type: "tree" | "blob" | string;
  oid?: string;
}

interface RefItem {
  name: string;
  oid: string;
}

interface CommitItem {
  oid: string;
  message?: string;
  author?: string;
  committed_at?: string;
}

export function RepoBrowserPage({ ctx }: { ctx: ServerShellContext }) {
  const [repos, setRepos] = useState<RepoItem[]>([]);
  const [selectedRepoId, setSelectedRepoId] = useState("");
  const [subTab, setSubTab] = useState<"code" | "commits" | "refs">("code");
  const [refs, setRefs] = useState<RefItem[]>([]);
  const [activeRef, setActiveRef] = useState("HEAD");
  const [tree, setTree] = useState<TreeEntry[]>([]);
  const [blobText, setBlobText] = useState<string>("");
  const [blobPath, setBlobPath] = useState<string>("");
  const [commits, setCommits] = useState<CommitItem[]>([]);
  const [commitDiff, setCommitDiff] = useState<Record<string, unknown> | null>(null);
  const [err, setErr] = useState<string | null>(null);

  const [newBranchOpen, setNewBranchOpen] = useState(false);
  const [newBranchName, setNewBranchName] = useState("");
  const [newBranchTarget, setNewBranchTarget] = useState("");

  const loadRepos = useCallback(async () => {
    const q = ctx.selectedProject ? `?project_hub=${encodeURIComponent(ctx.selectedProject)}` : "";
    const res = await apiGet<{ repositories?: RepoItem[] }>(`/api/hub/repos${q}`);
    if (res.ok) {
      const list = res.data.repositories || [];
      setRepos(list);
      if (list.length > 0 && !selectedRepoId) {
        setSelectedRepoId(list[0].id);
      }
    }
  }, [ctx.selectedProject, selectedRepoId]);

  const loadRepoData = useCallback(async (repoId: string, ref: string) => {
    if (!repoId) return;
    setErr(null);
    const [refsRes, treeRes, commitsRes] = await Promise.all([
      hubV1<{ refs?: RefItem[] }>("GET", `/repositories/${encodeURIComponent(repoId)}/refs`),
      hubV1<{ entries?: TreeEntry[] }>(
        "GET",
        `/repositories/${encodeURIComponent(repoId)}/tree?ref=${encodeURIComponent(ref)}`
      ),
      hubV1<{ commits?: CommitItem[] }>(
        "GET",
        `/repositories/${encodeURIComponent(repoId)}/commits?ref=${encodeURIComponent(ref)}`
      ),
    ]);
    if (refsRes.ok) setRefs(refsRes.data.refs || []);
    if (treeRes.ok) setTree(treeRes.data.entries || []);
    else if (treeRes.error) setErr(treeRes.error);
    if (commitsRes.ok) setCommits(commitsRes.data.commits || []);
  }, []);

  useEffect(() => {
    void loadRepos();
  }, [loadRepos]);

  useEffect(() => {
    if (selectedRepoId) void loadRepoData(selectedRepoId, activeRef);
  }, [selectedRepoId, activeRef, loadRepoData]);

  const openBlob = async (entry: TreeEntry) => {
    if (!entry.oid || entry.type === "tree") return;
    setBlobPath(entry.path || entry.name);
    const res = await hubV1<{ content_base64?: string; encoding?: string; text?: string }>(
      "GET",
      `/repositories/${encodeURIComponent(selectedRepoId)}/blobs/${encodeURIComponent(entry.oid)}`
    );
    if (res.ok) {
      if (typeof res.data.text === "string") {
        setBlobText(res.data.text);
      } else if (typeof res.data.content_base64 === "string") {
        try {
          setBlobText(decodeURIComponent(escape(atob(res.data.content_base64))));
        } catch {
          setBlobText(atob(res.data.content_base64));
        }
      }
    }
  };

  const openCommit = async (oid: string) => {
    const res = await hubV1<Record<string, unknown>>(
      "GET",
      `/repositories/${encodeURIComponent(selectedRepoId)}/commits/${encodeURIComponent(oid)}`
    );
    if (res.ok) setCommitDiff(res.data);
  };

  const handleCreateBranch = async () => {
    if (!selectedRepoId || !newBranchName.trim()) return;
    const res = await hubV1("POST", `/repositories/${encodeURIComponent(selectedRepoId)}/refs`, {
      ref: newBranchName.startsWith("refs/") ? newBranchName.trim() : `refs/heads/${newBranchName.trim()}`,
      target_oid: newBranchTarget.trim() || refs[0]?.oid || "",
    });
    if (res.ok) {
      ctx.notify("分支创建成功");
      setNewBranchOpen(false);
      setNewBranchName("");
      void loadRepoData(selectedRepoId, activeRef);
    } else {
      ctx.notify(res.error || "创建分支失败", "error");
    }
  };

  const handleDeleteRef = async (refItem: RefItem) => {
    const res = await hubV1("DELETE", `/repositories/${encodeURIComponent(selectedRepoId)}/refs`, {
      ref: refItem.name,
      expected_oid: refItem.oid,
    });
    if (res.ok) {
      ctx.notify(`已删除 ${refItem.name}`);
      void loadRepoData(selectedRepoId, activeRef);
    } else {
      ctx.notify(res.error || "删除分支/标签失败", "error");
    }
  };

  return (
    <div className="h-full flex flex-col gap-3 min-h-0">
      <div className="flex flex-wrap items-center justify-between gap-2 shrink-0">
        <div>
          <h1 className="text-[16px] font-semibold text-[#111827]">仓库代码、提交与分支</h1>
          <p className="text-[12px] text-[#6B7280]">直接复用 Hub Git Smart HTTP 仓库历史、目录树与 CAS 分支管理接口</p>
        </div>
        <div className="flex items-center gap-2">
          <select
            value={activeRef}
            onChange={(e) => setActiveRef(e.target.value)}
            className="px-3 py-1.5 text-[12.5px] rounded-xl border border-[#E2E2DC] bg-white"
          >
            <option value="HEAD">HEAD (默认分支)</option>
            {refs.map((r) => (
              <option key={r.name} value={r.name}>
                {r.name.replace("refs/heads/", "").replace("refs/tags/", "tag:")}
              </option>
            ))}
          </select>
          <Button size="sm" onClick={() => void loadRepoData(selectedRepoId, activeRef)}>
            <RefreshCw size={13} />
            <span>刷新</span>
          </Button>
        </div>
      </div>

      <ErrorAlert message={err} />

      <SplitPane
        leftWidth="w-[240px]"
        left={
          <>
            <div className="px-3.5 py-2.5 border-b border-[#EFEFEA] text-[12px] font-semibold text-[#4B5563]">
              项目仓库 ({repos.length})
            </div>
            <div className="flex-1 overflow-y-auto p-2 space-y-1">
              {repos.map((r) => (
                <button
                  key={r.id}
                  type="button"
                  onClick={() => {
                    setSelectedRepoId(r.id);
                    setBlobText("");
                    setCommitDiff(null);
                  }}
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
          <div className="space-y-3">
            <div className="flex items-center justify-between gap-2 border-b border-[#EFEFEA] pb-2">
              <div className="flex items-center gap-1.5">
                {[
                  { id: "code", label: "文件树与源码" },
                  { id: "commits", label: `提交历史 (${commits.length})` },
                  { id: "refs", label: `分支与标签 (${refs.length})` },
                ].map((t) => (
                  <button
                    key={t.id}
                    type="button"
                    onClick={() => setSubTab(t.id as typeof subTab)}
                    className={`px-3 py-1.5 text-[12.5px] rounded-xl cursor-pointer ${
                      subTab === t.id
                        ? "bg-[#111827] text-white font-medium"
                        : "bg-[#F3F3F0] text-[#4B5563] hover:text-[#111827]"
                    }`}
                  >
                    {t.label}
                  </button>
                ))}
              </div>
              {subTab === "refs" && (
                <Button size="sm" variant="primary" onClick={() => setNewBranchOpen(true)}>
                  <Plus size={13} />
                  <span>新建分支</span>
                </Button>
              )}
            </div>

            {subTab === "code" && (
              <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
                <Card title="目录条目">
                  {tree.length === 0 ? (
                    <EmptyState title="空目录或尚未提交" />
                  ) : (
                    <div className="space-y-1">
                      {tree.map((e) => (
                        <button
                          key={e.path || e.name}
                          type="button"
                          onClick={() => void openBlob(e)}
                          className="w-full flex items-center justify-between px-3 py-2 rounded-xl hover:bg-[#F5F5F2] text-left text-[12.5px] cursor-pointer"
                        >
                          <span className="flex items-center gap-2 truncate">
                            {e.type === "tree" ? (
                              <Folder size={14} className="text-[#6B7280] shrink-0" />
                            ) : (
                              <FileCode2 size={14} className="text-[#111827] shrink-0" />
                            )}
                            <span className="truncate">{e.name}</span>
                          </span>
                          <Badge>{e.type}</Badge>
                        </button>
                      ))}
                    </div>
                  )}
                </Card>
                <Card title={blobPath || "文件内容预览"}>
                  {blobText ? (
                    <pre className="text-[12px] font-mono text-[#1F2937] overflow-x-auto max-h-[420px] whitespace-pre-wrap">
                      {blobText}
                    </pre>
                  ) : (
                    <EmptyState title="点击左侧文件查看源码或 XML/JSON 内容" />
                  )}
                </Card>
              </div>
            )}

            {subTab === "commits" && (
              <div className="space-y-3">
                <Card title="最近提交">
                  {commits.length === 0 ? (
                    <EmptyState title="暂无提交记录" />
                  ) : (
                    <div className="space-y-1.5">
                      {commits.map((c) => (
                        <button
                          key={c.oid}
                          type="button"
                          onClick={() => void openCommit(c.oid)}
                          className="w-full text-left px-3 py-2.5 rounded-xl bg-[#FAFAF8] border border-[#EFEFEA] hover:bg-white flex items-center justify-between gap-2 cursor-pointer"
                        >
                          <div className="min-w-0">
                            <div className="flex items-center gap-2">
                              <GitCommit size={14} className="text-[#4B5563] shrink-0" />
                              <span className="text-[13px] font-medium text-[#111827] truncate">
                                {c.message || "(无提交说明)"}
                              </span>
                            </div>
                            <div className="text-[11.5px] text-[#6B7280] mt-0.5 pl-5">
                              {c.author || "-"} · {c.committed_at || ""}
                            </div>
                          </div>
                          <Badge>{c.oid.slice(0, 8)}</Badge>
                        </button>
                      ))}
                    </div>
                  )}
                </Card>
                {commitDiff && (
                  <Card title={`提交详情 ${String(commitDiff.oid || "").slice(0, 10)}`}>
                    <pre className="text-[12px] font-mono text-[#1F2937] overflow-x-auto max-h-64">
                      {JSON.stringify(commitDiff, null, 2)}
                    </pre>
                  </Card>
                )}
              </div>
            )}

            {subTab === "refs" && (
              <Card title="分支与标签列表">
                <div className="space-y-2">
                  {refs.map((r) => (
                    <div
                      key={r.name}
                      className="flex items-center justify-between px-3.5 py-2.5 rounded-xl bg-[#FAFAF8] border border-[#EFEFEA]"
                    >
                      <div className="flex items-center gap-2 min-w-0">
                        <GitBranch size={14} className="text-[#4B5563] shrink-0" />
                        <span className="text-[13px] font-medium text-[#111827] truncate">{r.name}</span>
                        <Badge>{r.oid.slice(0, 8)}</Badge>
                      </div>
                      <Button size="sm" variant="danger" onClick={() => void handleDeleteRef(r)}>
                        <Trash2 size={13} />
                        <span>删除</span>
                      </Button>
                    </div>
                  ))}
                </div>
              </Card>
            )}
          </div>
        }
      />

      <Modal
        open={newBranchOpen}
        onClose={() => setNewBranchOpen(false)}
        title="新建分支"
        footer={
          <>
            <Button onClick={() => setNewBranchOpen(false)}>取消</Button>
            <Button variant="primary" onClick={() => void handleCreateBranch()} disabled={!newBranchName.trim()}>
              创建分支
            </Button>
          </>
        }
      >
        <div className="space-y-3">
          <label className="block space-y-1">
            <span className="text-[12px] font-medium text-[#374151]">分支名称</span>
            <input
              value={newBranchName}
              onChange={(e) => setNewBranchName(e.target.value)}
              placeholder="feature/tune-v2"
              className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]"
            />
          </label>
          <label className="block space-y-1">
            <span className="text-[12px] font-medium text-[#374151]">基准 Commit OID（留空用当前首分支）</span>
            <input
              value={newBranchTarget}
              onChange={(e) => setNewBranchTarget(e.target.value)}
              placeholder={refs[0]?.oid || "40位 SHA-1"}
              className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]"
            />
          </label>
        </div>
      </Modal>
    </div>
  );
}
