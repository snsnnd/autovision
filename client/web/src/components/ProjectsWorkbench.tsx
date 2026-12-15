import { useEffect, useMemo, useRef, useState } from "react";
import {
  CheckCircle,
  CloudArrowUp,
  Code,
  Cube,
  FirstAidKit,
  FolderOpen,
  Graph,
  Image as ImageIcon,
  Sliders,
  WarningCircle,
} from "@phosphor-icons/react";
import { bridgeApi, mediaUrl, openLocalFolder } from "../api";
import type { BootstrapData, HubRepoItem, LocalProjectSummary } from "../types";
import { CapsuleButton, SectionRow, SegmentedPill, StatusPill } from "./Primitives";

interface ComponentNode {
  name: string;
  is_factory?: boolean;
  rect?: string;
  props_count?: number;
  slots_count?: number;
}

interface TopologyData {
  info: {
    name: string;
    path: string;
    libraries?: string[];
  };
  components: ComponentNode[];
  routes: Array<{ from: string; to: string }>;
  route_check?: { routes_total?: number; issues?: unknown[] };
  validate: {
    ok: boolean;
    structure_ok?: boolean;
    missing_resources?: string[];
    stats?: { components?: number; verify_calc?: number };
  };
  diagnose: { verdict?: string; log_error_count?: number };
  buffer: { total_records?: number; ng_count?: number };
  memos: { memos?: Array<{ memo_id: string; tag?: string; text: string }> };
}

interface CompDetailData {
  component: string;
  props: Array<{ name: string; value: string }>;
  slots: Array<{ name: string; props: Array<{ name: string; value: string }> }>;
  script_attributes?: Array<{ name: string; type: string; group?: string; default?: string }>;
}

function parseRectCenter(rectStr: string | undefined, idx: number): { x: number; y: number } {
  if (rectStr) {
    const nums = rectStr.match(/-?\d+/g)?.map(Number);
    if (nums && nums.length >= 2) {
      return {
        x: Math.max(40, Math.min(720, Math.round(nums[0] * 0.65))),
        y: Math.max(36, Math.min(440, Math.round(nums[1] * 0.65))),
      };
    }
  }
  const col = idx % 3;
  const row = Math.floor(idx / 3);
  return { x: 64 + col * 230, y: 48 + row * 108 };
}

