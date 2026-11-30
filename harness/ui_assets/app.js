(() => {
  const state = {
    agent: "pi",
    agentsMeta: {},
    pipelineStages: [],
    promptCatalog: [],
    prompts: {},
    activeLocId: null,
    selectedProject: null,
    selectedRunId: null,
    locations: [],
    collapsedLocs: new Set(),
    algos: [],
    libraries: [],
    algoCategory: "",
    sse: null,
    autoApprove: false,
    projectAbortCtrl: null,
    projectLoadSeq: 0,
    stageMode: "chat",
    currentProjData: null,
    canvasScale: 1,
    canvasTx: 16,
    canvasTy: 16,
    canvasSelectedNode: null,
    canvasSelectedToolIdx: 0,
    canvasLiveStatus: {},
    snapPayload: null,
    rawIdx: 0,
    procIdx: 0,
    activeRoiTool: null,
    roiEdits: {},
    lastBriefMarkdown: "",
    lastHotReload: null,
  };

  const $ = (id) => document.getElementById(id);

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  async function api(url, opts = {}) {
    const res = await fetch(url, {
      headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
      ...opts,
    });
    const data = await res.json();
    if (!res.ok && data.error) throw new Error(data.error);
    return data;
  }

  let toastTimer = null;
  function showToast(msg, isError = false) {
    const bar = $("toast-bar");
    if (!bar) return;
    bar.textContent = msg;
    bar.className = `toast ${isError ? "err" : ""}`;
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(() => bar.classList.add("hidden"), 4000);
  }

  const STATUS_LABELS = {
    running: "运行中",
    pending_human_review: "待人工复核",
    approved: "已批准固化",
    blocked: "已拦截",
    error: "出错",
    healthy: "健康",
    static_structure: "静态结构异常",
    host_or_webapi_unreachable: "宿主未启动或 WebApi 不可达",
    live_attr_missing: "在线属性缺失",
    capture: "采集环节异常",
    process: "算法/定位异常",
    aggregate: "综合汇总异常",
    output: "通讯/输出异常",
  };

  const CAT_LABELS = {
    locate: "定位",
    measure: "测量",
    inspect: "检测识别",
    preprocess: "预处理",
    flow: "相机/通讯",
    script: "脚本/AI",
  };

  function statusLabel(s) {
    return STATUS_LABELS[s] || s || "-";
  }

  function dotClass(status) {
    if (status === "approved" || status === "ok" || status === "healthy") return "ok";
    if (status === "pending_human_review") return "warn";
    if (status === "blocked" || status === "error" || status === "capture" || status === "process" || status === "output") return "err";
    if (status === "running") return "run";
    return "";
  }

  function chipClass(status) {
    return dotClass(status);
  }

  function locQuery(locId = state.activeLocId) {
    return locId ? `loc_id=${encodeURIComponent(locId)}` : "";
  }

  function openRightPane(panelName) {
    $("right-pane").classList.remove("hidden");
    $("right-resizer").classList.remove("hidden");
    if (panelName) switchRightPanel(panelName);
  }

  function closeRightPane() {
    $("right-pane").classList.add("hidden");
    $("right-resizer").classList.add("hidden");
  }

  function switchRightPanel(panelName) {
    document.querySelectorAll("#right-menu .rtab").forEach((b) => {
      b.classList.toggle("active", b.dataset.panel === panelName);
    });
    document.querySelectorAll("#right-body .panel-view").forEach((p) => {
      p.classList.toggle("active", p.id === `panel-${panelName}`);
    });
  }

  /* 左右侧边栏拖拽（右侧上限随窗口放大到 78%） */
  function setupResizer(handleEl, targetEl, { side, minW, maxW, storageKey }) {
    const getMax = () => (typeof maxW === "function" ? maxW() : maxW);
    const saved = Number(localStorage.getItem(storageKey));
    if (saved >= minW && saved <= getMax()) {
      targetEl.style.width = `${saved}px`;
    }
    let dragging = false;
    handleEl.addEventListener("mousedown", (e) => {
      e.preventDefault();
      dragging = true;
      handleEl.classList.add("active");
      document.body.classList.add("resizing");
    });
    window.addEventListener("mousemove", (e) => {
      if (!dragging) return;
      const cap = getMax();
      const newW = side === "left"
        ? Math.min(cap, Math.max(minW, e.clientX))
        : Math.min(cap, Math.max(minW, window.innerWidth - e.clientX));
      targetEl.style.width = `${newW}px`;
    });
    window.addEventListener("mouseup", () => {
      if (!dragging) return;
      dragging = false;
      handleEl.classList.remove("active");
      document.body.classList.remove("resizing");
      const w = parseInt(targetEl.style.width, 10);
      if (!Number.isNaN(w)) localStorage.setItem(storageKey, String(w));
    });
  }

  /* 轻量安全 Markdown 渲染 */
  function renderMarkdown(md) {
    const lines = String(md || "").replace(/\r\n/g, "\n").split("\n");
    const out = [];
    let inCode = false;
    let codeBuf = [];
    let inList = false;
    let inTable = false;

    const inline = (s) =>
      esc(s)
        .replace(/`([^`]+)`/g, "<code>$1</code>")
        .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");

    const closeBlocks = () => {
      if (inList) { out.push("</ul>"); inList = false; }
      if (inTable) { out.push("</tbody></table>"); inTable = false; }
    };

    for (let i = 0; i < lines.length; i++) {
      const line = lines[i];
      if (line.trim().startsWith("```")) {
        closeBlocks();
        if (inCode) {
          out.push(`<pre><code>${esc(codeBuf.join("\n"))}</code></pre>`);
          inCode = false;
          codeBuf = [];
        } else {
          inCode = true;
        }
        continue;
      }
      if (inCode) { codeBuf.push(line); continue; }

      if (line.startsWith("# ")) { closeBlocks(); out.push(`<h1>${inline(line.slice(2))}</h1>`); continue; }
      if (line.startsWith("## ")) { closeBlocks(); out.push(`<h2>${inline(line.slice(3))}</h2>`); continue; }
      if (line.startsWith("### ")) { closeBlocks(); out.push(`<h3>${inline(line.slice(4))}</h3>`); continue; }

      if (line.trim().startsWith("|") && line.trim().endsWith("|")) {
        if (inList) { out.push("</ul>"); inList = false; }
        const cells = line.trim().slice(1, -1).split("|").map((c) => c.trim());
        if (cells.every((c) => /^[-:]+$/.test(c))) continue;
        if (!inTable) {
          out.push(`<table><thead><tr>${cells.map((c) => `<th>${inline(c)}</th>`).join("")}</tr></thead><tbody>`);
          inTable = true;
        } else {
          out.push(`<tr>${cells.map((c) => `<td>${inline(c)}</td>`).join("")}</tr>`);
        }
        continue;
      }

      if (line.trim().startsWith("- ")) {
        if (inTable) { out.push("</tbody></table>"); inTable = false; }
        if (!inList) { out.push("<ul>"); inList = true; }
        out.push(`<li>${inline(line.trim().slice(2))}</li>`);
        continue;
      }

      closeBlocks();
      if (line.trim()) out.push(`<p style="margin:4px 0;">${inline(line)}</p>`);
    }
    closeBlocks();
    if (inCode) out.push(`<pre><code>${esc(codeBuf.join("\n"))}</code></pre>`);
    return out.join("");
  }

  async function loadOverview() {
    const q = locQuery();
    const data = await api(`/api/overview${q ? "?" + q : ""}`);
    state.locations = data.locations || [];
    if (!state.activeLocId && data.active_loc_id) {
      state.activeLocId = data.active_loc_id;
    }

    updateActiveLocationHeader();
    renderLocationsTree();
    renderSettingsLocations();

    const activeLoc = state.locations.find((l) => l.loc_id === state.activeLocId) || state.locations[0];
    if (!state.selectedProject && activeLoc && activeLoc.projects && activeLoc.projects.length > 0) {
      await selectProject(activeLoc.projects[0].name, activeLoc.loc_id);
    }
  }

  function updateActiveLocationHeader() {
    const loc = state.locations.find((l) => l.loc_id === state.activeLocId) || state.locations[0];
    if (!loc) return;
    $("crumb-location").textContent = loc.name;
    $("crumb-location").title = `${loc.exe_path}\n工程目录: ${loc.project_dir}`;
    const host = loc.host || {};
    const pill = $("host-pill");
    pill.textContent = host.running ? `宿主运行中 (${(host.pids || []).join(",")})` : "宿主空闲";
    pill.className = `status-chip ${host.running ? "ok" : ""}`;
  }

  function renderLocationsTree() {
    const tree = $("locations-tree");
    if (!state.locations.length) {
      tree.innerHTML = `<div class="empty-note">未发现 MVPlatform 位置</div>`;
      return;
    }
    tree.innerHTML = state.locations.map((loc) => {
      const isCollapsed = state.collapsedLocs.has(loc.loc_id);
      const isLocActive = loc.loc_id === state.activeLocId;
      const hostDot = (loc.host && loc.host.running) ? "ok" : (loc.exe_exists ? "" : "err");
      const projs = loc.projects || [];
      const projRows = projs.length
        ? projs.map((p) => {
            const isProjActive = isLocActive && p.name === state.selectedProject;
            return `
              <button type="button" class="rail-item ${isProjActive ? "active" : ""}" data-loc="${esc(loc.loc_id)}" data-project="${esc(p.name)}">
                <span class="rail-item-name"><span class="dot ${p.valid ? "ok" : "err"}"></span> ${esc(p.name)}</span>
                <span class="mono muted">${p.components ?? "-"}</span>
              </button>`;
          }).join("")
        : `<div class="empty-note" style="padding:2px 8px;font-size:11.5px;">（该位置下暂无工程）</div>`;

      return `
        <div class="loc-group ${isCollapsed ? "collapsed" : ""}" data-loc-group="${esc(loc.loc_id)}">
          <button type="button" class="loc-head ${isLocActive ? "active" : ""}" data-loc-toggle="${esc(loc.loc_id)}" title="${esc(loc.exe_path)}&#10;工程目录: ${esc(loc.project_dir)}">
            <span class="loc-head-left">
              <span class="loc-chevron">▾</span>
              <span class="dot ${hostDot}"></span>
              <span class="rail-item-name">${esc(loc.name)}</span>
            </span>
            <span class="mono muted">${projs.length}</span>
          </button>
          <div class="loc-children">${projRows}</div>
        </div>`;
    }).join("");

    tree.querySelectorAll("[data-loc-toggle]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const lid = btn.dataset.locToggle;
        if (state.activeLocId !== lid) {
          await switchLocation(lid);
        } else {
          if (state.collapsedLocs.has(lid)) state.collapsedLocs.delete(lid);
          else state.collapsedLocs.add(lid);
          renderLocationsTree();
        }
      });
    });

    tree.querySelectorAll("[data-project]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        await selectProject(btn.dataset.project, btn.dataset.loc);
        openRightPane();
      });
    });
  }

  function renderSettingsLocations() {
    const box = $("settings-locations-list");
    if (!box) return;
    box.innerHTML = state.locations.map((loc) => `
      <div class="loc-card">
        <div style="min-width:0;flex:1;">
          <div style="display:flex;flex-wrap:wrap;align-items:center;gap:6px;">
            <strong style="word-break:break-all;">${esc(loc.name)}</strong>
            <span class="status-chip ${loc.exe_exists ? "ok" : "warn"}">
              ${loc.exe_exists ? "MVPlatform.exe 就绪" : "仅工程目录"}
            </span>
            <span class="mono muted" style="white-space:nowrap;">${(loc.projects || []).length} 个工程</span>
          </div>
          <div class="mono muted" style="font-size:11px;margin-top:4px;word-break:break-all;">程序: ${esc(loc.exe_path)}</div>
          <div class="mono muted" style="font-size:11px;word-break:break-all;">工程: ${esc(loc.project_dir)}</div>
        </div>
        <div style="display:flex;gap:6px;">
          <button type="button" class="btn-soft" data-use-loc="${esc(loc.loc_id)}">切换</button>
          ${loc.removable ? `<button type="button" class="btn-soft" data-del-loc="${esc(loc.loc_id)}">移除</button>` : ""}
        </div>
      </div>`).join("");

    box.querySelectorAll("[data-use-loc]").forEach((b) => {
      b.addEventListener("click", async () => {
        await switchLocation(b.dataset.useLoc);
        $("settings-modal").classList.add("hidden");
      });
    });
    box.querySelectorAll("[data-del-loc]").forEach((b) => {
      b.addEventListener("click", async () => {
        await api(`/api/locations/${encodeURIComponent(b.dataset.delLoc)}`, { method: "DELETE" });
        if (state.activeLocId === b.dataset.delLoc) state.activeLocId = null;
        await loadOverview();
        await loadAlgos();
      });
    });
  }

  async function switchLocation(locId) {
    state.activeLocId = locId;
    state.collapsedLocs.delete(locId);
    const loc = state.locations.find((l) => l.loc_id === locId);
    updateActiveLocationHeader();
    renderLocationsTree();
    await loadAlgos();
    if (loc && loc.projects && loc.projects.length > 0) {
      await selectProject(loc.projects[0].name, locId);
    } else {
      state.selectedProject = null;
      $("crumb-project").textContent = "（暂无工程）";
    }
  }

  async function loadAlgos() {
    const lib = $("algo-lib-filter").value;
    const params = new URLSearchParams({ all: "true" });
    if (state.activeLocId) params.set("loc_id", state.activeLocId);
    if (lib) params.set("lib", lib);
    const data = await api(`/api/algos?${params.toString()}`);
    state.algos = data.algorithms || [];
    state.libraries = data.libraries || [];
    renderLibraryDropdown(lib);
    renderAlgos($("right-search").value);
  }

  function renderLibraryDropdown(selectedLib) {
    const sel = $("algo-lib-filter");
    const libs = state.libraries || [];
    const totalComponents = libs.reduce((acc, l) => acc + (l.component_count || 0), 0);
    const opts = [`<option value="">全部组件库（共 ${libs.length} 个 DLL / ${totalComponents} 项）</option>`]
      .concat(
        libs.map((l) => {
          const note = l.component_count > 0 ? `${l.component_count} 项` : "辅助/封装库";
          return `<option value="${esc(l.name)}">${esc(l.name)}.dll (${note})</option>`;
        })
      );
    sel.innerHTML = opts.join("");
    sel.value = selectedLib || "";
  }

  function renderAlgos(filterText = "") {
    const q = filterText.trim().toLowerCase();
    const items = state.algos.filter((a) => {
      if (state.algoCategory && a.category !== state.algoCategory) return false;
      if (!q) return true;
      return (
        a.name.toLowerCase().includes(q) ||
        (a.category || "").toLowerCase().includes(q) ||
        (a.library_dlls || []).some((d) => d.toLowerCase().includes(q))
      );
    });
    $("algos-count").textContent = String(items.length);
    $("algos-list").innerHTML = items.map((a) => {
      const dot = a.status === "ready" ? "ok" : a.status === "library-ui-ready" ? "warn" : "";
      const catText = CAT_LABELS[a.category] || a.category;
      const dllText = (a.library_dlls || [])[0] || "-";
      return `
        <button type="button" class="rail-item" data-algo="${esc(a.name)}">
          <span class="rail-item-name"><span class="dot ${dot}"></span> ${esc(a.name)}</span>
          <span class="mono muted" style="font-size:11px;">${esc(dllText)} · ${esc(catText)}</span>
        </button>`;
    }).join("") || `<div class="empty-note">当前过滤条件下无匹配组件（共 ${state.libraries.length} 个组件库）</div>`;

    $("algos-list").querySelectorAll("[data-algo]").forEach((btn) => {
      btn.addEventListener("click", () => openAlgoModal(btn.dataset.algo));
    });
  }

  async function openAlgoModal(algoName) {
    const q = locQuery();
    const data = await api(`/api/algos/${encodeURIComponent(algoName)}${q ? "?" + q : ""}`);
    $("algo-modal-title").textContent = `${data.name}（${CAT_LABELS[data.category] || data.category}）`;
    const ui = data.ui_schema || {};
    $("algo-modal-body").innerHTML = `
      <div class="card" style="margin-bottom:10px;">
        <div class="card-head-row">
          <h4>组件库归属与装配动作</h4>
          <button type="button" class="btn-dark" id="btn-insert-algo">+ 加入需求与方案</button>
        </div>
        <div class="mono">所属组件库 DLL: ${(data.library_dlls || []).join(", ") || "（未知）"}</div>
        <div class="mono muted" style="margin-top:4px;">现有工程模板: ${(data.templates || []).map((t) => `${t.project}:${t.instance}`).join(", ") || "暂无工程实例模板"}</div>
      </div>
      <div class="card" style="margin-bottom:10px;">
        <h4>原生 UI 定义（输入参数 ${(ui.inputs || []).length} / 链接 ${(ui.links || []).length}）</h4>
        <div class="mono">参数: ${(ui.inputs || []).join("、") || "（无）"}</div>
        <div class="mono" style="margin-top:4px;">链接: ${(ui.links || []).join("、") || "（无）"}</div>
        <div class="mono" style="margin-top:4px;">输出: ${(ui.outputs || []).join("、") || "（无）"}</div>
      </div>
      <div class="card">
        <h4>默认属性示例</h4>
        <pre class="brief-md">${esc(JSON.stringify(data.sample_props || [], null, 2))}</pre>
      </div>`;
    $("btn-insert-algo").addEventListener("click", () => {
      const dll = (data.library_dlls || [])[0] || "Com_dll";
      const keyInputs = (ui.inputs || []).slice(0, 6).join("、") || "默认参数";
      const snippet = `使用「${data.name}」（${dll}，关键参数: ${keyInputs}）`;
      const g = $("input-goal");
      g.value = g.value.trim() ? `${g.value.trim()}；${snippet}` : snippet;
      const pn = $("plan-text");
      if (pn) pn.value = pn.value.trim() ? `${pn.value.trim()}\n- [选型] ${snippet}` : `- [选型] ${snippet}`;
      $("algo-modal").classList.add("hidden");
      showToast(`已将 ${data.name} 加入需求与方案要点`);
    });
    $("algo-modal").classList.remove("hidden");
  }

  function switchStageMode(mode) {
    state.stageMode = mode || "chat";
    document.querySelectorAll("#stage-mode-switch .mode-pill").forEach((b) => {
      b.classList.toggle("active", b.dataset.stageMode === state.stageMode);
    });
    ["chat", "canvas", "image"].forEach((m) => {
      const el = $(`stage-${m}`);
      if (el) el.classList.toggle("hidden", m !== state.stageMode);
    });
    if (state.stageMode === "canvas" && state.currentProjData) {
      requestAnimationFrame(() => renderMvpCanvas(state.currentProjData, { fit: true }));
    } else if (state.stageMode === "image" && state.selectedProject) {
      loadGallery({ live: false });
    }
  }

  function populateImageSelectors(projData) {
    const srcSel = $("img-source-select");
    const stepSel = $("img-step-select");
    if (!srcSel || !stepSel) return;
    const sources = (projData && projData.image_sources) || [];
    const prevSrc = srcSel.value;
    if (!sources.length) {
      srcSel.innerHTML = `<option value="">（无图像源）</option>`;
      stepSel.innerHTML = `<option value="">（无步骤）</option>`;
      return;
    }
    srcSel.innerHTML = sources.map((s) => `<option value="${esc(s.id)}">${esc(s.label)}</option>`).join("");
    if (prevSrc && sources.some((s) => s.id === prevSrc)) {
      srcSel.value = prevSrc;
    } else {
      const firstDet = sources.find((s) => s.kind === "detector");
      srcSel.value = (firstDet || sources[0]).id;
    }
    syncStepSelect();
  }

  function syncStepSelect() {
    const srcSel = $("img-source-select");
    const stepSel = $("img-step-select");
    if (!srcSel || !stepSel) return;
    const sources = (state.currentProjData && state.currentProjData.image_sources) || [];
    const srcObj = sources.find((s) => s.id === srcSel.value) || sources[0];
    if (!srcObj || !(srcObj.steps || []).length) {
      stepSel.innerHTML = `<option value="">（无处理步骤）</option>`;
      return;
    }
    const prevStep = stepSel.value;
    stepSel.innerHTML = srcObj.steps.map((st) => `<option value="${esc(st.value)}">${esc(st.label)}</option>`).join("");
    if (prevStep && srcObj.steps.some((st) => st.value === prevStep)) {
      stepSel.value = prevStep;
    } else if (srcObj.current_output && srcObj.steps.some((st) => st.value === srcObj.current_output)) {
      stepSel.value = srcObj.current_output;
    }
  }

  async function selectProject(projName, locId = state.activeLocId) {
    if (locId && locId !== state.activeLocId) {
      state.activeLocId = locId;
      updateActiveLocationHeader();
      loadAlgos();
    }
    state.selectedProject = projName;
    $("crumb-project").textContent = projName;
    if (!state.selectedRunId) {
      $("crumb-title").textContent = "工程总览与工作台";
    }
    if (!$("input-project").value || $("input-project").dataset.autoFilled === "1") {
      $("input-project").value = `${projName}_v2`;
      $("input-project").dataset.autoFilled = "1";
      $("composer-target-tag").textContent = `目标: ${projName}_v2`;
    }
    renderLocationsTree();

    if (state.projectAbortCtrl) {
      try { state.projectAbortCtrl.abort(); } catch (_) {}
    }
    state.projectAbortCtrl = new AbortController();
    state.projectLoadSeq += 1;
    const mySeq = state.projectLoadSeq;
    state.canvasSelectedNode = null;
    state.canvasSelectedToolIdx = 0;
    state.canvasLiveStatus = {};
    state.roiEdits = {};
    state.activeRoiTool = null;

    try {
      const q = locQuery();
      const data = await api(`/api/projects/${encodeURIComponent(projName)}${q ? "?" + q : ""}`, {
        signal: state.projectAbortCtrl.signal,
      });
      if (state.projectLoadSeq !== mySeq) return;
      state.currentProjData = data;
      populateImageSelectors(data);
      renderMvpCanvas(data, { fit: true });
      renderRequirementsPanel(data);
      if (state.stageMode === "image") {
        loadGallery({ live: false });
      }
    } catch (err) {
      if (err && err.name === "AbortError") return;
      if (state.projectLoadSeq !== mySeq) return;
      const vp = $("mvp-canvas-viewport");
      if (vp) vp.innerHTML = `<div class="empty-note">${esc(err.message)}</div>`;
    }
  }

  function applyCanvasTransform() {
    const g = document.getElementById("mvp-canvas-world");
    if (g) g.setAttribute("transform", `translate(${state.canvasTx.toFixed(1)}, ${state.canvasTy.toFixed(1)}) scale(${state.canvasScale.toFixed(3)})`);
  }

  function fitCanvasBounds(nodes) {
    const vp = $("mvp-canvas-viewport");
    if (!vp || !nodes.length) return;
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
    for (const n of nodes) {
      minX = Math.min(minX, n.x);
      minY = Math.min(minY, n.y);
      maxX = Math.max(maxX, n.x + n.w);
      maxY = Math.max(maxY, n.y + n.h);
    }
    const vw = vp.clientWidth || 680;
    const vh = vp.clientHeight || 420;
    const bw = Math.max(160, maxX - minX + 64);
    const bh = Math.max(120, maxY - minY + 64);
    const scale = Math.min(1.35, Math.max(0.32, Math.min(vw / bw, vh / bh)));
    state.canvasScale = scale;
    state.canvasTx = (vw - (maxX - minX) * scale) / 2 - minX * scale;
    state.canvasTy = (vh - (maxY - minY) * scale) / 2 - minY * scale;
  }

  function renderCanvasInspector(node) {
    const box = $("canvas-inspector");
    if (!box) return;
    if (!node) {
      box.classList.add("hidden");
      box.innerHTML = "";
      return;
    }

    const routes = (state.currentProjData && state.currentProjData.routes) || [];
    const outRoutes = routes.filter((r) => String(r.source || "").startsWith(node.name + ":"));
    const inRoutes = [];
    for (const r of routes) {
      for (const t of r.targets || []) {
        if (String(t).startsWith(node.name + ":")) inRoutes.push(`${r.source} -> ${t}`);
      }
    }
    const routeBlock = (inRoutes.length || outRoutes.length)
      ? `<div class="muted" style="font-size:11.5px;margin-bottom:8px;">
           ${inRoutes.length ? `<div>输入路由：<code>${esc(inRoutes.join(" | "))}</code></div>` : ""}
           ${outRoutes.length ? `<div>输出路由：<code>${esc(outRoutes.map((r) => `${r.source} -> ${(r.targets || []).join(",")}`).join(" | "))}</code></div>` : ""}
         </div>`
      : "";

    const toolDetails = node.tool_details || [];
    let toolTabsHtml = "";
    let targetComp = node.name;
    let targetProps = Object.entries(node.props || {});

    if (toolDetails.length) {
      const idx = Math.max(0, Math.min(state.canvasSelectedToolIdx || 0, toolDetails.length - 1));
      state.canvasSelectedToolIdx = idx;
      const curTool = toolDetails[idx];
      toolTabsHtml = `
        <div class="tool-tabs-row">
          ${toolDetails.map((td, i) => `<button type="button" class="cat-pill ${i === idx ? "active" : ""}" data-canvas-tool-idx="${i}">${esc(td.name)}</button>`).join("")}
        </div>`;
      targetComp = curTool.name;
      targetProps = Object.entries(curTool.raw_props || curTool.params || {});
    }

    const propRows = targetProps.length
      ? `<div class="ro-props-grid">
          ${targetProps.slice(0, 18).map(([k, v]) => `
            <div class="ro-prop-row" title="${esc(k)}: ${esc(v)}">
              <span class="ro-prop-key">${esc(k)}</span>
              <span class="ro-prop-val">${esc(v)}</span>
            </div>`).join("")}
        </div>`
      : `<div class="empty-note">该节点为纯路由/转发组件，无业务可调参数。</div>`;

    box.innerHTML = `
      <div class="card-head-row">
        <h4>只读节点检视：${esc(node.name)}${toolDetails.length ? `（${toolDetails.length} 个算子工具）` : ""}</h4>
        <div style="display:flex;gap:6px;flex-wrap:wrap;">
          <button type="button" class="mini-btn" id="btn-ask-pi-node" title="预填调整需求并交给 Pi 执行">让 Pi 调整</button>
          ${node.is_detector ? `<button type="button" class="mini-btn" id="btn-jump-node-image">看该检测器图像</button>` : ""}
          <button type="button" class="mini-btn" id="btn-close-inspector">收起</button>
        </div>
      </div>
      ${routeBlock}
      ${toolTabsHtml}
      ${propRows}`;
    box.classList.remove("hidden");

    const askPiBtn = $("btn-ask-pi-node");
    if (askPiBtn) {
      askPiBtn.addEventListener("click", () => {
        const proj = state.selectedProject || "当前工程";
        const scope = toolDetails.length ? `节点 ${node.name} 的算子工具 ${targetComp}` : `节点 ${node.name}`;
        const goalInp = $("input-goal");
        if (goalInp) {
          goalInp.value = `请检查并调整工程 ${proj} 中${scope}的参数配置，然后重新验证结果。`;
        }
        switchStageMode("chat");
        if (goalInp) goalInp.focus();
        showToast(`已将 ${scope} 预填到对话输入框，可补充目标值后启动 Pi`);
      });
    }
    const jumpBtn = $("btn-jump-node-image");
    if (jumpBtn) {
      jumpBtn.addEventListener("click", () => {
        if ($("img-source-select")) {
          $("img-source-select").value = node.name;
          syncStepSelect();
        }
        switchStageMode("image");
      });
    }
    $("btn-close-inspector").addEventListener("click", () => {
      state.canvasSelectedNode = null;
      renderCanvasInspector(null);
      renderMvpCanvas(state.currentProjData, { fit: false });
    });
    box.querySelectorAll("[data-canvas-tool-idx]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.canvasSelectedToolIdx = Number(btn.dataset.canvasToolIdx || 0);
        renderCanvasInspector(node);
      });
    });
  }

  function renderMvpCanvas(projData, { fit = false } = {}) {
    const vp = $("mvp-canvas-viewport");
    const meta = $("canvas-meta");
    if (!vp || !projData) return;
    const rawNodes = projData.canvas_nodes || [];
    const wireLines = projData.wire_lines || [];
    const routes = projData.routes || [];
    if (!rawNodes.length) {
      vp.innerHTML = `<div class="empty-note">该工程画布暂无组件实例</div>`;
      if (meta) meta.textContent = `${projData.project} · 0 组件`;
      renderCanvasInspector(null);
      return;
    }

    // Mirror MVPlatform ComponentTrace.cpp: keep box clean with title + slot ports + compact badge (never overflow 10 tools)
    const layoutNodes = rawNodes.map((n, idx) => {
      const r = n.rect || { x: 40 + (idx % 4) * 200, y: 60 + Math.floor(idx / 4) * 150, w: 120, h: 90 };
      return { ...n, x: r.x, y: r.y, w: Math.max(88, r.w), h: Math.max(72, r.h) };
    });
    if (fit) fitCanvasBounds(layoutNodes);

    const posByName = Object.fromEntries(layoutNodes.map((n) => [n.name, n]));
    const slotColors = { "1": "#2563eb", "2": "#d97706", "3": "#059669", "6": "#7c3aed" };

    const wirePaths = [];
    const wiredPairs = new Set();
    for (const w of wireLines) {
      const color = slotColors[String(w.slot_type || "1")] || "#2563eb";
      const pts = w.points || [];
      const srcComp = String(w.source || "").split(":")[0];
      const dstComp = String(w.target || "").split(":")[0];
      wiredPairs.add(`${w.source}->${w.target}`);
      let dStr = "";
      if (pts.length >= 2) {
        dStr = pts.map(([px, py], i) => `${i === 0 ? "M" : "L"} ${px} ${py}`).join(" ");
      } else if (posByName[srcComp] && posByName[dstComp]) {
        const s = posByName[srcComp], d = posByName[dstComp];
        const x1 = s.x + s.w, y1 = s.y + s.h / 2, x2 = d.x, y2 = d.y + d.h / 2;
        const mx = (x1 + x2) / 2;
        dStr = `M ${x1} ${y1} L ${mx} ${y1} L ${mx} ${y2} L ${x2} ${y2}`;
      }
      if (dStr) {
        wirePaths.push(`<path d="${dStr}" stroke="${color}" stroke-width="2" fill="none" stroke-linejoin="round" marker-end="url(#mvp-arrow-${esc(w.slot_type || "1")})"><title>${esc(w.source)} -> ${esc(w.target)}</title></path>`);
      }
    }
    for (const r of routes) {
      for (const tgt of r.targets || []) {
        if (wiredPairs.has(`${r.source}->${tgt}`)) continue;
        const srcComp = String(r.source || "").split(":")[0];
        const dstComp = String(tgt || "").split(":")[0];
        const s = posByName[srcComp], d = posByName[dstComp];
        if (!s || !d) continue;
        const x1 = s.x + s.w, y1 = s.y + s.h / 2, x2 = d.x, y2 = d.y + d.h / 2;
        const mx = (x1 + x2) / 2;
        wirePaths.push(`<path d="M ${x1} ${y1} L ${mx} ${y1} L ${mx} ${y2} L ${x2} ${y2}" stroke="#2563eb" stroke-width="1.6" stroke-dasharray="4 3" fill="none" marker-end="url(#mvp-arrow-1)"><title>${esc(r.source)} -> ${esc(tgt)}</title></path>`);
      }
    }

    const clips = [];
    const nodeEls = layoutNodes.map((n, idx) => {
      const selected = state.canvasSelectedNode === n.name;
      const liveVal = state.canvasLiveStatus[n.name];
      const stroke = selected ? "var(--accent)" : (liveVal === false ? "var(--err)" : liveVal === true ? "var(--ok)" : "var(--border-strong)");
      const sw = selected ? 2.5 : 1.4;
      const clipId = `clip-node-${idx}`;
      clips.push(`<clipPath id="${clipId}"><rect x="${n.x + 6}" y="${n.y + 4}" width="${Math.max(30, n.w - 12)}" height="${Math.max(30, n.h - 8)}" rx="4"/></clipPath>`);

      // Left RecvSlot dots & Right SendSlot dots matching CComponentTrace::CaulcSlotRect
      const recvList = n.recv_slots || [];
      const sendList = n.send_slots || [];
      const slotDots = [
        ...recvList.map((sn, i) => {
          const sy = n.y + (n.h / (recvList.length + 1)) * (i + 1) - 4;
          return `<rect x="${n.x - 4}" y="${sy.toFixed(1)}" width="8" height="8" rx="1.5" fill="var(--bg-main)" stroke="var(--accent)" stroke-width="1.2"><title>接收槽: ${esc(sn)}</title></rect>`;
        }),
        ...sendList.map((sn, i) => {
          const sy = n.y + (n.h / (sendList.length + 1)) * (i + 1) - 4;
          return `<rect x="${n.x + n.w - 4}" y="${sy.toFixed(1)}" width="8" height="8" rx="1.5" fill="var(--accent-soft)" stroke="var(--accent)" stroke-width="1.2"><title>发送槽: ${esc(sn)}</title></rect>`;
        }),
      ].join("");

      const badgeText = n.tools.length
        ? `${n.tools.length} 个算子`
        : (n.is_camera ? "相机输入" : (n.is_detector ? "透传检测" : "组件"));
      const maxChars = Math.max(6, Math.floor((n.w - 12) / 9));
      const shortName = n.name.length > maxChars ? `${n.name.slice(0, maxChars - 1)}…` : n.name;

      return `
        <g class="mvp-node" data-node="${esc(n.name)}" style="cursor:pointer;">
          <title>${esc(n.name)}${n.tools.length ? " | 算子: " + n.tools.join(", ") : ""}</title>
          <rect x="${n.x}" y="${n.y}" width="${n.w}" height="${n.h}" rx="8" fill="var(--bg-main)" stroke="${stroke}" stroke-width="${sw}"/>
          <rect x="${n.x}" y="${n.y}" width="${n.w}" height="24" rx="8" fill="${n.is_detector ? "var(--accent-soft)" : "var(--bg-card)"}"/>
          <g clip-path="url(#${clipId})">
            <text x="${n.x + n.w / 2}" y="${n.y + 16}" text-anchor="middle" fill="var(--text)" font-size="10.5" font-weight="600">${esc(shortName)}</text>
            <rect x="${n.x + 10}" y="${n.y + Math.max(32, n.h / 2 - 4)}" width="${Math.max(36, n.w - 20)}" height="20" rx="10" fill="var(--bg-card)" stroke="var(--border)"/>
            <text x="${n.x + n.w / 2}" y="${n.y + Math.max(45, n.h / 2 + 9)}" text-anchor="middle" fill="var(--text-sec)" font-size="10">${esc(badgeText)}</text>
          </g>
          ${slotDots}
        </g>`;
    }).join("");

    const markers = Object.entries(slotColors).map(([st, col]) =>
      `<marker id="mvp-arrow-${st}" markerWidth="7" markerHeight="7" refX="6" refY="3.5" orient="auto"><path d="M 0 0 L 7 3.5 L 0 7 z" fill="${col}"/></marker>`
    ).join("");

    vp.innerHTML = `<svg id="mvp-canvas-svg"><defs>${markers}${clips.join("")}</defs><g id="mvp-canvas-world">${wirePaths.join("")}${nodeEls}</g></svg>`;
    applyCanvasTransform();
    if (meta) meta.textContent = `${projData.project} · ${layoutNodes.length} 组件 · ${wireLines.length || routes.length} 连线`;

    vp.querySelectorAll("[data-node]").forEach((el) => {
      el.addEventListener("click", (e) => {
        e.stopPropagation();
        const name = el.dataset.node;
        state.canvasSelectedNode = name;
        state.canvasSelectedToolIdx = 0;
        renderCanvasInspector(posByName[name] || null);
        renderMvpCanvas(state.currentProjData, { fit: false });
      });
    });
  }

  function setupCanvasPanZoom() {
    const vp = $("mvp-canvas-viewport");
    if (!vp) return;
    let panning = false, startX = 0, startY = 0, baseTx = 0, baseTy = 0;
    vp.addEventListener("mousedown", (e) => {
      if (e.target.closest("[data-node]")) return;
      panning = true;
      startX = e.clientX; startY = e.clientY;
      baseTx = state.canvasTx; baseTy = state.canvasTy;
    });
    window.addEventListener("mousemove", (e) => {
      if (!panning) return;
      state.canvasTx = baseTx + (e.clientX - startX);
      state.canvasTy = baseTy + (e.clientY - startY);
      applyCanvasTransform();
    });
    window.addEventListener("mouseup", () => { panning = false; });
    vp.addEventListener("wheel", (e) => {
      e.preventDefault();
      const factor = e.deltaY < 0 ? 1.12 : 0.89;
      const rect = vp.getBoundingClientRect();
      const mx = e.clientX - rect.left;
      const my = e.clientY - rect.top;
      const next = Math.min(2.4, Math.max(0.2, state.canvasScale * factor));
      const ratio = next / state.canvasScale;
      state.canvasTx = mx - (mx - state.canvasTx) * ratio;
      state.canvasTy = my - (my - state.canvasTy) * ratio;
      state.canvasScale = next;
      applyCanvasTransform();
    }, { passive: false });
  }

  function renderHotReloadBanner(hr) {
    state.lastHotReload = hr || null;
    const box = $("hot-reload-banner");
    const detail = $("hot-reload-detail");
    if (!box || !detail) return;
    if (!hr || (!hr.disk_changed && !(hr.unsaved_live_diffs || []).length)) {
      box.classList.add("hidden");
      detail.textContent = "";
      return;
    }
    const parts = [];
    if (hr.disk_changed && hr.disk_diff) {
      parts.push(`磁盘工程变更：${hr.disk_diff.summary}`);
    }
    if ((hr.unsaved_live_diffs || []).length) {
      parts.push(`运行态未保存差异：${hr.unsaved_live_diffs.map((x) => `${x.attribute} (${x.disk} -> ${x.live})`).join("; ")}`);
    }
    detail.textContent = parts.join(" | ");
    box.classList.remove("hidden");
  }

  function renderChangelog(items) {
    const el = $("changelog-list");
    if (!el) return;
    const list = items || [];
    if (!list.length) {
      el.innerHTML = `<div class="empty-note">暂无改动记录</div>`;
      return;
    }
    const srcLabel = { ai: "AI 规划", human: "人工修订", mvp_hot_reload: "MVP 热重载", deploy: "固化部署" };
    el.innerHTML = list.slice(0, 20).map((it) => `
      <div class="changelog-item src-${esc(it.source || "human")}">
        <div class="muted" style="font-size:11px;">${esc(it.ts || "")} · <strong>${esc(srcLabel[it.source] || it.source || "记录")}</strong></div>
        <div>${esc(it.summary || "")}</div>
      </div>`).join("");
  }

  function renderRequirementsPanel(projData) {
    const ws = projData.workspace || {};
    $("requirements-text").value = ws.requirements_text || "";
    $("plan-text").value = ws.plan_notes || "";
    if ($("req-system-prompt")) {
      $("req-system-prompt").value = ws.system_prompt || state.prompts.workspace_analyze || "";
    }
    const badge = $("req-confirm-badge");
    if (badge) {
      badge.textContent = ws.confirmed ? `已确认 (${ws.confirmed_at || ""})` : "待确认";
      badge.className = `status-chip ${ws.confirmed ? "ok" : "warn"}`;
    }
    renderChangelog(ws.changelog || []);
    renderHotReloadBanner(projData.hot_reload || null);
  }

  function _getScopedRois(rois) {
    const selSrc = $("img-source-select") ? $("img-source-select").value : "";
    const filtered = (rois || []).filter((r) => r.roi && (!selSrc || !selSrc.startsWith("图像检测器-") || r.detector === selSrc));
    return filtered.map((r) => state.roiEdits[r.tool] ? { ...r, roi: { ...state.roiEdits[r.tool] } } : r);
  }

  function renderRoiEditBar(rois) {
    const bar = $("roi-edit-bar");
    if (!bar) return;
    const showRoi = $("chk-show-roi") ? $("chk-show-roi").checked : true;
    const active = (rois || []).find((r) => r.tool === state.activeRoiTool) || (rois || [])[0];
    if (!showRoi || !active || !active.roi) {
      bar.classList.add("hidden");
      bar.innerHTML = "";
      return;
    }
    state.activeRoiTool = active.tool;
    const b = active.roi;
    const x2 = b.x + b.w, y2 = b.y + b.h;
    const valStr = `(${b.x},${b.y}),(${x2},${y2})`;
    bar.innerHTML = `
      <div>
        <strong>当前选中 ROI：</strong><code class="mono">${esc(active.tool)}</code>
        <span class="mono" style="margin-left:8px;">区域位置 = <strong>${esc(valStr)}</strong> (${b.w}×${b.h})</span>
      </div>
      <div style="display:flex;gap:6px;">
        <button type="button" class="btn-dark" id="btn-save-roi">保存 ROI 到工程</button>
      </div>`;
    bar.classList.remove("hidden");
    $("btn-save-roi").addEventListener("click", async () => {
      if (!state.selectedProject) return;
      const btn = $("btn-save-roi");
      btn.disabled = true;
      try {
        const out = await api(`/api/projects/${encodeURIComponent(state.selectedProject)}/prop`, {
          method: "POST",
          body: JSON.stringify({
            loc_id: state.activeLocId,
            component: active.tool,
            property: "区域位置",
            value: valStr,
          }),
        });
        delete state.roiEdits[active.tool];
        if (out.project_data) {
          state.currentProjData = out.project_data;
          if (state.snapPayload) state.snapPayload.tool_rois = out.project_data.tool_rois;
          renderRequirementsPanel(out.project_data);
        }
        showToast(`已保存 ${active.tool} 区域位置 = ${valStr}`);
      } catch (err) {
        showToast(`保存 ROI 失败：${err.message}`, true);
      } finally {
        btn.disabled = false;
      }
    });
  }

  function _buildDraggableRois(imgItem, rois) {
    const showRoi = $("chk-show-roi") ? $("chk-show-roi").checked : true;
    if (!showRoi || !rois || !rois.length) return "";
    const iw = Math.max(1, imgItem.width || 640);
    const ih = Math.max(1, imgItem.height || 480);
    return rois.filter((r) => r.roi).map((r) => {
      const b = r.roi;
      const isAct = r.tool === state.activeRoiTool;
      const leftPct = (b.x / iw) * 100;
      const topPct = (b.y / ih) * 100;
      const wPct = (b.w / iw) * 100;
      const hPct = (b.h / ih) * 100;
      return `
        <div class="roi-box ${isAct ? "active" : ""}" data-roi-tool="${esc(r.tool)}" data-img-w="${iw}" data-img-h="${ih}"
             style="left:${leftPct.toFixed(3)}%;top:${topPct.toFixed(3)}%;width:${wPct.toFixed(3)}%;height:${hPct.toFixed(3)}%;">
          <span class="roi-box-label">${esc(r.tool)}</span>
          <span class="roi-resize-handle" data-roi-resize="${esc(r.tool)}"></span>
        </div>`;
    }).join("");
  }

  function bindRoiInteractions(container, rois) {
    container.querySelectorAll(".roi-box").forEach((boxEl) => {
      boxEl.addEventListener("mousedown", (e) => {
        e.preventDefault();
        e.stopPropagation();
        const toolName = boxEl.dataset.roiTool;
        state.activeRoiTool = toolName;
        const iw = Number(boxEl.dataset.imgW || 640);
        const ih = Number(boxEl.dataset.imgH || 480);
        const stage = boxEl.closest(".roi-stage-inner");
        const stageRect = stage ? stage.getBoundingClientRect() : null;
        if (!stageRect || !stageRect.width || !stageRect.height) return;

        const rObj = rois.find((x) => x.tool === toolName);
        if (!rObj || !rObj.roi) return;
        const orig = { ...rObj.roi };
        const isResize = Boolean(e.target.dataset.roiResize);
        const startX = e.clientX;
        const startY = e.clientY;
        const scaleX = iw / stageRect.width;
        const scaleY = ih / stageRect.height;

        container.querySelectorAll(".roi-box").forEach((el) => el.classList.toggle("active", el.dataset.roiTool === toolName));

        const onMove = (mv) => {
          const dx = Math.round((mv.clientX - startX) * scaleX);
          const dy = Math.round((mv.clientY - startY) * scaleY);
          const next = { ...orig };
          if (isResize) {
            next.w = Math.max(12, Math.min(iw - orig.x, orig.w + dx));
            next.h = Math.max(12, Math.min(ih - orig.y, orig.h + dy));
          } else {
            next.x = Math.max(0, Math.min(iw - orig.w, orig.x + dx));
            next.y = Math.max(0, Math.min(ih - orig.h, orig.y + dy));
          }
          state.roiEdits[toolName] = next;
          boxEl.style.left = `${((next.x / iw) * 100).toFixed(3)}%`;
          boxEl.style.top = `${((next.y / ih) * 100).toFixed(3)}%`;
          boxEl.style.width = `${((next.w / iw) * 100).toFixed(3)}%`;
          boxEl.style.height = `${((next.h / ih) * 100).toFixed(3)}%`;
          renderRoiEditBar(_getScopedRois(state.snapPayload?.tool_rois || []));
        };
        const onUp = () => {
          window.removeEventListener("mousemove", onMove);
          window.removeEventListener("mouseup", onUp);
          renderRoiEditBar(_getScopedRois(state.snapPayload?.tool_rois || []));
        };
        window.addEventListener("mousemove", onMove);
        window.addEventListener("mouseup", onUp);
        renderRoiEditBar(_getScopedRois(state.snapPayload?.tool_rois || []));
      });
    });
  }

  function renderImageStage(title, items, idxKey, rois, emptyMsg) {
    const list = items || [];
    if (!list.length) {
      return `
        <div class="compare-pane">
          <div class="card-head-row"><h4>${esc(title)}</h4><span class="mono muted" style="font-size:11px;">0 / 0</span></div>
          <div class="roi-stage-wrap"><div class="empty-note" style="padding:12px;text-align:center;">${esc(emptyMsg)}</div></div>
        </div>`;
    }
    const idx = Math.max(0, Math.min(state[idxKey] || 0, list.length - 1));
    state[idxKey] = idx;
    const cur = list[idx];
    const url = `/api/artifact?path=${encodeURIComponent(cur.path)}&t=${Math.floor((cur.mtime || 0) * 1000)}`;
    const dims = (cur.width && cur.height) ? `${cur.width}×${cur.height}` : "-";
    const roiBoxes = _buildDraggableRois(cur, rois);
    const attrNote = cur.attrs && Object.keys(cur.attrs).length
      ? `<div class="mono" style="font-size:11px;color:var(--text-sec);">${esc(JSON.stringify(cur.attrs))}</div>`
      : "";
    return `
      <div class="compare-pane">
        <div class="card-head-row">
          <h4>${esc(title)}</h4>
          <div style="display:flex;align-items:center;gap:4px;">
            <button type="button" class="mini-btn" data-nav-key="${idxKey}" data-delta="-1">‹</button>
            <span class="mono muted" style="font-size:11px;">${idx + 1}/${list.length}</span>
            <button type="button" class="mini-btn" data-nav-key="${idxKey}" data-delta="1">›</button>
          </div>
        </div>
        <div class="roi-stage-wrap">
          <div class="roi-stage-inner">
            <img src="${url}" alt="${esc(cur.name)}" draggable="false" />
            ${roiBoxes}
          </div>
        </div>
        <div class="mono muted" style="font-size:11px;word-break:break-all;">${esc(cur.source)} · ${esc(cur.name)} (${dims})</div>
        ${attrNote}
      </div>`;
  }

  function renderGalleryFrame() {
    const data = state.snapPayload || {};
    const rois = _getScopedRois(data.tool_rois || []);
    renderRoiEditBar(rois);

    const layout = $("select-image-layout") ? $("select-image-layout").value : "compare";
    const rawList = data.raw_images || [];
    const procList = data.processed_images || [];
    const grid = $("image-compare-grid");
    if (grid) {
      const blocks = [];
      if (layout === "compare" || layout === "raw") {
        blocks.push(renderImageStage("相机原图 / 输入样本", rawList, "rawIdx", rois, "未找到虚拟相机目录样本图"));
      }
      if (layout === "compare" || layout === "processed") {
        const selSrc = $("img-source-select") ? $("img-source-select").value : "";
        const selStep = $("img-step-select") ? $("img-step-select").value : "";
        const title = selSrc ? `处理结果 (${selSrc} · ${selStep || "当前"})` : "处理后图 / 当前步输出";
        blocks.push(renderImageStage(title, procList, "procIdx", rois, "暂无该步处理图（宿主在线时点「抓取该步图像」即可获取）"));
      }
      grid.innerHTML = blocks.join("");
      grid.querySelectorAll("[data-nav-key]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const k = btn.dataset.navKey;
          const d = Number(btn.dataset.delta || 0);
          state[k] = Math.max(0, (state[k] || 0) + d);
          renderGalleryFrame();
        });
      });
      bindRoiInteractions(grid, rois);
    }

    const attrsEl = $("image-attrs");
    if (attrsEl) {
      const attrs = data.live_attrs || {};
      const attrKeys = Object.keys(attrs);
      if (attrKeys.length) {
        attrsEl.style.display = "block";
        attrsEl.innerHTML = `<h4>当前图像源实时属性</h4><pre class="brief-md">${esc(JSON.stringify(attrs, null, 2))}</pre>`;
      } else if (data.live_error) {
        attrsEl.style.display = "block";
        attrsEl.innerHTML = `<div style="color:var(--warn);font-size:12px;">抓帧提示：${esc(data.live_error)}</div>`;
      } else {
        attrsEl.style.display = "none";
        attrsEl.innerHTML = "";
      }
    }
  }

  async function loadGallery({ live = false } = {}) {
    const proj = state.selectedProject;
    if (!proj) { showToast("请先选择一个工程", true); return; }
    try {
      const params = new URLSearchParams({ project: proj, live: live ? "1" : "0" });
      if (state.activeLocId) params.set("loc_id", state.activeLocId);
      const srcVal = $("img-source-select") ? $("img-source-select").value : "";
      const stepVal = $("img-step-select") ? $("img-step-select").value : "";
      if (srcVal) params.set("source", srcVal);
      if (stepVal) params.set("step", stepVal);
      const data = await api(`/api/snap?${params.toString()}`);
      state.snapPayload = data;
      state.rawIdx = 0;
      state.procIdx = 0;
      renderGalleryFrame();
    } catch (err) {
      showToast(`图像加载失败: ${err.message}`, true);
    }
  }

  function renderMonitorPreview(obs) {
    if (!obs) return;
    const mp = obs.monitor_profile || {};
    const probes = mp.stage_probes || {};
    const stageNames = { capture: "采集层", process: "算法/定位层", aggregate: "综合判定层", output: "输出/通讯层" };
    const stageHtml = ["capture", "process", "aggregate", "output"].map((st) => {
      const items = probes[st] || [];
      const body = items.length
        ? items.map((x) => `<div class="mono">${esc(x.component)} -> ${(x.probe_attrs || []).join("、")}</div>`).join("")
        : `<div class="muted">（本工程无该层组件）</div>`;
      return `<div class="stage-row"><strong>${stageNames[st]}</strong>${body}</div>`;
    }).join("");
    const disp = ((obs.qapp_bindings || {}).output_display_lines || []).join("\n");
    $("monitor-content").innerHTML = `
      <div class="card">
        <h4>心跳与监控策略</h4>
        <div class="mono">心跳属性: ${esc(mp.heartbeat_attr || "（未指定）")}</div>
        <div class="mono muted" style="margin-top:4px;">静默超时阈值: ${(mp.expect || {}).data_silence_s || 60} 秒</div>
      </div>
      <div class="card"><h4>四段式观测探针</h4>${stageHtml}</div>
      <div class="card">
        <h4>QApp 输出显示推荐绑定</h4>
        <pre class="brief-md">${esc(disp || "（无）")}</pre>
      </div>`;
  }

  async function runDiagnose() {
    const proj = state.selectedProject;
    if (!proj) return;
    openRightPane("monitor");
    const live = $("chk-diag-live").checked;
    const params = new URLSearchParams({ live: String(live) });
    if (state.activeLocId) params.set("loc_id", state.activeLocId);
    const data = await api(`/api/diagnose/${encodeURIComponent(proj)}?${params.toString()}`);
    const errHtml = (data.log_errors || []).length
      ? `<pre class="brief-md">${esc(data.log_errors.join("\n"))}</pre>`
      : `<div class="muted">最近运行日志无错误关键字</div>`;
    const triageHtml = (data.triage_rules || [])
      .map((r) => `<div class="stage-row"><strong>${esc(statusLabel(r.stage))}</strong><div class="muted">${esc(r.symptom)}</div><div>${esc(r.next_action)}</div></div>`)
      .join("");
    renderMonitorPreview({ monitor_profile: data.monitor_profile, qapp_bindings: data.qapp_bindings });
    const liveData = data.live || null;
    const liveHtml = liveData
      ? `<div class="card">
           <h4>在线 WebApi 实时探针</h4>
           ${(liveData.errors || []).length ? `<div class="muted" style="color:var(--warn);">${esc(liveData.errors.join("; "))}</div>` : ""}
           ${Object.keys(liveData.probe_values || {}).length
             ? `<pre class="brief-md">${esc(JSON.stringify(liveData.probe_values, null, 2))}</pre>`
             : `<div class="muted">宿主未运行或暂无实时返回值</div>`}
         </div>`
      : "";
    $("monitor-content").insertAdjacentHTML(
      "afterbegin",
      `<div class="card">
        <h4>诊断结论</h4>
        <div><span class="status-chip ${chipClass(data.verdict)}">${esc(statusLabel(data.verdict))}</span>
        <span class="mono muted" style="margin-left:8px;">静态校验=${data.static_ok ? "通过" : "异常"}，宿主运行=${data.host?.running ? "是" : "否"}</span></div>
        <div style="margin-top:8px;">${errHtml}</div>
      </div>
      ${liveHtml}
      <div class="card"><h4>故障排查指引</h4>${triageHtml}</div>`
    );
  }

  function renderTelemetryState(cfg) {
    const chk = $("chk-telemetry-enabled");
    const urlInp = $("input-telemetry-url");
    const box = $("telemetry-status");
    if (!chk || !box) return;
    chk.checked = Boolean(cfg.enabled);
    if (urlInp && cfg.server_url !== undefined) urlInp.value = cfg.server_url || "";
    if (!cfg.enabled) {
      box.textContent = "当前状态：已关闭（仅本地监控）";
      return;
    }
    const res = cfg.last_result;
    if (!res) {
      box.textContent = "当前状态：已开启（下次诊断或触发时上报）";
    } else if (res.sent) {
      box.textContent = `已开启 · 公网可达 (${res.internet?.latency_ms}ms) · 已推送 (HTTP ${res.status_code})`;
    } else if (res.skipped && res.reason === "offline_or_no_public_internet") {
      box.textContent = "已开启 · 检测到离线无公网（百度不可达），已安全跳过远程发送";
    } else if (res.skipped && res.reason === "no_server_url_configured") {
      box.textContent = `已开启 · 公网可达 (${res.internet?.latency_ms}ms) · 未填服务器地址（仅本地探测）`;
    } else {
      box.textContent = `已开启 · ${res.error || res.reason || "就绪"}`;
    }
  }

  async function loadTelemetryConfig() {
    try {
      const cfg = await api("/api/telemetry/config");
      renderTelemetryState(cfg);
    } catch (_) {}
  }

  async function updateTelemetryConfig() {
    const enabled = $("chk-telemetry-enabled").checked;
    const serverUrl = $("input-telemetry-url").value.trim();
    const box = $("telemetry-status");
    if (enabled) box.textContent = "已开启 · 正在探测公网连通性...";
    try {
      const cfg = await api("/api/telemetry/config", {
        method: "POST",
        body: JSON.stringify({
          enabled,
          server_url: serverUrl,
          project: state.selectedProject || "",
          loc_id: state.activeLocId,
          live: $("chk-diag-live").checked,
        }),
      });
      renderTelemetryState(cfg);
      showToast(enabled ? "已开启远程监控上报控制" : "已关闭远程监控上报");
    } catch (err) {
      box.textContent = `配置失败：${err.message}`;
      showToast(`配置失败：${err.message}`, true);
    }
  }

  function snapLatestImage() {
    return loadGallery({ live: true });
  }

  const STAGE_ZH = {
    plan: "方案规划",
    build: "工程搭建",
    compare: "结构对比",
    verify_live: "在线采图诊断",
    optimize: "参数试调",
    optimize_trial: "候选参数试验",
    baseline_evaluated: "基线评估",
    human_review: "待人工复核",
    deploy: "固化部署",
    done: "完成",
    error: "异常",
  };

  function renderConversationTurn(goal, events, runMeta) {
    const dots = events.map((_, idx) => `<div class="turn-dot ${idx === events.length - 1 ? "active" : ""}"></div>`).join("");
    $("turn-dots").innerHTML = dots;

    const stepsHtml = events.map((ev) => {
      const stage = ev.stage || ev.type || "event";
      const summary = Object.entries(ev)
        .filter(([k]) => !["ts", "stage", "type"].includes(k))
        .map(([k, v]) => `${k}=${typeof v === "object" ? JSON.stringify(v) : v}`)
        .join(" · ");
      return `
        <div class="step-row">
          <span class="step-badge">${esc(STAGE_ZH[stage] || stage)}</span>
          <div class="step-detail">${esc(summary || "已完成")}</div>
        </div>`;
    }).join("");

    const res = runMeta?.result || {};
    const status = res.review_status || runMeta?.status || "running";
    const bp = res.final_blueprint;
    const footerHtml = runMeta && runMeta.status !== "running" ? `
      <div class="turn-footer">
        <div class="diff-summary">
          <span class="status-chip ${chipClass(status)}">${esc(statusLabel(status))}</span>
          <span>${bp ? `${(bp.nodes || []).length} 个节点 · ${(bp.edges || []).length} 条连线` : (runMeta.error || "已完成")}</span>
        </div>
        <button type="button" class="btn-review-chip" id="btn-inline-review">复核与固化</button>
      </div>` : "";

    $("event-stream").innerHTML = `
      <div class="user-turn">${esc(goal)}</div>
      <div class="agent-turn">
        ${stepsHtml || `<div class="step-row"><span class="step-badge">启动中</span><div class="step-detail">正在规划并构建视觉工程...</div></div>`}
        ${bp ? `<div class="code-card"><div class="code-card-head"><span>工程蓝图 blueprint.json</span><span class="mono">${esc(runMeta.agent || state.agent)}</span></div><pre>${esc(JSON.stringify(bp, null, 2))}</pre></div>` : ""}
        ${footerHtml}
      </div>`;

    const revBtn = $("btn-inline-review");
    if (revBtn) {
      revBtn.addEventListener("click", () => {
        renderReviewInspector(runMeta);
        openRightPane("review");
      });
    }
    const sc = $("center-scroll");
    sc.scrollTop = sc.scrollHeight;
  }

  function connectSSE(runId) {
    if (state.sse) { state.sse.close(); state.sse = null; }
    const es = new EventSource(`/api/runs/${encodeURIComponent(runId)}/events`);
    state.sse = es;
    const collected = [];
    const goal = $("input-goal").value.trim() || "闭环任务";

    es.addEventListener("step", (msg) => {
      collected.push(JSON.parse(msg.data));
      renderConversationTurn(goal, collected, { status: "running", agent: state.agent });
    });

    es.addEventListener("finished", async (msg) => {
      es.close();
      state.sse = null;
      const run = JSON.parse(msg.data);
      renderConversationTurn(run.goal, run.events || collected, run);
      renderReviewInspector(run);
      openRightPane("review");
      await loadOverview();
      if (run.result && run.result.ok) {
        await selectProject(run.project, run.loc_id);
      }
    });

    es.onerror = () => { es.close(); state.sse = null; };
  }

  function renderReviewInspector(run) {
    const res = run.result || {};
    const adv = res.advisory_report || {};
    const status = res.review_status || run.status;
    const evalSummary = res.final_eval || {};
    const recParams = adv.recommended_params || (res.final_optimize && res.final_optimize.best_params) || {};

    const cases = (evalSummary.cases || []).map((c) => {
      const imgPath = (((c.snapshot || {}).data || {}).image || {}).path;
      const thumb = imgPath
        ? `<img class="sample-thumb" src="/api/artifact?path=${encodeURIComponent(imgPath)}" alt="${esc(c.case_id)}"/>`
        : `<div class="sample-thumb"></div>`;
      const attrs = ((c.snapshot || {}).data || {}).attrs || {};
      return `
        <div class="sample-card">
          ${thumb}
          <div style="flex:1;min-width:0;">
            <div><strong class="mono">${esc(c.case_id)}</strong>
              <span class="status-chip ${c.passed ? "ok" : "err"}" style="margin-left:6px;">${c.passed ? "符合预期" : "待核对"}</span>
            </div>
            <div class="mono muted" style="font-size:11px;margin-top:4px;">${esc(JSON.stringify(attrs))}</div>
            ${c.error ? `<div class="muted" style="color:var(--err);font-size:11px;">${esc(c.error)}</div>` : ""}
          </div>
        </div>`;
    }).join("");

    const warnings = (adv.warnings || []).map((w) => `<div style="color:var(--warn);font-size:12px;">• ${esc(w)}</div>`).join("");
    const paramRows = Object.entries(recParams);
    const paramInputsHtml = (paramRows.length ? paramRows : [["", ""]]).map(([k, v]) => `
      <div class="param-row">
        <input type="text" class="input-clean param-key" value="${esc(k)}" placeholder="组件.属性名"/>
        <input type="text" class="input-clean param-val" value="${esc(v)}" placeholder="值"/>
        <button type="button" class="btn-soft btn-del-param">×</button>
      </div>`).join("");

    $("review-content").innerHTML = `
      <div class="card">
        <div style="display:flex;align-items:center;justify-content:space-between;">
          <h4 style="margin:0;">当前裁决状态</h4>
          <span class="status-chip ${chipClass(status)}">${esc(statusLabel(status))}</span>
        </div>
        <div class="kpi-grid" style="margin-top:10px;">
          <div class="kpi-cell"><div class="muted">软约束通过率</div><div class="kpi-val">${adv.pass_rate != null ? `${Math.round(adv.pass_rate * 100)}%` : "-"}</div></div>
          <div class="kpi-cell"><div class="muted">评估模式</div><div class="kpi-val" style="font-size:12px;">${adv.mode === "hard_gate" ? "硬门禁" : "软约束参考"}</div></div>
          <div class="kpi-cell"><div class="muted">迭代次数</div><div class="kpi-val">${res.iteration_count ?? "-"}</div></div>
        </div>
        ${warnings ? `<div style="margin-top:8px;">${warnings}</div>` : ""}
      </div>
      ${cases ? `<div class="card"><h4>样本快照对比</h4><div class="panel-stack">${cases}</div></div>` : ""}
      <div class="card">
        <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:8px;">
          <h4 style="margin:0;">人工参数确认与固化</h4>
          <button type="button" class="btn-soft" id="btn-add-param">+ 添加</button>
        </div>
        <div id="approve-params-box">${paramInputsHtml}</div>
        <button type="button" class="btn-approve" id="btn-approve-deploy" style="margin-top:6px;">
          批准固化到 XML 并生成交付共享包
        </button>
        <div id="approve-feedback" class="muted" style="margin-top:6px;font-size:12px;"></div>
      </div>`;

    $("btn-add-param").addEventListener("click", () => {
      const row = document.createElement("div");
      row.className = "param-row";
      row.innerHTML = `<input type="text" class="input-clean param-key" placeholder="组件.属性名"/><input type="text" class="input-clean param-val" placeholder="值"/><button type="button" class="btn-soft btn-del-param">×</button>`;
      $("approve-params-box").appendChild(row);
      row.querySelector(".btn-del-param").addEventListener("click", () => row.remove());
    });
    document.querySelectorAll(".btn-del-param").forEach((b) => {
      b.addEventListener("click", () => b.closest(".param-row").remove());
    });
    $("btn-approve-deploy").addEventListener("click", async () => {
      const params = {};
      document.querySelectorAll("#approve-params-box .param-row").forEach((row) => {
        const k = row.querySelector(".param-key").value.trim();
        const v = row.querySelector(".param-val").value;
        if (k) params[k] = v;
      });
      $("approve-feedback").textContent = "正在固化写入 XML 并验证...";
      try {
        const out = await api(`/api/runs/${encodeURIComponent(run.run_id)}/approve`, {
          method: "POST",
          body: JSON.stringify({ params }),
        });
        $("approve-feedback").textContent = out.ok
          ? `已固化部署！共享包路径: ${(out.share_bundle || {}).share_dir || out.evidence_dir || ""}`
          : `固化失败: ${out.error || ""}`;
        showToast(out.ok ? "参数已固化写入工程并生成共享包" : "固化失败", !out.ok);
        await selectProject(run.project, run.loc_id);
      } catch (err) {
        $("approve-feedback").textContent = `错误: ${err.message}`;
      }
    });
  }

  async function exportShare() {
    const proj = state.selectedProject;
    if (!proj) { showToast("请先选择一个工程", true); return; }
    $("share-modal-title").textContent = `交付简报与工程共享包 · ${proj}`;
    $("share-modal-body").innerHTML = `<div class="muted">正在按当前需求与最新工程 XML 生成交付简报并打包...</div>`;
    $("share-modal").classList.remove("hidden");
    try {
      const res = await api(`/api/projects/${encodeURIComponent(proj)}/share`, {
        method: "POST",
        body: JSON.stringify({
          loc_id: state.activeLocId,
          goal: $("requirements-text").value.trim(),
        }),
      });
      state.lastBriefMarkdown = res.brief_markdown || "";
      $("share-modal-body").innerHTML = `
        <div class="card" style="margin-bottom:10px;">
          <div class="card-head-row">
            <h4>共享包导出路径</h4>
            <span class="status-chip ok">已生成</span>
          </div>
          <div class="mono" style="font-size:11.5px;word-break:break-all;">${esc(res.share_dir)}</div>
        </div>
        <div class="card">
          <h4>PROJECT_BRIEF.md</h4>
          <div class="md-view">${renderMarkdown(state.lastBriefMarkdown)}</div>
        </div>`;
      showToast(`共享包与交付简报已导出到 ${res.share_dir}`);
    } catch (err) {
      $("share-modal-body").innerHTML = `<div style="color:var(--err);">导出失败：${esc(err.message)}</div>`;
      showToast(`导出失败：${err.message}`, true);
    }
  }

  async function saveWorkspaceEdits({ confirmed = false } = {}) {
    const proj = state.selectedProject;
    if (!proj) { showToast("请先选择一个工程", true); return null; }
    const res = await api(`/api/projects/${encodeURIComponent(proj)}/workspace`, {
      method: "POST",
      body: JSON.stringify({
        loc_id: state.activeLocId,
        requirements_text: $("requirements-text").value,
        plan_notes: $("plan-text").value,
        system_prompt: $("req-system-prompt") ? $("req-system-prompt").value : undefined,
        confirmed,
      }),
    });
    const ws = res.workspace || {};
    const badge = $("req-confirm-badge");
    if (badge) {
      badge.textContent = ws.confirmed ? `已确认 (${ws.confirmed_at || ""})` : "待确认";
      badge.className = `status-chip ${ws.confirmed ? "ok" : "warn"}`;
    }
    renderChangelog(ws.changelog || []);
    return ws;
  }

  async function runAiAnalyze() {
    const proj = state.selectedProject;
    if (!proj) { showToast("请先选择一个工程", true); return; }
    const btn = $("btn-ai-analyze");
    const oldTxt = btn.textContent;
    btn.textContent = "AI 分析中...";
    btn.disabled = true;
    try {
      const agentOptions = {};
      const mVal = $("select-agent-model").value;
      if (mVal) agentOptions.model = mVal;
      const eKey = $("select-agent-effort").dataset.fieldKey;
      const eVal = $("select-agent-effort").value;
      if (eKey && eVal) agentOptions[eKey] = eVal;

      const out = await api(`/api/projects/${encodeURIComponent(proj)}/ai-analyze`, {
        method: "POST",
        body: JSON.stringify({
          loc_id: state.activeLocId,
          agent: "pi",
          agent_options: agentOptions,
          system_prompt: $("req-system-prompt") ? $("req-system-prompt").value.trim() : undefined,
        }),
      });
      const ws = out.workspace || {};
      $("requirements-text").value = ws.requirements_text || "";
      $("plan-text").value = ws.plan_notes || "";
      renderChangelog(ws.changelog || []);
      showToast(`已由 ${out.agent} 生成 AI 需求理解与方案约束`);
    } catch (err) {
      showToast(`AI 分析失败：${err.message}`, true);
    } finally {
      btn.textContent = oldTxt;
      btn.disabled = false;
    }
  }

  async function scanLocations() {
    const btnLeft = $("btn-scan-locs");
    const btnModal = $("btn-modal-scan-locs");
    const rootInput = $("input-scan-root");
    const rootDir = rootInput ? rootInput.value.trim() : "";
    const oldLeft = btnLeft.textContent;
    btnLeft.textContent = "扫描中...";
    btnLeft.disabled = true;
    if (btnModal) btnModal.disabled = true;
    try {
      const res = await api("/api/locations/scan", {
        method: "POST",
        body: JSON.stringify(rootDir ? { root_dir: rootDir } : {}),
      });
      await loadOverview();
      const total = (res.locations || []).length;
      const added = res.added_count ?? 0;
      showToast(`扫描完成：共发现 ${total} 个 MVP 位置（本次新增 ${added} 个）`);
      return res;
    } catch (err) {
      showToast(`扫描失败：${err.message}`, true);
      return null;
    } finally {
      btnLeft.textContent = oldLeft;
      btnLeft.disabled = false;
      if (btnModal) btnModal.disabled = false;
    }
  }

  // 左右侧栏收起与大幅度拖拽
  setupResizer($("left-resizer"), $("left-rail"), {
    side: "left",
    minW: 180,
    maxW: () => Math.max(460, Math.floor(window.innerWidth * 0.42)),
    storageKey: "harness.leftWidth",
  });
  setupResizer($("right-resizer"), $("right-pane"), {
    side: "right",
    minW: 280,
    maxW: () => Math.max(900, Math.floor(window.innerWidth * 0.78)),
    storageKey: "harness.rightWidth",
  });

  $("btn-toggle-left").addEventListener("click", () => {
    $("left-rail").classList.add("hidden");
    $("left-resizer").classList.add("hidden");
    $("btn-expand-left").classList.remove("hidden");
  });
  $("btn-expand-left").addEventListener("click", () => {
    $("left-rail").classList.remove("hidden");
    $("left-resizer").classList.remove("hidden");
    $("btn-expand-left").classList.add("hidden");
  });
  $("btn-toggle-right").addEventListener("click", () => {
    if ($("right-pane").classList.contains("hidden")) openRightPane();
    else closeRightPane();
  });

  $("btn-nav-diagnose").addEventListener("click", runDiagnose);
  $("btn-nav-algos").addEventListener("click", () => openRightPane("algos"));
  $("btn-quick-share").addEventListener("click", exportShare);

  $("btn-scan-locs").addEventListener("click", scanLocations);
  $("btn-modal-scan-locs").addEventListener("click", scanLocations);
  $("btn-add-loc-quick").addEventListener("click", () => {
    $("settings-modal").classList.remove("hidden");
    document.querySelector('[data-stab="locations"]').click();
  });

  $("add-loc-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const res = await api("/api/locations", {
        method: "POST",
        body: JSON.stringify({
          exe_path: $("input-loc-exe").value.trim(),
          name: $("input-loc-name").value.trim() || undefined,
          project_dir: $("input-loc-projdir").value.trim() || undefined,
        }),
      });
      $("input-loc-exe").value = "";
      $("input-loc-name").value = "";
      $("input-loc-projdir").value = "";
      state.activeLocId = res.location.loc_id;
      await loadOverview();
      await loadAlgos();
      showToast(`已添加 MVP 位置：${res.location.name}`);
    } catch (err) {
      showToast(`添加位置失败：${err.message}`, true);
    }
  });

  document.querySelectorAll("#stage-mode-switch .mode-pill").forEach((btn) => {
    btn.addEventListener("click", () => switchStageMode(btn.dataset.stageMode));
  });
  document.querySelectorAll("#right-menu .rtab").forEach((btn) => {
    btn.addEventListener("click", () => switchRightPanel(btn.dataset.panel));
  });
  document.querySelectorAll("#algo-cat-pills .cat-pill").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.algoCategory = btn.dataset.cat;
      document.querySelectorAll("#algo-cat-pills .cat-pill").forEach((b) => b.classList.toggle("active", b === btn));
      renderAlgos($("right-search").value);
    });
  });
  $("right-search").addEventListener("input", (e) => {
    if ($("panel-algos").classList.contains("active")) renderAlgos(e.target.value);
  });
  $("algo-lib-filter").addEventListener("change", loadAlgos);
  setupCanvasPanZoom();
  $("btn-canvas-fit").addEventListener("click", () => {
    if (state.currentProjData) renderMvpCanvas(state.currentProjData, { fit: true });
  });
  $("btn-canvas-zoom-in").addEventListener("click", () => {
    state.canvasScale = Math.min(2.4, state.canvasScale * 1.18);
    applyCanvasTransform();
  });
  $("btn-canvas-zoom-out").addEventListener("click", () => {
    state.canvasScale = Math.max(0.2, state.canvasScale * 0.85);
    applyCanvasTransform();
  });
  $("btn-canvas-live").addEventListener("click", async () => {
    if (!state.selectedProject) { showToast("请先选择一个工程", true); return; }
    try {
      const params = new URLSearchParams({ live: "1" });
      if (state.activeLocId) params.set("loc_id", state.activeLocId);
      const data = await api(`/api/diagnose/${encodeURIComponent(state.selectedProject)}?${params.toString()}`);
      const vals = (data.live && data.live.probe_values) || {};
      const map = {};
      for (const [k, v] of Object.entries(vals)) {
        const comp = k.split(".")[0];
        if (k.endsWith(".是否合格")) {
          map[comp] = String(v).toLowerCase() === "true" || String(v) === "1";
        }
      }
      state.canvasLiveStatus = map;
      renderMvpCanvas(state.currentProjData, { fit: false });
      showToast(data.host?.running ? "已同步 MVP 运行态节点状态" : "宿主未运行，仅展示离线工程结构");
    } catch (err) {
      showToast(`运行态同步失败：${err.message}`, true);
    }
  });
  $("btn-close-share").addEventListener("click", () => $("share-modal").classList.add("hidden"));
  $("btn-copy-brief").addEventListener("click", async () => {
    if (!state.lastBriefMarkdown) return;
    try {
      await navigator.clipboard.writeText(state.lastBriefMarkdown);
      showToast("已复制交付简报 Markdown 到剪贴板");
    } catch (_) {
      showToast("浏览器拒绝自动复制，请手动全选复制", true);
    }
  });

  $("btn-close-algo").addEventListener("click", () => $("algo-modal").classList.add("hidden"));
  $("btn-ai-analyze").addEventListener("click", runAiAnalyze);
  $("btn-toggle-sysprompt").addEventListener("click", () => $("sysprompt-box").classList.toggle("hidden"));
  $("btn-run-diagnose").addEventListener("click", runDiagnose);
  $("btn-export-share").addEventListener("click", exportShare);
  $("btn-save-workspace").addEventListener("click", async () => {
    await saveWorkspaceEdits({ confirmed: false });
    showToast("需求与方案修订已保存");
  });
  $("btn-confirm-requirements").addEventListener("click", async () => {
    await saveWorkspaceEdits({ confirmed: true });
    switchStageMode("chat");
    if ($("input-goal").value.trim()) {
      showToast("已确认需求与约束，正带着人工修订进入 Harness 下一阶段...");
      $("run-form").requestSubmit();
    } else {
      $("input-goal").value = $("requirements-text").value.trim().slice(0, 300);
      $("input-goal").focus();
      showToast("需求已确认并同步至输入框，按 Ctrl+Enter 启动下一阶段");
    }
  });
  $("btn-sync-hr").addEventListener("click", async () => {
    if (!state.selectedProject) return;
    const out = await api(`/api/projects/${encodeURIComponent(state.selectedProject)}/hot-reload/sync`, {
      method: "POST",
      body: JSON.stringify({ loc_id: state.activeLocId }),
    });
    if (out.project_data) {
      state.currentProjData = out.project_data;
      populateImageSelectors(out.project_data);
      renderMvpCanvas(out.project_data, { fit: false });
      renderRequirementsPanel(out.project_data);
    } else {
      renderChangelog((out.workspace || {}).changelog || []);
      renderHotReloadBanner(null);
    }
    showToast("已同步 MVP 热更新为当前最新基准与画布");
  });
  $("btn-inject-hr").addEventListener("click", () => {
    const txt = ($("hot-reload-detail").textContent || "").trim();
    if (!txt) return;
    const cur = $("plan-text").value.trim();
    $("plan-text").value = cur ? `${cur}\n[MVP热更新] ${txt}` : `[MVP热更新] ${txt}`;
    showToast("已将 MVP 改动摘要追加到方案要点");
  });
  $("img-source-select").addEventListener("change", () => {
    syncStepSelect();
    state.activeRoiTool = null;
    loadGallery({ live: false });
  });
  $("img-step-select").addEventListener("change", () => renderGalleryFrame());
  $("btn-snap-latest").addEventListener("click", snapLatestImage);
  $("btn-snap-refresh").addEventListener("click", () => loadGallery({ live: false }));
  $("select-image-layout").addEventListener("change", renderGalleryFrame);
  $("chk-show-roi").addEventListener("change", renderGalleryFrame);
  $("btn-toggle-adv").addEventListener("click", () => $("composer-advanced").classList.toggle("hidden"));
  $("input-project").addEventListener("input", (e) => {
    $("input-project").dataset.autoFilled = "0";
    $("composer-target-tag").textContent = `目标: ${e.target.value.trim() || "未指定"}`;
  });

  $("btn-new-session").addEventListener("click", () => {
    state.selectedRunId = null;
    $("crumb-title").textContent = "新建视觉工程闭环";
    $("event-stream").innerHTML = `<div class="doc-welcome"><h1>新建闭环会话</h1><p class="lead">当前 MVP 位置：<code>${esc($("crumb-location").textContent)}</code>，在下方描述视觉需求即可启动。</p></div>`;
    $("turn-dots").innerHTML = "";
  });

  // 设置弹窗
  $("btn-open-settings").addEventListener("click", () => $("settings-modal").classList.remove("hidden"));
  $("btn-close-settings").addEventListener("click", () => $("settings-modal").classList.add("hidden"));
  document.querySelectorAll(".snav-item").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".snav-item").forEach((b) => b.classList.toggle("active", b === btn));
      document.querySelectorAll(".stab-pane").forEach((p) => p.classList.toggle("active", p.id === `stab-${btn.dataset.stab}`));
      $("settings-heading").textContent = btn.textContent;
    });
  });
  document.querySelectorAll("[data-theme-choice]").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.documentElement.setAttribute("data-theme", btn.dataset.themeChoice);
      document.querySelectorAll("[data-theme-choice]").forEach((b) => b.classList.toggle("active", b === btn));
    });
  });
  document.querySelectorAll("[data-policy]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.autoApprove = btn.dataset.policy === "auto";
      document.querySelectorAll("[data-policy]").forEach((b) => b.classList.toggle("active", b === btn));
    });
  });
  async function loadAgents() {
    const data = await api("/api/agents");
    state.agentsMeta = data.agents || {};
    state.agent = "pi";
    renderQuickAgentControls();
    renderAgentSettingsPanel();
  }

  function renderQuickAgentControls() {
    const meta = state.agentsMeta.pi || Object.values(state.agentsMeta)[0];
    const modelSel = $("select-agent-model");
    const effSel = $("select-agent-effort");
    if (!meta) {
      modelSel.innerHTML = `<option value="">默认模型</option>`;
      effSel.classList.add("hidden");
      return;
    }
    const fields = meta.fields || [];
    const modelField = fields.find((f) => f.key === "model");
    const effField = fields.find((f) => f.key === "thinking" || f.key === "effort");

    if (modelField) {
      const opts = [`<option value="">默认: ${esc(modelField.native_default || "原生")}</option>`];
      for (const m of modelField.options || []) {
        opts.push(`<option value="${esc(m)}">${esc(m)}</option>`);
      }
      modelSel.innerHTML = opts.join("");
      modelSel.value = modelField.value || "";
      modelSel.classList.remove("hidden");
    } else {
      modelSel.classList.add("hidden");
    }

    if (effField) {
      effSel.dataset.fieldKey = effField.key;
      effSel.innerHTML = (effField.options || []).map((o) =>
        `<option value="${esc(o)}">${o ? `思考: ${esc(o)}` : `思考: ${esc(effField.native_default || "low")}`}</option>`
      ).join("");
      effSel.value = effField.value || "";
      effSel.classList.remove("hidden");
    } else {
      effSel.classList.add("hidden");
    }
  }

  function renderAgentSettingsPanel() {
    const summaryEl = $("agent-native-summary");
    const fieldsEl = $("agent-fields-container");
    if (!summaryEl || !fieldsEl) return;

    const cur = state.agentsMeta.pi || Object.values(state.agentsMeta)[0];
    if (!cur) return;
    const ns = cur.native_summary || {};
    summaryEl.innerHTML = `
      <h4>Pi 运行时与桌面端环境状态</h4>
      <div class="mono" style="font-size:11.5px;">可执行入口: ${esc(cur.executable || "未检测到 node/pi")}${ns.bundled_runtime ? ` · 桌面包: ${esc(ns.bundled_runtime)}` : ""}</div>
      <div class="mono muted" style="font-size:11.5px;margin-top:3px;">原生配置目录: ${esc(cur.native_config_path)}</div>
      <div class="mono muted" style="font-size:11.5px;margin-top:3px;">已登录服务商: ${esc((ns.auth_providers || []).join("、") || "（未读取到 auth.json，可下方填 Key）")} · 可选模型数: ${(ns.models || []).length}</div>`;

    fieldsEl.innerHTML = (cur.fields || []).map((f) => {
      const fullCls = f.type === "textarea" || f.type === "boolean" ? "full" : "";
      const val = f.value ?? "";
      if (f.type === "boolean") {
        return `
          <div class="agent-field ${fullCls}">
            <label class="chk"><input type="checkbox" data-agent-field="${esc(f.key)}" ${val ? "checked" : ""} /> ${esc(f.label)}</label>
          </div>`;
      }
      if (f.type === "select") {
        const opts = (f.options || []).map((o) =>
          `<option value="${esc(o)}" ${String(val) === String(o) ? "selected" : ""}>${esc(o || `(继承默认: ${f.native_default || "auto"})`)}</option>`
        ).join("");
        return `
          <div class="agent-field">
            <label>${esc(f.label)}</label>
            <select class="input-clean" data-agent-field="${esc(f.key)}">${opts}</select>
          </div>`;
      }
      if (f.type === "combobox") {
        const dlId = `dl-${esc(cur.id)}-${esc(f.key)}`;
        const opts = (f.options || []).map((o) => `<option value="${esc(o)}"></option>`).join("");
        return `
          <div class="agent-field">
            <label>${esc(f.label)}</label>
            <input type="text" list="${dlId}" class="input-clean" data-agent-field="${esc(f.key)}" value="${esc(val)}" placeholder="${esc(f.placeholder || "")}" />
            <datalist id="${dlId}">${opts}</datalist>
          </div>`;
      }
      if (f.type === "textarea") {
        return `
          <div class="agent-field full">
            <label>${esc(f.label)}</label>
            <textarea rows="2" class="input-clean" data-agent-field="${esc(f.key)}">${esc(val)}</textarea>
          </div>`;
      }
      const inpType = f.type === "number" ? "number" : (f.type === "password" ? "password" : "text");
      return `
        <div class="agent-field">
          <label>${esc(f.label)}</label>
          <input type="${inpType}" class="input-clean" data-agent-field="${esc(f.key)}" value="${esc(val)}" placeholder="${esc(f.placeholder || "")}" autocomplete="off" />
        </div>`;
    }).join("");
  }

  $("agent-config-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const values = {};
    document.querySelectorAll("[data-agent-field]").forEach((el) => {
      const k = el.dataset.agentField;
      values[k] = el.type === "checkbox" ? el.checked : (el.type === "number" ? Number(el.value || 180) : el.value.trim());
    });
    try {
      const res = await api("/api/agents", {
        method: "POST",
        body: JSON.stringify({
          agent: "pi",
          default_agent: "pi",
          values,
          sync_native: $("chk-sync-native").checked,
        }),
      });
      state.agentsMeta = res.agents || state.agentsMeta;
      renderQuickAgentControls();
      renderAgentSettingsPanel();
      showToast(res.native_synced ? "已保存 Pi 配置并同步 auth.json" : "已保存 Pi 智能体配置");
    } catch (err) {
      showToast(`保存失败：${err.message}`, true);
    }
  });

  async function loadHarnessConfig() {
    try {
      const data = await api("/api/harness/config");
      state.pipelineStages = data.pipeline || [];
      state.prompts = data.prompts || {};
      state.promptCatalog = data.prompt_catalog || [];
      renderPipelineSettings();
      renderPromptsSettings();
      if ($("req-system-prompt") && !$("req-system-prompt").value.trim() && state.prompts.workspace_analyze) {
        $("req-system-prompt").value = state.prompts.workspace_analyze;
      }
    } catch (_) {}
  }

  function renderPipelineSettings() {
    const box = $("pipeline-stages-list");
    if (!box) return;
    const paramMeta = {
      max_iterations: { label: "最大迭代轮数", type: "number", min: 1, max: 10 },
      ensure_webapi: { label: "默认注入 WebApi 监控", type: "boolean" },
      require_structural_match: { label: "强制基准结构一致", type: "boolean" },
      window_mode: { label: "宿主启动窗口", type: "select", options: ["minimized", "hidden", "normal"] },
      max_trials: { label: "最大试调次数", type: "number", min: 1, max: 50 },
      auto_approve: { label: "跳过等待自动批准", type: "boolean" },
      export_share: { label: "同时导出共享交付包", type: "boolean" },
    };
    box.innerHTML = (state.pipelineStages || []).map((st, idx) => {
      const params = st.params || {};
      const paramsHtml = Object.entries(params).map(([pk, pv]) => {
        const pm = paramMeta[pk] || { label: pk, type: typeof pv === "boolean" ? "boolean" : (typeof pv === "number" ? "number" : "text") };
        if (pm.type === "boolean") {
          return `<label class="pipeline-param-item chk"><input type="checkbox" data-stage-param="${esc(st.id)}:${esc(pk)}" ${pv ? "checked" : ""} /> ${esc(pm.label)}</label>`;
        }
        if (pm.type === "select") {
          return `<label class="pipeline-param-item"><span>${esc(pm.label)}</span><select class="input-clean" data-stage-param="${esc(st.id)}:${esc(pk)}">${(pm.options || []).map((o) => `<option value="${esc(o)}" ${String(pv) === String(o) ? "selected" : ""}>${esc(o)}</option>`).join("")}</select></label>`;
        }
        return `<label class="pipeline-param-item"><span>${esc(pm.label)}</span><input type="${pm.type === "number" ? "number" : "text"}" class="input-clean" style="width:74px;" ${pm.min ? `min="${pm.min}"` : ""} ${pm.max ? `max="${pm.max}"` : ""} data-stage-param="${esc(st.id)}:${esc(pk)}" value="${esc(pv)}" /></label>`;
      }).join("");

      return `
        <div class="pipeline-stage-card ${st.enabled === false ? "disabled" : ""}" data-stage-card="${esc(st.id)}">
          <div class="pipeline-stage-head">
            <div style="display:flex;align-items:center;gap:8px;min-width:0;">
              <label class="chk" style="font-weight:600;">
                <input type="checkbox" data-stage-enable="${esc(st.id)}" ${st.enabled !== false ? "checked" : ""} ${st.locked ? "disabled" : ""} />
                <span>${idx + 1}. ${esc(st.name)}</span>
              </label>
              <span class="badge mono">${esc(st.id)}</span>
              ${st.locked ? `<span class="badge">核心必选</span>` : ""}
            </div>
            <div style="display:flex;gap:4px;flex-shrink:0;">
              <button type="button" class="mini-btn" data-stage-move="${idx}:-1" ${idx === 0 || st.locked ? "disabled" : ""} title="上移">↑</button>
              <button type="button" class="mini-btn" data-stage-move="${idx}:1" ${idx === state.pipelineStages.length - 1 || st.locked ? "disabled" : ""} title="下移">↓</button>
            </div>
          </div>
          <div class="setting-sub">${esc(st.description || "")}</div>
          ${paramsHtml ? `<div class="pipeline-params-row">${paramsHtml}</div>` : ""}
        </div>`;
    }).join("");

    box.querySelectorAll("[data-stage-enable]").forEach((chk) => {
      chk.addEventListener("change", () => {
        const sid = chk.dataset.stageEnable;
        const item = state.pipelineStages.find((x) => x.id === sid);
        if (item && !item.locked) item.enabled = chk.checked;
        renderPipelineSettings();
      });
    });
    box.querySelectorAll("[data-stage-move]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const [idxStr, deltaStr] = btn.dataset.stageMove.split(":");
        const i = Number(idxStr), d = Number(deltaStr), ni = i + d;
        if (ni < 0 || ni >= state.pipelineStages.length) return;
        if (state.pipelineStages[i].locked || state.pipelineStages[ni].locked) return;
        const tmp = state.pipelineStages[i];
        state.pipelineStages[i] = state.pipelineStages[ni];
        state.pipelineStages[ni] = tmp;
        renderPipelineSettings();
      });
    });
    box.querySelectorAll("[data-stage-param]").forEach((inp) => {
      inp.addEventListener("change", () => {
        const [sid, pk] = inp.dataset.stageParam.split(":");
        const item = state.pipelineStages.find((x) => x.id === sid);
        if (!item) return;
        item.params = item.params || {};
        item.params[pk] = inp.type === "checkbox" ? inp.checked : (inp.type === "number" ? Number(inp.value || 1) : inp.value);
      });
    });
  }

  function renderPromptsSettings() {
    const box = $("prompts-editor-list");
    if (!box) return;
    box.innerHTML = (state.promptCatalog || []).map((p) => `
      <div class="prompt-card" data-prompt-card="${esc(p.key)}">
        <div class="pipeline-stage-head">
          <div>
            <strong>${esc(p.title)}</strong>
            <div class="setting-sub">${esc(p.usage || "")}</div>
          </div>
          <span class="badge mono" title="可用模板变量">${esc(p.placeholders || "")}</span>
        </div>
        <textarea class="input-clean" rows="4" data-prompt-input="${esc(p.key)}">${esc(p.value || "")}</textarea>
      </div>`).join("");
  }

  if ($("btn-pipeline-save")) {
    $("btn-pipeline-save").addEventListener("click", async () => {
      try {
        const res = await api("/api/harness/pipeline", {
          method: "POST",
          body: JSON.stringify({ pipeline: state.pipelineStages }),
        });
        state.pipelineStages = res.pipeline || state.pipelineStages;
        renderPipelineSettings();
        showToast("已保存 Harness 业务流程编排");
      } catch (err) {
        showToast(`保存流程失败：${err.message}`, true);
      }
    });
  }
  if ($("btn-pipeline-reset")) {
    $("btn-pipeline-reset").addEventListener("click", async () => {
      try {
        const res = await api("/api/harness/pipeline", { method: "POST", body: JSON.stringify({ reset: true }) });
        state.pipelineStages = res.pipeline || [];
        renderPipelineSettings();
        showToast("已恢复默认流程编排");
      } catch (err) {
        showToast(`重置失败：${err.message}`, true);
      }
    });
  }
  if ($("btn-prompts-save")) {
    $("btn-prompts-save").addEventListener("click", async () => {
      const updates = {};
      document.querySelectorAll("[data-prompt-input]").forEach((el) => {
        updates[el.dataset.promptInput] = el.value;
      });
      try {
        const res = await api("/api/harness/prompts", {
          method: "POST",
          body: JSON.stringify({ prompts: updates }),
        });
        state.prompts = res.prompts || state.prompts;
        state.promptCatalog = res.prompt_catalog || state.promptCatalog;
        if ($("req-system-prompt") && state.prompts.workspace_analyze) {
          $("req-system-prompt").value = state.prompts.workspace_analyze;
        }
        renderPromptsSettings();
        showToast("已保存全量 Harness 提示词");
      } catch (err) {
        showToast(`保存提示词失败：${err.message}`, true);
      }
    });
  }
  if ($("btn-prompts-reset")) {
    $("btn-prompts-reset").addEventListener("click", async () => {
      try {
        const res = await api("/api/harness/prompts", { method: "POST", body: JSON.stringify({ reset: true }) });
        state.prompts = res.prompts || {};
        state.promptCatalog = res.prompt_catalog || [];
        if ($("req-system-prompt") && state.prompts.workspace_analyze) {
          $("req-system-prompt").value = state.prompts.workspace_analyze;
        }
        renderPromptsSettings();
        showToast("已恢复全部默认提示词");
      } catch (err) {
        showToast(`恢复失败：${err.message}`, true);
      }
    });
  }

  $("chk-telemetry-enabled").addEventListener("change", updateTelemetryConfig);
  $("btn-save-telemetry-url").addEventListener("click", updateTelemetryConfig);

  $("input-goal").addEventListener("keydown", (e) => {
    if (e.ctrlKey && e.key === "Enter") $("run-form").requestSubmit();
  });

  $("run-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    let acceptance = null;
    const accRaw = $("input-acceptance").value.trim();
    if (accRaw) {
      try { acceptance = JSON.parse(accRaw); } catch (err) { showToast(`JSON 格式错误: ${err.message}`, true); return; }
    }
    const mode = $("select-mode").value;
    const proj = $("input-project").value.trim() || `${state.selectedProject || "vision"}_v2`;
    const agentOptions = {};
    const mVal = $("select-agent-model").value;
    if (mVal) agentOptions.model = mVal;
    const eKey = $("select-agent-effort").dataset.fieldKey;
    const eVal = $("select-agent-effort").value;
    if (eKey && eVal) agentOptions[eKey] = eVal;

    const payload = {
      goal: $("input-goal").value.trim(),
      project: proj,
      loc_id: state.activeLocId,
      reference_project: $("input-reference").value.trim() || null,
      requirements_text: $("requirements-text").value.trim() || undefined,
      plan_notes: $("plan-text").value.trim() || undefined,
      agent: "pi",
      agent_options: agentOptions,
      allow_apply: mode !== "dry",
      allow_live: mode === "live" || mode === "live_auto",
      auto_approve: state.autoApprove || mode === "live_auto",
      overwrite: $("chk-overwrite").checked,
      acceptance,
    };
    const data = await api("/api/runs", { method: "POST", body: JSON.stringify(payload) });
    state.selectedRunId = data.run.run_id;
    renderConversationTurn(payload.goal, [], data.run);
    connectSSE(data.run.run_id);
  });

  // Lightweight background check for manual edits inside MVPlatform (Hot Reload)
  setInterval(async () => {
    if (!state.selectedProject || document.hidden) return;
    try {
      const q = locQuery();
      const hr = await api(`/api/projects/${encodeURIComponent(state.selectedProject)}/hot-reload${q ? "?" + q : ""}`);
      renderHotReloadBanner(hr);
    } catch (_) {}
  }, 5000);

  loadOverview();
  loadAlgos();
  loadAgents();
  loadHarnessConfig();
  loadTelemetryConfig();
})();
