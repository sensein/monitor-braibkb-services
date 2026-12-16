// BrainKB status page: renders data/status.json (written every 30 min by collector/collect.py).
// Filters: service (All or one), time range, which charts; the incident log filters by kind. State lives in the URL hash.
"use strict";

const STATE_LABEL = { up: "Up", operational: "Operational", degraded: "Degraded", down: "Down", outage: "Outage",
  maintenance: "Maintenance", nodata: "No data", unknown: "Unknown" };
const STATE_ICON = { operational: "✓", up: "✓", degraded: "!", down: "✕", maintenance: "⚙", unknown: "?", nodata: "?" };
const BANNER_TITLE = { operational: "All systems operational", degraded: "Degraded performance", down: "Service outage",
  maintenance: "Under maintenance", unknown: "Status unknown" };

let DATA = null;
const charts = {};
const ui = { service: "all", range: "7d", views: new Set(["availability", "requests", "latency", "errors"]), kind: "all" };

const $ = (s, el = document) => el.querySelector(s);
const css = (v) => getComputedStyle($(".viz-root")).getPropertyValue(v).trim();
const fmt = (n, d = 0) => n == null ? "–" : Number(n).toLocaleString("en-US", { maximumFractionDigits: d, minimumFractionDigits: d });
const fmtPct = (n) => n == null ? "–" : (n >= 99.995 ? "100" : n.toFixed(n >= 99 ? 2 : 1)) + "%";
const fmtMs = (n) => n == null ? "–" : n >= 1000 ? (n / 1000).toFixed(2) + " s" : Math.round(n) + " ms";
const utc = (iso) => iso ? iso.replace("T", " ").replace(/:\d\dZ$/, " UTC").replace("Z", " UTC") : "–";
const dur = (m) => m == null ? "" : m < 60 ? `${m} min` : m < 1440 ? `${(m / 60).toFixed(1)} h` : `${(m / 1440).toFixed(1)} days`;
const pill = (state, text) => `<span class="pill s-${state}"><span class="dot" aria-hidden="true"></span>${text ?? STATE_LABEL[state] ?? state}</span>`;
const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));

// ------------------------------------------------------------------ URL state
function readHash() {
  const p = new URLSearchParams(location.hash.slice(1));
  if (p.get("service")) ui.service = p.get("service");
  if (["24h", "7d", "30d", "90d"].includes(p.get("range"))) ui.range = p.get("range");
  if (p.get("views")) ui.views = new Set(p.get("views").split(",").filter(Boolean));
  if (p.get("kind")) ui.kind = p.get("kind");
}
function writeHash() {
  const p = new URLSearchParams({ service: ui.service, range: ui.range, views: [...ui.views].join(","), kind: ui.kind });
  history.replaceState(null, "", "#" + p.toString());
}

// ------------------------------------------------------------------ load
async function load() {
  try {
    const r = await fetch("data/status.json?t=" + Date.now(), { cache: "no-store" });
    if (!r.ok) throw new Error("HTTP " + r.status);
    DATA = await r.json();
  } catch (e) {
    $("#banner-title").textContent = "Status data not available yet";
    $("#banner-msg").textContent = "The first collection run has not finished, or the data file is missing (" + e.message + ").";
    $("#updated").textContent = "";
    return;
  }
  if (!DATA.services.some((s) => s.id === ui.service)) ui.service = DATA.services.length === 1 ? DATA.services[0].id : "all";
  render();
}

function selected() { return DATA.services.find((s) => s.id === ui.service) || null; }

// ------------------------------------------------------------------ render
function render() {
  writeHash();
  $("#title").textContent = DATA.title || "BrainKB service status";
  document.title = DATA.title || "BrainKB service status";
  $("#updated").textContent = "Updated " + utc(DATA.generated_at);
  renderServiceFilter();
  const svc = selected();
  renderBanner(svc);
  renderPlanned(svc);
  $("#overview").hidden = !!svc;
  $("#detail").hidden = !svc;
  if (!svc) renderOverview();
  else renderDetail(svc);
  renderLog(svc);
  const since = svc ? svc.monitoring_since : DATA.services.map((s) => s.monitoring_since).filter(Boolean).sort()[0];
  $("#since").textContent = since ? `Monitoring since ${utc(since)}.` : "";
}