export function ProjectsWorkbench({
  bootstrap,
  selectedProject,
  onSelectProject,
  repos,
  onRequestPreview,
  onNotify,
  onOpenScript,
}: {
  bootstrap: BootstrapData | null;
  selectedProject: string;
  onSelectProject: (name: string) => void;
  repos: HubRepoItem[];
  onRequestPreview: (title: string, subtitle: string, endpoint: string, body: Record<string, unknown>, onDone?: () => void) => void;
  onNotify: (msg: string, tone?: "ok" | "error") => void;
  onOpenScript: (scriptName: string, projectName: string) => void;
}) {
  const [projects, setProjects] = useState<LocalProjectSummary[]>([]);
  // Cache project topologies in memory so switching never flashes a blank loading screen
  const topoCacheRef = useRef<Record<string, TopologyData>>({});
  const [topology, setTopology] = useState<TopologyData | null>(null);
  const [selectedNode, setSelectedNode] = useState<string>("");
  const [compDetail, setCompDetail] = useState<CompDetailData | null>(null);

  const [centerMode, setCenterMode] = useState<"topology" | "collage" | "publish">("topology");
  const [collagePath, setCollagePath] = useState<string | null>(null);
  const [diagnosing, setDiagnosing] = useState(false);

  // Editable property quick editor
  const [editAttrName, setEditAttrName] = useState("");
  const [editAttrVal, setEditAttrVal] = useState("");

  // Publish form
  const [pubRepo, setPubRepo] = useState("");
  const [createMode, setCreateMode] = useState<"auto" | "existing">("auto");
  const [targetPlatform, setTargetPlatform] = useState("windows-x64");
  const [targetLabel, setTargetLabel] = useState("line=line-17");

  const loadProjects = async () => {
    const res = await bridgeApi.get<{ projects: LocalProjectSummary[] }>("/api/projects");
    if (res.ok) {
      const list = res.data.projects || [];
      setProjects(list);
      if (!selectedProject && list.length > 0) onSelectProject(list[0].name);
    }
  };

  const loadTopology = async (name: string) => {
    if (!name) return;
    if (topoCacheRef.current[name]) {
      setTopology(topoCacheRef.current[name]);
    }
    const res = await bridgeApi.get<TopologyData>(`/api/projects/topology?name=${encodeURIComponent(name)}`);
    if (res.ok) {
      topoCacheRef.current[name] = res.data;
      setTopology(res.data);
      const slug = name.toLowerCase().replace(/[^a-z0-9-]+/g, "-").replace(/^-|-$/g, "") || "vision-proj";
      setPubRepo(`${slug}-repo`);
      const comps = res.data.components || [];
      if (comps.length > 0) {
        const first = comps.find((c) => c.name !== "组件管理器") || comps[0];
        setSelectedNode(first.name);
      } else {
        setSelectedNode("");
      }
    }
  };

  useEffect(() => {
    void loadProjects();
  }, [bootstrap?.paths.project_dir]);

  useEffect(() => {
    if (selectedProject) {
      setCollagePath(null);
      void loadTopology(selectedProject);
    }
  }, [selectedProject]);

  useEffect(() => {
    if (!selectedProject || !selectedNode) {
      setCompDetail(null);
      return;
    }
    let active = true;
    void bridgeApi
      .get<CompDetailData>(
        `/api/comp/info?project=${encodeURIComponent(selectedProject)}&comp=${encodeURIComponent(selectedNode)}`
      )
      .then((res) => {
        if (active && res.ok) setCompDetail(res.data);
      });
    return () => {
      active = false;
    };
  }, [selectedProject, selectedNode]);

  const positionedNodes = useMemo(() => {
    const comps = (topology?.components || []).filter((c) => c.name !== "组件管理器");
    return comps.map((c, idx) => ({
      ...c,
      pos: parseRectCenter(c.rect, idx),
    }));
  }, [topology]);

  const nodePosMap = useMemo(() => {
    const m: Record<string, { x: number; y: number }> = {};
    for (const n of positionedNodes) m[n.name] = n.pos;
    return m;
  }, [positionedNodes]);

  const handleDiagnose = async () => {
    if (!selectedProject) return;
    setDiagnosing(true);
    try {
      const res = await bridgeApi.post<{ diagnose: Record<string, unknown>; collage: { path?: string } | null }>(
        "/api/projects/diagnose",
        { project: selectedProject, live: false }
      );
      if (res.ok) {
        setCollagePath(res.data.collage?.path || null);
        if (res.data.collage?.path) setCenterMode("collage");
        onNotify(`已完成「${selectedProject}」全面体检`, "ok");
        void loadTopology(selectedProject);
      } else {
        onNotify(res.error || "诊断失败", "error");
      }
    } finally {
      setDiagnosing(false);
    }
  };

  const scriptProp = compDetail?.props.find((p) => p.name === "组件源代码文件" && p.value.trim().endsWith(".c"));
  const missingDeps = topology?.validate.missing_resources || [];

  return (
    <div className="h-full flex gap-4 overflow-hidden">
      {/* 1. 左栏：本地工程目录 */}
      <div className="w-[184px] shrink-0 flex flex-col border-r border-[#EFF0F4] pr-3 overflow-hidden">
        <div className="flex items-center justify-between pb-2.5">
          <span className="text-[12.5px] font-semibold text-[#111827]">工程目录 ({projects.length})</span>
          {bootstrap?.paths.project_dir ? (
            <button
              type="button"
              onClick={() => openLocalFolder(bootstrap.paths.project_dir)}
              className="text-[11.5px] text-[#6B7280] hover:text-[#111827] cursor-pointer"
            >
              打开
            </button>
          ) : null}
        </div>
        <div className="flex-1 overflow-y-auto space-y-0.5">
          {projects.length === 0 ? (
            <div className="py-10 text-center text-[12px] text-[#9CA3AF]">
              <FolderOpen size={20} className="mx-auto mb-1.5" />
              暂无工程文件
            </div>
          ) : (
            projects.map((p) => {
              const active = p.name === selectedProject;
              return (
                <button
                  key={p.name}
                  type="button"
                  onClick={() => onSelectProject(p.name)}
                  className={`w-full text-left px-2.5 py-2 rounded-[8px] transition-colors cursor-pointer flex items-center justify-between gap-2 ${
                    active ? "bg-[#EEF4FF] text-[#1E3A8A] font-medium" : "text-[#374151] hover:bg-[#F5F6F8]"
                  }`}
                >
                  <span className="text-[12.5px] truncate">{p.name}</span>
                  {p.verify_ok ? (
                    <CheckCircle size={13} weight="fill" className="text-[#10B981] shrink-0" />
                  ) : (
                    <WarningCircle size={13} weight="fill" className="text-[#F59E0B] shrink-0" />
                  )}
                </button>
              );
            })
          )}
        </div>
      </div>

      {/* 2. 中栏：视觉拓扑画布 / 图像拼图视窗 / 发布页 */}
      <div className="flex-1 flex flex-col min-w-0 overflow-hidden">
        {/* 头部操作条 */}
        <div className="flex flex-wrap items-center justify-between gap-2.5 pb-3 border-b border-[#EFF0F4] shrink-0">
          <div className="flex items-center gap-2.5 min-w-0">
            <h1 className="text-[16.5px] font-semibold text-[#111827] truncate">{selectedProject || "未选择工程"}</h1>
            {topology ? (
              <StatusPill
                status={topology.validate.ok ? "ok" : topology.validate.structure_ok ? "warn" : "error"}
                label={topology.validate.ok ? "就绪" : topology.validate.structure_ok ? "缺扩展库" : "结构异常"}
              />
            ) : null}
          </div>

          <div className="flex items-center gap-2 shrink-0">
            <SegmentedPill
              layoutId="canvas-center-mode"
              value={centerMode}
              onChange={setCenterMode}
              options={[
                { value: "topology", label: "流程拓扑" },
                { value: "collage", label: "图像视窗" },
                { value: "publish", label: "打包发布" },
              ]}
            />
            <CapsuleButton variant="secondary" onClick={() => void handleDiagnose()} disabled={!selectedProject || diagnosing}>
              <FirstAidKit size={14} />
              {diagnosing ? "体检中..." : "体检与拼图"}
            </CapsuleButton>
          </div>
        </div>

        {/* 缺依赖提示条 */}
        {missingDeps.length > 0 ? (
          <div className="mt-3 px-3.5 py-2 rounded-[10px] bg-[#FFFBEB] border border-[#FEF3C7] flex items-center justify-between gap-3 shrink-0">
            <span className="text-[12px] text-[#92400E] truncate">缺失依赖库：{missingDeps.join("、")}</span>
            <CapsuleButton
              variant="secondary"
              onClick={() =>
                onRequestPreview(
                  `同步缺失插件：${selectedProject}`,
                  "将从平台公共依赖库按 SHA-256 校验并下载缺失 DLL 文件",
                  "/api/hub/deps-sync",
                  { project: selectedProject },
                  () => {
                    void loadTopology(selectedProject);
                    onNotify("插件依赖同步完成", "ok");
                  }
                )
              }
            >
              同步插件
            </CapsuleButton>
          </div>
        ) : null}

        {/* 画布正文 */}
        <div className="flex-1 mt-3 min-h-0 overflow-hidden">
          {centerMode === "topology" ? (
            <div className="h-full rounded-[12px] border border-[#E7E9EE] bg-[#FAFBFD] relative overflow-auto">
              {positionedNodes.length === 0 ? (
                <div className="h-full flex flex-col items-center justify-center text-[#9CA3AF] text-[13px]">
                  <Graph size={28} className="mb-2 opacity-60" />
                  <span>当前工程暂无可视化业务组件节点（仅含系统组件管理器）</span>
                </div>
              ) : (
                <svg width="920" height="540" className="block">
                  <defs>
                    <pattern id="vcli-grid" width="24" height="24" patternUnits="userSpaceOnUse">
                      <circle cx="1.5" cy="1.5" r="1" fill="#D9DCE3" />
                    </pattern>
                    <marker id="vcli-arrow" markerWidth="8" markerHeight="6" refX="7" refY="3" orient="auto">
                      <path d="M0,0 L8,3 L0,6 Z" fill="#64748B" />
                    </marker>
                  </defs>
                  <rect width="920" height="540" fill="url(#vcli-grid)" />

                  {/* 正交槽位连线 */}
                  {(topology?.routes || []).map((r, i) => {
                    const srcName = r.from.split(":")[0];
                    const dstName = r.to.split(":")[0];
                    const sPos = nodePosMap[srcName];
                    const dPos = nodePosMap[dstName];
                    if (!sPos || !dPos) return null;
                    const sx = sPos.x + 176;
                    const sy = sPos.y + 30;
                    const dx = dPos.x;
                    const dy = dPos.y + 30;
                    const mx = Math.round((sx + dx) / 2);
                    const highlighted = selectedNode === srcName || selectedNode === dstName;
                    return (
                      <path
                        key={`${r.from}-${r.to}-${i}`}
                        d={`M ${sx} ${sy} L ${mx} ${sy} L ${mx} ${dy} L ${dx} ${dy}`}
                        fill="none"
                        stroke={highlighted ? "#2563EB" : "#94A3B8"}
                        strokeWidth={highlighted ? 2 : 1.5}
                        markerEnd="url(#vcli-arrow)"
                      />
                    );
                  })}

                  {/* 组件节点卡片 */}
                  {positionedNodes.map((n) => {
                    const active = n.name === selectedNode;
                    return (
                      <g
                        key={n.name}
                        transform={`translate(${n.pos.x}, ${n.pos.y})`}
                        onClick={() => setSelectedNode(n.name)}
                        className="cursor-pointer"
                      >
                        <rect
                          width="176"
                          height="60"
                          rx="11"
                          fill={active ? "#EEF4FF" : "#FFFFFF"}
                          stroke={active ? "#3B82F6" : "#DCE0E8"}
                          strokeWidth={active ? 1.8 : 1.1}
                        />
                        <text x="14" y="25" fontSize="12.5" fontWeight="600" fill="#111827">
                          {n.name.length > 16 ? `${n.name.slice(0, 15)}…` : n.name}
                        </text>
                        <text x="14" y="44" fontSize="11" fill="#6B7280">
                          属性 {n.props_count ?? 0} · 槽位 {n.slots_count ?? 0}
                        </text>
                      </g>
                    );
                  })}
                </svg>
              )}
            </div>
          ) : null}

          {centerMode === "collage" ? (
            <div className="h-full rounded-[12px] border border-[#E7E9EE] bg-[#FAFBFD] p-5 flex flex-col items-center justify-center overflow-auto">
              {collagePath ? (
                <img
                  src={mediaUrl(collagePath)}
                  alt="异常样本拼图"
                  className="max-h-full max-w-full rounded-[10px] object-contain shadow-sm"
                />
              ) : (
                <div className="text-center text-[#9CA3AF] space-y-2">
                  <ImageIcon size={32} className="mx-auto opacity-60" />
                  <div className="text-[13px]">
                    当前缓存区共有 {topology?.buffer.total_records ?? 0} 帧样本（异常 {topology?.buffer.ng_count ?? 0} 帧）
                  </div>
                  <div className="text-[12px]">点击右上角「体检与拼图」可立即合成展示异常拼图</div>
                </div>
              )}
            </div>
          ) : null}

          {centerMode === "publish" ? (
            <div className="h-full overflow-y-auto pr-2">
              <div className="max-w-[560px] py-2">
                <SectionRow title="目标远程仓库" subtitle="填写仓库标识或选择已有视觉资产库" borderTop={false}>
                  <input
                    value={pubRepo}
                    onChange={(e) => setPubRepo(e.target.value)}
                    list="wb-hub-repos"
                    className="w-[210px] rounded-[8px] border border-[#D7DAE0] px-3 py-1.5 text-[12.5px] outline-none focus:border-[#3B82F6]"
                  />
                  <datalist id="wb-hub-repos">
                    {repos.map((r) => (
                      <option key={r.id} value={r.slug} />
                    ))}
                  </datalist>
                </SectionRow>
                <SectionRow title="仓库创建策略" subtitle="仓库不存在时是否自动在默认项目下新建">
                  <SegmentedPill
                    layoutId="wb-pub-create"
                    value={createMode}
                    onChange={setCreateMode}
                    options={[
                      { value: "auto", label: "不存在则新建" },
                      { value: "existing", label: "仅推已有" },
                    ]}
                  />
                </SectionRow>
                <SectionRow title="产线平台与标签" subtitle="指定允许执行该工程发布包的目标设备标签">
                  <input
                    value={targetPlatform}
                    onChange={(e) => setTargetPlatform(e.target.value)}
                    className="w-[108px] rounded-[8px] border border-[#D7DAE0] px-2.5 py-1.5 text-[12px] font-mono-code"
                  />
                  <input
                    value={targetLabel}
                    onChange={(e) => setTargetLabel(e.target.value)}
                    className="w-[116px] rounded-[8px] border border-[#D7DAE0] px-2.5 py-1.5 text-[12px] font-mono-code"
                  />
                </SectionRow>
                <div className="pt-4 flex justify-end">
                  <CapsuleButton
                    variant="primary"
                    disabled={!selectedProject || !pubRepo.trim()}
                    onClick={() =>
                      onRequestPreview(
                        `发布视觉工程：${selectedProject}`,
                        "将生成标准目录、依赖清单与知识页，确认后提交至仓库",
                        "/api/hub/publish",
                        {
                          project: selectedProject,
                          repo: pubRepo.trim(),
                          create_repo: createMode === "auto",
                          target_platform: targetPlatform.trim(),
                          target_labels: targetLabel.split(",").map((x) => x.trim()).filter(Boolean),
                        },
                        () => onNotify(`工程「${selectedProject}」已成功发布`, "ok")
                      )
                    }
                  >
                    <CloudArrowUp size={14} /> 发布至仓库
                  </CapsuleButton>
                </div>
              </div>
            </div>
          ) : null}
        </div>
      </div>

      {/* 3. 右栏：组件属性与关联脚本检查器 */}
      <div className="w-[272px] shrink-0 flex flex-col border-l border-[#EFF0F4] pl-3.5 overflow-hidden">
        <div className="pb-2.5 border-b border-[#EFF0F4] flex items-center justify-between">
          <div className="flex items-center gap-1.5 min-w-0">
            <Sliders size={15} className="text-[#2563EB] shrink-0" />
            <span className="text-[13px] font-semibold text-[#111827] truncate">
              {compDetail ? compDetail.component : "节点检查器"}
            </span>
          </div>
          {scriptProp ? (
            <button
              type="button"
              onClick={() => onOpenScript(scriptProp.value.trim(), selectedProject)}
              className="inline-flex items-center gap-1 text-[11.5px] font-medium text-[#2563EB] hover:underline cursor-pointer shrink-0"
            >
              <Code size={13} /> 打开脚本
            </button>
          ) : null}
        </div>

        <div className="flex-1 overflow-y-auto pt-3 space-y-4">
          {!compDetail ? (
            <div className="py-12 text-center text-[12px] text-[#9CA3AF]">
              <Cube size={22} className="mx-auto mb-1.5 opacity-60" />
              点击画布中的任意组件查看属性、连线与脚本
            </div>
          ) : (
            <>
              {/* 快速修改属性 */}
              <div className="space-y-2 pb-3 border-b border-[#F1F2F5]">
                <div className="text-[11.5px] font-medium text-[#6B7280]">修改静态属性（自动备份并重算校验）</div>
                <div className="flex items-center gap-1.5">
                  <input
                    value={editAttrName}
                    onChange={(e) => setEditAttrName(e.target.value)}
                    placeholder="属性名"
                    className="w-[105px] rounded-[7px] border border-[#D7DAE0] px-2 py-1 text-[12px] outline-none"
                  />
                  <input
                    value={editAttrVal}
                    onChange={(e) => setEditAttrVal(e.target.value)}
                    placeholder="新值"
                    className="flex-1 min-w-0 rounded-[7px] border border-[#D7DAE0] px-2 py-1 text-[12px] outline-none"
                  />
                </div>
                <CapsuleButton
                  variant="secondary"
                  className="w-full"
                  disabled={!editAttrName.trim()}
                  onClick={() =>
                    onRequestPreview(
                      `修改组件属性：${compDetail.component}`,
                      `将设置 ${editAttrName}=${editAttrVal}，自动检查宿主占用并备份 XML`,
                      "/api/comp/set",
                      {
                        project: selectedProject,
                        pairs: [`${compDetail.component}.${editAttrName.trim()}=${editAttrVal}`],
                      },
                      () => {
                        setEditAttrName("");
                        setEditAttrVal("");
                        void loadTopology(selectedProject);
                        onNotify("组件属性已写入并完成校验", "ok");
                      }
                    )
                  }
                >
                  应用属性变更
                </CapsuleButton>
              </div>

              {/* 属性键值列表 */}
              <div>
                <div className="text-[11.5px] font-medium text-[#6B7280] mb-1.5">当前属性 ({compDetail.props.length})</div>
                <div className="divide-y divide-[#F5F6F8]">
                  {compDetail.props.slice(0, 24).map((p) => (
                    <button
                      key={p.name}
                      type="button"
                      onClick={() => {
                        setEditAttrName(p.name);
                        setEditAttrVal(p.value);
                      }}
                      className="w-full text-left py-1.5 flex items-center justify-between gap-2 text-[12px] hover:bg-[#FAFBFD] cursor-pointer"
                    >
                      <span className="text-[#4B5563] truncate">{p.name}</span>
                      <span className="font-mono-code text-[#111827] truncate max-w-[130px]">{p.value || "-"}</span>
                    </button>
                  ))}
                </div>
              </div>

              {/* 脚本注册参数 */}
              {(compDetail.script_attributes || []).length > 0 ? (
                <div className="pt-2 border-t border-[#F1F2F5]">
                  <div className="text-[11.5px] font-medium text-[#6B7280] mb-1.5">
                    C 脚本导出参数 ({compDetail.script_attributes?.length})
                  </div>
                  <div className="divide-y divide-[#F5F6F8]">
                    {compDetail.script_attributes?.map((sa) => (
                      <div key={sa.name} className="py-1.5 flex items-center justify-between gap-2 text-[12px]">
                        <span className="text-[#1D4ED8] truncate">{sa.name}</span>
                        <span className="font-mono-code text-[11px] text-[#6B7280]">
                          {sa.type} · 默认 {sa.default || "-"}
                        </span>
                      </div>
                    ))}
                  </div>
                </div>
              ) : null}
            </>
          )}
        </div>
      </div>
    </div>
  );
}
