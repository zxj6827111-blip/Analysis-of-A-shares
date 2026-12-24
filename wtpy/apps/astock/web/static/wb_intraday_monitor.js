/* 工作台 · 跟踪 → 30分钟监控（共享目录只读） */
"use strict";
(function () {
  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g,
    (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const API = "/api/v1/daily-indicators/intraday";
  const S = { dates: [], date: "", slot: "", report: null, slots: [], seq: 0, searchSeq: 0, started: false };
  const GRADE_ORDER = { A: 0, D: 1, B: 2, C: 3, "待核": 4, E: 5 };
  const SLOT_LABELS = { PRE: "盘前", "1000": "10:00", "1030": "10:30", "1100": "11:00",
    "1130": "11:30", "1330": "13:30", "1400": "14:00", "1430": "14:30", "1500": "15:00" };
  function price(v) { if (v === null || v === undefined || v === "") return "—"; const n = Number(v); return Number.isFinite(n) ? n.toFixed(2) : "—"; }
  function vol(v) { if (v === null || v === undefined || v === "") return "—"; const n = Number(v); return Number.isFinite(n) ? n.toLocaleString("zh-CN", { minimumFractionDigits: 1, maximumFractionDigits: 1 }) : "—"; }
  function pct(v, nd = 2) { if (v === null || v === undefined || v === "") return "—"; const n = Number(v); return Number.isFinite(n) ? (n * 100).toFixed(nd) + "%" : "—"; }
  function slotText(s) { return s === "PRE" ? "盘前" : (SLOT_LABELS[s] || String(s || "—")); }
  function slotFromRaw(raw) { const s = String(raw || "").trim().toUpperCase(); if (!s) return ""; if (s === "PRE") return "PRE"; const c = s.replace(":", ""); return SLOT_LABELS[c] ? c : ""; }
  function setText(id, v) { const el = $(id); if (el) el.textContent = v; }
  function setStatus(msg, err) { const el = $("wbIaStatus"); if (el) { el.textContent = msg || ""; el.style.color = err ? "#ff9b9b" : "#8ea7c1"; } }
  async function api(path) {
    const res = await fetch(path, { cache: "no-store", headers: { Accept: "application/json" } });
    let body = null; try { body = await res.json(); } catch (_) {}
    if (!res.ok) throw new Error((body && (body.detail || body.error)) || `HTTP ${res.status}`);
    return body;
  }
  function badge(g) { return `<span class="wbt-dp-badge ${g === "A" ? "main" : g === "D" ? "bad" : g === "E" ? "" : "obs"}">${esc(g || "—")}</span>`; }
  function issue(r) { return (r.risk_reasons || []).concat(r.missing_items || []).join("；") || "—"; }
  function preTable(rows) {
    if (!rows.length) return '<div class="wbt-dp-empty">无</div>';
    const head = "<tr><th>代码</th><th>简称</th><th>行业</th><th>B预警日</th><th>收盘区间（元）</th><th>量上限（手）</th><th>L2（元）</th><th>剩余日数</th><th>排除原因</th></tr>";
    const body = rows.map((r) => `<tr><td>${esc(r.code)}</td><td>${esc(r.name || "")}</td><td>${esc(r.industry || "—")}</td>
      <td>${esc(r.warning_date || "")}</td><td>${price(r.price_lower)} 至 ${price(r.price_upper)}</td>
      <td style="text-align:right">${vol(r.volume_cap_hands)}</td><td>${price(r.l2)}</td>
      <td style="text-align:right">${r.remaining_days ?? "—"}</td><td>${esc(r.exclude_reason || "—")}</td></tr>`).join("");
    return `<table style="width:100%;font-size:12px;border-collapse:collapse"><thead>${head}</thead><tbody>${body}</tbody></table>`;
  }
  function snapTable(rows) {
    if (!rows.length) return '<div class="wbt-dp-empty">无</div>';
    const head = "<tr><th>等级</th><th>变化</th><th>代码</th><th>简称</th><th>行业</th><th>收盘</th><th>收盘区间</th><th>累计量（手）</th><th>量上限（手）</th><th>预计全天（手）</th><th>风险/缺项</th><th>下次检查</th></tr>";
    const body = rows.map((r) => `<tr><td>${badge(r.grade)}</td><td>${esc(r.grade_change || "—")}</td>
      <td>${esc(r.code)}</td><td>${esc(r.name || "")}</td><td>${esc(r.industry || "—")}</td>
      <td style="text-align:right">${price(r.close)}</td><td>${price(r.price_lower)} 至 ${price(r.price_upper)}</td>
      <td style="text-align:right">${vol(r.cum_volume_hands)}</td><td style="text-align:right">${vol(r.volume_cap_hands)}</td>
      <td style="text-align:right">${vol(r.estimated_full_day_volume_hands)}</td><td>${esc(issue(r))}</td><td>${esc(r.next_check || "—")}</td></tr>`).join("");
    return `<table style="width:100%;font-size:12px;border-collapse:collapse"><thead>${head}</thead><tbody>${body}</tbody></table>`;
  }
  function render(report) {
    report = report || {}; S.report = report;
    const isPre = report.schema === "double_pullback_intraday_premarket_v1";
    const date = report.asof_date || "";
    const slot = isPre ? "PRE" : String(report.asof_time || "").replace(":", "");
    setText("wbIaGenerated", report.generated_at_bjt || "—");
    const c = report.counts || {};
    if (isPre) {
      setText("wbIaTotal", String(c.candidates ?? 0)); setText("wbIaMonitorable", String(c.monitorable ?? 0));
      setText("wbIaA", "—"); setText("wbIaD", "—"); setText("wbIaB", "—"); setText("wbIaC", "—");
      setText("wbIaPending", String(c.data_pending ?? 0)); setText("wbIaE", "—"); setText("wbIaChanges", "—");
      const rows = report.rows || [];
      $("wbIaListPre").innerHTML = preTable(rows.filter((r) => r.monitorable));
      $("wbIaListSnap").innerHTML = '<div class="wbt-dp-empty">盘前尚未生成盘中快照；10:00 起每半小时更新。</div>';
      $("wbIaListAll").innerHTML = `<div class="wbt-dp-basis">昨日有效未触发预警共 ${rows.length} 只；无可行收盘价 ${c.no_feasible_price ?? 0} 只，量上限不为正 ${c.no_volume_cap ?? 0} 只，数据待核 ${c.data_pending ?? 0} 只。</div>` + preTable(rows);
    } else {
      setText("wbIaTotal", String(c.total ?? 0)); setText("wbIaMonitorable", String(c.monitorable ?? 0));
      setText("wbIaA", String(c.A ?? 0)); setText("wbIaD", String(c.D ?? 0));
      setText("wbIaB", String(c.B ?? 0)); setText("wbIaC", String(c.C ?? 0));
      setText("wbIaPending", String(c.pending ?? 0)); setText("wbIaE", String(c.E ?? 0));
      setText("wbIaChanges", String(c.grade_changes ?? 0));
      const sorted = (report.rows || []).slice().sort((a, b) => (GRADE_ORDER[a.grade] ?? 9) - (GRADE_ORDER[b.grade] ?? 9) || (b.remaining_days || 0) - (a.remaining_days || 0) || String(a.code).localeCompare(String(b.code)));
      const active = sorted.filter((r) => ["A", "D", "B", "C", "待核"].includes(r.grade));
      $("wbIaListPre").innerHTML = snapTable(active);
      $("wbIaListSnap").innerHTML = `时点 ${esc(report.asof_time || "")} · 监控 ${c.total ?? 0} 只（可继续监控 ${c.monitorable ?? 0} 只）· 等级变化 ${c.grade_changes ?? 0} 只。`;
      $("wbIaListAll").innerHTML = snapTable(sorted);
    }
    const md = $("wbIaMdLink");
    if (md) md.href = `${API}/markdown?date=${encodeURIComponent(date)}&slot=${encodeURIComponent(slot)}`;
    const sd = $("wbIaDate"); if (sd && date) sd.value = date;
    const ss = $("wbIaSlot"); if (ss && S.slots.some((x) => x.slot === slot)) ss.value = slot;
    const notes = $("wbIaNotes");
    if (notes) notes.innerHTML = (report.notes || []).map((x) => `<p>${esc(x)}</p>`).join("") +
      `<p>本页只读共享目录，不重复计算、不重复推送；仅观察，不包含模拟交易、资金轮转、收益回测与自动下单，不构成投资建议。</p>`;
  }
  async function loadDates() {
    try { const out = await api(`${API}/dates`); S.dates = (out && out.dates) || []; } catch (_) {}
    const sel = $("wbIaDate"); if (!sel) return;
    const cur = S.date || (S.dates[0] && S.dates[0].date) || "";
    if (cur && !S.dates.some((d) => d.date === cur)) S.dates.unshift({ date: cur, slots: 1 });
    if (!S.dates.length) { sel.innerHTML = '<option value="">暂无报告</option>'; return; }
    sel.innerHTML = S.dates.map((d) => `<option value="${esc(d.date)}"${d.date === cur ? " selected" : ""}>${esc(d.date)}</option>`).join("");
    sel.value = cur;
  }
  async function loadSlots(date, prefer) {
    let slots = [];
    try { const out = await api(`${API}/slots?date=${encodeURIComponent(date)}`); slots = (out && out.slots) || []; } catch (_) { slots = []; }
    S.slots = slots;
    const sel = $("wbIaSlot"); if (!sel) return;
    if (!slots.length) { sel.innerHTML = '<option value="">暂无时点</option>'; return; }
    const pref = slotFromRaw(prefer || S.slot);
    const chosen = slots.some((x) => x.slot === pref) ? pref : slots[slots.length - 1].slot;
    sel.innerHTML = slots.map((x) => `<option value="${esc(x.slot)}"${x.slot === chosen ? " selected" : ""}>${esc(slotText(x.slot))}</option>`).join("");
    sel.value = chosen;
  }
  async function loadReport(date, slot) {
    if (!date || !slot) return;
    const seq = ++S.seq; setStatus(`正在读取 ${date} ${slotText(slot)} …`);
    try {
      const rep = await api(`${API}/report?date=${encodeURIComponent(date)}&slot=${encodeURIComponent(slot)}`);
      if (seq !== S.seq) return;
      S.date = rep.asof_date || date; S.slot = slot; render(rep); setStatus("");
    } catch (e) {
      if (seq !== S.seq) return;
      const sd = $("wbIaDate"), ss = $("wbIaSlot");
      if (sd) sd.value = S.date || ""; if (ss) ss.value = S.slot || "";
      setStatus("读取失败：" + (e && e.message ? e.message : e), true);
    }
  }
  async function loadLatest() {
    const seq = ++S.seq; setStatus("正在读取最新监控报告…");
    try {
      const rep = await api(`${API}/report`);
      if (seq !== S.seq) return;
      const date = rep.asof_date || "";
      const slot = rep.slot || (rep.schema === "double_pullback_intraday_premarket_v1" ? "PRE" : String(rep.asof_time || "").replace(":", ""));
      S.date = date; S.slot = slot;
      await loadDates(); await loadSlots(date, slot); render(rep); setStatus("");
    } catch (e) {
      if (seq !== S.seq) return;
      setStatus("读取最新监控报告失败：" + (e && e.message ? e.message : e), true);
    }
  }
  async function show() {
    if (!S.started) { S.started = true; }
    if (!S.dates.length) await loadDates();
    if (!S.report) { await loadLatest(); return; }
    await loadSlots(S.date, S.slot);
  }
  async function activateInitial() {
    if (!S.dates.length) await loadDates();
    const d = S.date || (S.dates[0] && S.dates[0].date) || "";
    if (!d) { setStatus("暂无30分钟监控报告；盘前/盘中生成后可见。"); return; }
    await loadSlots(d, S.slot);
    const slot = (S.slots.find((x) => x.slot === slotFromRaw(S.slot)) || S.slots[S.slots.length - 1] || {}).slot;
    if (slot) await loadReport(d, slot);
  }
  function clearSearch() { S.searchSeq += 1; const el = $("wbIaSearchOut"); if (el) el.innerHTML = ""; }
  function renderSearch(out) {
    const el = $("wbIaSearchOut"); if (!el) return;
    if (!out) { el.innerHTML = ""; return; }
    if (out.match) {
      const r = out.match;
      const grid = [
        ["状态", `${r.grade || "—"}${r.grade_label ? " " + r.grade_label : ""}${r.grade_change ? "（变化 " + r.grade_change + "）" : ""}`],
        ["建议", r.advice || "—"], ["行业", r.industry || "—"],
        ["B 预警日 / 剩余日数", `${r.warning_date || "—"} / ${r.remaining_days ?? "—"}`],
        ["L2 / 前收", `${price(r.l2)} / ${price(r.prev_close)}`],
        ["收盘区间", `${price(r.price_lower)} 至 ${price(r.price_upper)}`],
        ["收盘 / 最低 / 最高", `${price(r.close)} / ${price(r.low)} / ${price(r.high)}`],
        ["本根量 / 累计量（手）", `${vol(r.bar_volume_hands)} / ${vol(r.cum_volume_hands)}`],
        ["量上限 / 剩余可用（手）", `${vol(r.volume_cap_hands)} / ${vol(r.remaining_volume_hands)}`],
        ["预计全天（手）/ 口径", `${vol(r.estimated_full_day_volume_hands)} / ${r.estimate_status || "—"}${r.estimate_reason ? "（" + r.estimate_reason + "）" : ""}`],
        ["分时均价 / VWAP≥", `${price(r.vwap)} / ${r.vwap_ok ? "是" : "否"}`],
        ["30分 MACD 柱/前值", `${r.macd30_hist ?? "—"} / ${r.macd30_prev_hist ?? "—"}（改善 ${r.macd30_hist_up ? "是" : "否"}）`],
        ["暂算日线柱值", `${r.provisional_daily_hist ?? "—"}${r.provisional_daily_gone ? "（已消失）" : ""}`],
        ["价格结构", r.price_structure_up === null || r.price_structure_up === undefined ? "—" : (r.price_structure_up ? "同步抬高" : "未同步抬高")],
        ["相对昨收涨跌 / 沪深300差", `${pct(r.relative_strength_pct)} / ${r.relative_strength_diff_pp ?? "—"}${r.relative_strength_note ? "（" + r.relative_strength_note + "）" : ""}`],
        ["行业上涨占比 / 变化", `${pct(r.industry_up_ratio, 1)} / ${pct(r.industry_up_ratio_change, 1)}（同业 ${r.industry_peers ?? "—"} 只）`],
        ["风险原因", (r.risk_reasons || []).join("；") || "—"],
        ["未满足条件", (r.missing_items || []).join("；") || "—"],
        ["下次检查", r.next_check || "—"], ["排除原因", r.premarket_exclude_reason || "—"],
      ];
      el.innerHTML = `<div class="wbt-dp-item" style="overflow:visible"><div style="padding:9px 11px;display:flex;gap:10px;align-items:center;flex-wrap:wrap">
        <span class="code">${esc(r.code)}</span><span class="name">${esc(r.name || "")}</span>${badge(r.grade)}
        <span style="font-size:11.5px;color:#6f8aa5">${esc(out.date || "")} ${esc(slotText(out.slot || ""))}</span></div>
        <div class="wbt-dp-body"><div class="wbt-dp-grid">${grid.map(([k, v]) => `<div><span style="color:#6f8aa5">${esc(k)}</span> <b style="color:#e8f1fb">${esc(v)}</b></div>`).join("")}</div></div></div>`;
      return;
    }
    const ms = out.matches || [];
    if (!ms.length) { el.innerHTML = `<div class="wbt-dp-empty">未找到股票「${esc(out.query || "")}」的监控记录。</div>`; return; }
    el.innerHTML = `<div class="wbt-dp-empty">匹配到 ${ms.length} 只，点击查看：` +
      ms.map((m) => `<button type="button" class="wbt-dp-btn" style="margin:4px 4px 0 0;height:28px;padding:0 9px;font-size:12px" data-wbia-pick="${esc(m.code)}">${esc(m.code)} ${esc(m.name || "")}${m.grade ? " · " + esc(m.grade) : ""}</button>`).join("") + "</div>";
    el.querySelectorAll("[data-wbia-pick]").forEach((b) => b.addEventListener("click", () => {
      const inp = $("wbIaSearchInput"); if (inp) inp.value = b.dataset.wbiaPick; searchStock();
    }));
  }
  async function searchStock() {
    const inp = $("wbIaSearchInput"); const q = (inp && inp.value || "").trim();
    if (!q) { renderSearch(null); return; }
    const date = S.date || (S.report && S.report.asof_date) || "";
    const slot = S.slot || "";
    const seq = ++S.searchSeq;
    setStatus("正在查询监控意见…");
    try {
      const out = await api(`${API}/stock?date=${encodeURIComponent(date)}&slot=${encodeURIComponent(slot)}&code=${encodeURIComponent(q)}`);
      if (seq !== S.searchSeq) return;
      renderSearch(out); setStatus("");
    } catch (e) {
      if (seq !== S.searchSeq) return;
      const el = $("wbIaSearchOut"); if (el) el.innerHTML = `<div class="wbt-dp-empty">查询失败：${esc((e && e.message) || e)}</div>`;
      setStatus("查询失败", true);
    }
  }
  function init() {
    const root = $("wbIntradayRoot"); if (!root) return;
    const sd = $("wbIaDate");
    if (sd) sd.addEventListener("change", async () => {
      clearSearch();
      const d = sd.value; if (!d) return;
      await loadSlots(d, ""); const sl = (S.slots[S.slots.length - 1] || {}).slot; if (sl) await loadReport(d, sl);
    });
    const ss = $("wbIaSlot");
    if (ss) ss.addEventListener("change", () => { clearSearch(); if (S.date && ss.value) loadReport(S.date, ss.value); });
    const lb = $("wbIaLatest"); if (lb) lb.addEventListener("click", () => { clearSearch(); loadLatest(); });
    const rb = $("wbIaRefresh"); if (rb) rb.addEventListener("click", () => { clearSearch(); S.date ? loadReport(S.date, S.slot) : loadLatest(); });
    const sb = $("wbIaSearchBtn"); if (sb) sb.addEventListener("click", searchStock);
    const si = $("wbIaSearchInput");
    if (si) si.addEventListener("keydown", (ev) => { if (ev.key === "Enter") { ev.preventDefault(); searchStock(); } });
    window.__wbIntradayOnShow = () => {
      if (!S.report) { if (!S.dates.length) loadDates().then(activateInitial); else activateInitial(); }
      else show();
    };
    const q = new URLSearchParams(location.search);
    if ((q.get("module") || "").toLowerCase() === "intraday" || q.get("indicator") === "double_pullback_intraday") {
      const dt = q.get("date") || ""; if (dt) S.date = dt;
      const sl = slotFromRaw(q.get("slot") || ""); if (sl) S.slot = sl;
      const sub = $("wbtSubTabIntraday"); if (sub) sub.click();
    }
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
