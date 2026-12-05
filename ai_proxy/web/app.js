"use strict";

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => Array.from(el.querySelectorAll(s));

let currentPage = "overview";

/* ================= 基础工具 ================= */

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, c => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
  ));
}
function setText(sel, v) { const el = $(sel); if (el) el.textContent = v; }

async function api(path, opts = {}) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), 6000);
  let res;
  try {
    res = await fetch(path, { headers: { "Content-Type": "application/json" }, ...opts, signal: ctrl.signal });
  } catch (e) {
    clearTimeout(timer);
    if (e && e.name === "AbortError") throw new Error("请求超时（后端未响应）");
    throw e;
  }
  clearTimeout(timer);
  if (!res.ok) {
    let msg = "HTTP " + res.status;
    try { const j = await res.json(); msg = j.detail || msg; } catch (e) {}
    throw new Error(typeof msg === "string" ? msg : "HTTP " + msg);
  }
  return res.json();
}

let toastTimer = null;
function toast(msg, ok = true) {
  const el = $("#toast");
  el.textContent = msg;
  el.className = "show" + (ok ? "" : " err");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.className = ""; }, 2800);
}

function fmtTime(ts) {
  if (!ts) return "—";
  const d = new Date(ts * 1000);
  const p = n => String(n).padStart(2, "0");
  return d.getFullYear() + "-" + p(d.getMonth() + 1) + "-" + p(d.getDate()) + " " +
    p(d.getHours()) + ":" + p(d.getMinutes()) + ":" + p(d.getSeconds());
}
function fmtNum(n) { return n == null ? "—" : Number(n).toLocaleString(); }
function shortNum(v) {
  if (v >= 1e6) return (v / 1e6).toFixed(1) + "M";
  if (v >= 1e3) return (v / 1e3).toFixed(1) + "k";
  return String(Math.round(v));
}

/* ================= 页面切换 ================= */

const navLinks = $$("nav a[data-page]");
const navIndicator = $("#nav-indicator");

/* 指示器目标：当前激活的页项；若其分组已折叠，则停靠到分组头（保持选中可见） */
function indicatorTarget() {
  const active = $("nav a[data-page].active");
  if (!active) return null;
  const sub = active.closest(".nav-sub");
  const group = sub && sub.previousElementSibling;
  return group && !group.classList.contains("open") ? group : active;
}

/* 移动指示器：transform 定位 + 尺寸对齐目标项（绝对定位，不引起回流） */
function moveIndicator(el, animate = true) {
  if (!el) { navIndicator.style.opacity = "0"; return; }
  if (!animate) navIndicator.classList.add("no-anim");
  navIndicator.style.transform = "translate(" + el.offsetLeft + "px," + el.offsetTop + "px)";
  navIndicator.style.width = el.offsetWidth + "px";
  navIndicator.style.height = el.offsetHeight + "px";
  navIndicator.style.opacity = "1";
  if (!animate) { void navIndicator.offsetWidth; navIndicator.classList.remove("no-anim"); }
}

function openGroupOf(a) {
  const sub = a.closest(".nav-sub");
  const group = sub && sub.previousElementSibling;
  if (group && !group.classList.contains("open")) group.classList.add("open");
}

function showPage(a) {
  if (a.classList.contains("active")) return;
  navLinks.forEach(x => { x.classList.remove("active"); x.removeAttribute("aria-current"); });
  a.classList.add("active");
  a.setAttribute("aria-current", "page");
  openGroupOf(a);
  $$(".page").forEach(p => p.classList.add("hidden"));
  currentPage = a.dataset.page;
  $("#page-" + currentPage).classList.remove("hidden");
  moveIndicator(a);
  refreshPage(currentPage);
}

navLinks.forEach(a => {
  a.addEventListener("click", () => showPage(a));
  a.addEventListener("keydown", e => {
    if (e.key === "Enter" || e.key === " ") { e.preventDefault(); showPage(a); }
  });
});

/* 分组头：开合（500ms 复杂转场），指示器随状态滑动 */
$$("nav a.nav-group").forEach(g => {
  const toggle = () => {
    g.classList.toggle("open");
    requestAnimationFrame(() => moveIndicator(indicatorTarget()));
  };
  g.addEventListener("click", toggle);
  g.addEventListener("keydown", e => {
    if (e.key === "Enter" || e.key === " ") { e.preventDefault(); toggle(); }
  });
});

let navResizeRaf = 0;
window.addEventListener("resize", () => {
  cancelAnimationFrame(navResizeRaf);
  navResizeRaf = requestAnimationFrame(() => moveIndicator(indicatorTarget(), false));
});

requestAnimationFrame(() => moveIndicator(indicatorTarget(), false));

function refreshPage(page) {
  if (page === "overview") { loadOverview(); loadHeartbeat(); }
  else if (page === "proxy") { loadConfigForm(); loadProbe(); }
  else if (page === "mcp") loadMcp();
  else if (page === "mcp-cache") loadMcpCache();
  else if (page === "cron") loadCron();
  else if (page === "server") loadConfigForm();
  else if (page === "cache") loadCache();
}

/* ---- 模型可用性心跳 ---- */
/* 侧边栏 LLM 心跳指示（全页面可见） */
async function loadHeartbeatLine() {
  const el = $("#llm-line");
  if (!el) return;
  try {
    const h = await api("/api/heartbeat");
    let cls = "", text = "HEARTBEAT OFF";
    if (h.interval > 0) {
      if (h.status === "ok") text = "LLM ONLINE";
      else if (h.status === "error") { cls = "red"; text = "LLM OFFLINE"; }
      else { cls = "amber"; text = "LLM CHECKING"; }
    }
    el.className = "sys-line" + (cls ? " " + cls : "");
    el.innerHTML = `<span class="pulse ${cls}"></span>${text}`;
  } catch (e) { /* 后端不可达时保留上次状态 */ }
}

async function loadHeartbeat() {
  try {
    const h = await api("/api/heartbeat");
    loadHeartbeatLine();
    const st = h.status;
    let cls = "gray", txt = "探测关闭";
    if (st === "checking") { cls = "amber"; txt = "探测中…"; }
    else if (st === "ok") { cls = "green"; txt = "可用"; }
    else if (st === "error") { cls = "red"; txt = "不可用"; }
    $("#hb-dot").className = "dot " + cls;
    const badge = $("#hb-badge");
    badge.className = "badge " + cls;
    badge.textContent = txt;
    $("#hb-interval-note").textContent = h.interval > 0
      ? "每 " + h.interval + " 秒探测一次" : "0 = 关闭";
    let last = "尚未探测";
    if (h.last_at) {
      last = fmtTime(h.last_at);
      if (h.last_status != null) last += "  ·  HTTP " + h.last_status;
      if (h.latency_ms != null) last += "  ·  " + h.latency_ms + " ms";
    }
    $("#hb-last").textContent = last;
    const eb = $("#hb-error");
    if (st === "error" && h.last_error) {
      eb.textContent = "最近一次探测失败：" + h.last_error;
      eb.classList.remove("hidden");
    } else {
      eb.classList.add("hidden");
    }
    const hist = (h.history || []).slice(-12).reverse();
    $("#hb-history").innerHTML = hist.length
      ? hist.map(x => {
          const t = x.at ? fmtTime(x.at).slice(11) : "—";
          const code = x.status != null ? "HTTP " + x.status + " " : "";
          const ms = x.latency_ms != null ? x.latency_ms + "ms" : "";
          const err = (!x.ok && x.error) ? "  " + esc(String(x.error).slice(0, 60)) : "";
          return `<div class="hb-line ${x.ok ? "ok" : "bad"}">` +
            `${t}  ${x.ok ? "✓" : "✗"} ${code}${ms}${err}</div>`;
        }).join("")
      : '<span class="muted">暂无探测记录</span>';
  } catch (e) { /* ignore */ }
}

