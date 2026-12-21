import { useCallback, useEffect, useState } from "react";
import { Plus, RefreshCw, ShieldAlert, UserCheck, Users } from "lucide-react";
import { hubV1 } from "../../core/api";
import type { ServerShellContext } from "../../core/moduleRegistry";
import { Badge, Button, Card, EmptyState, ErrorAlert, Modal } from "../../components/ui";

interface UserItem {
  id: string;
  username: string;
  display_name?: string;
  is_admin?: boolean;
  active?: boolean;
}

interface TeamItem {
  id: string;
  name: string;
  slug?: string;
  description?: string;
}

export function UsersTeamsPage({ ctx }: { ctx: ServerShellContext }) {
  const [tab, setTab] = useState<"users" | "teams">("users");
  const [users, setUsers] = useState<UserItem[]>([]);
  const [teams, setTeams] = useState<TeamItem[]>([]);
  const [err, setErr] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  const [createUserOpen, setCreateUserOpen] = useState(false);
  const [uName, setUName] = useState("");
  const [uDisplay, setUDisplay] = useState("");
  const [uPassword, setUPassword] = useState("");
  const [uAdmin, setUAdmin] = useState(false);

  const [createTeamOpen, setCreateTeamOpen] = useState(false);
  const [tName, setTName] = useState("");
  const [tSlug, setTSlug] = useState("");

  const loadAll = useCallback(async () => {
    setLoading(true);
    setErr(null);
    try {
      const [uRes, tRes] = await Promise.all([
        hubV1<{ users?: UserItem[]; items?: UserItem[] }>("GET", "/users"),
        hubV1<{ teams?: TeamItem[]; items?: TeamItem[] }>("GET", "/teams"),
      ]);
      if (uRes.ok) setUsers(uRes.data.users || uRes.data.items || []);
      else if (uRes.error) setErr(uRes.error);
      if (tRes.ok) setTeams(tRes.data.teams || tRes.data.items || []);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadAll();
  }, [loadAll]);

  const handleCreateUser = async () => {
    const res = await hubV1("POST", "/users", {
      username: uName.trim(),
      display_name: uDisplay.trim() || uName.trim(),
      password: uPassword,
      is_admin: uAdmin,
    });
    if (res.ok) {
      ctx.notify(`已创建用户 ${uName}`);
      setCreateUserOpen(false);
      setUName("");
      setUDisplay("");
      setUPassword("");
      void loadAll();
    } else {
      ctx.notify(res.error || "创建用户失败", "error");
    }
  };

  const handleToggleUser = async (u: UserItem) => {
    const res = await hubV1("PATCH", `/users/${encodeURIComponent(u.id)}`, {
      active: !(u.active ?? true),
    });
    if (res.ok) {
      ctx.notify("用户状态已更新");
      void loadAll();
    } else {
      ctx.notify(res.error || "操作失败", "error");
    }
  };

  const handleCreateTeam = async () => {
    const res = await hubV1("POST", "/teams", {
      name: tName.trim(),
      slug: tSlug.trim() || undefined,
    });
    if (res.ok) {
      ctx.notify(`已创建团队 ${tName}`);
      setCreateTeamOpen(false);
      setTName("");
      setTSlug("");
      void loadAll();
    } else {
      ctx.notify(res.error || "创建团队失败", "error");
    }
  };

  return (
    <div className="h-full overflow-y-auto space-y-3 pr-1">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h1 className="text-[16px] font-semibold text-[#111827]">用户与团队管理</h1>
          <p className="text-[12px] text-[#6B7280]">管理平台人类账号、管理员角色与协作团队（需管理员权限）</p>
        </div>
        <div className="flex items-center gap-2">
          <div className="inline-flex p-0.5 rounded-xl bg-[#F3F3F0] border border-[#E5E5E0]">
            <button
              type="button"
              onClick={() => setTab("users")}
              className={`px-3 py-1 text-[12px] rounded-lg cursor-pointer ${
                tab === "users" ? "bg-white text-[#111827] font-medium shadow-xs" : "text-[#6B7280]"
              }`}
            >
              用户 ({users.length})
            </button>
            <button
              type="button"
              onClick={() => setTab("teams")}
              className={`px-3 py-1 text-[12px] rounded-lg cursor-pointer ${
                tab === "teams" ? "bg-white text-[#111827] font-medium shadow-xs" : "text-[#6B7280]"
              }`}
            >
              团队 ({teams.length})
            </button>
          </div>
          <Button size="sm" onClick={() => void loadAll()} disabled={loading}>
            <RefreshCw size={13} className={loading ? "animate-spin" : ""} />
            <span>刷新</span>
          </Button>
          {tab === "users" ? (
            <Button size="sm" variant="primary" onClick={() => setCreateUserOpen(true)}>
              <Plus size={13} />
              <span>新建用户</span>
            </Button>
          ) : (
            <Button size="sm" variant="primary" onClick={() => setCreateTeamOpen(true)}>
              <Plus size={13} />
              <span>新建团队</span>
            </Button>
          )}
        </div>
      </div>

      <ErrorAlert message={err} />

      {tab === "users" ? (
        <Card title="平台用户列表">
          {users.length === 0 ? (
            <EmptyState title="暂无用户数据" description="请确认当前登录账号具备管理员权限。" />
          ) : (
            <div className="divide-y divide-[#EFEFEA] border border-[#E6E6E1] rounded-xl overflow-hidden">
              {users.map((u) => (
                <div key={u.id} className="px-4 py-3 bg-white flex flex-wrap items-center justify-between gap-2">
                  <div className="flex items-center gap-2.5">
                    <UserCheck size={15} className="text-[#4B5563]" />
                    <div>
                      <div className="text-[13px] font-medium text-[#111827]">
                        {u.display_name || u.username}
                        <span className="ml-1.5 text-[11.5px] text-[#6B7280] font-mono">@{u.username}</span>
                      </div>
                      <div className="text-[11px] text-[#9CA3AF] font-mono">{u.id}</div>
                    </div>
                  </div>
                  <div className="flex items-center gap-2">
                    {u.is_admin && <Badge tone="error">管理员</Badge>}
                    <Badge tone={(u.active ?? true) ? "ok" : "neutral"}>
                      {(u.active ?? true) ? "启用中" : "已停用"}
                    </Badge>
                    <Button size="sm" onClick={() => void handleToggleUser(u)}>
                      {(u.active ?? true) ? "停用" : "启用"}
                    </Button>
                  </div>
                </div>
              ))}
            </div>
          )}
        </Card>
      ) : (
        <Card title="团队列表">
          {teams.length === 0 ? (
            <EmptyState title="暂无团队" description="点击右上角「新建团队」把同产线/同项目工程师归组授权。" />
          ) : (
            <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
              {teams.map((t) => (
                <div key={t.id} className="p-3.5 rounded-xl bg-[#FAFAF8] border border-[#E6E6E1] flex items-center justify-between">
                  <div className="flex items-center gap-2.5 min-w-0">
                    <Users size={15} className="text-[#4B5563] shrink-0" />
                    <div className="min-w-0">
                      <div className="text-[13.5px] font-semibold text-[#111827] truncate">{t.name}</div>
                      <div className="text-[11.5px] text-[#6B7280] font-mono truncate">{t.slug || t.id}</div>
                    </div>
                  </div>
                  <Badge>团队</Badge>
                </div>
              ))}
            </div>
          )}
        </Card>
      )}

      <Modal
        open={createUserOpen}
        onClose={() => setCreateUserOpen(false)}
        title="新建平台用户"
        footer={
          <>
            <Button onClick={() => setCreateUserOpen(false)}>取消</Button>
            <Button variant="primary" onClick={() => void handleCreateUser()} disabled={!uName.trim() || !uPassword}>
              创建用户
            </Button>
          </>
        }
      >
        <div className="space-y-3">
          <div className="grid grid-cols-2 gap-3">
            <label className="block space-y-1">
              <span className="text-[12px] font-medium text-[#374151]">用户名</span>
              <input value={uName} onChange={(e) => setUName(e.target.value)} className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]" />
            </label>
            <label className="block space-y-1">
              <span className="text-[12px] font-medium text-[#374151]">显示名称</span>
              <input value={uDisplay} onChange={(e) => setUDisplay(e.target.value)} className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]" />
            </label>
          </div>
          <label className="block space-y-1">
            <span className="text-[12px] font-medium text-[#374151]">初始密码</span>
            <input type="password" value={uPassword} onChange={(e) => setUPassword(e.target.value)} className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]" />
          </label>
          <label className="inline-flex items-center gap-2 text-[12.5px] text-[#374151] cursor-pointer">
            <input type="checkbox" checked={uAdmin} onChange={(e) => setUAdmin(e.target.checked)} />
            <ShieldAlert size={14} className="text-[#B45309]" />
            <span>授予系统管理员权限</span>
          </label>
        </div>
      </Modal>

      <Modal
        open={createTeamOpen}
        onClose={() => setCreateTeamOpen(false)}
        title="新建协作团队"
        footer={
          <>
            <Button onClick={() => setCreateTeamOpen(false)}>取消</Button>
            <Button variant="primary" onClick={() => void handleCreateTeam()} disabled={!tName.trim()}>
              创建团队
            </Button>
          </>
        }
      >
        <div className="space-y-3">
          <label className="block space-y-1">
            <span className="text-[12px] font-medium text-[#374151]">团队名称</span>
            <input value={tName} onChange={(e) => setTName(e.target.value)} placeholder="17号产线视觉组" className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]" />
          </label>
          <label className="block space-y-1">
            <span className="text-[12px] font-medium text-[#374151]">团队标识 (slug, 可选)</span>
            <input value={tSlug} onChange={(e) => setTSlug(e.target.value)} placeholder="vision-line17" className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]" />
          </label>
        </div>
      </Modal>
    </div>
  );
}