function renderServiceFilter() {
  const seg = $("#service-seg");
  const items = [{ id: "all", name: "All services", state: DATA.overall }, ...DATA.services.map((s) => ({ id: s.id, name: s.name, state: s.status.state }))];
  seg.innerHTML = items.map((i) =>
    `<button type="button" role="radio" data-service="${esc(i.id)}" class="${i.id === ui.service ? "on" : ""}" aria-checked="${i.id === ui.service}">
       <span class="pill s-${i.state}"><span class="dot" aria-hidden="true"></span></span>${esc(i.name)}</button>`).join("");
  seg.onclick = (e) => {
    const b = e.target.closest("button"); if (!b) return;
    ui.service = b.dataset.service; render();
  };
}

function renderBanner(svc) {
  const state = svc ? svc.status.state : DATA.overall;
  const b = $("#banner");
  b.dataset.state = state;
  $(".banner-icon", b).textContent = STATE_ICON[state] || "?";
  let title = BANNER_TITLE[state] || state;
  let msg = svc ? svc.status.message : "";
  if (!svc) {
    const bad = DATA.services.filter((s) => s.status.state !== "operational");
    msg = bad.length ? bad.map((s) => `${s.name}: ${STATE_LABEL[s.status.state]}`).join(" · ") : `${DATA.services.length} service${DATA.services.length > 1 ? "s" : ""} monitored.`;
  }
  const m = svc ? svc.status.maintenance : DATA.services.map((s) => s.status.maintenance).find(Boolean);
  if (state === "maintenance" && m) {
    title = "Under maintenance";
    msg = `${m.message}. Started ${utc(m.start)}` + (m.expected_end ? `, expected back by ${utc(m.expected_end)}.` : ".") +
      " This is planned work, not a failure.";
  }
  $("#banner-title").textContent = (svc && DATA.services.length > 1 ? svc.name + ": " : "") + title;
  $("#banner-msg").textContent = msg;
}

function renderPlanned(svc) {
  const now = new Date().toISOString();
  const list = (svc ? [svc] : DATA.services).flatMap((s) => (s.maintenance || [])
    .filter((w) => w.planned && w.start > now).map((w) => ({ ...w, svc: s.name })));
  const el = $("#planned");
  el.hidden = !list.length;
  el.innerHTML = list.map((w) => `${pill("maintenance", "Planned maintenance")} <strong>${esc(w.svc)}</strong>: ${esc(w.message)}, ${utc(w.start)} to ${utc(w.end)}`).join("<br>");
}

function renderOverview() {
  $("#service-list").innerHTML = DATA.services.map((s) => `
    <button type="button" class="svc-row" data-service="${esc(s.id)}">
      <span><span class="svc-name">${esc(s.name)}</span><br><span class="muted">${esc(s.description || "")}</span></span>
      <span class="bars" role="img" aria-label="Daily availability of ${esc(s.name)}, last 90 days">${barsHtml(s.daily)}</span>
      <span class="svc-up">${pill(s.status.state)}<br>${fmtPct(s.summary?.["90d"]?.uptime)} uptime, 90 days</span>
    </button>`).join("");
  $("#service-list").onclick = (e) => { const b = e.target.closest(".svc-row"); if (b) { ui.service = b.dataset.service; render(); } };
  attachBarTips($("#service-list"));
}

