/* 绣花断线补绣台 —— 纯原生 JS，无构建步骤、无外部依赖。 */
(() => {
  "use strict";

  const PALETTE = [
    "#e53935", "#1e88e5", "#43a047", "#fb8c00",
    "#8e24aa", "#00897b", "#d81b60", "#546e7a",
    "#c0ca33", "#6d4c41",
  ];
  const KIND_JUMP = 1, KIND_CC = 2, KIND_END = 3;

  const $ = (id) => document.getElementById(id);
  const els = {
    dropzone: $("dropzone"), fileInput: $("fileInput"), fileInfo: $("fileInfo"),
    fileName: $("fileName"), fileSize: $("fileSize"), clearFileBtn: $("clearFileBtn"),
    provBadge: $("provenanceBadge"),
    count: $("needleCount"), countMinus: $("countMinus"), countPlus: $("countPlus"),
    analyzeBtn: $("analyzeBtn"), presetChips: $("presetChips"),
    sampleList: $("sampleList"),
    errorPanel: $("errorPanel"), errorTitle: $("errorTitle"), errorMessage: $("errorMessage"),
    truncBox: $("truncationBox"), posTableBody: $("posTableBody"), errorClearBtn: $("errorClearBtn"),
    emptyState: $("emptyState"), resultPanel: $("resultPanel"), planStatus: $("planStatus"),
    nextNeedle: $("nextNeedle"), nextSegment: $("nextSegment"), repairNeedles: $("repairNeedles"),
    planSummary: $("planSummary"),
    metaTotal: $("metaTotal"), metaCompleted: $("metaCompleted"), metaJoinStart: $("metaJoinStart"),
    metaNextPoint: $("metaNextPoint"), metaPosJumps: $("metaPosJumps"), metaSuffixCc: $("metaSuffixCc"),
    downloadBtn: $("downloadBtn"), downloadStatus: $("downloadStatus"),
    chainBox: $("chainBox"), loadRepairBtn: $("loadRepairBtn"),
    svg: $("previewSvg"), legend: $("legend"), segTableBody: $("segTableBody"),
    toastWrap: $("toastWrap"),
  };

  const state = {
    file: null,
    analysis: null,
    manifest: null,
    busy: false,
    analyzeTimer: null,
    lastRepairBlob: null,
    lastRepairName: null,
  };

  // ---------------------------------------------------------------- utils
  const fmtSize = (n) => {
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
    return `${(n / 1024 / 1024).toFixed(2)} MB`;
  };
  const mm = (units) => (units / 10).toFixed(1);
  const segColor = (segNo1Based) => PALETTE[(segNo1Based - 1) % PALETTE.length];
  const escapeHtml = (s) => String(s).replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  function toast(message, type = "ok", ttl = 3600) {
    const node = document.createElement("div");
    node.className = `toast ${type === "ok" ? "" : type}`;
    node.textContent = message;
    els.toastWrap.appendChild(node);
    setTimeout(() => { node.style.opacity = "0"; node.style.transition = "opacity .3s"; }, ttl - 300);
    setTimeout(() => node.remove(), ttl);
  }

  // ---------------------------------------------------------------- samples
  async function loadManifest() {
    try {
      const resp = await fetch("/api/samples");
      state.manifest = await resp.json();
      renderSampleList();
    } catch (e) {
      els.sampleList.innerHTML = `<p class="muted">样例清单加载失败：${escapeHtml(e.message)}</p>`;
    }
  }

  function renderSampleList() {
    const samples = (state.manifest && state.manifest.samples) || [];
    if (!samples.length) {
      els.sampleList.innerHTML = `<p class="muted">未发现随附样例。</p>`;
      return;
    }
    const order = { good: 0, repair: 1, truncated: 2 };
    const sorted = [...samples].sort((a, b) => (order[a.kind] ?? 9) - (order[b.kind] ?? 9));
    els.sampleList.innerHTML = "";
    for (const s of sorted) {
      const item = document.createElement("div");
      item.className = `sample-item ${s.kind === "truncated" ? "truncated" : s.kind === "repair" ? "repair" : ""}`;
      const tagText = s.kind === "good" ? "原始花样" : s.kind === "repair" ? "补绣件" : "截断副本";
      let meta = `${escapeHtml(s.file)} · ${fmtSize(s.size || 0)}`;
      if (s.counts) {
        meta += ` · ${s.counts.needles ?? "?"} 针`;
        if (s.counts.segments) meta += ` · ${s.counts.segments} 色段`;
        if (s.counts.jumps !== undefined) meta += ` · ${s.counts.jumps} 跳针`;
        if (s.counts.color_changes !== undefined) meta += ` · ${s.counts.color_changes} 换色`;
      }
      if (s.truncation && s.truncation.expected_position) {
        const p = s.truncation.expected_position;
        meta += `<br>预期截断位置：偏移 ${p.offset}（${p.hex}）· 记录序号 ${p.record_index}`;
      }
      item.innerHTML = `
        <div class="sample-item-top">
          <span class="sample-kind-tag kind-${s.kind}">${tagText}</span>
          <div>
            <p class="sample-title">${escapeHtml(s.title || s.file)}</p>
            <p class="sample-desc">${escapeHtml(s.description || "")}</p>
          </div>
        </div>
        <p class="sample-meta">${meta}</p>
        <div class="sample-actions">
          <button type="button" class="sample-load-btn" data-file="${escapeHtml(s.file)}" data-kind="${s.kind}">
            ${s.kind === "truncated" ? "载入并查看截断位置" : s.kind === "repair" ? "载入补绣件续绣" : "载入该花样"}
          </button>
        </div>`;
      item.querySelector(".sample-load-btn").addEventListener("click", () => loadSample(s));
      els.sampleList.appendChild(item);
    }
  }

  async function loadSample(entry) {
    const btn = els.sampleList.querySelector(`button[data-file="${CSS.escape(entry.file)}"]`);
    const originalLabel = btn ? btn.textContent : "载入";
    if (btn) { btn.disabled = true; btn.textContent = "加载中…"; }
    try {
      const resp = await fetch(`/samples/${encodeURIComponent(entry.file)}`);
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const blob = await resp.blob();
      const file = new File([blob], entry.file, { type: "application/octet-stream" });
      els.count.value = "0";
      setFile(file);
      if (entry.kind === "truncated") {
        toast(`已载入截断副本 ${entry.file}，正在定位截断处…`, "warn");
      } else if (entry.kind === "repair") {
        toast(`已载入补绣件 ${entry.file}，可填入本轮落针数继续续绣`, "ok");
      } else {
        toast(`已载入样例 ${entry.file}`, "ok");
      }
    } catch (e) {
      toast(`样例加载失败：${e.message}`, "error");
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = originalLabel; }
    }
  }

  // ---------------------------------------------------------------- file
  function setFile(file) {
    state.file = file;
    state.analysis = null;
    els.fileInput.value = "";
    els.fileName.textContent = file.name;
    els.fileSize.textContent = `${fmtSize(file.size)} · ${file.type || "application/octet-stream"}`;
    els.fileInfo.hidden = false;
    els.provBadge.hidden = true;
    els.presetChips.innerHTML = "";
    els.chainBox.hidden = true;
    hideError();
    analyze();
  }

  function clearFile() {
    state.file = null;
    state.analysis = null;
    els.fileInput.value = "";
    els.fileInfo.hidden = true;
    els.resultPanel.hidden = true;
    els.errorPanel.hidden = true;
    els.emptyState.hidden = false;
    els.presetChips.innerHTML = "";
    els.chainBox.hidden = true;
  }

  function bindDropzone() {
    const dz = els.dropzone;
    dz.addEventListener("click", () => els.fileInput.click());
    dz.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); els.fileInput.click(); }
    });
    els.fileInput.addEventListener("change", () => {
      if (els.fileInput.files && els.fileInput.files[0]) setFile(els.fileInput.files[0]);
    });
    ["dragenter", "dragover"].forEach((ev) => dz.addEventListener(ev, (e) => {
      e.preventDefault(); dz.classList.add("dragover");
    }));
    ["dragleave", "drop"].forEach((ev) => dz.addEventListener(ev, (e) => {
      e.preventDefault(); dz.classList.remove("dragover");
    }));
    dz.addEventListener("drop", (e) => {
      const f = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
      if (f) setFile(f);
    });
    els.clearFileBtn.addEventListener("click", clearFile);
    els.errorClearBtn.addEventListener("click", clearFile);
  }

  // ---------------------------------------------------------------- analyze
  function currentCount() {
    const v = parseInt(els.count.value, 10);
    return Number.isFinite(v) && v >= 0 ? v : 0;
  }

  function scheduleAnalyze() {
    clearTimeout(state.analyzeTimer);
    state.analyzeTimer = setTimeout(analyze, 220);
  }

  async function analyze() {
    if (!state.file) return;
    const k = currentCount();
    state.busy = true;
    els.analyzeBtn.disabled = true;
    els.downloadBtn.disabled = true;
    els.analyzeBtn.textContent = "分析中…";
    try {
      const fd = new FormData();
      fd.append("file", state.file, state.file.name);
      fd.append("needle_count", String(k));
      const resp = await fetch("/api/analyze", { method: "POST", body: fd });
      const data = await resp.json().catch(() => null);
      if (!resp.ok || !data || !data.ok) {
        showError((data && data.error) || { code: "BAD_RESPONSE", message: `分析失败（HTTP ${resp.status}）` });
        state.analysis = null;
        return;
      }
      state.analysis = data;
      hideError();
      renderAnalysis(data);
    } catch (e) {
      showError({ code: "NETWORK", message: `无法连接补绣台服务：${e.message}` });
      state.analysis = null;
    } finally {
      state.busy = false;
      els.analyzeBtn.disabled = false;
      els.analyzeBtn.textContent = "分析";
      if (state.analysis && !state.analysis.plan.finished) els.downloadBtn.disabled = false;
    }
  }

  // ---------------------------------------------------------------- render
  function renderAnalysis(a) {
    els.emptyState.hidden = true;
    els.errorPanel.hidden = true;
    els.resultPanel.hidden = false;
    els.chainBox.hidden = true;

    // 溯源徽标
    const p = a.provenance || {};
    if (p.kind === "repair") {
      els.provBadge.hidden = false;
      els.provBadge.classList.add("repair");
      els.provBadge.textContent =
        `补绣文件（无原档可续）· 本台第 1 针 ↔ 原花样第 ${p.base_needle} 针 / 第 ${p.base_segment} 色段`;
    } else {
      els.provBadge.hidden = false;
      els.provBadge.classList.remove("repair");
      els.provBadge.textContent = "原始 Tajima DST 花样";
    }

    const plan = a.plan;
    els.metaTotal.textContent = `${a.counts.needles} 针 / ${a.counts.segments} 色段 / ${a.counts.jumps} 跳针 / ${a.counts.color_changes} 换色`;
    els.metaCompleted.textContent = String(plan.completed);

    if (plan.finished) {
      els.planStatus.textContent = "全部针迹已完成";
      els.planStatus.classList.add("done");
      els.nextNeedle.textContent = "—";
      els.nextSegment.textContent = "—";
      els.repairNeedles.textContent = "0";
      els.planSummary.textContent =
        `落针数 K=${plan.completed} 已等于文件总落针数 ${plan.total_needles}，花样已全部绣完，无需补绣。`;
      els.metaJoinStart.textContent = "—";
      els.metaNextPoint.textContent = "—";
      els.metaPosJumps.textContent = "0";
      els.metaSuffixCc.textContent = "0";
      els.downloadBtn.disabled = true;
      renderSegmentTable(a, null);
      renderPreview(a, null);
      renderChips(a);
      return;
    }

    els.planStatus.textContent = `断点 K=${plan.completed} · 可补绣`;
    els.planStatus.classList.remove("done");
    els.nextNeedle.textContent = String(plan.next_needle_no);
    els.nextSegment.textContent = String(plan.next_segment_no);
    els.repairNeedles.textContent = String(plan.repair_needles);
    els.planSummary.textContent =
      `已完成 ${plan.completed} 落针，下一针是本文件第 ${plan.next_local_needle_no} 针，` +
      `在原花样中为第 ${plan.next_needle_no} 针、属于第 ${plan.next_segment_no} 色段。` +
      `补绣件将先抬针移动 ${plan.positioning_jump_records} 段定位跳针到接针起点，` +
      `再逐字节复刻原针迹，后续 ${plan.suffix_color_changes} 次换色仍在原位置停机。`;
    els.metaJoinStart.textContent = `(${mm(plan.join_start[0])}, ${mm(plan.join_start[1])}) mm`;
    els.metaNextPoint.textContent = `(${mm(plan.next_point[0])}, ${mm(plan.next_point[1])}) mm`;
    els.metaPosJumps.textContent = String(plan.positioning_jump_records);
    els.metaSuffixCc.textContent = String(plan.suffix_color_changes);
    els.downloadBtn.disabled = false;

    renderSegmentTable(a, plan.next_segment_no);
    renderPreview(a, plan);
    renderLegend(a, plan);
    renderChips(a);
  }

  function renderSegmentTable(a, highlightOrigSeg) {
    const tbody = els.segTableBody;
    tbody.innerHTML = "";
    for (const s of a.segments) {
      const tr = document.createElement("tr");
      if (highlightOrigSeg != null && s.original_segment_no === highlightOrigSeg) tr.className = "highlight";
      const color = segColor(s.segment_no);
      tr.innerHTML = `
        <td><span class="seg-dot" style="background:${color}"></span>第 ${s.original_segment_no} 段${
          a.provenance.kind === "repair" && s.original_segment_no !== s.segment_no ? `（本文件第 ${s.segment_no} 段）` : ""
        }</td>
        <td>第 ${s.segment_no} 段</td>
        <td>第 ${s.original_needle_start} – ${s.original_needle_end} 针${
          s.original_needle_start !== s.needle_start ? `（本文件 ${s.needle_start}–${s.needle_end}）` : ""
        }</td>
        <td>${s.needle_count}</td>
        <td>${s.color_change_after ? '<span class="tag-yes">是 · 原位置换色</span>' : '<span class="tag-no">段末无换色（结束）</span>'}</td>`;
      tbody.appendChild(tr);
    }
  }

  function renderChips(a) {
    const wrap = els.presetChips;
    wrap.innerHTML = "";
    const fileName = state.file ? state.file.name : "";
    const manifestEntry = state.manifest && state.manifest.samples.find((s) => s.file === fileName);
    let chips = [];
    if (manifestEntry && Array.isArray(manifestEntry.presets) && manifestEntry.presets.length) {
      chips = manifestEntry.presets.map((p) => ({ label: p.label, k: p.completed }));
    } else {
      chips.push({ label: "从头（0 针）", k: 0 });
      for (const s of a.segments) {
        if (s.color_change_after) chips.push({ label: `第 ${s.needle_end} 针后 · 色段边界`, k: s.needle_end });
      }
      if (a.counts.needles > 1) chips.push({ label: `末针前（${a.counts.needles - 1}）`, k: a.counts.needles - 1 });
    }
    for (const c of chips) {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "chip" + (c.k === currentCount() ? " active" : "");
      b.textContent = c.label;
      b.addEventListener("click", () => {
        els.count.value = String(c.k);
        for (const x of wrap.querySelectorAll(".chip")) x.classList.remove("active");
        b.classList.add("active");
        analyze();
      });
      wrap.appendChild(b);
    }
  }

  // ---------------------------------------------------------------- SVG
  function renderPreview(a, plan) {
    const W = 760, H = 460, PAD = 54;
    const [minx, miny, maxx, maxy] = a.bounds;
    const spanX = maxx - minx || 1;
    const spanY = maxy - miny || 1;
    const scale = Math.min((W - 2 * PAD) / spanX, (H - 2 * PAD) / spanY);
    const x0 = PAD + ((W - 2 * PAD) - spanX * scale) / 2;
    const y0 = PAD + ((H - 2 * PAD) - spanY * scale) / 2;
    const X = (x) => x0 + (x - minx) * scale;
    const Y = (y) => y0 + (maxy - y) * scale;
    const pt = (x, y) => `${X(x).toFixed(1)},${Y(y).toFixed(1)}`;

    const parts = [];

    // 原点
    if (minx <= 0 && maxx >= 0 && miny <= 0 && maxy >= 0) {
      const ox = X(0), oy = Y(0);
      parts.push(`<g class="origin">
        <line class="origin-mark" x1="${ox - 7}" y1="${oy}" x2="${ox + 7}" y2="${oy}"/>
        <line class="origin-mark" x1="${ox}" y1="${oy - 7}" x2="${ox}" y2="${oy + 7}"/>
        <text class="svg-label-origin" x="${ox + 9}" y="${oy + 4}">原点 (0,0)</text>
      </g>`);
    }

    const track = a.track || [];
    // 跳针虚线（每条 jump 记录从前一累计点到该记录终点）
    for (let i = 0; i < track.length; i++) {
      const t = track[i];
      if (t.k === KIND_JUMP) {
        const prev = i === 0 ? [0, 0] : [track[i - 1].x, track[i - 1].y];
        parts.push(`<line class="jump-line" x1="${X(prev[0]).toFixed(1)}" y1="${Y(prev[1]).toFixed(1)}"
          x2="${X(t.x).toFixed(1)}" y2="${Y(t.y).toFixed(1)}"><title>跳针（抬针移动）</title></line>`);
      } else if (t.k === KIND_CC) {
        const cx = X(t.x), cy = Y(t.y), r = 5;
        parts.push(`<rect class="cc-marker" x="${(cx - r).toFixed(1)}" y="${(cy - r).toFixed(1)}"
          width="${2 * r}" height="${2 * r}" transform="rotate(45 ${cx.toFixed(1)} ${cy.toFixed(1)})">
          <title>换色指令（色段边界）</title></rect>`);
      }
    }

    // 普通针迹：按连续 stitch 记录分段着色
    let run = null;
    const flush = () => {
      if (!run) return;
      const color = segColor(run.seg);
      parts.push(`<path d="${run.d}" fill="none" stroke="${color}" stroke-width="2.1"
        stroke-linecap="round" stroke-linejoin="round" opacity="0.92"><title>第 ${run.seg} 色段针迹</title></path>`);
      run = null;
    };
    for (let i = 0; i < track.length; i++) {
      const t = track[i];
      if (t.k === 0) {
        if (!run || run.seg !== t.seg) { flush(); run = { seg: t.seg || 1, d: "" }; }
        const prev = i === 0 ? [0, 0] : [track[i - 1].x, track[i - 1].y];
        if (!run.d) run.d = `M ${pt(prev[0], prev[1])} L ${pt(t.x, t.y)}`;
        else run.d += ` L ${pt(t.x, t.y)}`;
      } else {
        flush();
      }
    }
    flush();

    // 落针点
    for (const t of track) {
      if (t.k === 0) {
        parts.push(`<circle cx="${X(t.x).toFixed(1)}" cy="${Y(t.y).toFixed(1)}" r="1.7"
          fill="${segColor(t.seg || 1)}" opacity="0.85"/>`);
      }
    }

    // 补绣接针路径与标记
    if (plan && !plan.finished && plan.positioning_track && plan.positioning_track.length > 1) {
      const d = plan.positioning_track.map((p, i) => `${i === 0 ? "M" : "L"} ${pt(p[0], p[1])}`).join(" ");
      parts.push(`<path class="route-line" d="${d}"><title>补绣件原点抬针定位路径</title></path>`);
      const [jsx, jsy] = plan.join_start;
      parts.push(`<circle class="join-marker" cx="${X(jsx).toFixed(1)}" cy="${Y(jsy).toFixed(1)}" r="6.5">
        <title>接针起点（第一针起点）</title></circle>`);
      parts.push(`<text class="svg-label-join" x="${(X(jsx) + 10).toFixed(1)}" y="${(Y(jsy) - 10).toFixed(1)}">接针起点</text>`);

      const [nx, ny] = plan.next_point;
      // 高亮第一针：起点 → 落点
      parts.push(`<line class="first-stitch-line" x1="${X(jsx).toFixed(1)}" y1="${Y(jsy).toFixed(1)}"
        x2="${X(nx).toFixed(1)}" y2="${Y(ny).toFixed(1)}"><title>补绣第一针（与原样同记录）</title></line>`);
      parts.push(`<circle class="marker-pulse" cx="${X(nx).toFixed(1)}" cy="${Y(ny).toFixed(1)}" r="6"/>`);
      parts.push(`<circle class="marker-core" cx="${X(nx).toFixed(1)}" cy="${Y(ny).toFixed(1)}" r="5.5">
        <title>下一针落点：原花样第 ${plan.next_needle_no} 针 / 第 ${plan.next_segment_no} 色段</title></circle>`);
      const label = `下一针 第${plan.next_needle_no}针 · 段${plan.next_segment_no}`;
      const lx = Math.min(X(nx) + 12, W - 210);
      const ly = Math.max(Y(ny) - 14, 18);
      parts.push(`<text class="svg-label" x="${lx.toFixed(1)}" y="${ly.toFixed(1)}">${escapeHtml(label)}</text>`);
    }

    els.svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
    els.svg.innerHTML = parts.join("");
  }

  function renderLegend(a, plan) {
    const items = [];
    for (const s of a.segments) {
      items.push(`<span class="legend-item"><span class="legend-swatch" style="background:${segColor(s.segment_no)}"></span>
        原第 ${s.original_segment_no} 色段（针 ${s.original_needle_start}–${s.original_needle_end}）</span>`);
    }
    items.push(`<span class="legend-item"><span class="legend-dash"></span>跳针（抬针移动）</span>`);
    items.push(`<span class="legend-item"><span class="legend-diamond"></span>换色</span>`);
    if (plan && !plan.finished) {
      items.push(`<span class="legend-item"><span class="legend-route"></span>补绣定位路径</span>`);
      items.push(`<span class="legend-item"><span class="legend-dot" style="background:#dc2626"></span>下一针落点</span>`);
    }
    els.legend.innerHTML = items.join("");
  }

  // ---------------------------------------------------------------- errors
  function showError(err) {
    els.resultPanel.hidden = true;
    els.emptyState.hidden = true;
    els.errorPanel.hidden = false;
    els.downloadBtn.disabled = true;
    const code = err && err.code ? err.code : "ERROR";
    els.errorTitle.textContent = code === "DST_TRUNCATED" ? "检测到 DST 针步记录截断" : "处理失败";
    els.errorMessage.textContent = (err && err.message) || "未知错误";
    if (code === "DST_TRUNCATED" && err.position) {
      const p = err.position;
      els.truncBox.hidden = false;
      const kindText = {
        partial_record: "残缺记录（3 字节记录未读全）",
        missing_end: "完整记录结束但缺少 0xF3 结束标记",
        header: "DST 头部不完整",
        internal: "内部边界错误",
      }[p.kind] || p.kind || "截断";
      const rows = [
        ["截断字节偏移", `${p.offset} 字节（十六进制 ${p.hex}）`],
        ["记录序号（从 0 开始）", p.record_index == null ? "—" : `第 ${p.record_index} 条`],
        ["残缺记录已读字节", p.bytes_available == null ? "—" : `${p.bytes_available} / 3 字节`],
        ["截断类型", kindText],
      ];
      els.posTableBody.innerHTML = rows.map(([k, v]) =>
        `<tr><th>${escapeHtml(k)}</th><td>${escapeHtml(String(v))}</td></tr>`).join("");
    } else {
      els.truncBox.hidden = true;
    }
  }

  function hideError() {
    els.errorPanel.hidden = true;
    els.truncBox.hidden = true;
  }

  // ---------------------------------------------------------------- download
  function parseFilename(disposition, fallback) {
    if (!disposition) return fallback;
    const star = /filename\*=UTF-8''([^;]+)/i.exec(disposition);
    if (star) { try { return decodeURIComponent(star[1]); } catch (_) { /* ignore */ } }
    const plain = /filename="?([^";]+)"?/i.exec(disposition);
    return plain ? plain[1] : fallback;
  }

  function triggerBrowserDownload(blob, name) {
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = name;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 4000);
  }

  async function downloadRepair() {
    if (!state.file) return;
    const k = currentCount();
    els.downloadBtn.disabled = true;
    els.downloadStatus.textContent = "正在生成补绣 DST…";
    els.downloadStatus.className = "download-status";
    try {
      const fd = new FormData();
      fd.append("file", state.file, state.file.name);
      fd.append("needle_count", String(k));
      const resp = await fetch("/api/repair", { method: "POST", body: fd });
      if (!resp.ok) {
        const data = await resp.json().catch(() => null);
        showError((data && data.error) || { code: "ERROR", message: `下载失败（HTTP ${resp.status}）` });
        els.downloadStatus.textContent = "";
        if (state.analysis && !state.analysis.plan.finished) els.downloadBtn.disabled = false;
        return;
      }
      const blob = await resp.blob();
      const nextNeedle = resp.headers.get("X-GSB-Next-Needle") || (state.analysis && state.analysis.plan.next_needle_no);
      const nextSeg = resp.headers.get("X-GSB-Next-Segment") || (state.analysis && state.analysis.plan.next_segment_no);
      const baseName = state.file.name.replace(/\.dst$/i, "");
      const cnName = `补绣_${baseName}_第${nextNeedle}针_色段${nextSeg}.dst`;
      const name = parseFilename(resp.headers.get("Content-Disposition"), cnName);
      triggerBrowserDownload(blob, cnName || name);
      state.lastRepairBlob = blob;
      state.lastRepairName = cnName || name;
      els.downloadStatus.textContent = `已下载：${cnName || name}`;
      els.chainBox.hidden = false;
      els.downloadBtn.disabled = false;
      toast(`补绣 DST 已生成：原花样第 ${nextNeedle} 针 / 第 ${nextSeg} 色段`, "ok", 4500);
    } catch (e) {
      els.downloadStatus.textContent = "";
      showError({ code: "NETWORK", message: `下载请求失败：${e.message}` });
      els.downloadBtn.disabled = false;
    }
  }

  function loadLastRepair() {
    if (!state.lastRepairBlob) return;
    const file = new File([state.lastRepairBlob], state.lastRepairName || "repair.dst",
      { type: "application/octet-stream" });
    els.count.value = "0";
    setFile(file);
    toast("已载入上一轮补绣件：请填入本轮断线前的落针数", "warn", 5000);
    document.querySelector(".col-left").scrollIntoView({ behavior: "smooth", block: "start" });
  }

  // ---------------------------------------------------------------- events
  function bindControls() {
    els.count.addEventListener("input", () => {
      const v = currentCount();
      if (String(v) !== els.count.value) els.count.value = String(v);
      for (const x of els.presetChips.querySelectorAll(".chip")) x.classList.remove("active");
      scheduleAnalyze();
    });
    els.countMinus.addEventListener("click", () => {
      els.count.value = String(Math.max(0, currentCount() - 1));
      scheduleAnalyze();
    });
    els.countPlus.addEventListener("click", () => {
      els.count.value = String(currentCount() + 1);
      scheduleAnalyze();
    });
    els.analyzeBtn.addEventListener("click", analyze);
    els.downloadBtn.addEventListener("click", downloadRepair);
    els.loadRepairBtn.addEventListener("click", loadLastRepair);
    // 数字框回车触发分析
    els.count.addEventListener("keydown", (e) => { if (e.key === "Enter") analyze(); });
  }

  document.addEventListener("DOMContentLoaded", () => {
    bindDropzone();
    bindControls();
    loadManifest();
  });
})();