/* ================= 概览 ================= */

async function loadOverview() {
  try {
    const u = await api("/api/usage?days=14");
    const today = u.days[u.days.length - 1];
    setText("#st-today-tokens", fmtNum(today.total_tokens));
    setText("#st-today-reqs", fmtNum(today.requests));
    setText("#st-today-reqs-sub", "错误 " + fmtNum(today.errors) + " 次");
    setText("#st-today-err-sub", "P " + shortNum(today.prompt_tokens) + " / C " + shortNum(today.completion_tokens));
    setText("#st-month-tokens", fmtNum(u.month.total_tokens));
    setText("#st-month-reqs", fmtNum(u.month.requests));
    setText("#st-month-reqs-sub", "错误 " + fmtNum(u.month.errors) + " 次");
    setText("#st-month-err-sub", "本月累计");
    setText("#st-all-tokens", fmtNum(u.all.total_tokens));
    setText("#st-all-reqs", fmtNum(u.all.requests));
    setText("#st-all-reqs-sub", "错误 " + fmtNum(u.all.errors) + " 次");
    setText("#st-all-err-sub", "历史累计");

    if (drillDate) {
      try {
        await renderHourPair(drillDate);
      } catch (e) {
        toast("加载小时数据失败: " + e.message, false);
        drillDate = null;
      }
    }
    if (!drillDate) {
      setUsageView("daily");
      dailyGeom = drawChart($("#usage-chart"), u.days, "daily", null);
      // 请求时长卡片（加载失败不影响用量展示）
      try {
        const l = await api("/api/latency?days=14");
        setLatencyView("daily");
        latencyDailyGeom = drawLatencyChart($("#latency-chart"), l.days, "daily", null);
      } catch (e) { /* 保留旧图 */ }
    }

    const tb = $("#model-table tbody");
    tb.innerHTML = "";
    for (const m of u.by_model) {
      const tr = document.createElement("tr");
      tr.innerHTML =
        `<td class="mono">${esc(m.model)}</td><td>${fmtNum(m.prompt_tokens)}</td>` +
        `<td>${fmtNum(m.completion_tokens)}</td><td>${fmtNum(m.prompt_tokens + m.completion_tokens)}</td>` +
        `<td>${fmtNum(m.requests)}</td><td>${fmtNum(m.errors)}</td>`;
      tb.appendChild(tr);
    }
    if (!u.by_model.length) tb.innerHTML = '<tr><td colspan="6" class="muted center">暂无用量数据</td></tr>';
  } catch (e) { toast("加载用量失败: " + e.message, false); }
}

function niceMax(v) {
  if (v <= 0) return 1;
  const p = Math.pow(10, Math.floor(Math.log10(v)));
  for (const m of [1, 2, 5, 10]) if (v <= m * p) return m * p;
  return 10 * p;
}

/* 图表：返回柱条几何信息用于点击下钻 */
function drawChart(canvas, data, mode, activeDay) {
  if (!canvas) return [];
  const dpr = window.devicePixelRatio || 1;
  const W = canvas.clientWidth || 640;
  const H = canvas.clientHeight || 240;
  canvas.width = W * dpr;
  canvas.height = H * dpr;
  const ctx = canvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, W, H);

  const isDay = mode === "daily";
  const labels = isDay ? data.map(d => d.day.slice(5)) : data.map(d => d.hour + "时");
  const padL = 54, padR = 10, padT = 16, padB = 28;
  const cw = W - padL - padR, ch = H - padT - padB;
  const top = niceMax(Math.max(1, ...data.map(d => d.total_tokens)));

  ctx.font = "10.5px 'JetBrains Mono', 'Cascadia Code', Consolas, monospace";
  ctx.textBaseline = "middle";
  for (let i = 0; i <= 4; i++) {
    const y = padT + ch - (ch * i) / 4;
    ctx.strokeStyle = "rgba(37,99,235,.10)";
    ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(W - padR, y); ctx.stroke();
    ctx.fillStyle = "#7d8ca6";
    ctx.textAlign = "left";
    ctx.fillText(shortNum((top * i) / 4), 8, y);
  }

  const n = data.length;
  const slot = cw / n;
  const bw = Math.min(34, slot * 0.56);
  const geom = [];
  data.forEach((d, i) => {
    const x = padL + slot * (i + 0.5) - bw / 2;
    const hp = (d.prompt_tokens / top) * ch;
    const hc = (d.completion_tokens / top) * ch;
    const active = isDay && activeDay && data[i] && d.day === activeDay;
    let y = padT + ch;
    ctx.fillStyle = active ? "#0e7490" : "#0891b2";
    if (active) { ctx.shadowColor = "rgba(8,145,178,.45)"; ctx.shadowBlur = 12; }
    y -= hp; ctx.fillRect(x, y, bw, d.prompt_tokens > 0 ? Math.max(hp, 1) : 0);
    ctx.fillStyle = active ? "#1d4ed8" : "#3b82f6";
    y -= hc; ctx.fillRect(x, y, bw, d.completion_tokens > 0 ? Math.max(hc, 1) : 0);
    ctx.shadowBlur = 0;
    if (active) {
      ctx.strokeStyle = "rgba(37,99,235,.5)";
      ctx.strokeRect(x - 3, padT, bw + 6, ch);
    }
    const showLabel = isDay ? (i % 2 === 1) : (i % 3 === 0);
    if (showLabel) {
      ctx.fillStyle = active ? "#1d4ed8" : "#7d8ca6";
      ctx.textAlign = "center";
      ctx.fillText(labels[i], x + bw / 2, H - 10);
    }
    geom.push({ x0: padL + slot * i, x1: padL + slot * (i + 1), day: isDay ? d.day : null, data: d });
  });
  return geom;
}

/* ---- 小时下钻（与按天视图共用同一卡片，canvas 切换）---- */
let drillDate = null;
let dailyGeom = [];
let hourGeom = [];

function setUsageView(mode, day, sub) {
  const daily = mode === "daily";
  $("#usage-chart").classList.toggle("hidden", !daily);
  $("#hour-chart").classList.toggle("hidden", daily);
  $("#hour-close").classList.toggle("hidden", daily);
  const t = $("#usage-title");
  if (daily) {
    t.innerHTML = 'TOKEN 使用量 · 近 14 天 <span class="muted">点击柱条下钻按小时分布</span>';
  } else {
    t.innerHTML = esc(day) + " · 小时分布" +
      (sub ? ' <span class="muted">' + sub + '</span>' : '');
  }
}

/* 两张卡片的小时视图一起渲染（下钻 / 返回联动） */
async function renderHourPair(day) {
  const [d, l] = await Promise.all([
    api("/api/usage/hour?day=" + day),
    api("/api/latency/hour?day=" + day),
  ]);
  const h = d.hours;
  const tot = h.reduce((s, x) => s + x.prompt_tokens + x.completion_tokens, 0);
  const reqs = h.reduce((s, x) => s + x.requests, 0);
  setUsageView("hour", day, "总 " + fmtNum(tot) + " tokens / " + reqs + " 请求");
  hourGeom = drawChart($("#hour-chart"), h, "hour");
  const lh = l.hours;
  const lreqs = lh.reduce((s, x) => s + x.requests, 0);
  setLatencyView("hour", day, lreqs ? lreqs + " 请求" : "无数据");
  latencyHourGeom = drawLatencyChart($("#latency-hour-chart"), lh, "hour");
}

