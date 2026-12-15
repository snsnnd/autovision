import { useEffect, useState } from "react";
import { AnimatePresence, motion } from "motion/react";
import { Briefcase, ShieldCheck, Wrench, X } from "@phosphor-icons/react";
import { bridgeApi, openLocalFolder, pickLocalDirectory } from "../api";
import type { BootstrapData } from "../types";
import { CapsuleButton, EASE_SMOOTH, SPRING_CALM, SectionRow, SegmentedPill, SelectableCard, StatusPill } from "./Primitives";

type SettingsSection = "general" | "workspace" | "runner" | "safety";

export function SettingsModal({
  open,
  bootstrap,
  workspaceMode,
  onChangeWorkspaceMode,
  onClose,
  onRefreshAll,
  onRequestPreview,
  onNotify,
}: {
  open: boolean;
  bootstrap: BootstrapData | null;
  workspaceMode: "engineering" | "field";
  onChangeWorkspaceMode: (m: "engineering" | "field") => void;
  onClose: () => void;
  onRefreshAll: () => void;
  onRequestPreview: (title: string, subtitle: string, endpoint: string, body: Record<string, unknown>, onDone?: () => void) => void;
  onNotify: (msg: string, tone?: "ok" | "error") => void;
}) {
  const [tab, setTab] = useState<SettingsSection>("general");
  const [applyPolicy, setApplyPolicy] = useState<"preview" | "strict">("preview");

  // Hub 认证参数
  const [serverUrl, setServerUrl] = useState("");
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [token, setToken] = useState("");
  const [defaultProject, setDefaultProject] = useState("");
  const [depsRepo, setDepsRepo] = useState("");

  // 本地目录
  const [binDir, setBinDir] = useState("");
  const [projectDir, setProjectDir] = useState("");
  const [stateDir, setStateDir] = useState("");

  // 执行器注册
  const [runnerName, setRunnerName] = useState("win-studio-node");
  const [runnerPlatform, setRunnerPlatform] = useState("windows-x64");
  const [runnerLabels, setRunnerLabels] = useState("line=line-17");

  useEffect(() => {
    if (!bootstrap) return;
    setServerUrl(bootstrap.hub.server_url || "http://127.0.0.1:18080");
    setUsername(bootstrap.hub.username || "");
    setDefaultProject(bootstrap.hub.default_project_slug || "vision-assets");
    setDepsRepo(bootstrap.hub.deps_repo || "common-deps");
    setBinDir(bootstrap.paths.bin_dir || "");
    setProjectDir(bootstrap.paths.project_dir || "");
    setStateDir(bootstrap.paths.state_dir || "");
  }, [bootstrap, open]);

  const navItems: Array<{ id: SettingsSection; label: string }> = [
    { id: "general", label: "常规与认证" },
    { id: "workspace", label: "目录与宿主" },
    { id: "runner", label: "本机执行器" },
    { id: "safety", label: "安全边界" },
  ];

  const handleSavePaths = async () => {
    const res = await bridgeApi.post("/api/settings/paths", {
      bin_dir: binDir.trim(),
      project_dir: projectDir.trim(),
      state_dir: stateDir.trim(),
      prefs: { workspace_mode: workspaceMode },
    });
    if (res.ok) {
      onNotify("工作目录设置已生效", "ok");
      onRefreshAll();
    } else {
      onNotify(res.error || "更新目录失败", "error");
    }
  };

  const handlePick = async (cur: string, setter: (val: string) => void) => {
    const picked = await pickLocalDirectory(cur);
    if (picked) setter(picked);
  };

  return (
    <AnimatePresence>
      {open ? (
        <div className="fixed inset-0 z-40 flex items-center justify-center p-8">
          <motion.div
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0 }}
            transition={{ duration: 0.14, ease: EASE_SMOOTH }}
            onClick={onClose}
            className="fixed inset-0 bg-[#111827]/22"
          />
          {/* 1:1 对照参考图的双栏浅色悬浮设置窗口 */}
          <motion.div
            initial={{ scale: 0.968, y: 10 }}
            animate={{ scale: 1, y: 0 }}
            exit={{ scale: 0.976, y: 6, opacity: 0 }}
            transition={SPRING_CALM}
            className="surface-sheet relative z-10 w-full max-w-[900px] h-[630px] flex overflow-hidden bg-white"
          >
            {/* 左侧设置菜单 */}
            <div className="w-[196px] shrink-0 border-r border-[#F0F1F4] bg-white px-3.5 py-5 flex flex-col justify-between">
              <div>
                <div className="px-2.5 pb-3 text-[12px] font-medium text-[#6B7280]">设置</div>
                <nav className="space-y-0.5">
                  {navItems.map((item) => {
                    const active = item.id === tab;
                    return (
                      <button
                        key={item.id}
                        type="button"
                        onClick={() => setTab(item.id)}
                        className={`relative w-full text-left px-3 py-2 rounded-[8px] text-[13px] transition-colors cursor-pointer ${
                          active ? "text-[#111827] font-medium" : "text-[#4B5563] hover:text-[#111827]"
                        }`}
                      >
                        {active ? (
                          <motion.span
                            layoutId="settings-nav-pill"
                            transition={SPRING_CALM}
                            className="absolute inset-0 rounded-[8px] bg-[#EFEFF2]"
                          />
                        ) : null}
                        <span className="relative z-10">{item.label}</span>
                      </button>
                    );
                  })}
                </nav>

                <div className="px-2.5 pt-6 pb-1.5 text-[11.5px] font-medium text-[#9CA3AF]">默认归属项目</div>
                <div className="px-2.5 text-[12.5px] text-[#374151] truncate">
                  {bootstrap?.hub.default_project_slug || "本地工程"}
                </div>
              </div>

              <div className="px-2 pt-3 border-t border-[#F2F3F5] flex items-center gap-2.5">
                <div className="w-7 h-7 rounded-full bg-[#F59E0B] text-white text-[12px] font-semibold flex items-center justify-center shrink-0">
                  {(bootstrap?.hub.username || "本").slice(0, 1).toUpperCase()}
                </div>
                <div className="min-w-0">
                  <div className="text-[12.5px] font-medium text-[#111827] truncate">
                    {bootstrap?.hub.username || "本地离线"}
                  </div>
                  <div className="text-[11px] text-[#6B7280] truncate">{bootstrap?.hub.server_url || "未连接"}</div>
                </div>
              </div>
            </div>

            {/* 右侧设置正文 */}
            <div className="flex-1 flex flex-col min-w-0 bg-white">
              <div className="flex items-center justify-between px-8 pt-6 pb-3">
                <div>
                  <h2 className="text-[20px] font-semibold text-[#111827] tracking-tight">
                    {tab === "general" && "常规与认证"}
                    {tab === "workspace" && "目录与宿主"}
                    {tab === "runner" && "本机执行器"}
                    {tab === "safety" && "安全边界"}
                  </h2>
                  <p className="text-[12.5px] text-[#6B7280] mt-0.5">
                    {tab === "general" && "选择界面布局模式并配置私有服务账号连接。"}
                    {tab === "workspace" && "指定隔离的工程文件夹与运行目录，不修改生产默认目录。"}
                    {tab === "runner" && "查看本地节点凭证并向平台注册产线执行器。"}
                    {tab === "safety" && "由命令行底层强制执行的预览确认与路径隔离护栏。"}
                  </p>
                </div>
                <button
                  type="button"
                  onClick={onClose}
                  className="p-1.5 rounded-full text-[#6B7280] hover:bg-[#F3F4F6] hover:text-[#111827] cursor-pointer"
                >
                  <X size={18} />
                </button>
              </div>

              <div className="flex-1 overflow-y-auto px-8 pb-8">
                <div className={tab === "general" ? "block" : "hidden"}>
                      <div className="space-y-6 pt-2">
                        <div>
                          <div className="text-[13px] font-medium text-[#111827] mb-2.5">界面布局</div>
                          <div className="grid grid-cols-2 gap-3.5">
                            <SelectableCard
                              selected={workspaceMode === "field"}
                              onClick={() => onChangeWorkspaceMode("field")}
                              icon={<Briefcase size={20} />}
                              title="产线现场模式"
                              description="精简聚焦本地工程校验、诊断与任务执行的轻量视图。"
                            />
                            <SelectableCard
                              selected={workspaceMode === "engineering"}
                              onClick={() => onChangeWorkspaceMode("engineering")}
                              icon={<Wrench size={20} />}
                              title="研发工程模式"
                              description="完整工程台，支持发布、知识检索、封版部署与安全回滚。"
                            />
                          </div>
                        </div>

                        <div>
                          <div className="text-[13.5px] font-semibold text-[#111827] mb-1">Hub 服务认证</div>
                          <p className="text-[12.5px] text-[#6B7280] mb-2">
                            登录账号会自动换取临时会话令牌，本地不保留明文密码。
                          </p>
                          <SectionRow title="服务地址" subtitle="私有平台 HTTP 访问地址。" borderTop={false}>
                            <input
                              value={serverUrl}
                              onChange={(e) => setServerUrl(e.target.value)}
                              className="w-[240px] rounded-[8px] border border-[#D7DAE0] px-3 py-1.5 text-[13px] outline-none focus:border-[#3B82F6]"
                            />
                          </SectionRow>
                          <SectionRow title="账号与密码" subtitle="使用账号密码登录，或留空并在下方直接填写令牌。">
                            <input
                              value={username}
                              onChange={(e) => setUsername(e.target.value)}
                              placeholder="用户名"
                              className="w-[115px] rounded-[8px] border border-[#D7DAE0] px-2.5 py-1.5 text-[13px] outline-none"
                            />
                            <input
                              type="password"
                              value={password}
                              onChange={(e) => setPassword(e.target.value)}
                              placeholder="密码"
                              className="w-[125px] rounded-[8px] border border-[#D7DAE0] px-2.5 py-1.5 text-[13px] outline-none"
                            />
                          </SectionRow>
                          <SectionRow title="访问令牌（可选）" subtitle="适用于自动化令牌或会话令牌覆盖。">
                            <input
                              type="password"
                              value={token}
                              onChange={(e) => setToken(e.target.value)}
                              placeholder={bootstrap?.hub.token_masked || "填写访问令牌"}
                              className="w-[240px] rounded-[8px] border border-[#D7DAE0] px-3 py-1.5 text-[13px] font-mono-code outline-none"
                            />
                          </SectionRow>
                          <SectionRow title="默认工程与依赖仓" subtitle="发布与拉取时自动关联的目标项目与公共插件库。">
                            <input
                              value={defaultProject}
                              onChange={(e) => setDefaultProject(e.target.value)}
                              placeholder="vision-assets"
                              className="w-[118px] rounded-[8px] border border-[#D7DAE0] px-2.5 py-1.5 text-[12.5px] outline-none"
                            />
                            <input
                              value={depsRepo}
                              onChange={(e) => setDepsRepo(e.target.value)}
                              placeholder="common-deps"
                              className="w-[118px] rounded-[8px] border border-[#D7DAE0] px-2.5 py-1.5 text-[12.5px] outline-none"
                            />
                          </SectionRow>
                          <SectionRow title="保存配置" subtitle="先预览写入路径，确认后保存至本地凭据文件。">
                            <CapsuleButton
                              variant="primary"
                              onClick={() =>
                                onRequestPreview(
                                  "保存平台连接配置",
                                  "将验证凭据有效性并写入本地 hub/config.json",
                                  "/api/hub/auth",
                                  {
                                    server: serverUrl.trim(),
                                    username: username.trim() || undefined,
                                    password: password || undefined,
                                    token: token.trim() || undefined,
                                    default_project: defaultProject.trim() || undefined,
                                    deps_repo: depsRepo.trim() || undefined,
                                  },
                                  () => {
                                    setPassword("");
                                    setToken("");
                                    onRefreshAll();
                                    onNotify("连接配置已保存并生效", "ok");
                                  }
                                )
                              }
                            >
                              保存并连接
                            </CapsuleButton>
                          </SectionRow>
                        </div>
                      </div>
                    </div>

                    <div className={tab === "workspace" ? "block" : "hidden"}>
                      <div className="pt-2">
                        <SectionRow title="视觉平台运行目录" subtitle="用于只读读取组件清单或连接隔离环境。" borderTop={false}>
                          <input
                            value={binDir}
                            onChange={(e) => setBinDir(e.target.value)}
                            className="w-[220px] rounded-[8px] border border-[#D7DAE0] px-2.5 py-1.5 text-[12px] font-mono-code"
                          />
                          <CapsuleButton variant="secondary" onClick={() => void handlePick(binDir, setBinDir)}>
                            选择
                          </CapsuleButton>
                          <CapsuleButton variant="subtle" onClick={() => openLocalFolder(binDir)}>
                            打开
                          </CapsuleButton>
                        </SectionRow>
                        <SectionRow title="本地视觉工程目录" subtitle="存放工程 XML 文件及伴生脚本、模板。">
                          <input
                            value={projectDir}
                            onChange={(e) => setProjectDir(e.target.value)}
                            className="w-[220px] rounded-[8px] border border-[#D7DAE0] px-2.5 py-1.5 text-[12px] font-mono-code"
                          />
                          <CapsuleButton variant="secondary" onClick={() => void handlePick(projectDir, setProjectDir)}>
                            选择
                          </CapsuleButton>
                          <CapsuleButton variant="subtle" onClick={() => openLocalFolder(projectDir)}>
                            打开
                          </CapsuleButton>
                        </SectionRow>
                        <SectionRow title="状态与证据存储目录" subtitle="用于保存备份、环形图像缓存、诊断拼图与凭据。">
                          <input
                            value={stateDir}
                            onChange={(e) => setStateDir(e.target.value)}
                            className="w-[220px] rounded-[8px] border border-[#D7DAE0] px-2.5 py-1.5 text-[12px] font-mono-code"
                          />
                          <CapsuleButton variant="secondary" onClick={() => void handlePick(stateDir, setStateDir)}>
                            选择
                          </CapsuleButton>
                          <CapsuleButton variant="subtle" onClick={() => openLocalFolder(stateDir)}>
                            打开
                          </CapsuleButton>
                        </SectionRow>
                        <SectionRow title="运行宿主状态" subtitle="仅被动探测当前是否有运行中的视觉宿主进程。">
                          <StatusPill
                            status={bootstrap?.host.running ? "ok" : "neutral"}
                            label={bootstrap?.host.running ? `运行中 (PID ${bootstrap.host.pid})` : "离线"}
                          />
                        </SectionRow>
                        <div className="pt-5 flex justify-end">
                          <CapsuleButton variant="primary" onClick={() => void handleSavePaths()}>
                            应用目录设置
                          </CapsuleButton>
                        </div>
                      </div>
                    </div>

                    <div className={tab === "runner" ? "block" : "hidden"}>
                      <div className="pt-2">
                        <SectionRow title="当前节点凭证状态" subtitle="独立保存在本地 runner.json，不与个人登录凭据混用。" borderTop={false}>
                          <StatusPill
                            status={bootstrap?.runner.config.configured ? "ok" : "warn"}
                            label={
                              bootstrap?.runner.config.configured
                                ? `${bootstrap.runner.config.name}（${bootstrap.runner.config.platform}）`
                                : "尚未注册"
                            }
                          />
                        </SectionRow>
                        <SectionRow title="节点名称与平台标识" subtitle="用于精确区分不同操作系统与工控机机台。">
                          <input
                            value={runnerName}
                            onChange={(e) => setRunnerName(e.target.value)}
                            className="w-[140px] rounded-[8px] border border-[#D7DAE0] px-2.5 py-1.5 text-[12.5px]"
                          />
                          <input
                            value={runnerPlatform}
                            onChange={(e) => setRunnerPlatform(e.target.value)}
                            className="w-[120px] rounded-[8px] border border-[#D7DAE0] px-2.5 py-1.5 text-[12.5px] font-mono-code"
                          />
                        </SectionRow>
                        <SectionRow title="产线标签（键值对）" subtitle="多个标签可用英文逗号分隔，如 line=line-17,station=cam1。">
                          <input
                            value={runnerLabels}
                            onChange={(e) => setRunnerLabels(e.target.value)}
                            className="w-[268px] rounded-[8px] border border-[#D7DAE0] px-2.5 py-1.5 text-[12.5px] font-mono-code"
                          />
                        </SectionRow>
                        <SectionRow title="注册并保存本机节点" subtitle="需要已连接管理员账号权限，成功后自动保存凭据。">
                          <CapsuleButton
                            variant="primary"
                            onClick={() =>
                              onRequestPreview(
                                `注册本机执行节点：${runnerName}`,
                                "将在服务端登记节点并生成专属本地 runner.json 凭据",
                                "/api/hub/runner-register",
                                {
                                  name: runnerName.trim(),
                                  platform: runnerPlatform.trim(),
                                  labels: runnerLabels.split(",").map((x) => x.trim()).filter(Boolean),
                                  save: true,
                                },
                                () => {
                                  onRefreshAll();
                                  onNotify(`节点「${runnerName}」已注册并保存`, "ok");
                                }
                              )
                            }
                          >
                            注册节点
                          </CapsuleButton>
                        </SectionRow>
                      </div>
                    </div>

                    <div className={tab === "safety" ? "block" : "hidden"}>
                      <div className="pt-2">
                        <SectionRow title="写入保护策略" subtitle="所有文件落盘、仓库提交、版本部署与回滚均默认先预览。" borderTop={false}>
                          <SegmentedPill
                            layoutId="safety-policy-pill"
                            value={applyPolicy}
                            onChange={setApplyPolicy}
                            options={[
                              { value: "preview", label: "预览优先" },
                              { value: "strict", label: "严格审计" },
                            ]}
                          />
                        </SectionRow>
                        <SectionRow title="本地闭环通信令牌" subtitle="仅绑定本机 127.0.0.1 回环端口并强制校验随机令牌。">
                          <StatusPill status="ok" label="已启用保护" />
                        </SectionRow>
                        <SectionRow title="底层安全护栏" subtitle="强制校验文件占用锁、XML 校验和、解压路径逃逸防护。">
                          <StatusPill status="info" label="硬编码生效中" />
                        </SectionRow>
                        <div className="mt-5 rounded-[12px] bg-[#F8F9FB] border border-[#ECEEF2] p-4 flex items-start gap-3">
                          <ShieldCheck size={19} className="text-[#2563EB] shrink-0 mt-0.5" />
                          <div className="text-[12.5px] text-[#4B5563] leading-relaxed">
                            本客户端基于内嵌原生桌面窗口运行，不启动外部浏览器。界面操作全部经由本地安全桥接层调用核心执行引擎，与命令行共享同等安全边界。
                          </div>
                        </div>
                      </div>
                    </div>
              </div>
            </div>
          </motion.div>
        </div>
      ) : null}
    </AnimatePresence>
  );
}