function renderDetail(svc) {
  $("#detail-title").textContent = DATA.services.length > 1 ? svc.name : "";
  $("#detail-desc").textContent = DATA.services.length > 1 ? (svc.description || "") : "";
  $("#subtitle").textContent = DATA.services.length > 1 ? "Live status of BrainKB's services" : (svc.description || svc.name);

  $("#components").innerHTML = svc.components.map((c) => `
    <div class="card"><div class="card-name"><span>${esc(c.name)}</span>${pill(c.state)}</div>
    <div class="card-detail">${esc(c.detail)}</div></div>`).join("");

  const s = svc.summary || {};
  const k = (label, value, sub) => `<div class="kpi"><div class="kpi-label">${label}</div><div class="kpi-value">${value}</div><div class="kpi-sub">${sub}</div></div>`;
  $("#kpis").innerHTML = [
    k("Uptime, 24 hours", fmtPct(s["24h"]?.uptime), `7 days ${fmtPct(s["7d"]?.uptime)} · 30 days ${fmtPct(s["30d"]?.uptime)}`),
    k("Requests, 24 hours", fmt(s["24h"]?.requests), `7 days ${fmt(s["7d"]?.requests)}`),
    k("Response time p95, 24 hours", fmtMs(s["24h"]?.p95_ms), `7 days ${fmtMs(s["7d"]?.p95_ms)}`),
    k("Server errors, 24 hours", fmt(s["24h"]?.errors), s["24h"]?.error_rate == null ? "no requests" : `${fmt(s["24h"].error_rate, 2)}% of requests`),
  ].join("");

  $("#bars").innerHTML = barsHtml(svc.daily);
  $("#uptime90").textContent = `${fmtPct(s["90d"]?.uptime)} uptime (maintenance excluded)`;
  $("#state-legend").innerHTML = ["up", "degraded", "down", "maintenance", "nodata"].map((x) => pill(x)).join("");
  attachBarTips($("#bars").parentElement);

  renderCharts(svc);
}

function barsHtml(daily) {
  const days = (daily || []).slice(-90);
  const pad = Array.from({ length: Math.max(0, 90 - days.length) }, () => ({ state: "nodata" }));
  return [...pad, ...days].map((d) => `<span class="bar" tabindex="0" data-state="${d.state}" data-tip="${esc(d.date ? tipForDay(d) : "No data")}"></span>`).join("");
}
function tipForDay(d) {
  return `${d.date}: ${STATE_LABEL[d.state]}` + (d.uptime != null ? ` · ${fmtPct(d.uptime)} up` : "") +
    (d.maintenance_hours ? ` · ${d.maintenance_hours} h maintenance` : "") + ` · ${fmt(d.requests)} requests` + (d.errors ? ` · ${d.errors} errors` : "");
}
let tipEl;
function attachBarTips(root) {
  tipEl = tipEl || Object.assign(document.createElement("div"), { className: "tip", hidden: true });
  $(".viz-root").appendChild(tipEl);
  const show = (e) => {
    const b = e.target.closest(".bar"); if (!b) return;
    tipEl.textContent = b.dataset.tip; tipEl.hidden = false;
    const r = b.getBoundingClientRect();
    tipEl.style.left = Math.min(window.innerWidth - 270, Math.max(8, r.left - 100)) + "px";
    tipEl.style.top = (r.top - 44) + "px";
  };
  root.addEventListener("mouseover", show); root.addEventListener("focusin", show);
  root.addEventListener("mouseout", () => (tipEl.hidden = true)); root.addEventListener("focusout", () => (tipEl.hidden = true));
}

// ------------------------------------------------------------------ charts
function rowsFor(svc) {
  const hours = { "24h": 24, "7d": 168, "30d": 720, "90d": 2160 }[ui.range];
  const src = hours <= 168 ? svc.fine : svc.hourly;
  const cut = new Date(Date.now() - hours * 3600e3).toISOString();
  return { rows: src.filter((r) => r.t >= cut), period: hours <= 168 ? "5 min" : "hour" };
}

function baseOptions(yTitle, extra = {}) {
  const grid = css("--grid"), text = css("--text-secondary");
  return {
    responsive: true, maintainAspectRatio: false, animation: false, normalized: true,
    interaction: { mode: "index", intersect: false },
    plugins: {
      legend: { display: true, position: "top", align: "end", labels: { color: text, boxWidth: 12, boxHeight: 2, usePointStyle: false } },
      tooltip: { backgroundColor: css("--surface-1"), titleColor: css("--text-primary"), bodyColor: css("--text-primary"),
        borderColor: css("--border"), borderWidth: 1, padding: 10 },
    },
    scales: {
      x: { type: "time", time: { tooltipFormat: "yyyy-MM-dd HH:mm 'UTC'" }, grid: { color: grid }, ticks: { color: text, maxRotation: 0, autoSkipPadding: 20 }, border: { color: grid } },
      y: { beginAtZero: true, title: { display: !!yTitle, text: yTitle, color: text }, grid: { color: grid }, ticks: { color: text }, border: { display: false } },
    },
    ...extra,
  };
}
const line = (label, color, data) => ({ label, data, borderColor: color, backgroundColor: color, borderWidth: 2, pointRadius: 0, pointHoverRadius: 4, spanGaps: false, tension: 0 });