async function openHour(day) {
  drillDate = day;
  try {
    await renderHourPair(day);
  } catch (e) {
    drillDate = null;
    setUsageView("daily");
    setLatencyView("daily");
    loadOverview();
    toast("加载小时数据失败: " + e.message, false);
  }
}
function closeHour() {
  drillDate = null;
  setUsageView("daily");
  setLatencyView("daily");
  loadOverview();
}
/* 点击任一卡片的某天 → 两卡同时下钻；再点同一天 → 两卡同时返回 */
function bindDayDrill(canvas, getGeom) {
  canvas.addEventListener("click", ev => {
    const r = canvas.getBoundingClientRect();
    const x = ev.clientX - r.left;
    const hit = getGeom().find(b => x >= b.x0 && x < b.x1 && b.day);
    if (!hit) return;
    if (drillDate === hit.day) closeHour();
    else openHour(hit.day);
  });
}
bindDayDrill($("#usage-chart"), () => dailyGeom);
bindDayDrill($("#latency-chart"), () => latencyDailyGeom);
$("#hour-close").addEventListener("click", closeHour);
$("#latency-hour-close").addEventListener("click", closeHour);

/* ---- 图表柱条悬停：展示该柱条实际数值 ---- */
const chartTip = $("#chart-tip");
function bindChartTip(canvas, getGeom, isDay) {
  canvas.addEventListener("mousemove", ev => {
    const r = canvas.getBoundingClientRect();
    const x = ev.clientX - r.left;
    const b = getGeom().find(g => x >= g.x0 && x < g.x1 && g.data);
    if (!b) { chartTip.classList.add("hidden"); return; }
    const d = b.data;
    const label = isDay ? d.day : String(d.hour).padStart(2, "0") + ":00";
    chartTip.innerHTML =
      '<div class="tip-title">' + esc(label) + '</div>' +
      '<div><i class="lg lg-prompt"></i>Prompt <b>' + fmtNum(d.prompt_tokens) + '</b></div>' +
      '<div><i class="lg lg-comp"></i>Completion <b>' + fmtNum(d.completion_tokens) + '</b></div>' +
      '<div class="tip-total">合计 <b>' + fmtNum(d.total_tokens) + '</b> tokens  ' +
      fmtNum(d.requests) + ' 请求' +
      (d.errors ? '  <span class="tip-err">' + fmtNum(d.errors) + ' 错误</span>' : "") + '</div>';
    chartTip.classList.remove("hidden");
    const tw = chartTip.offsetWidth, th = chartTip.offsetHeight;
    const px = Math.max(8, Math.min(ev.clientX - tw / 2, window.innerWidth - tw - 8));
    let py = ev.clientY - th - 14;
    if (py < 8) py = ev.clientY + 18;
    chartTip.style.left = px + "px";
    chartTip.style.top = py + "px";
  });
  canvas.addEventListener("mouseleave", () => chartTip.classList.add("hidden"));
}
bindChartTip($("#usage-chart"), () => dailyGeom, true);
bindChartTip($("#hour-chart"), () => hourGeom, false);

/* ================= 请求时长（P5 / P50 / P95 分位折线图） ================= */

function fmtMs(v) {
  if (v == null) return "—";
  if (v < 1000) return Math.round(v) + "ms";
  const s = v / 1000;
  return (s < 10 ? s.toFixed(2) : s < 100 ? s.toFixed(1) : String(Math.round(s))) + "s";
}

const LAT_COLORS = { p5: "#059669", p50: "#3b82f6", p95: "#d97706" };

/* 折线图：三条分位数序列；无数据的小时/天不画点，相邻有点的项直接连线（跨空档），线从第一个数据点起、到最后一个数据点止；返回列几何供点击下钻 */
function drawLatencyChart(canvas, data, mode, activeDay) {
  if (!canvas) return [];
  const dpr = window.devicePixelRatio || 1;
  const W = canvas.clientWidth || 640;
  const H = canvas.clientHeight || 240;
  canvas.width = W * dpr;
  canvas.height = H * dpr;
  const ctx = canvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, W, H);

  const isDay = mode === "daily";
  const labels = isDay ? data.map(d => d.day.slice(5)) : data.map(d => d.hour + "时");
  const padL = 54, padR = 10, padT = 16, padB = 28;
  const cw = W - padL - padR, ch = H - padT - padB;
  const top = niceMax(Math.max(1, ...data.map(d => d.p95 ?? 0)));

  ctx.font = "10.5px 'JetBrains Mono', 'Cascadia Code', Consolas, monospace";
  ctx.textBaseline = "middle";
  for (let i = 0; i <= 4; i++) {
    const y = padT + ch - (ch * i) / 4;
    ctx.strokeStyle = "rgba(37,99,235,.10)";
    ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(W - padR, y); ctx.stroke();
    ctx.fillStyle = "#7d8ca6";
    ctx.textAlign = "left";
    ctx.fillText(fmtMs((top * i) / 4), 8, y);
  }

  const n = data.length;
  const slot = cw / n;
  const px = i => padL + slot * (i + 0.5);
  const py = v => padT + ch - (v / top) * ch;

  if (isDay && activeDay) {
    const ai = data.findIndex(d => d.day === activeDay);
    if (ai >= 0) {
      ctx.strokeStyle = "rgba(37,99,235,.35)";
      ctx.setLineDash([4, 4]);
      ctx.beginPath(); ctx.moveTo(px(ai), padT); ctx.lineTo(px(ai), padT + ch); ctx.stroke();
      ctx.setLineDash([]);
    }
  }

  ctx.textAlign = "center";
  const showLabel = i => isDay ? (i % 2 === 1) : (i % 3 === 0);
  for (let i = 0; i < n; i++) {
    if (!showLabel(i)) continue;
    const active = isDay && activeDay && data[i].day === activeDay;
    ctx.fillStyle = active ? "#1d4ed8" : "#7d8ca6";
    ctx.fillText(labels[i], px(i), H - 10);
  }

  for (const key of ["p5", "p50", "p95"]) {
    ctx.strokeStyle = LAT_COLORS[key];
    ctx.lineWidth = key === "p50" ? 2 : 1.4;
    ctx.beginPath();
    let last = -1;  // 上一个有数据的列：空档不画点，直接连到下一个有数据的点
    data.forEach((d, i) => {
      if (d[key] == null) return;
      if (last === -1) ctx.moveTo(px(i), py(d[key]));
      else ctx.lineTo(px(i), py(d[key]));
      last = i;
    });
    ctx.stroke();
    data.forEach((d, i) => {
      if (d[key] == null) return;
      ctx.beginPath();
      ctx.arc(px(i), py(d[key]), 2.6, 0, Math.PI * 2);
      ctx.fillStyle = LAT_COLORS[key];
      ctx.fill();
    });
  }
  ctx.lineWidth = 1;

  const geom = [];
  data.forEach((d, i) => {
    geom.push({ x0: padL + slot * i, x1: padL + slot * (i + 1),
                day: isDay ? d.day : null, data: d });
  });
  return geom;
}

/* ---- 下钻状态（下钻日期与用量图表共用 drillDate：两卡同时下钻 / 同时返回，见 openHour / closeHour） ---- */
let latencyDailyGeom = [];
let latencyHourGeom = [];

function setLatencyView(mode, day, sub) {
  const daily = mode === "daily";
  $("#latency-chart").classList.toggle("hidden", !daily);
  $("#latency-hour-chart").classList.toggle("hidden", daily);
  $("#latency-hour-close").classList.toggle("hidden", daily);
  const t = $("#latency-title");
  if (daily) {
    t.innerHTML = '请求时长  近 14 天 <span class="muted">点击数据点下钻分时分位</span>';
  } else {
    t.innerHTML = esc(day) + "  分时分位" +
      (sub ? ' <span class="muted">' + sub + '</span>' : '');
  }
}

