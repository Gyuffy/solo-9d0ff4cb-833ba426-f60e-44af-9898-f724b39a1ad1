/* 机台工单台账前端 —— 纯原生 JS，与单文件补绣页共存，无外部依赖。 */
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const els = {
    tabLedger: $("tabLedger"), tabSingle: $("tabSingle"),
    viewLedger: $("viewLedger"), viewSingle: $("viewSingle"),
    dzOrder: $("dzOrder"), orderFileInput: $("orderFileInput"),
    orderMachine: $("orderMachine"), orderFileInfo: $("orderFileInfo"),
    orderFileName: $("orderFileName"), orderFileSize: $("orderFileSize"),
    createOrderBtn: $("createOrderBtn"),
    snapNote: $("snapNote"), createSnapshotBtn: $("createSnapshotBtn"),
    cleanupBtn: $("cleanupBtn"), refreshLedgerBtn: $("refreshLedgerBtn"),
    statsBox: $("statsBox"),
    orderTableBody: $("orderTableBody"), orderSummary: $("orderSummary"),
    detailCard: $("orderDetailCard"), detailOrderId: $("detailOrderId"),
    detailStatus: $("detailStatus"), detailMeta: $("detailMeta"),
    updateBox: $("updateBox"), stitchInput: $("stitchInput"), ripInput: $("ripInput"),
    submitUpdateBtn: $("submitUpdateBtn"), detailCloseBtn: $("detailCloseBtn"),
    detailRepairBtn: $("detailRepairBtn"), eventTableBody: $("eventTableBody"),
    snapshotTableBody: $("snapshotTableBody"),
    snapshotDetailCard: $("snapshotDetailCard"), snapshotDetailId: $("snapshotDetailId"),
    snapshotOrderBody: $("snapshotOrderBody"),
    toastWrap: $("toastWrap"),
  };

  const state = { orderFile: null, selectedOrderId: null, selectedSnapshotId: null };

  const escapeHtml = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const fmtSize = (n) => n < 1024 ? `${n} B`
    : n < 1024 * 1024 ? `${(n / 1024).toFixed(1)} KB` : `${(n / 1024 / 1024).toFixed(2)} MB`;

  function toast(message, type = "ok", ttl = 3800) {
    const node = document.createElement("div");
    node.className = `toast ${type === "ok" ? "" : type}`;
    node.textContent = message;
    els.toastWrap.appendChild(node);
    setTimeout(() => { node.style.opacity = "0"; node.style.transition = "opacity .3s"; }, ttl - 300);
    setTimeout(() => node.remove(), ttl);
  }

  async function api(method, path, body) {
    const opt = { method, headers: {} };
    if (body !== undefined) {
      opt.headers["Content-Type"] = "application/json";
      opt.body = JSON.stringify(body);
    }
    const resp = await fetch(path, opt);
    const text = await resp.text();
    const data = text ? JSON.parse(text) : {};
    if (!resp.ok) throw Object.assign(new Error(data?.error?.message || `HTTP ${resp.status}`),
      { code: data?.error?.code, status: resp.status, data });
    return data;
  }

  function triggerDownload(blob, name) {
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url; a.download = name;
    document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 4000);
  }

  async function downloadByGet(path, fallbackName) {
    const resp = await fetch(path);
    if (!resp.ok) {
      const err = await resp.json().catch(() => null);
      throw new Error(err?.error?.message || `HTTP ${resp.status}`);
    }
    const blob = await resp.blob();
    const disp = resp.headers.get("Content-Disposition") || "";
    const m = /filename\*=UTF-8''([^;]+)/i.exec(disp) || /filename="?([^";]+)"?/i.exec(disp);
    const name = m ? decodeURIComponent(m[1]) : fallbackName;
    triggerDownload(blob, name);
  }

  const STATUS_CN = { active: "未完", completed: "绣满停用", closed: "结单停用" };
  const statusClass = (s) => s === "active" ? "st-active" : s === "completed" ? "st-done" : "st-closed";

  // ---------------------------------------------------------------- 视图切换
  function bindTabs() {
    const switchTo = (which) => {
      const ledger = which === "ledger";
      els.tabLedger.classList.toggle("active", ledger);
      els.tabSingle.classList.toggle("active", !ledger);
      els.tabLedger.setAttribute("aria-selected", String(ledger));
      els.tabSingle.setAttribute("aria-selected", String(!ledger));
      els.viewLedger.hidden = !ledger;
      els.viewSingle.hidden = ledger;
      if (ledger) refreshAll();
    };
    els.tabLedger.addEventListener("click", () => switchTo("ledger"));
    els.tabSingle.addEventListener("click", () => switchTo("single"));
  }

  // ---------------------------------------------------------------- 开单
  function bindOrderUpload() {
    els.dzOrder.addEventListener("click", () => els.orderFileInput.click());
    els.dzOrder.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); els.orderFileInput.click(); }
    });
    els.orderFileInput.addEventListener("change", () => {
      if (els.orderFileInput.files?.[0]) setOrderFile(els.orderFileInput.files[0]);
    });
    ["dragenter", "dragover"].forEach((ev) => els.dzOrder.addEventListener(ev, (e) => {
      e.preventDefault(); els.dzOrder.classList.add("dragover");
    }));
    ["dragleave", "drop"].forEach((ev) => els.dzOrder.addEventListener(ev, (e) => {
      e.preventDefault(); els.dzOrder.classList.remove("dragover");
    }));
    els.dzOrder.addEventListener("drop", (e) => {
      const f = e.dataTransfer?.files?.[0];
      if (f) setOrderFile(f);
    });
    els.createOrderBtn.addEventListener("click", createOrder);
  }

  function setOrderFile(file) {
    state.orderFile = file;
    els.orderFileName.textContent = file.name;
    els.orderFileSize.textContent = fmtSize(file.size);
    els.orderFileInfo.hidden = false;
  }

  async function createOrder() {
    if (!state.orderFile) { toast("请先选择 .dst 花样文件", "warn"); return; }
    els.createOrderBtn.disabled = true;
    try {
      const b64 = await fileToBase64(state.orderFile);
      const data = await api("POST", "/api/orders", {
        filename: state.orderFile.name,
        machine: els.orderMachine.value.trim(),
        content_base64: b64,
      });
      toast(`工单 ${data.order.id} 已开单，累计从 0 计`, "ok");
      state.orderFile = null;
      els.orderFileInfo.hidden = true;
      els.orderFileInput.value = "";
      state.selectedOrderId = data.order.id;
      await refreshAll();
    } catch (e) {
      toast(e.code === "DST_TRUNCATED" ? `花样截断，已拒收：${e.message}` : `开单失败：${e.message}`,
            "error", 6000);
    } finally {
      els.createOrderBtn.disabled = false;
    }
  }

  function fileToBase64(file) {
    return new Promise((resolve, reject) => {
      const fr = new FileReader();
      fr.onload = () => resolve(String(fr.result).split(",")[1]);
      fr.onerror = reject;
      fr.readAsDataURL(file);
    });
  }

  // ---------------------------------------------------------------- 台账渲染
  async function refreshAll() {
    await Promise.all([refreshOrders(), refreshSnapshots(), refreshStats()]);
    if (state.selectedOrderId) await renderDetail(state.selectedOrderId);
  }

  async function refreshOrders() {
    const { orders } = await api("GET", "/api/orders");
    const active = orders.filter((o) => o.active).length;
    els.orderSummary.textContent = `共 ${orders.length} 单 · 未完 ${active} · 停用 ${orders.length - active}`;
    els.orderTableBody.innerHTML = orders.map((o) => `
      <tr class="${state.selectedOrderId === o.id ? "row-selected" : ""}">
        <td><button type="button" class="link-btn" data-order="${escapeHtml(o.id)}">${escapeHtml(o.id)}</button></td>
        <td>${escapeHtml(o.machine)}</td>
        <td title="${escapeHtml(o.filename)}">${escapeHtml(o.filename)}</td>
        <td><span class="status-tag ${statusClass(o.status)}">${STATUS_CN[o.status]}</span></td>
        <td>${o.cumulative} / ${o.total_needles}</td>
        <td>${o.active ? o.next_needle_no : "—"}</td>
        <td>${o.active ? o.next_segment_no : "—"}</td>
        <td>
          ${o.active ? `<button type="button" class="mini-btn" data-repair="${escapeHtml(o.id)}">下补绣件</button>` : ""}
          <button type="button" class="mini-btn" data-pick="${escapeHtml(o.id)}">详情</button>
        </td>
      </tr>`).join("") || `<tr><td colspan="8" class="muted">暂无工单，先在左侧上传 DST 开单。</td></tr>`;
    els.orderTableBody.querySelectorAll("[data-order]").forEach((b) =>
      b.addEventListener("click", () => renderDetail(b.dataset.order)));
    els.orderTableBody.querySelectorAll("[data-pick]").forEach((b) =>
      b.addEventListener("click", () => renderDetail(b.dataset.pick)));
    els.orderTableBody.querySelectorAll("[data-repair]").forEach((b) =>
      b.addEventListener("click", () => repairOrder(b.dataset.repair)));
  }

  async function renderDetail(orderId) {
    const { order: o } = await api("GET", `/api/orders/${encodeURIComponent(orderId)}`);
    state.selectedOrderId = orderId;
    els.detailCard.hidden = false;
    els.detailOrderId.textContent = o.id;
    els.detailStatus.textContent = STATUS_CN[o.status];
    els.detailStatus.className = `status-pill ${statusClass(o.status)}`;
    const rows = [
      ["机台号", o.machine], ["花样文件", o.filename],
      ["总落针 / 色段", `${o.total_needles} 针 / ${o.segment_count} 段`],
      ["当前累计", `${o.cumulative} 针`],
      ["累计实绣 / 拆退", `${o.total_stitched} / ${o.total_ripped}`],
      ["剩余", `${o.remaining} 针`],
      ["下一针原针号", o.active ? `第 ${o.next_needle_no} 针` : "—"],
      ["下一针色段", o.active ? `第 ${o.next_segment_no} 段` : "—"],
      ["开单 / 更新时间", `${o.created_at} / ${o.updated_at}`],
    ];
    els.detailMeta.innerHTML = rows.map(([k, v]) =>
      `<div><dt>${escapeHtml(k)}</dt><dd>${escapeHtml(v)}</dd></div>`).join("");
    els.updateBox.hidden = !o.active;
    els.eventTableBody.innerHTML = (o.events || []).map((ev) => `
      <tr><td>${ev.seq_start ?? ev.seq}${ev.seq_end && ev.seq_end !== ev.seq_start ? `–${ev.seq_end}` : ""}</td>
          <td>${escapeHtml(ev.at)}</td><td>${ev.stitched}</td><td>${ev.ripped}</td>
          <td>${ev.cumulative}</td></tr>`).join("")
      || `<tr><td colspan="5" class="muted">暂无登记明细（高频更新按 10 次汇总一条）。</td></tr>`;
    await refreshOrders();
  }

  async function submitUpdate() {
    if (!state.selectedOrderId) return;
    const st = els.stitchInput.value, rp = els.ripInput.value;
    els.submitUpdateBtn.disabled = true;
    try {
      const data = await api("POST",
        `/api/orders/${encodeURIComponent(state.selectedOrderId)}/updates`,
        { stitched: st, ripped: rp });
      toast(`已登记：累计更新为 ${data.order.cumulative} 针`, "ok");
      els.stitchInput.value = "0"; els.ripInput.value = "0";
      if (!data.order.active) toast(`工单已${STATUS_CN[data.order.status]}`, "warn");
      await renderDetail(state.selectedOrderId);
    } catch (e) {
      toast(`登记被拒收，现态不变：${e.message}`, "error", 6000);
    } finally {
      els.submitUpdateBtn.disabled = false;
    }
  }

  async function repairOrder(orderId) {
    try {
      const { order: o } = await api("GET", `/api/orders/${encodeURIComponent(orderId)}`);
      await downloadByGet(`/api/orders/${encodeURIComponent(orderId)}/repair`,
        `补绣_${o.filename.replace(/\.dst$/i, "")}_累计${o.cumulative}.dst`);
      toast("补绣 DST 已下载（与原页同累计值产物一致）", "ok");
    } catch (e) {
      toast(`补绣件下载失败：${e.message}`, "error", 6000);
    }
  }

  async function closeSelected() {
    if (!state.selectedOrderId) return;
    if (!confirm(`确认结单 ${state.selectedOrderId}？结单后将停用，不能再登记拆补或下补绣件。`)) return;
    try {
      await api("POST", `/api/orders/${encodeURIComponent(state.selectedOrderId)}/close`, {});
      toast("工单已结单停用", "ok");
      await renderDetail(state.selectedOrderId);
    } catch (e) {
      toast(`结单失败：${e.message}`, "error");
    }
  }

  // ---------------------------------------------------------------- 快照
  async function refreshSnapshots() {
    const { snapshots } = await api("GET", "/api/snapshots");
    els.snapshotTableBody.innerHTML = snapshots.map((s) => `
      <tr>
        <td><button type="button" class="link-btn" data-snap="${escapeHtml(s.id)}">${escapeHtml(s.id)}</button></td>
        <td>${escapeHtml(s.created_at)}</td><td>${escapeHtml(s.note)}</td>
        <td>${s.order_count}</td><td>${s.active_count}</td>
        <td><button type="button" class="mini-btn" data-snap-view="${escapeHtml(s.id)}">查当刻各单</button></td>
      </tr>`).join("") || `<tr><td colspan="6" class="muted">暂无交班快照。</td></tr>`;
    els.snapshotTableBody.querySelectorAll("[data-snap],[data-snap-view]").forEach((b) =>
      b.addEventListener("click", () => renderSnapshot(b.dataset.snap || b.dataset.snapView)));
  }

  async function renderSnapshot(snapshotId) {
    const { snapshot } = await api("GET", `/api/snapshots/${encodeURIComponent(snapshotId)}`);
    state.selectedSnapshotId = snapshotId;
    els.snapshotDetailCard.hidden = false;
    els.snapshotDetailId.textContent = snapshot.id;
    els.snapshotOrderBody.innerHTML = snapshot.orders.map((o) => `
      <tr>
        <td>${escapeHtml(o.id)}</td><td>${escapeHtml(o.machine)}</td>
        <td><span class="status-tag ${statusClass(o.status)}">${STATUS_CN[o.status]}</span></td>
        <td>${o.cumulative}</td>
        <td>${o.active ? o.next_needle_no : "—"}</td>
        <td>${o.active ? o.next_segment_no : "—"}</td>
        <td>${o.active ? `<button type="button" class="mini-btn"
              data-snap-repair="${escapeHtml(snapshot.id)}" data-order="${escapeHtml(o.id)}">下当刻补绣件</button>`
            : `<span class="muted">当刻已停用</span>`}</td>
      </tr>`).join("");
    els.snapshotOrderBody.querySelectorAll("[data-snap-repair]").forEach((b) =>
      b.addEventListener("click", () => snapshotRepair(b.dataset.snapRepair, b.dataset.order)));
    els.snapshotDetailCard.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  async function snapshotRepair(snapshotId, orderId) {
    try {
      await downloadByGet(
        `/api/snapshots/${encodeURIComponent(snapshotId)}/orders/${encodeURIComponent(orderId)}/repair`,
        `快照${snapshotId}_${orderId}_补绣.dst`);
      toast(`快照 ${snapshotId} 当刻补绣件已下载`, "ok");
    } catch (e) {
      toast(`快照补绣件失败：${e.message}`, "error", 6000);
    }
  }

  async function createSnapshot() {
    els.createSnapshotBtn.disabled = true;
    try {
      const data = await api("POST", "/api/snapshots", { note: els.snapNote.value.trim() });
      toast(`快照 ${data.snapshot.id} 已建立，冻结 ${data.snapshot.order_count} 单`, "ok");
      els.snapNote.value = "";
      await refreshSnapshots();
    } catch (e) {
      toast(`建快照失败：${e.message}`, "error");
    } finally {
      els.createSnapshotBtn.disabled = false;
    }
  }

  // ---------------------------------------------------------------- 整理 / 统计
  async function cleanup() {
    if (!confirm("确认在线整理？将回收无未完单 / 快照补绣引用的花样与旧记录（快照本身保留）。")) return;
    els.cleanupBtn.disabled = true;
    try {
      const { cleanup: rep } = await api("POST", "/api/cleanup", {});
      toast(`整理完成：回收花样 ${rep.removed_pattern_count} 个、压缩工单 ${rep.compacted_orders} 单`, "ok", 5200);
      await refreshAll();
    } catch (e) {
      toast(`整理失败：${e.message}`, "error");
    } finally {
      els.cleanupBtn.disabled = false;
    }
  }

  async function refreshStats() {
    try {
      const { stats } = await api("GET", "/api/stats");
      els.statsBox.textContent = JSON.stringify({
        数据目录: stats.data_dir,
        占用: `${stats.total_bytes} 字节（${stats.total_bytes_mib} MiB）`,
        文件数: stats.file_count,
        工单: stats.orders_by_status,
        快照: stats.snapshots,
        花样: stats.patterns,
      }, null, 2);
    } catch (e) {
      els.statsBox.textContent = `统计加载失败：${e.message}`;
    }
  }

  // ---------------------------------------------------------------- 事件绑定
  document.addEventListener("DOMContentLoaded", () => {
    bindTabs();
    bindOrderUpload();
    els.submitUpdateBtn.addEventListener("click", submitUpdate);
    els.detailCloseBtn.addEventListener("click", closeSelected);
    els.detailRepairBtn.addEventListener("click", () => state.selectedOrderId
      && repairOrder(state.selectedOrderId));
    els.createSnapshotBtn.addEventListener("click", createSnapshot);
    els.cleanupBtn.addEventListener("click", cleanup);
    els.refreshLedgerBtn.addEventListener("click", refreshAll);
    [els.stitchInput, els.ripInput].forEach((inp) =>
      inp.addEventListener("keydown", (e) => { if (e.key === "Enter") submitUpdate(); }));
    refreshAll().catch((e) => toast(`台账加载失败：${e.message}`, "error"));
  });
})();