function draw(id, config) {
  charts[id]?.destroy();
  charts[id] = new Chart(document.getElementById(id), config);
}

function renderCharts(svc) {
  if (typeof Chart === "undefined") return setTimeout(() => renderCharts(svc), 100);
  const { rows, period } = rowsFor(svc);
  const T = (r) => new Date(r.t);
  document.querySelectorAll(".chart").forEach((f) => (f.hidden = !ui.views.has(f.dataset.view)));
  $("#req-unit").textContent = `(per ${period})`;

  // Availability: one stacked bar per period, colored and named by state
  const states = ["up", "degraded", "down", "maintenance", "nodata"];
  const color = { up: css("--good"), degraded: css("--warning"), down: css("--critical"), maintenance: css("--maint"), nodata: css("--nodata") };
  draw("c-availability", { type: "bar", data: { datasets: states.map((st) => ({
      label: STATE_LABEL[st], backgroundColor: color[st], borderWidth: 0, barPercentage: 1, categoryPercentage: 1,
      data: rows.map((r) => ({ x: T(r), y: r.state === st ? 1 : null })) })) },
    options: baseOptions("", { plugins: { legend: { display: true, position: "top", align: "end", labels: { color: css("--text-secondary"), boxWidth: 10, boxHeight: 10 } },
      tooltip: { ...baseOptions().plugins.tooltip, mode: "nearest", intersect: false, filter: (i) => i.raw.y === 1,
        callbacks: { label: (i) => STATE_LABEL[states[i.datasetIndex]] } } },
      scales: { x: { ...baseOptions().scales.x, stacked: true, offset: false }, y: { stacked: true, display: false, max: 1 } } }) });

  draw("c-requests", { type: "bar", data: { datasets: [{ label: "Requests", data: rows.map((r) => ({ x: T(r), y: r.requests })),
      backgroundColor: css("--series-1"), borderRadius: { topLeft: 2, topRight: 2 }, borderSkipped: "bottom", barPercentage: 0.9, categoryPercentage: 1 }] },
    options: baseOptions("requests", { plugins: { ...baseOptions().plugins, legend: { display: false } } }) });

  draw("c-latency", { type: "line", data: { datasets: [
      line("p50", css("--series-1"), rows.map((r) => ({ x: T(r), y: r.p50 }))),
      line("p95", css("--series-2"), rows.map((r) => ({ x: T(r), y: r.p95 }))) ] },
    options: baseOptions("ms") });

  draw("c-errors", { type: "line", data: { datasets: [
      line("Server errors (5xx)", css("--series-2"), rows.map((r) => ({ x: T(r), y: r.errors }))),
      line("Failed queries (memory, timeout)", css("--series-1"), rows.map((r) => ({ x: T(r), y: r.failed_queries }))) ] },
    options: baseOptions("count") });

  const pctOpts = () => { const o = baseOptions("%", { plugins: { ...baseOptions().plugins, legend: { display: false } } }); o.scales.y.max = 100; return o; };
  draw("c-memory", { type: "line", data: { datasets: [line("Memory used", css("--series-1"), rows.map((r) => ({ x: T(r), y: r.mem })))] }, options: pctOpts() });
  draw("c-disk", { type: "line", data: { datasets: [line("Data disk used", css("--series-1"), rows.map((r) => ({ x: T(r), y: r.disk })))] }, options: pctOpts() });

  // Table view of the same rows (newest first)
  const head = `<tr><th>Time (UTC)</th><th>State</th><th class="num">Requests</th><th class="num">p50</th><th class="num">p95</th><th class="num">5xx</th><th class="num">Failed queries</th><th class="num">Memory</th><th class="num">Disk</th></tr>`;
  $("#data-table").innerHTML = head + rows.slice().reverse().map((r) => `<tr><td>${utc(r.t)}</td><td>${pill(r.state)}</td>
    <td class="num">${fmt(r.requests)}</td><td class="num">${fmtMs(r.p50)}</td><td class="num">${fmtMs(r.p95)}</td>
    <td class="num">${fmt(r.errors)}</td><td class="num">${fmt(r.failed_queries)}</td><td class="num">${r.mem == null ? "–" : fmt(r.mem, 1) + "%"}</td><td class="num">${r.disk == null ? "–" : fmt(r.disk) + "%"}</td></tr>`).join("");
}