/* ---- 折线图悬停：展示该点实际分位数值 ---- */
function bindLatencyTip(canvas, getGeom, isDay) {
  canvas.addEventListener("mousemove", ev => {
    const r = canvas.getBoundingClientRect();
    const x = ev.clientX - r.left;
    const b = getGeom().find(g => x >= g.x0 && x < g.x1 && g.data);
    if (!b) { chartTip.classList.add("hidden"); return; }
    const d = b.data;
    const label = isDay ? d.day : String(d.hour).padStart(2, "0") + ":00";
    chartTip.innerHTML =
      '<div class="tip-title">' + esc(label) + '</div>' +
      '<div><i class="lg lg-p5"></i>P5 <b>' + fmtMs(d.p5) + '</b></div>' +
      '<div><i class="lg lg-p50"></i>P50 <b>' + fmtMs(d.p50) + '</b></div>' +
      '<div><i class="lg lg-p95"></i>P95 <b>' + fmtMs(d.p95) + '</b></div>' +
      '<div class="tip-total">' + fmtNum(d.requests) + ' 请求</div>';
    chartTip.classList.remove("hidden");
    const tw = chartTip.offsetWidth, th = chartTip.offsetHeight;
    const px2 = Math.max(8, Math.min(ev.clientX - tw / 2, window.innerWidth - tw - 8));
    let py2 = ev.clientY - th - 14;
    if (py2 < 8) py2 = ev.clientY + 18;
    chartTip.style.left = px2 + "px";
    chartTip.style.top = py2 + "px";
  });
  canvas.addEventListener("mouseleave", () => chartTip.classList.add("hidden"));
}
bindLatencyTip($("#latency-chart"), () => latencyDailyGeom, true);
bindLatencyTip($("#latency-hour-chart"), () => latencyHourGeom, false);

$("#usage-reset").addEventListener("click", async () => {
  if (!confirm("重置全部用量统计（今日 / 本月 / 历史 / 请求时长）？此操作不可恢复。")) return;
  try {
    await api("/api/usage/reset", { method: "POST" });
    drillDate = null;
    toast("统计已重置");
    loadOverview();
  } catch (e) { toast(e.message, false); }
});

/* ================= 代理设置 ================= */

async function loadConfigForm() {
  try {
    const c = await api("/api/config");
    $("#f-url").value = c.proxy.upstream_base_url;
    $("#f-key").value = c.proxy.upstream_api_key_masked;
    $("#f-verify").checked = c.proxy.verify_ssl;
    $("#f-timeout").value = c.proxy.timeout_seconds;
    $("#f-model").value = c.proxy.model_override;
    $("#f-cache").value = c.proxy.max_cache_entries;
    $("#f-heartbeat").value = c.proxy.heartbeat_interval_seconds;
    $("#f-headers").value = Object.entries(c.proxy.extra_headers || {})
      .map(([k, v]) => k + ": " + v).join("\n");
    $("#key-hint").textContent = c.proxy.has_api_key
      ? "已配置（加密展示；保持不变则无需重新输入）" : "尚未配置";
    $("#f-proxy-port").value = c.server.proxy_listen_port;
    $("#f-venv").value = c.server.venv_python;
  } catch (e) { toast("加载配置失败: " + e.message, false); }
}

/* 解析「Key: Value 每行一对」的通用 headers（# 开头为注释行） */
function parseHeaderLines(text) {
  const out = {};
  for (const raw of String(text || "").split("\n")) {
    const line = raw.trim();
    if (!line || line.startsWith("#")) continue;
    const i = line.indexOf(":");
    if (i <= 0) continue;
    const k = line.slice(0, i).trim();
    if (k) out[k] = line.slice(i + 1).trim();
  }
  return out;
}

$("#save-config").addEventListener("click", async () => {
  const pport = parseInt($("#f-proxy-port").value || "0", 10);
  if (Number.isNaN(pport) || pport < 0 || pport > 65535) { toast("转发端口无效", false); return; }
  const payload = {
    upstream_base_url: $("#f-url").value.trim(),
    upstream_api_key: $("#f-key").value.trim(),
    verify_ssl: $("#f-verify").checked,
    timeout_seconds: parseFloat($("#f-timeout").value) || 120,
    model_override: $("#f-model").value.trim(),
    max_cache_entries: parseInt($("#f-cache").value, 10) || 20,
    heartbeat_interval_seconds: parseInt($("#f-heartbeat").value, 10) || 0,
    extra_headers: parseHeaderLines($("#f-headers").value),
  };
  try {
    await api("/api/config", { method: "POST",
      body: JSON.stringify({ proxy: payload, proxy_listen_port: pport }) });
    toast("已保存，即时生效");
  } catch (e) { toast("保存失败: " + e.message, false); }
});

$("#save-venv").addEventListener("click", async () => {
  try {
    await api("/api/config", { method: "POST",
      body: JSON.stringify({ venv_python: $("#f-venv").value.trim() }) });
    toast("已保存，下次 MCP 启动时生效");
  } catch (e) { toast("保存失败: " + e.message, false); }
});

/* ================= 配置验证 / 手动请求测试 ================= */

const PROBE_SAMPLE = {
  model: "gpt-4o-mini",
  messages: [{ role: "user", content: "你好，请回复 ok" }],
  stream: false,
};

async function loadProbe() {
  try {
    const c = await api("/api/config");
    const base = c.proxy.upstream_base_url;
    $("#probe-target").textContent = base
      ? "POST " + base.replace(/\/$/, "") + "/chat/completions"
      : "未配置上游地址 — 请先在上方填写并保存";
    $("#probe-headers").textContent =
      "Content-Type: application/json\n" +
      "Authorization: Bearer " + (c.proxy.has_api_key ? c.proxy.upstream_api_key_masked : "（未配置）");
    if (!$("#probe-body").value.trim()) {
      $("#probe-body").value = JSON.stringify(PROBE_SAMPLE, null, 2);
    }
  } catch (e) { /* ignore */ }
}

$("#probe-reset").addEventListener("click", () => {
  $("#probe-body").value = JSON.stringify(PROBE_SAMPLE, null, 2);
  $("#probe-note").textContent = "";
  $("#probe-result").classList.add("hidden");
});

/* 模型覆盖动态同步到配置验证 body 的 model 字段 */
$("#f-model").addEventListener("input", () => {
  const v = $("#f-model").value.trim();
  const ta = $("#probe-body");
  if (!v || !ta) return;
  try {
    const j = JSON.parse(ta.value);
    if (j && typeof j === "object" && !Array.isArray(j)) {
      j.model = v;
      ta.value = JSON.stringify(j, null, 2);
    }
  } catch (e) { /* body 非合法 JSON 时不动 */ }
});

$("#probe-send").addEventListener("click", async () => {
  let body;
  try { body = JSON.parse($("#probe-body").value); }
  catch (e) { toast("请求体不是合法 JSON: " + e.message, false); return; }
  $("#probe-note").textContent = "发送中 …";
  $("#probe-result").classList.add("hidden");
  try {
    const r = await api("/api/probe", { method: "POST",
      body: JSON.stringify({ body, path: "/chat/completions" }) });
    const box = $("#probe-result");
    box.classList.remove("hidden");
    box.innerHTML =
      `<div class="meta">` +
      (r.ok != null ? `<span class="badge ${r.ok ? "green" : "red"}">${r.status != null ? "HTTP " + r.status : (r.ok ? "OK" : "FAIL")}</span>` : "") +
      (r.latency_ms != null ? `<span class="muted">${r.stream ? "流式" : "一次性"} · ${r.latency_ms} ms${r.lines != null ? " · " + r.lines + " 行 SSE" : ""}</span>` : "") +
      (r.content_type ? `<span class="muted">${esc(r.content_type)}</span>` : "") +
      "</div>" +
      (r.error ? `<div class="errbox">⚠ 连接/超时错误<pre class="code">${esc(r.error)}</pre></div>` : "") +
      (r.body ? "<h4>响应体</h4><pre class=\"code\">" + esc(r.body) + "</pre>" : "");
  } catch (e) { toast(e.message, false); }
  $("#probe-note").textContent = "";
});

