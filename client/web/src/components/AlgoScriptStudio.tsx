import { useEffect, useState } from "react";
import { BookOpenText, Code, Cube, MagnifyingGlass, Play } from "@phosphor-icons/react";
import { bridgeApi } from "../api";
import { CapsuleButton, SegmentedPill, StatusPill } from "./Primitives";

interface ScriptRow {
  name: string;
  project?: string;
  scope: string;
  encoding: string;
  lines: number;
}

interface AlgoRow {
  name: string;
  category: string;
  status: string;
  library_dlls?: string[];
}

export function AlgoScriptStudio({
  externalScript,
  onNotify,
}: {
  externalScript: { script: string; project: string } | null;
  onNotify: (msg: string, tone?: "ok" | "error") => void;
}) {
  const [subTab, setSubTab] = useState<"scripts" | "catalog" | "docs">("scripts");

  // C 脚本工作区
  const [scripts, setScripts] = useState<ScriptRow[]>([]);
  const [activeScript, setActiveScript] = useState<ScriptRow | null>(null);
  const [scriptText, setScriptText] = useState("");
  const [testOutput, setTestOutput] = useState<{ ok: boolean; text: string } | null>(null);
  const [testing, setTesting] = useState(false);

  // 算法目录
  const [algoSearch, setAlgoSearch] = useState("");
  const [algos, setAlgos] = useState<AlgoRow[]>([]);
  const [algoDetail, setAlgoDetail] = useState<{
    name?: string;
    category?: string;
    library_dlls?: string[];
    sample_props?: Array<{ name: string; default: string }>;
    sample_links?: Record<string, string>;
  } | null>(null);

  // 离线手册
  const [docQuery, setDocQuery] = useState("图像检测");
  const [docMatches, setDocMatches] = useState<Array<{ source: string; title: string; ref: string }>>([]);
  const [docBody, setDocBody] = useState("");

  useEffect(() => {
    void bridgeApi.get<{ scripts?: ScriptRow[] }>("/api/scripts/list").then((res) => {
      if (res.ok) {
        const list = res.data.scripts || [];
        setScripts(list);
        if (!activeScript && list.length > 0) void openScript(list[0]);
      }
    });
    void loadAlgos("");
  }, []);

  useEffect(() => {
    if (externalScript) {
      setSubTab("scripts");
      void openScript({
        name: externalScript.script,
        project: externalScript.project,
        scope: "project",
        encoding: "gbk",
        lines: 0,
      });
    }
  }, [externalScript]);

  const openScript = async (row: ScriptRow) => {
    setActiveScript(row);
    setTestOutput(null);
    const pParam = row.project ? `&project=${encodeURIComponent(row.project)}` : "";
    const res = await bridgeApi.get<{ content?: string; text?: string }>(
      `/api/scripts/read?script=${encodeURIComponent(row.name)}${pParam}`
    );
    if (res.ok) {
      setScriptText(String(res.data.content || res.text || ""));
    }
  };

  const runScriptTest = async () => {
    if (!activeScript) return;
    setTesting(true);
    try {
      const res = await bridgeApi.post<Record<string, unknown>>("/api/scripts/test", {
        script: activeScript.name,
        project: activeScript.project || undefined,
      });
      setTestOutput({
        ok: res.ok,
        text: res.text || res.error || JSON.stringify(res.data, null, 2),
      });
      onNotify(res.ok ? `脚本 ${activeScript.name} 编译与仿真通过` : res.error || "脚本检查未通过", res.ok ? "ok" : "error");
    } finally {
      setTesting(false);
    }
  };

  const loadAlgos = async (kw: string) => {
    const q = kw.trim() ? `?search=${encodeURIComponent(kw.trim())}` : "";
    const res = await bridgeApi.get<{ algorithms?: AlgoRow[] }>(`/api/catalog/list${q}`);
    if (res.ok) setAlgos(res.data.algorithms || []);
  };

  const inspectAlgo = async (name: string) => {
    const res = await bridgeApi.get<typeof algoDetail>(`/api/catalog/algo?name=${encodeURIComponent(name)}`);
    if (res.ok) setAlgoDetail(res.data);
  };

  const searchDocs = async (e?: React.FormEvent) => {
    e?.preventDefault();
    if (!docQuery.trim()) return;
    const res = await bridgeApi.get<{ matches?: Array<{ source: string; title: string; ref: string }> }>(
      `/api/doc/search?q=${encodeURIComponent(docQuery.trim())}`
    );
    if (res.ok) {
      const list = res.data.matches || [];
      setDocMatches(list);
      if (list.length > 0) void openDoc(list[0].title);
    }
  };

  const openDoc = async (title: string) => {
    const res = await bridgeApi.get<{ content?: string }>(`/api/doc/show?target=${encodeURIComponent(title)}`);
    if (res.ok) setDocBody(String(res.data.content || res.text || ""));
  };

  return (
    <div className="h-full flex flex-col gap-4 overflow-hidden">
      <div className="flex items-center justify-between pb-2.5 border-b border-[#EFF0F4] shrink-0">
        <SegmentedPill
          layoutId="algo-script-subtab"
          value={subTab}
          onChange={setSubTab}
          options={[
            { value: "scripts", label: "C 脚本仿真" },
            { value: "catalog", label: "组件与算法目录" },
            { value: "docs", label: "离线手册" },
          ]}
        />
        <span className="text-[12px] text-[#6B7280]">
          {subTab === "scripts" && `共扫描到 ${scripts.length} 个脚本文件 · 使用 MVPScriptTest 离线编译验证`}
          {subTab === "catalog" && `内置与扩展算子目录 · 当前显示 ${algos.length} 项`}
          {subTab === "docs" && "直接检索本地算子说明书与属性说明"}
        </span>
      </div>

      {subTab === "scripts" ? (
        <div className="flex-1 flex gap-5 min-h-0 overflow-hidden">
          <div className="w-[230px] shrink-0 border-r border-[#EFF0F4] pr-3 overflow-y-auto space-y-1">
            {scripts.length === 0 ? (
              <div className="py-10 text-center text-[12px] text-[#9CA3AF]">未发现 `.c` 脚本文件</div>
            ) : (
              scripts.map((s) => {
                const active = activeScript?.name === s.name && activeScript?.project === s.project;
                return (
                  <button
                    key={`${s.project || "com"}-${s.name}`}
                    type="button"
                    onClick={() => void openScript(s)}
                    className={`w-full text-left px-2.5 py-2 rounded-[8px] cursor-pointer transition-colors ${
                      active ? "bg-[#EEF4FF] text-[#1E3A8A] font-medium" : "text-[#374151] hover:bg-[#F5F6F8]"
                    }`}
                  >
                    <div className="text-[12.5px] truncate flex items-center gap-1.5">
                      <Code size={14} className="shrink-0" />
                      <span className="truncate">{s.name}</span>
                    </div>
                    <div className="text-[11px] text-[#6B7280] pl-5 truncate">
                      {s.project || "公共库"} · {s.lines} 行
                    </div>
                  </button>
                );
              })
            )}
          </div>

          <div className="flex-1 flex flex-col min-w-0 overflow-hidden gap-3">
            <div className="flex items-center justify-between shrink-0">
              <div className="flex items-center gap-2 min-w-0">
                <span className="text-[14px] font-semibold text-[#111827] truncate">
                  {activeScript ? `${activeScript.project || "Com_dll"} / ${activeScript.name}` : "选择脚本"}
                </span>
                {activeScript ? <StatusPill status="neutral" label={activeScript.encoding.toUpperCase()} /> : null}
              </div>
              <CapsuleButton variant="primary" disabled={!activeScript || testing} onClick={() => void runScriptTest()}>
                <Play size={13} weight="fill" /> {testing ? "编译仿真中..." : "离线编译与仿真"}
              </CapsuleButton>
            </div>

            <div className="flex-1 min-h-0 flex flex-col gap-3 overflow-hidden">
              <pre className="flex-1 overflow-auto rounded-[12px] border border-[#E7E9EE] bg-[#FAFBFD] p-4 font-mono-code text-[12px] leading-relaxed text-[#1F2937] selectable-text">
                {scriptText || "从左侧选择 .c 脚本查看源码。"}
              </pre>
              {testOutput ? (
                <div className="h-[170px] shrink-0 overflow-auto rounded-[12px] border border-[#E7E9EE] bg-white p-3.5">
                  <div className="flex items-center gap-2 mb-1.5">
                    <StatusPill status={testOutput.ok ? "ok" : "error"} label={testOutput.ok ? "编译仿真通过" : "存在异常"} />
                    <span className="text-[12px] font-medium text-[#111827]">MVPScriptTest 输出</span>
                  </div>
                  <pre className="font-mono-code text-[11.5px] leading-relaxed text-[#374151] whitespace-pre-wrap selectable-text">
                    {testOutput.text}
                  </pre>
                </div>
              ) : null}
            </div>
          </div>
        </div>
      ) : null}

      {subTab === "catalog" ? (
        <div className="flex-1 flex gap-5 min-h-0 overflow-hidden">
          <div className="w-[300px] shrink-0 flex flex-col border-r border-[#EFF0F4] pr-4 overflow-hidden gap-3">
            <div className="flex items-center gap-2 rounded-full border border-[#D7DAE0] bg-[#FAFBFD] px-3 py-1.5">
              <MagnifyingGlass size={14} className="text-[#6B7280]" />
              <input
                value={algoSearch}
                onChange={(e) => {
                  setAlgoSearch(e.target.value);
                  void loadAlgos(e.target.value);
                }}
                placeholder="筛选算子名称或类别..."
                className="flex-1 bg-transparent text-[12.5px] outline-none"
              />
            </div>
            <div className="flex-1 overflow-y-auto space-y-1">
              {algos.map((a) => (
                <button
                  key={a.name}
                  type="button"
                  onClick={() => void inspectAlgo(a.name)}
                  className={`w-full text-left px-3 py-2 rounded-[8px] cursor-pointer flex items-center justify-between gap-2 ${
                    algoDetail?.name === a.name ? "bg-[#EEF4FF] text-[#1E3A8A] font-medium" : "hover:bg-[#F5F6F8] text-[#374151]"
                  }`}
                >
                  <span className="text-[12.5px] truncate">{a.name}</span>
                  <span className="text-[11px] text-[#9CA3AF] shrink-0">{a.category}</span>
                </button>
              ))}
            </div>
          </div>

          <div className="flex-1 overflow-y-auto pr-2">
            {!algoDetail ? (
              <div className="py-16 text-center text-[13px] text-[#9CA3AF]">
                <Cube size={24} className="mx-auto mb-2 opacity-60" />
                点击左侧算子查看默认属性结构与联动参数
              </div>
            ) : (
              <div className="max-w-[660px] space-y-4">
                <div>
                  <h2 className="text-[18px] font-semibold text-[#111827]">{algoDetail.name}</h2>
                  <p className="text-[12.5px] text-[#6B7280] mt-0.5">
                    类别：{algoDetail.category} · 依赖库：{(algoDetail.library_dlls || []).join("、") || "内置"}
                  </p>
                </div>
                <div className="border-t border-[#F1F2F5] divide-y divide-[#F5F6F8]">
                  {(algoDetail.sample_props || []).map((p) => (
                    <div key={p.name} className="py-2 flex items-center justify-between gap-4 text-[12.5px]">
                      <span className="text-[#374151]">{p.name}</span>
                      <span className="font-mono-code text-[#6B7280] truncate max-w-[260px]">{p.default || "-"}</span>
                    </div>
                  ))}
                </div>
              </div>
            )}
          </div>
        </div>
      ) : null}

      {subTab === "docs" ? (
        <div className="flex-1 flex flex-col gap-3 min-h-0 overflow-hidden">
          <form onSubmit={(e) => void searchDocs(e)} className="flex items-center gap-2 shrink-0">
            <div className="flex-1 flex items-center gap-2 rounded-full border border-[#D7DAE0] bg-[#FAFBFD] px-3.5 py-1.5">
              <MagnifyingGlass size={15} className="text-[#6B7280]" />
              <input
                value={docQuery}
                onChange={(e) => setDocQuery(e.target.value)}
                placeholder="搜索算子帮助说明（例如 轮廓匹配、二值化、标定）..."
                className="flex-1 bg-transparent text-[13px] outline-none"
              />
            </div>
            <CapsuleButton type="submit" variant="primary">
              查找手册
            </CapsuleButton>
          </form>

          <div className="flex-1 flex gap-5 min-h-0 overflow-hidden">
            <div className="w-[240px] shrink-0 border-r border-[#EFF0F4] pr-3 overflow-y-auto space-y-1">
              {docMatches.map((m) => (
                <button
                  key={`${m.source}-${m.ref}`}
                  type="button"
                  onClick={() => void openDoc(m.title)}
                  className="w-full text-left px-2.5 py-2 rounded-[8px] hover:bg-[#F5F6F8] cursor-pointer"
                >
                  <div className="text-[12.5px] font-medium text-[#111827] truncate">{m.title}</div>
                  <div className="text-[11px] text-[#9CA3AF] truncate">{m.source}</div>
                </button>
              ))}
            </div>
            <div className="flex-1 overflow-y-auto pr-2">
              {docBody ? (
                <pre className="whitespace-pre-wrap text-[13px] leading-relaxed text-[#1F2937] font-sans selectable-text max-w-[740px]">
                  {docBody}
                </pre>
              ) : (
                <div className="py-14 text-center text-[13px] text-[#9CA3AF]">
                  <BookOpenText size={26} className="mx-auto mb-2 opacity-60" />
                  输入关键词搜索本地帮助手册内容
                </div>
              )}
            </div>
          </div>
        </div>
      ) : null}
    </div>
  );
}