// ------------------------------------------------------------------ incident and maintenance log
function renderLog(svc) {
  const list = (svc ? [svc] : DATA.services).flatMap((s) => [
    ...(s.incidents || []).map((i) => ({ ...i, svc: s.name })),
    ...(s.maintenance || []).filter((w) => !w.planned || w.start <= new Date().toISOString()).map((w) => ({
      kind: "maintenance", start: w.start, end: w.end, svc: s.name, message: w.message,
      minutes: w.end ? Math.round((new Date(w.end) - new Date(w.start)) / 60000) : null })),
  ]).filter((e) => ui.kind === "all" || e.kind === ui.kind).sort((a, b) => b.start.localeCompare(a.start));
  $("#log-scope").textContent = svc && DATA.services.length > 1 ? `(${svc.name})` : "";
  const multi = DATA.services.length > 1 && !svc;
  $("#log").innerHTML = list.length ? `<tr><th>Started (UTC)</th><th>Type</th>${multi ? "<th>Service</th>" : ""}<th>Duration</th><th>Details</th></tr>` +
    list.map((e) => `<tr><td>${utc(e.start)}</td><td>${pill(e.kind === "outage" ? "down" : e.kind, STATE_LABEL[e.kind])}</td>${multi ? `<td>${esc(e.svc)}</td>` : ""}
      <td>${e.end ? dur(e.minutes) : "ongoing"}</td><td>${esc(e.message || (e.kind === "outage" ? "Not responding" : "Self-test failed or partial availability"))}</td></tr>`).join("") : "";
  $("#log-empty").hidden = !!list.length;
}

// ------------------------------------------------------------------ controls
function wire() {
  $("#range").onclick = (e) => { const b = e.target.closest("button"); if (!b) return; ui.range = b.dataset.range; syncControls(); render(); };
  $("#views").onchange = () => { ui.views = new Set([...document.querySelectorAll("#views input:checked")].map((i) => i.value)); render(); };
  $("#log-filter").onclick = (e) => { const b = e.target.closest("button"); if (!b) return; ui.kind = b.dataset.kind; syncControls(); render(); };
  $("#theme").onclick = () => {
    const dark = document.documentElement.dataset.theme ? document.documentElement.dataset.theme === "dark" : matchMedia("(prefers-color-scheme: dark)").matches;
    document.documentElement.dataset.theme = dark ? "light" : "dark";
    localStorage.setItem("theme", document.documentElement.dataset.theme);
    if (DATA) render();
  };
  matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => DATA && render());
}
function syncControls() {
  document.querySelectorAll("#range button").forEach((b) => { const on = b.dataset.range === ui.range; b.classList.toggle("on", on); b.setAttribute("aria-checked", on); });
  document.querySelectorAll("#log-filter button").forEach((b) => { const on = b.dataset.kind === ui.kind; b.classList.toggle("on", on); b.setAttribute("aria-checked", on); });
  document.querySelectorAll("#views input").forEach((i) => (i.checked = ui.views.has(i.value)));
}

const saved = localStorage.getItem("theme"); if (saved) document.documentElement.dataset.theme = saved;
readHash(); wire(); syncControls(); load();
setInterval(load, 5 * 60 * 1000);   // pick up the next collection without a reload