/* ================= MCP 服务 ================= */

/* 侧边栏系统状态：按 MCP 服务实际状态动态显示 */
async function refreshSysLine(items) {
  const el = $("#sys-line");
  if (!el) return;
  let cls = "", text = "SYSTEM ONLINE";
  if (items === undefined) {
    try {
      items = (await api("/api/mcp")).items;
    } catch (e) {
      items = null; // 后端 API 不可达
    }
  }
  if (items === null) {
    cls = "red"; text = "SYSTEM OFFLINE";
  } else if (items.length) {
    const good = items.filter(s => s.status === "running" && s.healthy).length;
    const running = items.filter(s => s.status === "running").length;
    if (good < items.length && good > 0 || (good === 0 && running > 0)) {
      cls = "amber"; text = "PARTIAL ONLINE";
    } else if (good === 0 && running === 0) {
      cls = "red"; text = "SYSTEM OFFLINE";
    }
  }
  el.className = "sys-line" + (cls ? " " + cls : "");
  el.innerHTML = `<span class="pulse ${cls}"></span>${text}`;
}

async function loadMcp() {
  try {
    const { items } = await api("/api/mcp");
    // 先构建全部卡片，成功后再替换列表——单张卡片异常不会清空整个列表
    const cards = items.map(mcpCard);
    const wrap = $("#mcp-list");
    setText("#mcp-count", items.length ? items.length + " 个服务 · 可并发运行" : "");
    wrap.innerHTML = items.length
      ? "" : '<div class="card empty">还没有 MCP 服务。在下方添加一个——直接填写现有 MCP 的 Python 文件路径即可。</div>';
    for (const c of cards) wrap.appendChild(c);
    const sel = $("#mcp-cache-svc");
    const curSel = sel.value;
    sel.innerHTML = '<option value="">全部服务</option>' +
      items.map(s => `<option value="${s.id}">${esc(s.name)}</option>`).join("");
    if (curSel) sel.value = curSel;
    refreshSysLine(items);
  } catch (e) { toast("加载 MCP 服务失败: " + e.message, false); }
}

function mcpCard(s) {
  const el = document.createElement("div");
  el.className = "card mcp-card";
  let dot = "gray", st = "STOPPED";
  if (s.status === "running") {
    dot = s.healthy ? "green" : "amber";
    st = s.healthy ? "RUNNING  PORT OK" : "RUNNING  PORT DOWN";
    if (s.tools && s.tools.count != null) st += "  TOOLS ×" + s.tools.count;
  } else if (s.status.startsWith("exited")) {
    dot = "red";
    st = "EXITED" + (s.exit_code != null ? " (" + s.exit_code + ")" : "");
  }
  const running = s.status === "running";
  el.innerHTML =
    '<div class="mcp-head">' +
    `<span class="dot ${dot}"></span>` +
    '<div class="mcp-title">' +
    `<div class="mcp-name">${esc(s.name)}<span class="mcp-status muted"${s.tools && s.tools.names && s.tools.names.length ? ` title="${esc(s.tools.names.join(", "))}"` : ""}>${esc(st)}</span></div>` +
    `<div class="mcp-cmd mono">${esc(s.file || s.command)}${s.port ? "　: " + s.port : ""}${s.host === "0.0.0.0" ? "　@0.0.0.0" : ""}${s.proxy_port ? "　PROXY : " + s.proxy_port : ""}${s.enabled ? "　AUTO-START" : ""}　LOG×${s.log_lines}</div>` +
    "</div>" +
    '<div class="mcp-actions">' +
    (running
      ? '<button class="btn secondary" data-act="stop">停止</button>' +
        '<button class="btn ghost" data-act="restart">⟳ 重启</button>'
      : '<button class="btn" data-act="start">启动</button>') +
    '<button class="btn ghost" data-act="log">日志</button>' +
    '<button class="btn ghost danger" data-act="del">删除</button>' +
    "</div></div>" +
    '<div class="mcp-log hidden"><pre>（暂无输出）</pre></div>';
  const act = name => el.querySelector('[data-act="' + name + '"]');
  const bStart = act("start"), bStop = act("stop"), bRestart = act("restart");
  if (bStart) bStart.onclick = async () => {
    try {
      await api(`/api/mcp/${s.id}/start`, { method: "POST" });
      toast("已启动"); loadMcp();
      setTimeout(loadMcp, 2500); // 延迟复检：等服务端口就绪后状态变绿
    }
    catch (e) { toast(e.message, false); }
  };
  if (bStop) bStop.onclick = async () => {
    try { await api(`/api/mcp/${s.id}/stop`, { method: "POST" }); toast("已停止"); loadMcp(); }
    catch (e) { toast(e.message, false); }
  };
  if (bRestart) bRestart.onclick = async () => {
    try {
      await api(`/api/mcp/${s.id}/restart`, { method: "POST" });
      toast("已重启"); loadMcp();
      setTimeout(loadMcp, 2500); // 延迟复检：等服务端口就绪后状态变绿
    }
    catch (e) { toast(e.message, false); }
  };
  act("log").onclick = async () => {
    const box = el.querySelector(".mcp-log");
    box.classList.toggle("hidden");
    if (!box.classList.contains("hidden")) {
      const { items } = await api("/api/mcp");
      const cur = items.find(x => x.id === s.id);
      box.querySelector("pre").textContent = (cur && cur.log) || "（暂无输出）";
    }
  };
  act("del").onclick = async () => {
    if (!confirm(`确定删除服务「${s.name}」？`)) return;
    try { await api(`/api/mcp/${s.id}`, { method: "DELETE" }); toast("已删除"); loadMcp(); }
    catch (e) { toast(e.message, false); }
  };
  return el;
}

$("#mcp-add").addEventListener("click", async () => {
  const payload = {
    name: $("#m-name").value.trim(),
    file: $("#m-file").value.trim(),
    command: $("#m-cmd").value.trim(),
    attr: $("#m-attr").value.trim() || "app",
    port: $("#m-port").value.trim(),
    host: $("#m-host").value,
    proxy_port: parseInt($("#m-proxy-port").value, 10) || 0,
    log_lines: parseInt($("#m-loglines").value, 10) || 200,
    enabled: $("#m-enabled").checked,
  };
  if (!payload.name) { toast("请填写名称", false); return; }
  if (!payload.file && !payload.command) { toast("请填写 Python 文件或启动命令", false); return; }
  try {
    await api("/api/mcp", { method: "POST", body: JSON.stringify(payload) });
    $("#m-name").value = ""; $("#m-file").value = "";
    $("#m-cmd").value = ""; $("#m-port").value = "";
    $("#m-host").value = "127.0.0.1";
    $("#m-proxy-port").value = ""; $("#m-enabled").checked = false;
    toast("已添加" + (payload.enabled ? " 并启动" : ""));
    loadMcp();
  } catch (e) { toast(e.message, false); }
});

/* ================= 定时任务 ================= */

let editingCronId = null;   // 非空 = 表单处于编辑模式

