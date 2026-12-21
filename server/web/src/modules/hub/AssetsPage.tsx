import { useState } from "react";
import { Boxes, Download, FolderGit2, Layers, Upload } from "lucide-react";
import type { ServerShellContext } from "../../core/moduleRegistry";
import { Badge, Button, Card, SplitPane } from "../../components/ui";

type AssetWorkflow = "publish" | "pull" | "deps" | "runtime";

export function AssetsPage({ ctx }: { ctx: ServerShellContext }) {
  const [flow, setFlow] = useState<AssetWorkflow>("publish");

  // Publish state
  const [pubProject, setPubProject] = useState("");
  const [pubRepo, setPubRepo] = useState("");
  const [pubEnvRoot, setPubEnvRoot] = useState("");
  const [pubPlatform, setPubPlatform] = useState("windows-x64");
  const [pubCreateRepo, setPubCreateRepo] = useState(true);

  // Pull state
  const [pullRepo, setPullRepo] = useState("");
  const [pullRef, setPullRef] = useState("");
  const [pullAsName, setPullAsName] = useState("");
  const [pullWithDeps, setPullWithDeps] = useState(true);

  // Deps state
  const [depsFiles, setDepsFiles] = useState("");
  const [depsSyncProj, setDepsSyncProj] = useState("");
  const [depsRepo, setDepsRepo] = useState("");

  // Runtime & Assemble state
  const [rtSource, setRtSource] = useState("");
  const [rtRepo, setRtRepo] = useState("runtime-repo");
  const [rtProfile, setRtProfile] = useState<"minimal" | "full">("minimal");
  const [rtTarget, setRtTarget] = useState(".state/runtime-pulled");
  const [asmProjDir, setAsmProjDir] = useState(".state/pulled-project");
  const [asmTargetDir, setAsmTargetDir] = useState(".state/workspaces/demo");

  const workflows: Array<{ id: AssetWorkflow; title: string; desc: string; icon: React.ReactNode }> = [
    { id: "publish", title: "工程快照发布", desc: "XML / 伴生脚本 / .mem / BRIEF", icon: <Upload size={15} /> },
    { id: "pull", title: "工程拉取与导入", desc: "校验 SHA-256 与补齐 Com_dll", icon: <Download size={15} /> },
    { id: "deps", title: "公共 Com_dll 依赖", desc: "插件上传与缺失依赖同步", icon: <Boxes size={15} /> },
    { id: "runtime", title: "运行时增量与组装", desc: "minimal/full 切片与 Workspace", icon: <Layers size={15} /> },
  ];

  return (
    <div className="h-full flex flex-col gap-3 min-h-0">
      <div className="shrink-0">
        <h1 className="text-[16px] font-semibold text-[#111827]">工程与运行时资产中心</h1>
        <p className="text-[12px] text-[#6B7280]">
          严格遵循「先 Dry-run 预览、再 --apply 提交」，支持 64 MiB 大文件分块与增量去重
        </p>
      </div>

      <SplitPane
        leftWidth="w-[260px]"
        left={
          <>
            <div className="px-3.5 py-2.5 border-b border-[#EFEFEA] text-[12px] font-semibold text-[#4B5563]">
              资产收发工作流
            </div>
            <div className="p-2 space-y-1">
              {workflows.map((w) => {
                const active = flow === w.id;
                return (
                  <button
                    key={w.id}
                    type="button"
                    onClick={() => setFlow(w.id)}
                    className={`w-full text-left px-3 py-2.5 rounded-xl border transition-all cursor-pointer ${
                      active
                        ? "bg-white border-[#D6D6D0] shadow-xs"
                        : "border-transparent hover:bg-[#EFEFEA]"
                    }`}
                  >
                    <div className="flex items-center gap-2 text-[13px] font-medium text-[#111827]">
                      {w.icon}
                      <span>{w.title}</span>
                    </div>
                    <div className="text-[11.5px] text-[#6B7280] mt-0.5 pl-6">{w.desc}</div>
                  </button>
                );
              })}
            </div>
          </>
        }
        right={
          <div className="space-y-3">
            {flow === "publish" && (
              <Card
                title="发布本地视觉工程到 Hub (hub publish)"
                subtitle="自动打包 project/*.xml、companion/、blueprint.json、memos.json、BRIEF.md 与 .hub/knowledge/"
              >
                <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
                  <label className="block space-y-1">
                    <span className="text-[12px] font-medium text-[#374151]">本地工程名称</span>
                    <input
                      value={pubProject}
                      onChange={(e) => setPubProject(e.target.value)}
                      placeholder="PinPitch_Line17"
                      className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]"
                    />
                  </label>
                  <label className="block space-y-1">
                    <span className="text-[12px] font-medium text-[#374151]">目标 Hub 仓库名</span>
                    <input
                      value={pubRepo}
                      onChange={(e) => setPubRepo(e.target.value)}
                      placeholder="pin-pitch-line17"
                      className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]"
                    />
                  </label>
                  <label className="block space-y-1">
                    <span className="text-[12px] font-medium text-[#374151]">可选环境基线清单 (--env-root)</span>
                    <input
                      value={pubEnvRoot}
                      onChange={(e) => setPubEnvRoot(e.target.value)}
                      placeholder=".state/mvp_environment（仅生成哈希清单，不传二进制）"
                      className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]"
                    />
                  </label>
                  <label className="block space-y-1">
                    <span className="text-[12px] font-medium text-[#374151]">目标部署平台</span>
                    <input
                      value={pubPlatform}
                      onChange={(e) => setPubPlatform(e.target.value)}
                      className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]"
                    />
                  </label>
                </div>
                <label className="mt-3 inline-flex items-center gap-2 text-[12.5px] text-[#374151] cursor-pointer">
                  <input
                    type="checkbox"
                    checked={pubCreateRepo}
                    onChange={(e) => setPubCreateRepo(e.target.checked)}
                  />
                  <span>若仓库不存在则自动创建</span>
                </label>
                <div className="mt-4 flex justify-end">
                  <Button
                    variant="primary"
                    disabled={!pubProject.trim() || !pubRepo.trim()}
                    onClick={() =>
                      void ctx.requestPreviewAndApply({
                        title: `发布工程 ${pubProject} → ${pubRepo}`,
                        subtitle: "预览打包文件清单与 env.manifest.json",
                        endpoint: "/api/hub/assets/publish",
                        body: {
                          project: pubProject.trim(),
                          repo: pubRepo.trim(),
                          env_root: pubEnvRoot.trim() || undefined,
                          target_platform: pubPlatform.trim() || undefined,
                          create_repo: pubCreateRepo,
                        },
                        onApplied: () => ctx.notify("工程快照已发布至 Hub"),
                      })
                    }
                  >
                    <Upload size={14} />
                    <span>预览打包清单并发布</span>
                  </Button>
                </div>
              </Card>
            )}

            {flow === "pull" && (
              <Card title="从 Hub 拉取视觉工程 (hub pull)" subtitle="拉取快照、校验 SHA-256 并可选自动同步缺失的 Com_dll">
                <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
                  <label className="block space-y-1">
                    <span className="text-[12px] font-medium text-[#374151]">Hub 仓库名</span>
                    <input
                      value={pullRepo}
                      onChange={(e) => setPullRepo(e.target.value)}
                      placeholder="pin-pitch-line17"
                      className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]"
                    />
                  </label>
                  <label className="block space-y-1">
                    <span className="text-[12px] font-medium text-[#374151]">分支 / Tag (可选)</span>
                    <input
                      value={pullRef}
                      onChange={(e) => setPullRef(e.target.value)}
                      placeholder="main"
                      className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]"
                    />
                  </label>
                  <label className="block space-y-1">
                    <span className="text-[12px] font-medium text-[#374151]">本地导入名称 (可选)</span>
                    <input
                      value={pullAsName}
                      onChange={(e) => setPullAsName(e.target.value)}
                      placeholder="留空沿用原工程名"
                      className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]"
                    />
                  </label>
                </div>
                <label className="mt-3 inline-flex items-center gap-2 text-[12.5px] text-[#374151] cursor-pointer">
                  <input
                    type="checkbox"
                    checked={pullWithDeps}
                    onChange={(e) => setPullWithDeps(e.target.checked)}
                  />
                  <span>同步补齐缺失的 Com_dll 依赖 (--with-deps)</span>
                </label>
                <div className="mt-4 flex justify-end">
                  <Button
                    variant="primary"
                    disabled={!pullRepo.trim()}
                    onClick={() =>
                      void ctx.requestPreviewAndApply({
                        title: `拉取 Hub 工程 ${pullRepo}`,
                        subtitle: "检查目标工程冲突与缺失 Com_dll 列表",
                        endpoint: "/api/hub/assets/pull",
                        body: {
                          repo: pullRepo.trim(),
                          ref: pullRef.trim() || undefined,
                          as_name: pullAsName.trim() || undefined,
                          with_deps: pullWithDeps,
                        },
                        onApplied: () => ctx.notify("工程已拉取并校验落盘"),
                      })
                    }
                  >
                    <Download size={14} />
                    <span>预览拉取与依赖校验</span>
                  </Button>
                </div>
              </Card>
            )}

            {flow === "deps" && (
              <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
                <Card title="上传公共 Com_dll (deps-publish)" subtitle="更新公共依赖附件库与 deps-manifest.json">
                  <div className="space-y-3">
                    <label className="block space-y-1">
                      <span className="text-[12px] font-medium text-[#374151]">依赖仓库 (留空用默认 deps_repo)</span>
                      <input
                        value={depsRepo}
                        onChange={(e) => setDepsRepo(e.target.value)}
                        placeholder="common-com-dll"
                        className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]"
                      />
                    </label>
                    <label className="block space-y-1">
                      <span className="text-[12px] font-medium text-[#374151]">DLL 路径（逗号分隔）</span>
                      <input
                        value={depsFiles}
                        onChange={(e) => setDepsFiles(e.target.value)}
                        placeholder="Com_dll/BlobTool.dll, Com_dll/HikCam.dll"
                        className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]"
                      />
                    </label>
                    <Button
                      variant="primary"
                      disabled={!depsFiles.trim()}
                      onClick={() =>
                        void ctx.requestPreviewAndApply({
                          title: "上传公共 Com_dll 依赖",
                          subtitle: "计算 SHA-256 并预览更新 deps-manifest.json",
                          endpoint: "/api/hub/assets/deps-publish",
                          body: {
                            repo: depsRepo.trim() || undefined,
                            files: depsFiles
                              .split(",")
                              .map((s) => s.trim())
                              .filter(Boolean),
                          },
                          onApplied: () => ctx.notify("公共依赖上传完成"),
                        })
                      }
                    >
                      预览并上传依赖
                    </Button>
                  </div>
                </Card>

                <Card title="同步缺失 Com_dll (deps-sync)" subtitle="按工程 env.manifest.json 检查并补齐缺失组件">
                  <div className="space-y-3">
                    <label className="block space-y-1">
                      <span className="text-[12px] font-medium text-[#374151]">本地工程名称</span>
                      <input
                        value={depsSyncProj}
                        onChange={(e) => setDepsSyncProj(e.target.value)}
                        placeholder="PinPitch_Line17"
                        className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]"
                      />
                    </label>
                    <Button
                      variant="primary"
                      disabled={!depsSyncProj.trim()}
                      onClick={() =>
                        void ctx.requestPreviewAndApply({
                          title: `同步工程 ${depsSyncProj} 缺失依赖`,
                          subtitle: "比对本地 Com_dll 哈希并下载缺失项",
                          endpoint: "/api/hub/assets/deps-sync",
                          body: {
                            project: depsSyncProj.trim(),
                            repo: depsRepo.trim() || undefined,
                          },
                          onApplied: () => ctx.notify("依赖同步完成"),
                        })
                      }
                    >
                      检查并同步依赖
                    </Button>
                  </div>
                </Card>
              </div>
            )}

            {flow === "runtime" && (
              <div className="space-y-3">
                <Card
                  title="MVPlatform 运行时增量发布与拉取"
                  subtitle="支持 minimal（最小运行面）/ full 扫描、未变更跳过与 >100 MiB 自动 64 MiB 分块"
                  actions={<Badge tone="info">Incremental + 64 MiB Chunk</Badge>}
                >
                  <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
                    <label className="block space-y-1">
                      <span className="text-[12px] font-medium text-[#374151]">本地运行时源目录 (发布用)</span>
                      <input
                        value={rtSource}
                        onChange={(e) => setRtSource(e.target.value)}
                        placeholder=".state/runtime"
                        className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]"
                      />
                    </label>
                    <label className="block space-y-1">
                      <span className="text-[12px] font-medium text-[#374151]">运行时 Hub 仓库</span>
                      <input
                        value={rtRepo}
                        onChange={(e) => setRtRepo(e.target.value)}
                        className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]"
                      />
                    </label>
                    <label className="block space-y-1">
                      <span className="text-[12px] font-medium text-[#374151]">采集 Profile</span>
                      <select
                        value={rtProfile}
                        onChange={(e) => setRtProfile(e.target.value as "minimal" | "full")}
                        className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC] bg-white"
                      >
                        <option value="minimal">minimal（推荐 · 最小运行面）</option>
                        <option value="full">full（全扩展名扫描）</option>
                      </select>
                    </label>
                  </div>
                  <div className="mt-3 flex flex-wrap items-end justify-between gap-3">
                    <label className="block space-y-1 flex-1 min-w-[220px]">
                      <span className="text-[12px] font-medium text-[#374151]">隔离拉取目标目录 (runtime-pull)</span>
                      <input
                        value={rtTarget}
                        onChange={(e) => setRtTarget(e.target.value)}
                        className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]"
                      />
                    </label>
                    <div className="flex items-center gap-2">
                      <Button
                        onClick={() =>
                          void ctx.requestPreviewAndApply({
                            title: `拉取运行时制品 (${rtRepo})`,
                            subtitle: `写入隔离目录 ${rtTarget} 并逐片校验 SHA-256`,
                            endpoint: "/api/hub/assets/runtime-pull",
                            body: { repo: rtRepo.trim(), target_dir: rtTarget.trim() },
                            onApplied: () => ctx.notify("运行时拉取完成"),
                          })
                        }
                      >
                        <Download size={13} />
                        <span>预览拉取</span>
                      </Button>
                      <Button
                        variant="primary"
                        disabled={!rtSource.trim()}
                        onClick={() =>
                          void ctx.requestPreviewAndApply({
                            title: `增量发布运行时 (${rtProfile})`,
                            subtitle: "统计 skip_unchanged 节省字节与 64 MiB 分块清单",
                            endpoint: "/api/hub/assets/runtime-publish",
                            body: {
                              source_root: rtSource.trim(),
                              repo: rtRepo.trim(),
                              profile: rtProfile,
                            },
                            onApplied: () => ctx.notify("运行时增量发布完成"),
                          })
                        }
                      >
                        <Upload size={13} />
                        <span>扫描并增量发布</span>
                      </Button>
                    </div>
                  </div>
                </Card>

                <Card title="组合隔离 Workspace (hub assemble)" subtitle="将已拉取的工程目录与运行时目录安全组合，不污染生产目录">
                  <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
                    <label className="block space-y-1">
                      <span className="text-[12px] font-medium text-[#374151]">已拉取工程目录</span>
                      <input
                        value={asmProjDir}
                        onChange={(e) => setAsmProjDir(e.target.value)}
                        className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]"
                      />
                    </label>
                    <label className="block space-y-1">
                      <span className="text-[12px] font-medium text-[#374151]">目标隔离 Workspace</span>
                      <input
                        value={asmTargetDir}
                        onChange={(e) => setAsmTargetDir(e.target.value)}
                        className="w-full px-3 py-2 text-[13px] rounded-xl border border-[#E2E2DC]"
                      />
                    </label>
                  </div>
                  <div className="mt-3 flex justify-end">
                    <Button
                      variant="primary"
                      onClick={() =>
                        void ctx.requestPreviewAndApply({
                          title: "组装隔离 Workspace",
                          subtitle: `工程 ${asmProjDir} + 运行时 ${rtTarget} → ${asmTargetDir}`,
                          endpoint: "/api/hub/assets/assemble",
                          body: {
                            project_dir: asmProjDir.trim(),
                            runtime_dir: rtTarget.trim(),
                            target_dir: asmTargetDir.trim(),
                          },
                          onApplied: () => ctx.notify("隔离 Workspace 组装完成"),
                        })
                      }
                    >
                      <FolderGit2 size={14} />
                      <span>预览组装计划</span>
                    </Button>
                  </div>
                </Card>
              </div>
            )}
          </div>
        }
      />
    </div>
  );
}
