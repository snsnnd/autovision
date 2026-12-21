import React, { useState } from "react";
import { BookMarked, BookOpen, Globe, Sparkles } from "lucide-react";
import { KnowledgeData, studioPost } from "../core/api";
import { Badge, Button, Card, EmptyState, SectionTitle } from "../components/ui";

export function KnowledgeHubPage({
  knowledge,
  onMemoSaved,
}: {
  knowledge: KnowledgeData | null;
  onMemoSaved: () => void;
}) {
  const memos = knowledge?.memos || [];
  const skills = knowledge?.skills || [];
  const hubPages = knowledge?.hub_pages || [];

  const [newKey, setNewKey] = useState("");
  const [newVal, setNewVal] = useState("");
  const [saving, setSaving] = useState(false);
  const [notice, setNotice] = useState("");

  const handleAddMemo = async () => {
    if (!newKey.trim() || !newVal.trim()) return;
    setSaving(true);
    setNotice("");
    const res = await studioPost("/api/studio/knowledge/memo", {
      key: newKey.trim(),
      value: newVal.trim(),
    });
    setSaving(false);
    if (res.ok) {
      setNewKey("");
      setNewVal("");
      setNotice("经验条目已保存并同步给 Agent");
      onMemoSaved();
    } else {
      setNotice(res.error || "保存失败");
    }
  };

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold tracking-tight text-zinc-900">
            三层知识库与 Agent 技能中心
          </h1>
          <p className="mt-1 text-xs text-zinc-500">
            统一管理项目经验备忘（Memo）、可复用 Agent 技能（Skills）与 Hub 团队知识文档
          </p>
        </div>
        <div className="flex items-center gap-2">
          <Badge tone="dark">{memos.length} 条 Memo</Badge>
          <Badge tone="info">{skills.length} 项 Agent 技能</Badge>
          <Badge tone="neutral">{hubPages.length} 篇 Hub 文档</Badge>
        </div>
      </div>

      {/* Quick Memo Entry Bar */}
      <Card>
        <SectionTitle
          title="快速新增 Agent 经验条目"
          subtitle="写入后立即对当前工作区的所有 Agent 任务生效"
        />
        <div className="grid grid-cols-1 gap-3 md:grid-cols-12">
          <input
            value={newKey}
            onChange={(e) => setNewKey(e.target.value)}
            placeholder="键名（如 camera.gain_limit）"
            className="rounded-xl border border-zinc-200 bg-white px-3 py-2 font-mono text-xs focus:border-zinc-900 focus:outline-none md:col-span-4"
          />
          <input
            value={newVal}
            onChange={(e) => setNewVal(e.target.value)}
            placeholder="填写工程约束、根因结论或产线调参经验..."
            className="rounded-xl border border-zinc-200 bg-white px-3 py-2 text-xs focus:border-zinc-900 focus:outline-none md:col-span-6"
          />
          <div className="md:col-span-2 flex justify-end">
            <Button
              variant="primary"
              className="w-full"
              disabled={saving}
              onClick={handleAddMemo}
            >
              <BookMarked className="h-3.5 w-3.5" />
              {saving ? "保存中" : "写入 Memo"}
            </Button>
          </div>
        </div>
        {notice && (
          <p className="mt-2.5 text-xs font-medium text-emerald-700">{notice}</p>
        )}
      </Card>

      {/* Three-Column Knowledge Layers */}
      <div className="grid grid-cols-1 gap-5 xl:grid-cols-3">
        {/* Layer 1: Memos */}
        <Card>
          <SectionTitle
            title="项目经验 Memo"
            subtitle="实时沉淀的调参规律与避坑记录"
            right={<BookMarked className="h-4 w-4 text-zinc-400" />}
          />
          {memos.length === 0 ? (
            <EmptyState
              title="暂无 Memo"
              description="在上方输入框或右侧 Agent 抽屉中点击「沉淀经验」即可添加。"
            />
          ) : (
            <div className="space-y-2.5 max-h-[360px] overflow-y-auto pr-1">
              {memos.map((m, idx) => (
                <div
                  key={idx}
                  className="rounded-xl border border-zinc-200/80 bg-zinc-50/70 p-3"
                >
                  <div className="font-mono text-xs font-semibold text-zinc-900 break-all">
                    {String(m.key || m.name || `memo_${idx}`)}
                  </div>
                  <p className="mt-1 text-xs leading-relaxed text-zinc-600">
                    {String(m.text || m.value || m.content || "")}
                  </p>
                </div>
              ))}
            </div>
          )}
        </Card>

        {/* Layer 2: Agent Skills */}
        <Card>
          <SectionTitle
            title="Agent 技能库 (Skills)"
            subtitle="标准化多步排障与调优 SOP"
            right={<Sparkles className="h-4 w-4 text-zinc-400" />}
          />
          {skills.length === 0 ? (
            <EmptyState
              title="暂无已加载技能"
              description="通过 vision_cli 技能机制注册的 SOP 会自动列在此处。"
            />
          ) : (
            <div className="space-y-2.5 max-h-[360px] overflow-y-auto pr-1">
              {skills.map((sk, idx) => (
                <div
                  key={idx}
                  className="rounded-xl border border-zinc-200/80 bg-zinc-50/70 p-3"
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="truncate font-mono text-xs font-semibold text-zinc-900">
                      {String(sk.name || `skill_${idx}`)}
                    </span>
                    <Badge tone="info">SOP</Badge>
                  </div>
                  {sk.description && (
                    <p className="mt-1 text-xs leading-relaxed text-zinc-600">
                      {String(sk.description)}
                    </p>
                  )}
                </div>
              ))}
            </div>
          )}
        </Card>

        {/* Layer 3: Hub Knowledge Tree */}
        <Card>
          <SectionTitle
            title="Hub 团队知识树"
            subtitle="跨产线共享的标准规范与案例库"
            right={<Globe className="h-4 w-4 text-zinc-400" />}
          />
          {hubPages.length === 0 ? (
            <EmptyState
              title="暂无 Hub 团队文档"
              description="连接 AutoVision Hub 后，团队沉淀的机台知识与排障手册将同步至此。"
            />
          ) : (
            <div className="space-y-2.5 max-h-[360px] overflow-y-auto pr-1">
              {hubPages.map((pg, idx) => (
                <div
                  key={idx}
                  className="flex items-start gap-2.5 rounded-xl border border-zinc-200/80 bg-zinc-50/70 p-3"
                >
                  <BookOpen className="mt-0.5 h-3.5 w-3.5 shrink-0 text-zinc-500" />
                  <div className="min-w-0">
                    <div className="truncate text-xs font-semibold text-zinc-900">
                      {String(pg.title || pg.path || `doc_${idx}`)}
                    </div>
                    {pg.summary && (
                      <p className="mt-0.5 text-[11px] text-zinc-500">
                        {String(pg.summary)}
                      </p>
                    )}
                  </div>
                </div>
              ))}
            </div>
          )}
        </Card>
      </div>
    </div>
  );
}