function resetCronForm() {
  editingCronId = null;
  $("#cron-form-title").textContent = "新增任务";
  $("#cron-save").textContent = "新增任务";
  $("#cron-cancel").classList.add("hidden");
  $("#c-name").value = ""; $("#c-script").value = "";
  $("#c-cron").value = "* * * * *"; $("#c-enabled").checked = false;
}

async function loadCron() {
  try {
    const { items, cron_log_lines } = await api("/api/cron");
    setText("#cron-count", items.length ? items.length + " 个任务" : "");
    const wrap = $("#cron-list");
    const cards = items.map(cronCard);
    wrap.innerHTML = items.length ? "" :
      '<div class="card empty">还没有定时任务。在上方表单添加一个——填写 Python 文件路径与 cron 表达式即可。</div>';
    for (const c of cards) wrap.appendChild(c);
    const sel = $("#cron-log-job");
    const curSel = sel.value;
    sel.innerHTML = '<option value="">全部任务</option>' +
      items.map(j => `<option value="${j.id}">${esc(j.name)}</option>`).join("");
    if (curSel) sel.value = curSel;
    const linesInput = $("#cron-lines");
    if (document.activeElement !== linesInput) linesInput.value = cron_log_lines;
    loadCronLogs();
  } catch (e) { toast("加载定时任务失败: " + e.message, false); }
}

function cronCard(j) {
  const el = document.createElement("div");
  el.className = "card mcp-card";
  const running = j.status === "running";
  const started = j.status === "started" || running;
  const dot = started ? "green" : "gray";
  const st = running ? "EXECUTING" : started ? "STARTED" : "STOPPED";
  el.innerHTML =
    '<div class="mcp-head">' +
    `<span class="dot ${dot}"></span>` +
    '<div class="mcp-title">' +
    `<div class="mcp-name">${esc(j.name)}<span class="mcp-status muted">${esc(st)}${j.enabled ? "  AUTO-START" : ""}</span></div>` +
    `<div class="mcp-cmd mono">${esc(j.script)}　CRON ${esc(j.cron)}${j.pid ? "　PID " + j.pid : ""}</div>` +
    "</div>" +
    '<div class="mcp-actions">' +
    (started
      ? '<button class="btn secondary" data-act="stop">停止</button>'
      : '<button class="btn" data-act="start">启动</button>') +
    '<button class="btn ghost" data-act="edit">编辑</button>' +
    '<button class="btn ghost danger" data-act="del">删除</button>' +
    "</div></div>";
  const act = name => el.querySelector('[data-act="' + name + '"]');
  if (act("start")) act("start").onclick = async () => {
    try { await api(`/api/cron/${j.id}/start`, { method: "POST" }); toast("已启动"); loadCron(); }
    catch (e) { toast(e.message, false); }
  };
  if (act("stop")) act("stop").onclick = async () => {
    try { await api(`/api/cron/${j.id}/stop`, { method: "POST" }); toast("已停止"); loadCron(); }
    catch (e) { toast(e.message, false); }
  };
  act("edit").onclick = () => {
    if (started) { toast("任务已启动，请先停止再编辑", false); return; }
    editingCronId = j.id;
    $("#cron-form-title").textContent = "编辑任务";
    $("#cron-save").textContent = "保存修改";
    $("#cron-cancel").classList.remove("hidden");
    $("#c-name").value = j.name;
    $("#c-cron").value = j.cron;
    $("#c-script").value = j.script;
    $("#c-enabled").checked = j.enabled;
    window.scrollTo({ top: 0, behavior: "smooth" });
  };
  act("del").onclick = async () => {
    if (!confirm(`确定删除任务「${j.name}」？（执行历史仍保留）`)) return;
    try { await api(`/api/cron/${j.id}`, { method: "DELETE" }); toast("已删除"); loadCron(); }
    catch (e) { toast(e.message, false); }
  };
  return el;
}

$("#cron-save").addEventListener("click", async () => {
  const payload = {
    name: $("#c-name").value.trim(),
    cron: $("#c-cron").value.trim(),
    script: $("#c-script").value.trim(),
    enabled: $("#c-enabled").checked,
  };
  if (!payload.name) { toast("请填写任务名称", false); return; }
  if (!payload.script) { toast("请填写脚本路径", false); return; }
  try {
    if (editingCronId) {
      await api(`/api/cron/${editingCronId}`, { method: "PUT", body: JSON.stringify(payload) });
      toast("已保存修改");
      resetCronForm();
    } else {
      await api("/api/cron", { method: "POST", body: JSON.stringify(payload) });
      toast("已添加" + (payload.enabled ? " 并启动" : ""));
      resetCronForm();
    }
    loadCron();
  } catch (e) { toast(e.message, false); }
});

$("#cron-cancel").addEventListener("click", resetCronForm);

let cronLogItems = [];
let cronLogOpenId = null;  // 当前展开的明细行 ID（跨自动刷新保留）

async function loadCronLogs() {
  try {
    const jobId = $("#cron-log-job").value;
    const { items } = await api("/api/cron/logs?limit=100" +
      (jobId ? "&job_id=" + encodeURIComponent(jobId) : ""));
    cronLogItems = items;
    renderCronLogList();
  } catch (e) { toast("加载执行历史失败: " + e.message, false); }
}

function renderCronLogList() {
  const tb = $("#cron-log-tbody");
  tb.innerHTML = "";
  $$(".cron-log-detail-row").forEach(r => r.remove());
  if (!cronLogItems.length) {
    cronLogOpenId = null;
    tb.innerHTML = '<tr><td colspan="6"><span class="muted">暂无执行记录 —— 启动任务后，cron 命中即自动执行并记录输出</span></td></tr>';
    return;
  }
  let reopened = false;
  for (const it of cronLogItems) {
    const tr = document.createElement("tr");
    tr.className = "clickable";
    const badge = it.status === "ok" ? '<span class="badge green">OK</span>'
      : it.status === "error" ? '<span class="badge red">ERROR</span>'
      : `<span class="badge gray">${esc(it.status || "—")}</span>`;
    tr.innerHTML =
      `<td class="mono">${fmtTime(it.ts)}</td>` +
      `<td>${esc(it.job_name || "")}</td>` +
      `<td>${badge}</td>` +
      `<td class="mono">${it.duration_ms != null ? it.duration_ms + " ms" : "—"}</td>` +
      `<td class="mono">${it.exit_code != null ? it.exit_code : "—"}</td>` +
      `<td><span class="err-preview" title="点击展开">${esc((it.preview || "").slice(0, 120))}</span></td>`;
    tr.addEventListener("click", () => toggleCronLogDetail(tr, it.id));
    tb.appendChild(tr);
    if (!reopened && it.id === cronLogOpenId) {
      reopened = true;
      toggleCronLogDetail(tr, it.id);  // 保留展开状态：刷新后自动重新展开原行
    }
  }
  if (!reopened) cronLogOpenId = null;
}

async function toggleCronLogDetail(tr, id) {
  const prev = $("#cron-log-detail-" + id);
  if (prev) { prev.remove(); cronLogOpenId = null; return; }
  $$(".cron-log-detail-row").forEach(r => r.remove());
  cronLogOpenId = id;
  const row = document.createElement("tr");
  row.className = "cron-log-detail-row cache-detail-row";
  row.innerHTML = '<td colspan="6"><div class="cache-detail" id="cron-log-detail-' + id +
    '"><span class="muted">加载中…</span></div></td>';
  tr.after(row);
  try {
    const d = await api("/api/cron/logs/" + id);
    const box = $("#cron-log-detail-" + id);
    if (!box) return;
    const badge = d.status === "ok" ? "green" : d.status === "error" ? "red" : "gray";
    box.innerHTML =
      '<div class="detail-meta">' +
      `<span class="badge ${badge}">${esc(d.status || "—")}${d.exit_code != null ? "  exit " + d.exit_code : ""}</span>` +
      `<span class="muted">${fmtTime(d.ts)}  ${esc(d.job_name || "")}${d.duration_ms != null ? "  " + d.duration_ms + " ms" : ""}</span>` +
      "</div>" +
      '<div class="detail-grid"><div><div class="detail-label">输出（stdout + stderr）</div>' +
      '<div class="detail-box">' + esc(d.output || "（无输出）") + "</div></div></div>";
  } catch (e) {
    const box = $("#cron-log-detail-" + id);
    if (box) box.innerHTML = '<span class="warn">加载失败：' + esc(e.message) + "</span>";
  }
}

