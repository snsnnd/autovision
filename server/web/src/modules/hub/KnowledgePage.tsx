import { useCallback, useEffect, useState } from "react";
import { BookOpen, FileText, Search } from "lucide-react";
import { apiGet } from "../../core/api";
import type { ServerShellContext } from "../../core/moduleRegistry";
import { Badge, Button, Card, EmptyState, ErrorAlert, SplitPane } from "../../components/ui";

interface SearchHit {
  repository?: string;
  repository_id?: string;
  path?: string;
  snippet?: string;
}

export function KnowledgePage({ ctx }: { ctx: ServerShellContext }) {
  const [query, setQuery] = useState(ctx.routeParams.q || "");
  const [hits, setHits] = useState<SearchHit[]>([]);
  const [selectedDoc, setSelectedDoc] = useState<{ repo: string; path: string } | null>(null);
  const [pageContent, setPageContent] = useState<string>("");
  const [err, setErr] = useState<string | null>(null);
  const [searching, setSearching] = useState(false);

  const runSearch = useCallback(async (q: string) => {
    const trimmed = q.trim();
    if (!trimmed) return;
    setSearching(true);
    setErr(null);
    try {
      const res = await apiGet<{ hits?: SearchHit[]; results?: SearchHit[] }>(
        `/api/hub/knowledge/search?q=${encodeURIComponent(trimmed)}${ctx.selectedProject ? `&project_hub=${encodeURIComponent(ctx.selectedProject)}` : ""}`
      );
      if (res.ok) {
        const list = res.data.hits || res.data.results || [];
        setHits(list);
      } else {
        setErr(res.error || "知识库检索失败");
      }
    } finally {
      setSearching(false);
    }
  }, []);

  useEffect(() => {
    if (ctx.routeParams.q) {
      setQuery(ctx.routeParams.q);
      void runSearch(ctx.routeParams.q);
    }
  }, [ctx.routeParams.q, runSearch]);

  const openPage = async (repo: string, path: string) => {
    setSelectedDoc({ repo, path });
    setPageContent("正在加载...");
    const res = await apiGet<{ content?: string; markdown?: string }>(
      `/api/hub/knowledge/page?repo=${encodeURIComponent(repo)}&path=${encodeURIComponent(path)}`
    );
    if (res.ok) {
      setPageContent(String(res.data.content || res.data.markdown || JSON.stringify(res.data, null, 2)));
    } else {
      setPageContent(`加载失败: ${res.error || "未知错误"}`);
    }
  };

  return (
    <div className="h-full flex flex-col gap-3 min-h-0">
      <div className="flex flex-wrap items-center justify-between gap-2 shrink-0">
        <div>
          <h1 className="text-[16px] font-semibold text-[#111827]">视觉知识库检索</h1>
          <p className="text-[12px] text-[#6B7280]">
            跨仓库检索 .hub/knowledge/ 下的工程总览、调参经验红线（Memo）与排查指南
          </p>
        </div>
        <form
          onSubmit={(e) => {
            e.preventDefault();
            void runSearch(query);
          }}
          className="flex items-center gap-2"
        >
          <div className="relative">
            <Search size={14} className="absolute left-3 top-1/2 -translate-y-1/2 text-[#9CA3AF]" />
            <input
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="输入关键词，如 二值化 / Com_dll..."
              className="pl-8 pr-3 py-1.5 text-[12.5px] rounded-xl border border-[#E2E2DC] bg-white w-64"
            />
          </div>
          <Button type="submit" variant="primary" size="sm" disabled={searching}>
            {searching ? "检索中..." : "跨仓检索"}
          </Button>
        </form>
      </div>

      <ErrorAlert message={err} />

      <SplitPane
        left={
          <>
            <div className="px-3.5 py-2.5 border-b border-[#EFEFEA] text-[12px] font-semibold text-[#4B5563]">
              检索命中 ({hits.length})
            </div>
            <div className="flex-1 overflow-y-auto p-2 space-y-1">
              {hits.length === 0 ? (
                <div className="p-4 text-center text-[12px] text-[#6B7280]">输入关键词开始跨仓库全文检索</div>
              ) : (
                hits.map((h, i) => {
                  const repo = String(h.repository || h.repository_id || "");
                  const path = String(h.path || "");
                  const active = selectedDoc?.repo === repo && selectedDoc?.path === path;
                  return (
                    <button
                      key={`${repo}-${path}-${i}`}
                      type="button"
                      onClick={() => void openPage(repo, path)}
                      className={`w-full text-left px-3 py-2.5 rounded-xl border transition-all cursor-pointer ${
                        active ? "bg-white border-[#D6D6D0] shadow-xs" : "border-transparent hover:bg-[#EFEFEA]"
                      }`}
                    >
                      <div className="flex items-center gap-1.5 text-[12.5px] font-medium text-[#111827] truncate">
                        <FileText size={13} className="shrink-0 text-[#6B7280]" />
                        <span className="truncate">{path}</span>
                      </div>
                      <div className="mt-1 flex items-center gap-1.5">
                        <Badge>{repo}</Badge>
                      </div>
                      {h.snippet && (
                        <p className="mt-1 text-[11px] text-[#6B7280] line-clamp-2">{h.snippet}</p>
                      )}
                    </button>
                  );
                })
              )}
            </div>
          </>
        }
        right={
          selectedDoc ? (
            <Card
              title={selectedDoc.path}
              subtitle={`来源仓库: ${selectedDoc.repo}`}
              actions={<Badge tone="info">Markdown</Badge>}
            >
              <pre className="whitespace-pre-wrap text-[13px] leading-relaxed text-[#1F2937] font-sans">
                {pageContent}
              </pre>
            </Card>
          ) : (
            <EmptyState
              title="选择左侧命中文档阅读详情"
              description="支持从顶部全局搜索栏 (⌘K) 直接跳转。"
              action={
                <span className="inline-flex items-center gap-1.5 text-[12px] text-[#6B7280]">
                  <BookOpen size={14} /> 覆盖 overview.md / tuning-notes.md / troubleshooting.md
                </span>
              }
            />
          )
        }
      />
    </div>
  );
}
