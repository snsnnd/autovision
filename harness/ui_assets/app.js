(() => {
  const state = {
    agent: "cc",
    agentsMeta: {},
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
    galleryImages: [],
    galleryIdx: 0,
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
        openRightPane("requirements");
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
        <h4>组件库归属与工程模板</h4>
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
    $("algo-modal").classList.remove("hidden");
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
    const expEl = $("brief-export-preview");
    if (expEl) expEl.innerHTML = "";

    try {
      const q = locQuery();
      const data = await api(`/api/projects/${encodeURIComponent(projName)}${q ? "?" + q : ""}`, {
        signal: state.projectAbortCtrl.signal,
      });
      if (state.projectLoadSeq !== mySeq) return;
      renderRequirementsPanel(data);
      if ($("panel-images") && $("panel-images").classList.contains("active")) {
        loadGallery({ live: false });
      }
    } catch (err) {
      if (err && err.name === "AbortError") return;
      if (state.projectLoadSeq !== mySeq) return;
      const topoWrap = $("req-topo-wrap");
      if (topoWrap) topoWrap.innerHTML = `<div class="empty-note">${esc(err.message)}</div>`;
    }
  }

  function renderTopologySvg(routes) {
    const edges = [];
    const nodeList = [];
    const seen = new Set();
    const addNode = (n) => {
      if (n && !seen.has(n)) { seen.add(n); nodeList.push(n); }
    };
    for (const r of routes || []) {
      const [src, srcSlot] = String(r.source || "").split(":");
      addNode(src);
      for (const t of r.targets || []) {
        const [dst, dstSlot] = String(t || "").split(":");
        addNode(dst);
        if (src && dst) edges.push({ src, srcSlot: srcSlot || "", dst, dstSlot: dstSlot || "" });
      }
    }
    if (!nodeList.length) return `<div class="empty-note">暂无数据流连线</div>`;

    // Kahn topological layering so DAG branches flow cleanly left -> right without overlap
    const inDeg = Object.fromEntries(nodeList.map((n) => [n, 0]));
    const adj = Object.fromEntries(nodeList.map((n) => [n, []]));
    for (const e of edges) {
      adj[e.src].push(e.dst);
      inDeg[e.dst] = (inDeg[e.dst] || 0) + 1;
    }
    const level = Object.fromEntries(nodeList.map((n) => [n, 0]));
    const q = nodeList.filter((n) => inDeg[n] === 0);
    const visited = new Set();
    while (q.length) {
      const u = q.shift();
      visited.add(u);
      for (const v of adj[u]) {
        level[v] = Math.max(level[v], level[u] + 1);
        inDeg[v] -= 1;
        if (inDeg[v] === 0) q.push(v);
      }
    }
    let fallbackCol = Math.max(0, ...Object.values(level));
    for (const n of nodeList) {
      if (!visited.has(n)) {
        level[n] = fallbackCol;
        fallbackCol += 1;
      }
    }

    const cols = {};
    for (const n of nodeList) {
      const c = level[n] || 0;
      (cols[c] = cols[c] || []).push(n);
    }
    const colIds = Object.keys(cols).map(Number).sort((a, b) => a - b);
    const maxRows = Math.max(1, ...colIds.map((c) => cols[c].length));

    const NODE_W = 148;
    const NODE_H = 36;
    const COL_GAP = 56;
    const ROW_GAP = 18;
    const PAD_X = 16;
    const PAD_Y = 26;
    const canvasH = Math.max(106, PAD_Y * 2 + maxRows * NODE_H + (maxRows - 1) * ROW_GAP);
    const canvasW = Math.max(360, PAD_X * 2 + colIds.length * NODE_W + Math.max(0, colIds.length - 1) * COL_GAP);

    const pos = {};
    for (const c of colIds) {
      const list = cols[c];
      const colH = list.length * NODE_H + (list.length - 1) * ROW_GAP;
      const startY = (canvasH - colH) / 2;
      list.forEach((n, r) => {
        pos[n] = {
          col: c,
          row: r,
          x: PAD_X + c * (NODE_W + COL_GAP),
          y: startY + r * (NODE_H + ROW_GAP),
          w: NODE_W,
          h: NODE_H,
        };
      });
    }

    const paths = edges.map((e) => {
      const s = pos[e.src];
      const d = pos[e.dst];
      if (!s || !d) return "";
      const x1 = s.x + s.w;
      const y1 = s.y + s.h / 2;
      const x2 = d.x - 4;
      const y2 = d.y + d.h / 2;
      const title = `${e.src}:${e.srcSlot} -> ${e.dst}:${e.dstSlot}`;
      let dPath;
      if (d.col > s.col + 1) {
        const arc = (s.row % 2 === 0 ? -34 : 34);
        dPath = `M ${x1} ${y1} C ${x1 + 36} ${y1 + arc}, ${x2 - 36} ${y2 + arc}, ${x2} ${y2}`;
      } else if (d.col <= s.col) {
        dPath = `M ${x1} ${y1} C ${x1 + 30} ${y1 - 48}, ${x2 - 30} ${y2 - 48}, ${x2} ${y2}`;
      } else {
        const dx = Math.max(24, (x2 - x1) * 0.5);
        dPath = `M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`;
      }
      return `<path d="${dPath}" stroke="var(--accent)" stroke-width="1.6" fill="none" marker-end="url(#topo-arrow)"><title>${esc(title)}</title></path>`;
    }).join("");

    const rects = nodeList.map((n) => {
      const p = pos[n];
      const label = n.length > 16 ? `${n.slice(0, 15)}…` : n;
      return `
        <g>
          <title>${esc(n)}</title>
          <rect x="${p.x}" y="${p.y}" width="${p.w}" height="${p.h}" rx="8" fill="var(--bg-card)" stroke="var(--border-strong)"/>
          <text x="${p.x + p.w / 2}" y="${p.y + 22}" text-anchor="middle" fill="var(--text)" font-size="11" font-family="sans-serif">${esc(label)}</text>
        </g>`;
    }).join("");

    return `
      <svg width="${canvasW}" height="${canvasH}" viewBox="0 0 ${canvasW} ${canvasH}">
        <defs>
          <marker id="topo-arrow" markerWidth="7" markerHeight="7" refX="5.5" refY="3.5" orient="auto">
            <path d="M 0 0 L 7 3.5 L 0 7 z" fill="var(--accent)"/>
          </marker>
        </defs>
        ${paths}${rects}
      </svg>`;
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
    const routes = projData.routes || [];
    const topoWrap = $("req-topo-wrap");
    if (topoWrap) topoWrap.innerHTML = renderTopologySvg(routes);

    const ws = projData.workspace || {};
    $("requirements-text").value = ws.requirements_text || "";
    $("plan-text").value = ws.plan_notes || "";
    const badge = $("req-confirm-badge");
    if (badge) {
      badge.textContent = ws.confirmed ? `已确认 (${ws.confirmed_at || ""})` : "待确认";
      badge.className = `status-chip ${ws.confirmed ? "ok" : "warn"}`;
    }
    renderChangelog(ws.changelog || []);
    renderHotReloadBanner(projData.hot_reload || null);
  }

  function renderGalleryFrame() {
    const imgs = state.galleryImages || [];
    const viewer = $("image-viewer");
    const counter = $("image-counter");
    const info = $("image-info");
    if (!imgs.length) {
      viewer.innerHTML = `<div class="empty-note">暂无图像（可运行宿主后点「实时抓帧」，或检查工程虚拟相机图像目录）</div>`;
      if (counter) counter.textContent = "0 / 0";
      if (info) info.textContent = "暂无图像";
      return;
    }
    const idx = Math.max(0, Math.min(state.galleryIdx, imgs.length - 1));
    state.galleryIdx = idx;
    const cur = imgs[idx];
    const url = `/api/artifact?path=${encodeURIComponent(cur.path)}&t=${Math.floor((cur.mtime || 0) * 1000)}`;
    viewer.innerHTML = `<img src="${url}" alt="${esc(cur.name)}" title="点击新窗口查看原图" onclick="window.open('${url}','_blank')" />`;
    if (counter) counter.textContent = `${idx + 1} / ${imgs.length}`;
    const kb = cur.size_bytes ? `${(cur.size_bytes / 1024).toFixed(1)} KB` : "";
    const dims = (cur.width && cur.height) ? `${cur.width}×${cur.height} · ` : "";
    const mtime = cur.mtime ? new Date(cur.mtime * 1000).toLocaleString("zh-CN") : "";
    if (info) info.textContent = `${cur.source || "图像"} · ${cur.name} · ${dims}${kb} · ${mtime}`;
  }

  async function loadGallery({ live = false } = {}) {
    const proj = state.selectedProject;
    if (!proj) { showToast("请先选择一个工程", true); return; }
    $("image-info").textContent = live ? "正在从宿主 WebApi 抓帧..." : "正在加载工程图像...";
    try {
      const params = new URLSearchParams({ project: proj, live: live ? "1" : "0" });
      if (state.activeLocId) params.set("loc_id", state.activeLocId);
      const data = await api(`/api/snap?${params.toString()}`);
      state.galleryImages = data.images || [];
      state.galleryIdx = 0;
      renderGalleryFrame();
      const attrs = data.live_attrs || {};
      const attrKeys = Object.keys(attrs);
      $("image-attrs").innerHTML = attrKeys.length
        ? `<pre class="brief-md">${esc(JSON.stringify(attrs, null, 2))}</pre>`
        : (data.live_error && live ? `<div class="muted" style="font-size:11.5px;color:var(--warn);">实时抓帧提示：${esc(data.live_error)}</div>` : "");
    } catch (err) {
      $("image-info").textContent = `加载失败: ${err.message}`;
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
    openRightPane("requirements");
    const box = $("brief-export-preview");
    box.innerHTML = `<div class="card"><div class="muted">正在按当前需求与最新工程 XML 生成交付简报并打包...</div></div>`;
    try {
      const res = await api(`/api/projects/${encodeURIComponent(proj)}/share`, {
        method: "POST",
        body: JSON.stringify({
          loc_id: state.activeLocId,
          goal: $("requirements-text").value.trim(),
        }),
      });
      box.innerHTML = `
        <div class="card">
          <div class="card-head-row">
            <h4>导出成果：交付简报与共享包</h4>
            <span class="status-chip ok">已生成</span>
          </div>
          <div class="mono muted" style="font-size:11.5px;margin-bottom:8px;word-break:break-all;">共享目录: ${esc(res.share_dir)}</div>
          <div class="md-view">${renderMarkdown(res.brief_markdown || "")}</div>
        </div>`;
      showToast(`共享包与交付简报已导出到 ${res.share_dir}`);
    } catch (err) {
      box.innerHTML = `<div class="card" style="color:var(--err);">导出失败：${esc(err.message)}</div>`;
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

  document.querySelectorAll("#right-menu .rtab").forEach((btn) => {
    btn.addEventListener("click", () => {
      switchRightPanel(btn.dataset.panel);
      if (btn.dataset.panel === "images" && state.selectedProject) loadGallery({ live: false });
    });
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
  $("btn-close-algo").addEventListener("click", () => $("algo-modal").classList.add("hidden"));
  $("btn-run-diagnose").addEventListener("click", runDiagnose);
  $("btn-export-share").addEventListener("click", exportShare);
  $("btn-save-workspace").addEventListener("click", async () => {
    await saveWorkspaceEdits({ confirmed: false });
    showToast("需求与方案修订已保存");
  });
  $("btn-confirm-requirements").addEventListener("click", async () => {
    await saveWorkspaceEdits({ confirmed: true });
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
    renderChangelog((out.workspace || {}).changelog || []);
    renderHotReloadBanner(null);
    showToast("已同步 MVP 热更新为当前最新基准");
  });
  $("btn-inject-hr").addEventListener("click", () => {
    const txt = ($("hot-reload-detail").textContent || "").trim();
    if (!txt) return;
    const cur = $("plan-text").value.trim();
    $("plan-text").value = cur ? `${cur}\n[MVP热更新] ${txt}` : `[MVP热更新] ${txt}`;
    showToast("已将 MVP 改动摘要追加到方案要点");
  });
  $("btn-snap-latest").addEventListener("click", snapLatestImage);
  $("btn-snap-refresh").addEventListener("click", () => loadGallery({ live: false }));
  $("btn-img-prev").addEventListener("click", () => {
    if (state.galleryIdx > 0) { state.galleryIdx -= 1; renderGalleryFrame(); }
  });
  $("btn-img-next").addEventListener("click", () => {
    if (state.galleryIdx + 1 < state.galleryImages.length) { state.galleryIdx += 1; renderGalleryFrame(); }
  });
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
    if (data.default_agent && state.agentsMeta[data.default_agent]) {
      state.agent = data.default_agent;
    }
    $("select-agent").value = state.agent;
    renderQuickAgentControls();
    renderAgentSettingsPanel();
  }

  function renderQuickAgentControls() {
    const meta = state.agentsMeta[state.agent];
    const modelSel = $("select-agent-model");
    const effSel = $("select-agent-effort");
    if (!meta) {
      modelSel.innerHTML = `<option value="">默认模型</option>`;
      effSel.classList.add("hidden");
      return;
    }
    const fields = meta.fields || [];
    const modelField = fields.find((f) => f.key === "model");
    const effField = fields.find((f) => f.key === "effort" || f.key === "thinking");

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
        `<option value="${esc(o)}">${o ? `深度: ${esc(o)}` : `深度: ${esc(effField.native_default || "auto")}`}</option>`
      ).join("");
      effSel.value = effField.value || "";
      effSel.classList.remove("hidden");
    } else {
      effSel.classList.add("hidden");
    }
  }

  function renderAgentSettingsPanel() {
    const cardsEl = $("agent-cards-list");
    const summaryEl = $("agent-native-summary");
    const fieldsEl = $("agent-fields-container");
    if (!cardsEl || !summaryEl || !fieldsEl) return;

    const list = Object.values(state.agentsMeta);
    cardsEl.innerHTML = list.map((a) => `
      <button type="button" class="layout-card ${a.id === state.agent ? "active" : ""}" data-agent-card="${esc(a.id)}">
        <strong>${esc(a.label)}</strong>
        <span><span class="dot ${a.installed ? "ok" : ""}"></span> ${a.installed ? "本机已就绪" : "未检测到命令"}</span>
      </button>`).join("");

    cardsEl.querySelectorAll("[data-agent-card]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.agent = btn.dataset.agentCard;
        $("select-agent").value = state.agent;
        renderQuickAgentControls();
        renderAgentSettingsPanel();
      });
    });

    const cur = state.agentsMeta[state.agent];
    if (!cur) return;
    summaryEl.innerHTML = `
      <h4>原生环境与继承配置</h4>
      <div class="mono" style="font-size:11.5px;">可执行文件: ${esc(cur.executable || "未安装")}</div>
      <div class="mono muted" style="font-size:11.5px;margin-top:3px;">原生配置: ${esc(cur.native_config_path)}</div>
      <div class="mono muted" style="font-size:11.5px;margin-top:3px;">继承摘要: ${esc(JSON.stringify(cur.native_summary || {}))}</div>`;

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
      return `
        <div class="agent-field">
          <label>${esc(f.label)}</label>
          <input type="${f.type === "number" ? "number" : "text"}" class="input-clean" data-agent-field="${esc(f.key)}" value="${esc(val)}" placeholder="${esc(f.placeholder || "")}" />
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
          agent: state.agent,
          default_agent: state.agent,
          values,
          sync_native: $("chk-sync-native").checked,
        }),
      });
      state.agentsMeta = res.agents || state.agentsMeta;
      renderQuickAgentControls();
      renderAgentSettingsPanel();
      showToast(res.native_synced ? "已保存工作台配置并同步写回原生配置" : "已保存智能体配置");
    } catch (err) {
      showToast(`保存失败：${err.message}`, true);
    }
  });

  $("select-agent").addEventListener("change", () => {
    state.agent = $("select-agent").value;
    renderQuickAgentControls();
    renderAgentSettingsPanel();
  });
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
      agent: $("select-agent").value,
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
  loadTelemetryConfig();
})();