$("#cron-log-job").addEventListener("change", () => loadCronLogs());

$("#cron-lines-save").addEventListener("click", async () => {
  const n = parseInt($("#cron-lines").value, 10);
  if (Number.isNaN(n) || n < 10 || n > 5000) { toast("保留条数需在 10 - 5000 之间", false); return; }
  try {
    await api("/api/config", { method: "POST", body: JSON.stringify({ cron_log_lines: n }) });
    toast("已保存（写入时按新条数裁剪）");
    loadCron();
  } catch (e) { toast(e.message, false); }
});

$("#cron-logs-clear").addEventListener("click", async () => {
  const jobId = $("#cron-log-job").value;
  const scope = jobId ? "该任务的执行历史" : "全部执行历史";
  if (!confirm(`确定清空${scope}？`)) return;
  try {
    await api("/api/cron/logs/clear", { method: "POST",
      body: JSON.stringify(jobId ? { job_id: jobId } : {}) });
    toast("已清空"); loadCronLogs();
  } catch (e) { toast(e.message, false); }
});

/* ================= MCP 报文缓存 ================= */

let mcpCacheItems = [];
let mcpCacheOpenId = null;  // 当前展开的明细行 ID（跨自动刷新保留）

async function loadMcpCache() {
  try {
    const svcId = $("#mcp-cache-svc").value;
    const { items, count } = await api(
      "/api/mcp/cache?limit=100" + (svcId ? "&svc_id=" + encodeURIComponent(svcId) : ""));
    mcpCacheItems = items;
    setText("#mcp-cache-count", `共 ${count} 条（按上限自动裁剪）`);
    renderMcpCacheList();
  } catch (e) { toast("加载 MCP 报文缓存失败: " + e.message, false); }
}

function renderMcpCacheList() {
  const tb = $("#mcp-cache-tbody");
  tb.innerHTML = "";
  $$(".mcp-cache-detail-row").forEach(r => r.remove());
  if (!mcpCacheItems.length) {
    mcpCacheOpenId = null;
    tb.innerHTML = '<tr><td colspan="7"><span class="muted">暂无缓存报文 —— 为 MCP 服务配置「代理端口」，客户端经该端口访问即可捕获</span></td></tr>';
    return;
  }
  let reopened = false;
  for (const it of mcpCacheItems) {
    const tr = document.createElement("tr");
    tr.className = "clickable";
    const path = it.method + " " + it.path;
    const badge = it.status == null
      ? '<span class="badge gray">—</span>'
      : `<span class="badge ${it.status >= 400 ? "red" : "green"}">${it.status}</span>`;
    tr.innerHTML =
      `<td class="mono">${fmtTime(it.ts)}</td>` +
      `<td>${esc(it.svc_name || "")}</td>` +
      `<td class="path mono" title="${esc(path)}">${esc(path)}</td>` +
      `<td>${badge}</td>` +
      `<td>${it.is_stream ? "流式" : "一次性"}</td>` +
      `<td class="mono">${it.latency_ms != null ? it.latency_ms + " ms" : "—"}</td>` +
      `<td>${it.error ? `<span class="err-preview" title="${esc(it.error)}">${esc(it.error)}</span>` : ""}</td>`;
    tr.addEventListener("click", () => toggleMcpCacheDetail(tr, it.id));
    tb.appendChild(tr);
    if (!reopened && it.id === mcpCacheOpenId) {
      reopened = true;
      toggleMcpCacheDetail(tr, it.id);  // 保留展开状态：刷新后自动重新展开原行
    }
  }
  if (!reopened) mcpCacheOpenId = null;
}

async function toggleMcpCacheDetail(tr, id) {
  const prev = $("#mcp-cache-detail-" + id);
  if (prev) { prev.remove(); mcpCacheOpenId = null; return; }
  $$(".mcp-cache-detail-row").forEach(r => r.remove());
  mcpCacheOpenId = id;
  const row = document.createElement("tr");
  row.className = "mcp-cache-detail-row cache-detail-row";
  row.innerHTML = '<td colspan="7"><div class="cache-detail" id="mcp-cache-detail-' + id +
    '"><span class="muted">加载中…</span></div></td>';
  tr.after(row);
  try {
    const d = await api("/api/mcp/cache/" + id);
    const box = $("#mcp-cache-detail-" + id);
    if (!box) return;
    const badge = d.status == null ? "gray" : (d.status >= 400 ? "red" : "green");
    const reqText = prettyJson(d.request_headers) + "\n\n" + prettyJson(d.request_body);
    const respText = d.error
      ? "--- error ---\n" + d.error
      : (d.is_stream ? String(d.response_body || "（空）") : prettyJson(d.response_body));
    box.innerHTML =
      '<div class="detail-meta">' +
      `<span class="badge ${badge}">${d.status != null ? "HTTP " + d.status : "CONNECTION"}</span>` +
      `<span class="muted">${fmtTime(d.ts)}  ${d.method} ${esc(d.path)}${d.latency_ms != null ? "  " + d.latency_ms + " ms" : ""}</span>` +
      "</div>" +
      '<div class="detail-grid">' +
      '<div><div class="detail-label">Request</div><div class="detail-box">' + esc(reqText) + "</div></div>" +
      '<div><div class="detail-label">Response</div><div class="detail-box">' + esc(respText) + "</div></div>" +
      "</div>";
  } catch (e) {
    const box = $("#mcp-cache-detail-" + id);
    if (box) box.innerHTML = '<span class="warn">加载失败：' + esc(e.message) + "</span>";
  }
}

$("#mcp-cache-svc").addEventListener("change", () => loadMcpCache());

$("#mcp-cache-clear").addEventListener("click", async () => {
  if (!confirm("确定清空全部 MCP 报文缓存？")) return;
  try {
    await api("/api/mcp/cache/clear", { method: "POST" });
    toast("已清空"); loadMcpCache();
  } catch (e) { toast(e.message, false); }
});

/* ================= 报文缓存（含错误分析） ================= */

let cacheItems = [];
let cacheErrOnly = false;
let cacheOpenId = null;  // 当前展开的明细行 ID（跨自动刷新保留）

async function loadCache() {
  try {
    const { items, count } = await api("/api/cache?limit=100");
    cacheItems = items;
    setText("#cache-count", "共 " + count + " 条（按上限自动裁剪）");
    renderCacheList();
    loadErrorStats();
  } catch (e) { toast("加载缓存失败: " + e.message, false); }
}

async function loadErrorStats() {
  try {
    const { stats } = await api("/api/errors?limit=100");
    $("#err-stats").innerHTML = stats.by_status.length
      ? stats.by_status.map(s =>
          `<div class="chip"><b>${s.s === 0 ? "CONNECTION" : "HTTP " + s.s}</b><span>${s.c} 次</span></div>`
        ).join("")
      : '<div class="chip"><b>0</b><span>暂无错误</span></div>';
    $("#err-paths").innerHTML = stats.by_path.length
      ? stats.by_path.map(p => `<span class="tag">${esc(p.path)} × ${p.c}</span>`).join("")
      : "";
  } catch (e) { /* 统计加载失败不影响列表 */ }
}

