import { useCallback, useEffect, useMemo, useState } from "react";
import { Plus, RefreshCw, Shield, Trash2, UserPlus } from "lucide-react";
import { hubV1 } from "../../core/api";
import type { ServerShellContext } from "../../core/moduleRegistry";
import { Badge, Button, Card, EmptyState, ErrorAlert, Modal } from "../../components/ui";

interface GrantItem {
  id: string;
  subject_type: string;
  subject_id: string;
  subject_name?: string;
  role: string;
  created_at?: string;
}

const ROLE_TONES: Record<string, "error" | "warn" | "info" | "ok" | "neutral"> = {
  owner: "error",
  maintainer: "warn",
  developer: "info",
  reporter: "ok",
  viewer: "neutral",
};

export function ProjectMembersPage({ ctx }: { ctx: ServerShellContext }) {
  const activeProjectObj = useMemo(() => {
    if (ctx.selectedProject) {
      return ctx.projects.find((p) => p.slug === ctx.selectedProject || p.id === ctx.selectedProject) || null;
    }
    return ctx.projects[0] || null;
  }, [ctx.projects, ctx.selectedProject]);

  const [grants, setGrants] = useState<GrantItem[]>([]);
  const [loading, setLoading] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [addOpen, setAddOpen] = useState(false);

  const [subjectType, setSubjectType] = useState<"user" | "team" | "service_account">("user");
  const [subjectId, setSubjectId] = useState("");
  const [role, setRole] = useState("developer");

  const loadGrants = useCallback(async () => {
    if (!activeProjectObj?.id) return;
    setLoading(true);
    setErr(null);
    try {
      const res = await hubV1<{ grants?: GrantItem[]; items?: GrantItem[] }>(
        "GET",
        `/projects/${encodeURIComponent(activeProjectObj.id)}/grants`
      );
      if (res.ok) {
        setGrants(res.data.grants || res.data.items || []);
      } else {
        setErr(res.error || "加载成员授权失败");
      }
    } finally {
      setLoading(false);
    }
  }, [activeProjectObj?.id]);

  useEffect(() => {
    void loadGrants();
  }, [loadGrants]);

  const handleAddGrant = async () => {
    if (!activeProjectObj?.id || !subjectId.trim()) return;
    const res = await hubV1("POST", `/projects/${encodeURIComponent(activeProjectObj.id)}/grants`, {
      subject_type: subjectType,
      subject_id: subjectId.trim(),
      role,
    });
    if (res.ok) {
      ctx.notify("已添加成员权限");
      setAddOpen(false);
      setSubjectId("");
      void loadGrants();
    } else {
      ctx.notify(res.error || "添加授权失败", "error");
    }
  };

  const handleRemove = async (grantId: string) => {
    const res = await hubV1("DELETE", `/grants/${encodeURIComponent(grantId)}`);
    if (res.ok) {
      ctx.notify("已移除授权");
      void loadGrants();
    } else {
      ctx.notify(res.error || "移除授权失败（注意不可删除最后一位 Owner）", "error");
    }
  };

  return (
    <div className="h-full overflow-y-auto space-y-3 pr-1">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h1 className="text-[16px] font-semibold text-[#111827]">
            成员与权限分配 {activeProjectObj ? `· ${activeProjectObj.name || activeProjectObj.slug}` : ""}
          </h1>
          <p className="text-[12px] text-[#6B7280]">
            基于 Hub 五级工程角色（owner / maintainer / developer / reporter / viewer）管理个人、团队与 Service Account 权限
          </p>
        </div>
        <div className="flex items-center gap-2">
          <Button size="sm" onClick={() => void loadGrants()} disabled={loading}>
            <RefreshCw size={13} className={loading ? "animate-spin" : ""} />
            <span>刷新</span>
          </Button>
          <Button size="sm" variant="primary" onClick={() => setAddOpen(true)} disabled={!activeProjectObj}>
            <UserPlus size={13} />
            <span>分配成员权限</span>
          </Button>
        </div>
      </div>

      <ErrorAlert message={err} />

      {!activeProjectObj ? (
        <EmptyState title="请先选择或连接 Hub 项目" description="在左上角选择需要管理成员权限的项目。" />
      ) : (
        <Card title={`已授权主体 (${grants.length})`} subtitle="个人权限与团队权限自动取并集，内置最后一位 Owner 保护">
          {grants.length === 0 ? (
            <EmptyState title="暂无授权记录" description="点击右上角「分配成员权限」添加工程师或团队。" />
          ) : (
            <div className="divide-y divide-[#EFEFEA] border border-[#E6E6E1] rounded-xl overflow-hidden">
              {grants.map((g) => (
                <div
                  key={g.id}
                  className="px-4 py-3 bg-white flex flex-wrap items-center justify-between gap-2 text-[13px]"
                >
                  <div className="flex items-center gap-2.5 min-w-0">
                    <Shield size={15} className="text-[#4B5563] shrink-0" />
                    <div className="min-w-0">
                      <div className="font-medium text-[#111827] truncate">
                        {g.subject_name || g.subject_id}
                      </div>
                      <div className="text-[11.5px] text-[#6B7280] font-mono">
                        {g.subject_type} · {g.subject_id}
                      </div>
                    </div>
                  </div>
                  <div className="flex items-center gap-2">
                    <Badge tone={ROLE_TONES[g.role] || "neutral"}>{g.role}</Badge>
                    <Button size="sm" variant="danger" onClick={() => void handleRemove(g.id)}>
                      <Trash2 size={13} />
                      <span>移除</span>
                    </Button>
                  </div>
                </div>
              ))}
            </div>
          )}
        </Card>
      )}

      <Modal
        open={addOpen}
        onClose={() => setAddOpen(false)}
        title="分配项目成员权限"
        footer={
          <>
            <Button onClick={() => setAddOpen(false)}>取消</Button>
            <Button variant="primary" onClick={() => void handleAddGrant()} disabled={!subjectId.trim()}>
              <Plus size={13} />
              <span>确认授权</span>
            </Button>
          </>
        }
      >
        <div className="space-y-3">
          <label className="block space-y-1">
            <span className="text-[12px] font-medium text-[#374151]">主体类型</span>
            <select
              value={subjectType}
              onChange={(e) => setSubjectType(e.target.value as typeof subjectType)}
              className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC] bg-white"
            >
              <option value="user">用户 (user)</option>
              <option value="team">团队 (team)</option>
              <option value="service_account">服务账号 (service_account)</option>
            </select>
          </label>
          <label className="block space-y-1">
            <span className="text-[12px] font-medium text-[#374151]">主体 ID / 用户名</span>
            <input
              value={subjectId}
              onChange={(e) => setSubjectId(e.target.value)}
              placeholder="输入 user_id / team_id / service_account_id"
              className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]"
            />
          </label>
          <label className="block space-y-1">
            <span className="text-[12px] font-medium text-[#374151]">项目角色</span>
            <select
              value={role}
              onChange={(e) => setRole(e.target.value)}
              className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC] bg-white"
            >
              <option value="owner">owner（工程所有者）</option>
              <option value="maintainer">maintainer（维护者）</option>
              <option value="developer">developer（研发工程师）</option>
              <option value="reporter">reporter（只读+诊断）</option>
              <option value="viewer">viewer（只读访客）</option>
            </select>
          </label>
        </div>
      </Modal>
    </div>
  );
}
