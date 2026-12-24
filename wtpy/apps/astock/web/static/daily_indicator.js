/* A 股研究工作台 · 跟踪 → 日线指标报告（共享目录只读）
 *
 * 数据源：GET /api/v1/daily-indicators/{dates,report,stock}
 * 与 AStock_History_Scan 生存者日报的双回踩标签页读写同一份 JSON；本页不重复计算、不发送飞书。
 */
"use strict";

(function () {
  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g,
    (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  const S = { dates: [], date: "", report: null, active: "track", prevVisible: null, seq: 0, searchSeq: 0, datesSeq: 0 };

  const STAGE_LABEL = {
    passed: "条件全部通过（待引擎状态判定）", warning: "今日新增 B 预警", observing: "持续观察中",
    first_rq: "首次 RQ", first_rq_main: "首次 RQ · 主组", first_rq_control: "首次 RQ · 对照组",
    first_rq_pending: "首次 RQ · 待分组", invalid: "今日失效", expired: "今日过期",
    dedupe_skip: "19 日去重跳过", prior_high_filtered: "前高剔除",
    st: "ST / 风险警示（不触发，计入分母）", no_quote: "当日无报价（停牌等，计入分母）",
    insufficient_quotes: "有效报价不足 120 日", not_continuous_60: "最近 60 日未连续有报价",
    bottom_fail: "底部位置条件未通过", macd_fail: "MACD 红柱条件未通过",
    structure_fail: "两次回踩峰谷结构未通过", conditions_fail: "回踩细节条件未通过",
  };
  const FAIL_LABEL = {
    no_quote: "当日无报价", st: "ST 风险警示", valid_quotes_lt_120: "有效报价不足 120 日",
    not_continuous_60: "最近 60 日未连续有报价", l0_offset: "L0 不在 d 前第 14–19 日",
    l0_near_60d_low: "L0 高于 60 日最低价 1.05 倍", bottom_drop_lt_15pct: "见底前跌幅不足 15%",
    red_bars_out_of_range: "连续红柱不在 10–20 根", turn_not_underwater: "转红当天 DIF/DEA 未同时低于 0",
    dea_not_higher_than_10d: "d 日 DEA 未高于 10 日前", no_two_pullbacks: "未找到两次独立回踩（单段不足 3%）",
    low_not_rising: "L0 < L1 < L2 低点抬高不成立", warning_low_below_l2: "预警日最低价低于 L2",
    "warning_close_below_1.01_l2": "预警日收盘不足 L2 的 1.01 倍", l2_not_before_d: "L2 未早于预警日",
    retrace_not_shallower: "第二次回撤未严格小于第一次", vol_shrink_1_fail: "第一轮回踩均量 > 上攻均量 80%",
    vol_shrink_2_fail: "第二轮回踩均量 > 上攻均量 80%", volume_missing_segment: "回踩/上攻段缺成交量",
    hist_min_not_positive: "回踩段红柱最小值非正", hist_min_not_higher: "第二段红柱谷底未严格高于第一段",
    prior_high_unavailable: "此前 15 日最高价不可用", close_above_prior_high: "收盘超过此前 15 日最高价",
    dedupe_skip: "距上次 B 预警不足 20 个交易日（19 日去重）",
    active_observation_exists: "已有观察记录，禁止覆盖",
    missing_quote: "当日缺报价", became_st: "转为 ST", red_bar_gone: "MACD 红柱消失",
    close_below_l2: "收盘跌破 L2",
    not_triggered_by_d5: "到 d+5 仍未触发首次 RQ", group_data_missing: "五日密度数据缺失，暂停分组",
  };
  const INVALID_LABEL = {
    missing_quote: "缺报价", became_st: "转为 ST", red_bar_gone: "MACD 红柱消失",
    close_below_l2: "收盘跌破 L2", close_above_prior_high: "收盘超过此前 15 日最高价",
  };
  const TERMINAL_STAGES = ["first_rq", "first_rq_main", "first_rq_control",
    "first_rq_pending", "invalid", "expired", "prior_high_filtered", "filtered"];
  const CLOSED_CATEGORIES = ["invalid", "expired", "filtered_prior_high"];

  function rowTerminal(r, category) {
    const st = String((r && r.status) || "");
    return CLOSED_CATEGORIES.includes(category) || TERMINAL_STAGES.includes(st)
      || !!(r && (r.invalidation_reason || r.expiry_date));
  }
  function isRqRow(r, category) {
    const st = String((r && r.status) || "");
    return ["first_rq_main", "first_rq_control", "first_rq_pending"].includes(category)
      || ["first_rq", "first_rq_main", "first_rq_control", "first_rq_pending"].includes(st);
  }
  function remainingLabel(r, category) {
    if (isRqRow(r, category)) return (r && r.judgment_date) ? `判定 ${r.judgment_date}` : "已结束";
    if (rowTerminal(r, category)) return "已结束";
    if (r && r.remaining_days != null) return `剩 ${r.remaining_days} 日`;
    return (r && r.judgment_date) || "—";
  }

  function num(v, nd = 2) { const n = Number(v); return (v === null || v === undefined || v === "" || !Number.isFinite(n)) ? "—" : n.toFixed(nd); }
  function pct(v, nd = 1) { const n = Number(v); return (v === null || v === undefined || v === "" || !Number.isFinite(n)) ? "—" : (n * 100).toFixed(nd) + "%"; }
  function price(v) { const n = Number(v); return (v === null || v === undefined || v === "" || !Number.isFinite(n)) ? "—" : n.toFixed(2); }
  function ratio(v) { const n = Number(v); return (v === null || v === undefined || v === "" || !Number.isFinite(n)) ? "—" : (n * 100).toFixed(1) + "%"; }
  function hv(v) { const n = Number(v); return (v === null || v === undefined || v === "" || !Number.isFinite(n)) ? "—" : n.toFixed(4); }
  function failLabel(c) { return FAIL_LABEL[c] || c; }

  async function api(path) {
    const res = await fetch(path, { cache: "no-store", headers: { Accept: "application/json" } });
    let body = null;
    try { body = await res.json(); } catch (_) {}
    if (!res.ok) throw new Error((body && (body.detail || body.error)) || `HTTP ${res.status}`);
    return body;
  }

  function setStatus(msg, err) {
    const el = $("wbDpStatus");
    if (!el) return;
    el.textContent = msg || "";
    el.style.color = err ? "#ff9b9b" : "#8ea7c1";
  }

  function setText(id, v) { const el = $(id); if (el) el.textContent = v; }

  function kv(k, v) {
    return `<div><span style="color:#6f8aa5">${esc(k)}</span> <b style="color:#e8f1fb">${esc(v)}</b></div>`;
  }

  function badge(category, group) {
    if (category === "first_rq_main" || group === "main") return '<span class="wbt-dp-badge main">主组</span>';
    if (category === "first_rq_control" || group === "control") return '<span class="wbt-dp-badge control">对照组</span>';
    if (category === "new_warning" || category === "warning") return '<span class="wbt-dp-badge obs">新增预警</span>';
    if (category === "observing") return '<span class="wbt-dp-badge obs">观察中</span>';
    if (category === "invalid") return '<span class="wbt-dp-badge bad">失效</span>';
    if (category === "expired") return '<span class="wbt-dp-badge bad">过期</span>';
    if (category === "filtered_prior_high") return '<span class="wbt-dp-badge">前高剔除</span>';
    return `<span class="wbt-dp-badge">${esc(category || "—")}</span>`;
  }

  function detailHtml(r) {
    const ended = rowTerminal(r, r.category);
    const inv = r.invalidation_reason ? `<div class="wbt-dp-basis">失效原因：<b>${esc(INVALID_LABEL[r.invalidation_reason] || r.invalidation_reason)}</b>（${esc(r.invalidation_date || "—")}）</div>` : "";
    const rq = r.rq || {};
    const rqLine = r.judgment_date ? `<div class="wbt-dp-basis">首次 RQ：<b>${esc(r.judgment_date)}</b>；收盘 <b>${price(rq.close)}</b>；MA5 <b>${price(rq.ma5)}</b>，MA20×1.02 <b>${price(rq.ma20_floor)}</b>；3 日均量 <b>${num(rq.vol3, 1)}</b> ≤ 前 10 日均量 <b>${num(rq.vol10, 1)}</b>${rq.density != null ? `；五日密度 <b>${pct(rq.density, 4)}</b>（${rq.new_warning_count_5d || 0}/${rq.denominator || 0}，阈值 ${rq.threshold_count || "—"} 只）→ ${rq.group === "main" ? "主组" : "对照组"}` : ""}</div>` : "";
    return `<div class="wbt-dp-grid">
      ${kv("L0（底部低点）", `${price(r.l0)}（${r.l0_date || "—"}，d 前第 ${r.l0_offset ?? "—"} 日）`)}
      ${kv("第一峰 H1 → 第一谷 L1", `${price(r.h1)}（${r.h1_date || "—"}）→ ${price(r.l1)}（${r.l1_date || "—"}）`)}
      ${kv("第二峰 H2 → 第二谷 L2", `${price(r.h2)}（${r.h2_date || "—"}）→ ${price(r.l2)}（${r.l2_date || "—"}）`)}
      ${kv("两次回撤", `${pct(r.retrace1)} → ${pct(r.retrace2)}（第二次严格更浅）`)}
      ${kv("两段回踩均量比", `${ratio(r.vol_ratio1)} / ${ratio(r.vol_ratio2)}（均 ≤ 80%）`)}
      ${kv("两段红柱谷底", `${hv(r.hist_min1)} → ${hv(r.hist_min2)}（第二次严格更高）`)}
      ${kv("连续红柱 / 转红日", `${r.red_streak ?? "—"} 根 / ${r.turn_red_date || "—"}`)}
      ${kv("预警日收盘 / 最低", `${price(r.close_warning)} / ${price(r.low_warning)}`)}
      ${kv("此前 15 日最高价", price(r.prior15_high))}
      ${kv("预警日 / 剩余观察天数", `${r.warning_date || "—"} / ${ended ? "已结束" : (r.remaining_days ?? "—")}`)}
      ${kv("已检查收盘次数", r.checks_done ?? "—")}
    </div><div class="wbt-dp-basis">触发依据：${esc(r.basis || "—")}</div>${rqLine}${inv}`;
  }

  function itemHtml(r, category) {
    const rem = remainingLabel(r, category);
    return `<details class="wbt-dp-item"><summary>
      <span><span class="code">${esc(r.code || "")}</span><br><span class="name">${esc(r.name || "")}</span></span>
      <span>状态<b>${badge(category, r.group)}</b></span>
      <span>B 预警日<b>${esc(r.warning_date || "—")}</b></span>
      <span>观察<b>${esc(rem)}</b></span>
      <span>回撤 1/2<b>${pct(r.retrace1)} / ${pct(r.retrace2)}</b></span>
      <span>量比 1/2<b>${ratio(r.vol_ratio1)} / ${ratio(r.vol_ratio2)}</b></span>
    </summary><div class="wbt-dp-body">${detailHtml(r)}</div></details>`;
  }

  function renderList(listId, countId, rows, emptyText, category) {
    const list = $(listId); const cnt = $(countId); const arr = rows || [];
    if (cnt) cnt.textContent = String(arr.length);
    if (list) list.innerHTML = arr.length ? arr.map((r) => itemHtml(r, category)).join("")
      : `<div class="wbt-dp-empty">${esc(emptyText)}</div>`;
  }

  function render(rep) {
    rep = rep || {};
    const c = rep.counts || {}; const d = rep.density || {}; const g = rep.groups || {};
    setText("wbDpGenerated", rep.generated_at_bjt || "—");
    setText("wbDpUniverse", rep.universe_count != null ? Number(rep.universe_count).toLocaleString("zh-CN") : "—");
    setText("wbDpWarnings", String(c.new_warnings_today ?? 0));
    setText("wbDpObserving", String(c.observing ?? 0));
    setText("wbDpRq", String(c.first_rq_total ?? 0));
    setText("wbDpRqDetail", `主组 ${c.first_rq_main ?? 0} / 对照组 ${c.first_rq_control ?? 0}` + (c.first_rq_pending ? ` / 待分组 ${c.first_rq_pending}` : ""));
    setText("wbDpDCount", d.ok ? `${d.new_warnings_5d ?? 0} 只` : "—");
    setText("wbDpDensity", d.ok ? pct(d.density, 4) : "数据不足");
    setText("wbDpDenom", d.ok ? `${Number(d.denominator || 0).toLocaleString("zh-CN")} 只` : "—");
    setText("wbDpThreshold", d.threshold_count != null ? String(d.threshold_count) : "—");
    setText("wbDpWindow", d.window && d.window.length ? `窗口：${d.window.join("、")}` : "");
    const md = $("wbDpMdLink");
    if (md) md.href = `/api/v1/daily-indicators/markdown?date=${encodeURIComponent(rep.asof_date || "")}`;
    const sel = $("wbDpDate");
    if (sel && rep.asof_date) sel.value = rep.asof_date;
    renderList("wbDpListMain", "wbDpCntMain", g.first_rq_main, "今日无首次 RQ · 主组", "first_rq_main");
    renderList("wbDpListControl", "wbDpCntControl", g.first_rq_control, "今日无首次 RQ · 对照组", "first_rq_control");
    renderList("wbDpListWarn", "wbDpCntWarn", g.new_warnings, "今日全市场无新增 B 预警（零命中仍按日生成）", "new_warning");
    renderList("wbDpListObs", "wbDpCntObs", g.observing, "当前没有持续观察中的股票", "observing");
    const closed = [].concat((g.invalid_today || []).map((r) => Object.assign({}, r, { _cat: "invalid" })),
      (g.expired_today || []).map((r) => Object.assign({}, r, { _cat: "expired" })),
      (g.filtered_today || []).map((r) => Object.assign({}, r, { _cat: "filtered_prior_high" })));
    const cl = $("wbDpListClosed"); const cc = $("wbDpCntClosed");
    if (cc) cc.textContent = String(closed.length);
    if (cl) cl.innerHTML = closed.length ? closed.map((r) => itemHtml(r, r._cat)).join("")
      : '<div class="wbt-dp-empty">今日无失效、过期或前高剔除</div>';
    if ((g.first_rq_pending || []).length) {
      const list = $("wbDpListMain");
      if (list) list.insertAdjacentHTML("beforeend",
        `<div style="margin-top:8px;font-size:12px;color:#8ea7c1">首次 RQ · 待分组（缺数据暂停）</div>` +
        g.first_rq_pending.map((r) => itemHtml(r, "first_rq_pending")).join(""));
    }
    const notes = $("wbDpNotes");
    if (notes) notes.innerHTML = `
      <p>规则版本 <b>${esc(rep.rules_version || "—")}</b>；${esc((rep.version_info || {}).rules_doc || "底部红柱双回踩策略与执行方案 2026-12-23 试行版")}。</p>
      <p>展示价 = 原始价 × 复权因子 ÷ 报告日复权因子（前复权），跨日判定内部用后复权价；成交量用原始手数。密度分母取判定日在市 A 股名单数（ST、停牌仍计入分母）。</p>
      <p>${esc(rep.data_source_note || "")}</p>
      <p>本页只读共享目录，不重复计算、不重复发送飞书；首版仅覆盖 B 预警、观察、首次 RQ 与分组，不含模拟买卖与自动下单，不构成投资建议。</p>`;
  }

  function showDatesHint(failed) {
    const sel = $("wbDpDate");
    if (!sel) return;
    let hint = $("wbDpDatesHint");
    if (!hint) {
      hint = document.createElement("span");
      hint.id = "wbDpDatesHint";
      hint.style.cssText = "margin-left:8px;font-size:12px;color:#ff9b9b;white-space:nowrap";
      sel.parentNode.insertBefore(hint, sel.nextSibling);
    }
    if (!failed) { hint.innerHTML = ""; return; }
    hint.innerHTML = '日期列表刷新失败（已保留上次列表） ' +
      '<button type="button" id="wbDpDatesRetry" class="wbt-dp-btn" style="height:24px;padding:0 8px;font-size:11px">重试</button>';
    const btn = $("wbDpDatesRetry");
    if (btn) btn.addEventListener("click", () => { loadDates(); });
  }

  async function loadDates() {
    const seq = ++S.datesSeq;
    let failed = false;
    try {
      const out = await api("/api/v1/daily-indicators/dates");
      if (seq !== S.datesSeq) return true;
      S.dates = (out && out.dates) || [];
    } catch (_) {
      if (seq !== S.datesSeq) return false;
      failed = true;
      // 刷新失败保留上次有效列表，绝不整表清空
    }
    const curDate = S.date || (S.report && S.report.asof_date) || "";
    let dates = (S.dates || []).slice();
    if (curDate && !dates.some((d) => d.date === curDate)) {
      dates.unshift({ date: curDate, slots: 1 });
    }
    if (dates.length) S.dates = dates;
    const sel = $("wbDpDate");
    if (sel) {
      if (!dates.length) {
        sel.innerHTML = '<option value="">暂无报告</option>';
        sel.value = "";
      } else {
        const cur = curDate || dates[0].date;
        sel.innerHTML = dates.map((d) => `<option value="${esc(d.date)}"${d.date === cur ? " selected" : ""}>${esc(d.date)}</option>`).join("");
        sel.value = cur;
      }
    }
    showDatesHint(failed);
    return !failed;
  }

  function clearSearchResult() {
    S.searchSeq += 1;
    const out = $("wbDpSearchOut");
    if (out) out.innerHTML = "";
  }

  async function loadLatest() {
    const seq = ++S.seq;
    clearSearchResult();
    setStatus("正在读取日线指标报告…");
    try {
      const rep = await api("/api/v1/daily-indicators/report");
      if (seq !== S.seq) return;
      S.report = rep; S.date = rep.asof_date || "";
      render(rep); await loadDates(); setStatus("");
    } catch (e) {
      if (seq !== S.seq) return;
      setStatus("读取失败：" + (e && e.message ? e.message : e), true);
    }
  }

  async function loadDate(date) {
    if (!date) return;
    const seq = ++S.seq;
    clearSearchResult();
    setStatus(`正在读取 ${date}…`);
    try {
      const rep = await api(`/api/v1/daily-indicators/report?date=${encodeURIComponent(date)}`);
      if (seq !== S.seq) return;
      S.report = rep; S.date = rep.asof_date || date;
      render(rep); await loadDates(); setStatus("");
    } catch (e) {
      if (seq !== S.seq) return;
      // 失败时回退选择框到上一个有效日期，保持选择框/报告/查询一致
      const sel = $("wbDpDate");
      if (sel) sel.value = S.date || (S.report && S.report.asof_date) || "";
      setStatus("读取失败：" + (e && e.message ? e.message : e), true);
    }
  }

  function renderDiag(rec, date) {
    const m = rec.metrics || {};
    const lc = rec.last_check || {};
    const stage = rec.stage || "";
    const title = STAGE_LABEL[stage] || stage || "—";
    const passStages = ["passed", "warning", "observing", "first_rq", "first_rq_main",
      "first_rq_control", "first_rq_pending"];
    const fails = (rec.failed || []).length
      ? `<div>${rec.failed.map((f) => `<span class="wbt-dp-fail">${esc(failLabel(f))}</span>`).join("")}</div>`
      : (passStages.includes(stage)
          ? `<span style="color:#5aa9ff">${stage === "warning" ? "B 预警条件全部通过" : "B 预警条件全部通过（当前观察状态见上）"}</span>`
          : '<span style="color:#6f8aa5">—</span>');
    const inv = rec.invalidation_reason
      ? `<div class="wbt-dp-basis">失效原因：<b>${esc(INVALID_LABEL[rec.invalidation_reason] || failLabel(rec.invalidation_reason))}</b>${rec.invalidation_date ? `（${esc(rec.invalidation_date)}）` : ""}</div>` : "";
    const obsLine = (stage === "observing" || stage === "invalid" || stage === "expired" || stage === "first_rq_main" || stage === "first_rq_control" || stage === "first_rq_pending")
      ? `<div class="wbt-dp-basis">观察期最近检查${rec.last_checked ? `（${esc(rec.last_checked)}，第 ${rec.checks_done ?? "—"} 次）` : ""}：
          ${lc.close != null ? `收盘 <b>${price(lc.close)}</b> vs L2 <b>${price(m.l2)}</b>；` : ""}
          ${lc.ma5 != null ? `MA5 <b>${price(lc.ma5)}</b>，MA20×1.02 <b>${price(lc.ma20_floor)}</b>；` : ""}
          ${lc.vol3 != null ? `3 日均量 <b>${num(lc.vol3, 1)}</b> / 前 10 日均量 <b>${num(lc.vol10, 1)}</b>` : ""}
          ${(lc.close == null && lc.ma5 == null && lc.vol3 == null) ? "无有效报价/红柱已消失" : ""}</div>` : "";
    const rq = rec.rq || {};
    const rqLine = (rq.density != null)
      ? `<div class="wbt-dp-basis">首次 RQ 分组：${esc(rec.judgment_date || "")}，五日密度 <b>${pct(rq.density, 4)}</b>（${rq.new_warning_count_5d ?? "—"}/${rq.denominator ?? "—"}，阈值 ${rq.threshold_count ?? "—"} 只）→ <b>${rq.group === "main" ? "主组" : "对照组"}</b></div>` : "";
    const terminal = ["invalid", "expired", "first_rq", "first_rq_main", "first_rq_control",
      "first_rq_pending", "prior_high_filtered", "filtered"].includes(stage)
      || !!rec.invalidation_reason || !!rec.expiry_date;
    return `<div class="wbt-dp-item" style="overflow:visible"><div style="padding:9px 11px;display:flex;gap:10px;align-items:center;flex-wrap:wrap">
        <span class="code">${esc(rec.code || "")}</span><span class="name">${esc(rec.name || "")}</span>
        <span class="wbt-dp-badge">${esc(title)}</span><span style="font-size:11.5px;color:#6f8aa5">${esc(date || "")}</span>
      </div><div class="wbt-dp-body">
        <div class="wbt-dp-basis">状态：<b>${esc(title)}</b>${rec.group ? `（${rec.group === "main" ? "主组" : "对照组"}）` : ""}${rec.warning_date ? `；B 预警日 ${esc(rec.warning_date)}` : ""}${rec.judgment_date ? `；首次 RQ ${esc(rec.judgment_date)}` : ""}${!terminal && rec.remaining_days != null ? `；剩余观察 ${rec.remaining_days} 日` : ""}</div>
        <div style="margin:5px 0">${fails}</div>${obsLine}${rqLine}${inv}
        <div class="wbt-dp-grid">
          ${kv("L0 / 日期 / 偏移", `${price(m.l0)} / ${m.l0_date || "—"} / ${m.l0_offset ?? "—"}`)}
          ${kv("60 日最低 / 见底前高", `${price(m.low60_min)} / ${price(m.high_before_l0)}`)}
          ${kv("连续红柱 / 转红日", `${m.red_streak ?? "—"} / ${m.turn_red_date || "—"}`)}
          ${kv("转红 DIF/DEA", `${num(m.turn_dif, 4)} / ${num(m.turn_dea, 4)}`)}
          ${kv("H1 → L1", `${price(m.h1)}（${m.h1_date || "—"}）→ ${price(m.l1)}（${m.l1_date || "—"}）`)}
          ${kv("H2 → L2", `${price(m.h2)}（${m.h2_date || "—"}）→ ${price(m.l2)}（${m.l2_date || "—"}）`)}
          ${kv("两次回撤", `${pct(m.retrace1)} → ${pct(m.retrace2)}`)}
          ${kv("两段量比", `${ratio(m.vol_ratio1)} / ${ratio(m.vol_ratio2)}`)}
          ${kv("红柱谷底 1→2", `${hv(m.hist_min1)} → ${hv(m.hist_min2)}`)}
          ${kv("此前 15 日高 / 预警日收盘", `${price(m.prior15_high)} / ${price(m.close ?? m.close_warning)}`)}
        </div>
        ${rec.basis ? `<div class="wbt-dp-basis">触发依据：${esc(rec.basis)}</div>` : ""}
      </div></div>`;
  }

  function renderSearch(out) {
    const el = $("wbDpSearchOut");
    if (!el) return;
    if (out.match) { el.innerHTML = renderDiag(out.match, out.date); return; }
    const ms = out.matches || [];
    if (!ms.length) {
      el.innerHTML = `<div class="wbt-dp-empty">未找到股票「${esc(out.query || "")}」在 ${esc(out.date || "")} 的诊断记录。该日期可能未保留全市场诊断文件，或代码/名称有误。</div>`;
      return;
    }
    el.innerHTML = `<div class="wbt-dp-empty">匹配到 ${ms.length} 只，点击查看：` +
      ms.map((m) => `<button type="button" class="wbt-dp-btn" style="margin:4px 4px 0 0;height:28px;padding:0 9px;font-size:12px" data-wbdp-pick="${esc(m.code)}">${esc(m.code)} ${esc(m.name || "")}</button>`).join("") + "</div>";
    el.querySelectorAll("[data-wbdp-pick]").forEach((b) => b.addEventListener("click", () => {
      const inp = $("wbDpSearchInput"); if (inp) inp.value = b.dataset.wbdpPick; searchStock();
    }));
  }

  async function searchStock() {
    const inp = $("wbDpSearchInput");
    const q = (inp && inp.value || "").trim();
    if (!q) { renderSearch({ query: "", matches: [] }); return; }
    const date = S.date || (S.report && S.report.asof_date) || "";
    const seq = ++S.searchSeq;
    const queryDate = date;
    setStatus("正在查询个股诊断…");
    try {
      const out = await api(`/api/v1/daily-indicators/stock?date=${encodeURIComponent(date)}&code=${encodeURIComponent(q)}`);
      if (seq !== S.searchSeq || queryDate !== (S.date || (S.report && S.report.asof_date) || "")) return;
      renderSearch(out); setStatus("");
    } catch (e) {
      if (seq !== S.searchSeq || queryDate !== (S.date || (S.report && S.report.asof_date) || "")) return;
      const el = $("wbDpSearchOut");
      if (el) el.innerHTML = `<div class="wbt-dp-empty">查询失败：${esc((e && e.message) || e)}</div>`;
      setStatus("查询失败", true);
    }
  }

  function switchSub(name) {
    S.active = name;
    // 切换子页签清空旧搜索结果并作废在途响应，避免跨日期/跨页签残留
    S.seq += 1;
    clearSearchResult();
    document.querySelectorAll("#wbtSubTabs [data-wbt-sub]").forEach((b) => {
      const on = b.dataset.wbtSub === name;
      b.classList.toggle("active", on);
      b.setAttribute("aria-selected", on ? "true" : "false");
    });
    const daily = $("wbDailyIndicatorRoot");
    const intraday = $("wbIntradayRoot");
    const trackEls = [$("wbTrackL0"), $("wbTrackL1"), $("wbTrackL2")].filter(Boolean);
    if (name === "daily" || name === "intraday") {
      if (!S.prevVisible) S.prevVisible = trackEls.map((el) => !el.hidden);
      trackEls.forEach((el) => { el.hidden = true; });
      if (daily) daily.hidden = name !== "daily";
      if (intraday) intraday.hidden = name !== "intraday";
      window.__wbDailyActive = true;
      window.__wbIntradayActive = name === "intraday";
      if (name === "daily") {
        if (!S.dates.length) loadDates();
        if (!S.report) loadLatest();
      } else if (window.__wbIntradayOnShow) {
        window.__wbIntradayOnShow();
      }
    } else {
      if (daily) daily.hidden = true;
      if (intraday) intraday.hidden = true;
      window.__wbDailyActive = false;
      window.__wbIntradayActive = false;
      const vis = S.prevVisible || [true, false, false];
      trackEls.forEach((el, i) => { el.hidden = !vis[i]; });
      S.prevVisible = null;
    }
  }

  function init() {
    const root = $("wbDailyIndicatorRoot");
    if (!root) return;
    document.querySelectorAll("#wbtSubTabs [data-wbt-sub]").forEach((b) => {
      b.addEventListener("click", () => switchSub(b.dataset.wbtSub));
    });
    const sel = $("wbDpDate");
    if (sel) sel.addEventListener("change", () => loadDate(sel.value));
    const latest = $("wbDpLatest"); if (latest) latest.addEventListener("click", loadLatest);
    const refresh = $("wbDpRefresh"); if (refresh) refresh.addEventListener("click", () => S.date ? loadDate(S.date) : loadLatest());
    const sbtn = $("wbDpSearchBtn"); if (sbtn) sbtn.addEventListener("click", searchStock);
    const sinp = $("wbDpSearchInput");
    if (sinp) sinp.addEventListener("keydown", (ev) => { if (ev.key === "Enter") { ev.preventDefault(); searchStock(); } });
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