function renderCacheList() {
  const tb = $("#cache-tbody");
  tb.innerHTML = "";
  $$(".cache-detail-row").forEach(r => r.remove());
  const items = cacheErrOnly
    ? cacheItems.filter(it => (it.status != null && it.status >= 400) || it.error)
    : cacheItems;
  let reopened = false;
  for (const it of items) {
    const tr = document.createElement("tr");
    tr.className = "clickable";
    const tok = (it.prompt_tokens != null && it.completion_tokens != null)
      ? fmtNum(it.prompt_tokens) + " / " + fmtNum(it.completion_tokens) : "—";
    const badge = it.status == null
      ? '<span class="badge gray">—</span>'
      : `<span class="badge ${it.status >= 400 ? "red" : "green"}">${it.status}</span>`;
    tr.innerHTML =
      `<td>${fmtTime(it.ts)}</td>` +
      `<td class="mono path">${esc(it.method)} ${esc(it.path)}</td>` +
      `<td>${badge}</td>` +
      `<td>${it.is_stream ? "流式" : "一次性"}</td>` +
      `<td class="mono">${esc(it.model || "")}</td>` +
      `<td>${tok}</td>` +
      `<td>${it.latency_ms != null ? it.latency_ms + " ms" : "—"}</td>` +
      `<td>${it.error ? '<span class="warn">⚠ 出错</span>' : ""}</td>`;
    tr.onclick = () => toggleCacheDetail(tr, it.id);
    tb.appendChild(tr);
    if (!reopened && it.id === cacheOpenId) {
      reopened = true;
      toggleCacheDetail(tr, it.id);  // 保留展开状态：刷新后自动重新展开原行
    }
  }
  if (!reopened) cacheOpenId = null;
  if (!items.length) {
    tb.innerHTML = '<tr><td colspan="8" class="muted center">' +
      (cacheErrOnly ? "没有错误记录" : "暂无缓存记录") + "</td></tr>";
  }
}

$("#cache-err-only").addEventListener("change", () => {
  cacheErrOnly = $("#cache-err-only").checked;
  renderCacheList();
});

$("#cache-clear").addEventListener("click", async () => {
  if (!confirm("确定清空全部报文缓存？")) return;
  try {
    await api("/api/cache/clear", { method: "POST" });
    toast("已清空"); loadCache();
  } catch (e) { toast(e.message, false); }
});

/* ---- 行展开详情（请求 / 响应固定高度文本框，流式聚合展示）---- */

async function toggleCacheDetail(tr, id) {
  const prev = $("#cache-detail-" + id);
  if (prev) { prev.remove(); cacheOpenId = null; return; }
  $$(".cache-detail-row").forEach(r => r.remove());
  cacheOpenId = id;
  const row = document.createElement("tr");
  row.className = "cache-detail-row";
  row.innerHTML = '<td colspan="8"><div class="cache-detail" id="cache-detail-' + id +
    '"><span class="muted">加载中…</span></div></td>';
  tr.after(row);
  try {
    const d = await api("/api/cache/" + id);
    const box = $("#cache-detail-" + id);
    if (!box) return;
    const badge = d.status == null ? "gray" : (d.status >= 400 ? "red" : "green");
    const reqText = prettyJson(d.request_headers) + "\n\n" + prettyJson(d.request_body);
    const respText = d.is_stream ? aggregateSse(d.response_body) : prettyJson(d.response_body);
    box.innerHTML =
      '<div class="detail-meta">' +
      (d.status != null ? `<span class="badge ${badge}">HTTP ${d.status}</span>` : "") +
      `<span class="mono">${esc(d.method)} ${esc(d.path)}</span>` +
      `<span class="muted">${fmtTime(d.ts)}</span>` +
      `<span class="muted">${d.is_stream ? "流式响应（已聚合）" : "一次性响应"}${d.latency_ms != null ? " · " + d.latency_ms + " ms" : ""}</span>` +
      (d.error ? `<span class="warn">⚠ ${esc(String(d.error).slice(0, 160))}</span>` : "") +
      '<button class="btn ghost danger detail-del">✕ 删除此条</button>' +
      "</div>" +
      '<div class="detail-grid">' +
      '<div><div class="detail-label">Request（Headers + Body，Key 已脱敏）</div>' +
      '<pre class="detail-box">' + esc(reqText) + "</pre></div>" +
      '<div><div class="detail-label">Response</div>' +
      '<pre class="detail-box">' + esc(respText) + "</pre></div>" +
      "</div>";
    box.querySelector(".detail-del").onclick = async () => {
      try {
        await api("/api/cache/" + id, { method: "DELETE" });
        toast("已删除"); loadCache();
      } catch (e) { toast(e.message, false); }
    };
  } catch (e) {
    const box = $("#cache-detail-" + id);
    if (box) box.innerHTML = '<span class="warn">加载失败：' + esc(e.message) + "</span>";
  }
}

function prettyJson(s) {
  if (s == null || s === "") return "（空）";
  try { return JSON.stringify(JSON.parse(s), null, 2); } catch (e) { return String(s); }
}

function aggregateSse(text) {
  let content = "";
  let usage = null;
  let errObj = null;
  for (const line of String(text || "").split("\n")) {
    const t = line.trim();
    if (!t.startsWith("data:")) continue;
    const data = t.slice(5).trim();
    if (!data || data === "[DONE]") continue;
    let obj;
    try { obj = JSON.parse(data); } catch (e) { continue; }
    if (!obj || typeof obj !== "object") continue;
    if (obj.error) { errObj = obj.error; continue; }
    if (obj.usage && typeof obj.usage === "object") usage = obj.usage;
    for (const ch of obj.choices || []) {
      if (!ch || typeof ch !== "object") continue;
      const delta = ch.delta || {};
      if (typeof delta.content === "string") content += delta.content;
      if (ch.message && typeof ch.message.content === "string") content += ch.message.content;
    }
  }
  let out = content || "（无可聚合内容）";
  if (usage) {
    out += "\n\n--- usage ---\n" +
      "prompt_tokens: " + (usage.prompt_tokens ?? "—") +
      "\ncompletion_tokens: " + (usage.completion_tokens ?? "—") +
      "\ntotal_tokens: " + (usage.total_tokens ?? "—");
  }
  if (errObj) out += (content ? "\n\n" : "") + "--- error ---\n" + JSON.stringify(errObj, null, 2);
  return out;
}

/* ================= 侧栏信息 + 自动刷新 ================= */

async function loadServerInfo() {
  try {
    const c = await api("/api/config");
    setText("#port-info", "PORT " + location.port);
    const dir = c.server.data_dir.replace(/[\\/]+/g, "/").split("/");
    setText("#server-info", "v" + c.server.version + " · " + dir.slice(-2).join("/"));
  } catch (e) { /* ignore */ }
  refreshSysLine();
  loadHeartbeatLine();
}

setInterval(() => {
  if (document.hidden) return;
  if (currentPage === "overview") loadOverview();
  else if (currentPage === "mcp") loadMcp();
  else if (currentPage === "mcp-cache") loadMcpCache();
  else if (currentPage === "cron") loadCron();
  else if (currentPage === "cache") loadCache();
}, 30000);

/* 心跳与系统状态每 5 秒刷新（全页面）：后端恢复后 5 秒内侧边栏自动回到 ONLINE */
setInterval(() => {
  if (document.hidden) return;
  loadHeartbeatLine();
  refreshSysLine();
  if (currentPage === "overview") loadHeartbeat();
}, 5000);

loadServerInfo();
refreshPage("overview");
