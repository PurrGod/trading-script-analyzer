// Swing Positioning window: expiry multi-select + gamma/delta exposure by strike.
// Reads /api/swing/expiries and /api/swing/positioning (src/web/swing_app.py).
"use strict";

const $ = id => document.getElementById(id);
const SYMBOLS = ["SPX", "QQQ", "SPY", "NDX", "AAPL", "MSFT", "AMZN", "GOOGL",
                 "META", "NVDA", "TSLA"];
const STATE = {
  symbol: ((new URLSearchParams(location.search).get("symbol") || "SPX").toUpperCase()),
  catalog: null,
  selected: new Set(),
  positioning: null,
  range: "near",
  posSeq: 0,
  loading: false,
};
const fmtTimeET = d => (d || new Date()).toLocaleTimeString("en-US", {
  hour12: false, hour: "2-digit", minute: "2-digit", second: "2-digit",
  timeZone: "America/New_York",
});
const fmtNum = (v, d = 2) => (v == null || !isFinite(v)) ? "—" : Number(v).toFixed(d);
function fmtExp(v, short = false) {
  if (v == null || !isFinite(v)) return "—";
  const a = Math.abs(v), sign = v < 0 ? "-" : "+";
  if (a >= 1e9) return sign + (a / 1e9).toFixed(short ? 1 : 2) + "bn";
  if (a >= 1e6) return sign + (a / 1e6).toFixed(short ? 0 : 0) + "M";
  if (a >= 1e3) return sign + (a / 1e3).toFixed(0) + "K";
  return (v < 0 ? "-" : "+") + a.toFixed(0);
}
const cls = v => (v == null || !isFinite(v) || v === 0) ? "" : (v > 0 ? "up" : "down");

function dayUTC(iso) {
  const [y, m, d] = iso.split("-").map(Number);
  return new Date(Date.UTC(y, m - 1, d));
}
function isoOf(dt) { return dt.toISOString().slice(0, 10); }
function mondayOf(iso) {
  const d = dayUTC(iso);
  const dow = (d.getUTCDay() + 6) % 7;      // Mon=0 .. Sun=6
  d.setUTCDate(d.getUTCDate() - dow);
  return d;
}
function addDays(dt, n) { const x = new Date(dt.getTime()); x.setUTCDate(x.getUTCDate() + n); return x; }

function initSymbols() {
  const sel = $("symbol-select");
  const opts = SYMBOLS.slice();
  if (!opts.includes(STATE.symbol)) opts.unshift(STATE.symbol);
  sel.innerHTML = opts.map(s => `<option value="${s}">${s}</option>`).join("");
  sel.value = STATE.symbol;
  sel.onchange = () => {
    STATE.symbol = sel.value;
    STATE.selected.clear();
    STATE.positioning = null;
    try { history.replaceState(null, "", `?symbol=${encodeURIComponent(STATE.symbol)}`); } catch (e) {}
    loadCatalog();
  };
}

async function getJSON(url) {
  const r = await fetch(url);
  if (!r.ok) throw new Error(`HTTP ${r.status}`);
  return r.json();
}

function setStatus(text, warn) {
  const el = $("status");
  el.textContent = text;
  el.style.color = warn ? "var(--yellow)" : "var(--dim)";
}

// ── expiries / chips ──────────────────────────────────────────────────────
function saveSelection() {
  try { localStorage.setItem("swing.sel." + STATE.symbol, JSON.stringify([...STATE.selected])); } catch (e) {}
}
function loadSavedSelection() {
  try {
    const raw = localStorage.getItem("swing.sel." + STATE.symbol);
    const arr = raw ? JSON.parse(raw) : [];
    return Array.isArray(arr) ? arr : [];
  } catch (e) { return []; }
}
function weekDates(offsetWeeks) {
  const cat = STATE.catalog;
  if (!cat || !cat.today) return [];
  const start = addDays(mondayOf(cat.today), offsetWeeks * 7);
  const end = addDays(start, 6);
  const lo = isoOf(start), hi = isoOf(end);
  return (cat.expiries || []).filter(e => e.date >= lo && e.date <= hi).map(e => e.date);
}
function defaultSelection() {
  const cat = STATE.catalog || { expiries: [] };
  const exps = cat.expiries || [];
  let sel = weekDates(1);                                  // next week
  if (!sel.length) sel = exps.filter(e => e.dte >= 1 && e.dte <= 7).map(e => e.date);
  if (!sel.length) sel = exps.slice(0, 3).map(e => e.date);
  return sel;
}
function renderChips() {
  const cat = STATE.catalog || { expiries: [] };
  const box = $("expiry-chips");
  const exps = cat.expiries || [];
  if (!exps.length) {
    box.innerHTML = `<div class="empty">${cat.error ? "error: " + escapeHtml(cat.error) : "no expiries found"}</div>`;
    return;
  }
  box.innerHTML = exps.map(e => {
    const on = STATE.selected.has(e.date);
    const g = (e.net_gex != null && isFinite(e.net_gex))
      ? `<span class="gex ${cls(e.net_gex)}">${fmtExp(e.net_gex, true)}</span>` : "";
    const src = e.source === "matrix" ? " (matrix)" : "";
    return `<button class="chip${on ? " active" : ""}" data-exp="${e.date}" ` +
      `title="${e.date} · ${e.dte}d · net GEX ${fmtExp(e.net_gex)}${src}">` +
      `<span>${e.date.slice(5)}</span><span class="dte">${e.dte}d${e.dte === 0 ? " · 0DTE" : ""}</span>${g}</button>`;
  }).join("");
  box.querySelectorAll("[data-exp]").forEach(b => {
    b.onclick = () => {
      const d = b.dataset.exp;
      if (STATE.selected.has(d)) STATE.selected.delete(d); else STATE.selected.add(d);
      saveSelection();
      renderChips();
      loadPositioning();
    };
  });
}
function setPreset(kind) {
  const cat = STATE.catalog || { expiries: [] };
  let pick = [];
  if (kind === "this_week") pick = weekDates(0);
  else if (kind === "next_week") pick = weekDates(1);
  else if (kind === "week_after") pick = weekDates(2);
  else if (kind === "all") pick = (cat.expiries || []).map(e => e.date);
  STATE.selected = new Set(pick);
  saveSelection();
  renderChips();
  loadPositioning();
}

async function loadCatalog(force) {
  setStatus("loading expiries…");
  try {
    const d = await getJSON(`/api/swing/expiries?symbol=${encodeURIComponent(STATE.symbol)}&days=21`);
    STATE.catalog = d;
    const have = new Set((d.expiries || []).map(e => e.date));
    let sel = loadSavedSelection().filter(x => have.has(x));
    if (!sel.length) sel = defaultSelection();
    STATE.selected = new Set(sel);
    $("spot").textContent = d.spot != null ? `spot ${fmtNum(d.spot)}` : "";
    $("asof").textContent = d.as_of ? `map ${String(d.as_of).slice(11, 16)}` : "";
    renderChips();
    if (d.warnings && d.warnings.length) setStatus(d.warnings.join(" · "), true);
    else setStatus("");
    await loadPositioning();
  } catch (e) {
    setStatus("expiry load failed: " + e.message, true);
  }
}

// ── positioning ───────────────────────────────────────────────────────────
async function loadPositioning() {
  const seq = ++STATE.posSeq;
  const exps = [...STATE.selected].sort();
  if (!exps.length) {
    STATE.positioning = null;
    renderAll();
    setStatus("select at least one expiry");
    return;
  }
  setStatus("updating…");
  try {
    const url = `/api/swing/positioning?symbol=${encodeURIComponent(STATE.symbol)}` +
      `&expiries=${encodeURIComponent(exps.join(","))}`;
    const d = await getJSON(url);
    if (seq !== STATE.posSeq) return;
    STATE.positioning = d;
    renderAll();
    setStatus("updated " + fmtTimeET());
    $("asof").textContent = d.as_of ? `as of ${String(d.as_of).slice(0, 16).replace("T", " ")}` : "";
  } catch (e) {
    if (seq === STATE.posSeq) setStatus("positioning failed: " + e.message, true);
  }
}

function mergeByStrike(p) {
  const m = new Map();
  const c = p && p.combined;
  if (!c) return m;
  for (const b of c.gamma_bars || []) {
    const r = m.get(b.strike) || { strike: b.strike };
    r.gc = b.calls; r.gp = b.puts; r.gt = b.total; m.set(b.strike, r);
  }
  for (const b of c.delta_bars || []) {
    const r = m.get(b.strike) || { strike: b.strike };
    r.dc = b.calls; r.dp = b.puts; r.dt = b.total; m.set(b.strike, r);
  }
  return m;
}

function renderAll() {
  renderTiles();
  renderCharts();
  renderTable();
}

function renderTiles() {
  const p = STATE.positioning;
  const box = $("tiles");
  if (!p || !p.combined || !(p.selected || []).length) {
    box.innerHTML = `<div class="tile"><div class="k">POSITIONING</div><div class="v dim">no expiries selected</div></div>`;
    return;
  }
  const c = p.combined;
  const spot = p.spot;
  const good = (p.per_expiry || []).filter(e => e.available);
  const nSel = p.selected.length;
  const tiles = [
    { k: "SPOT", v: fmtNum(spot), s: `${nSel} ${nSel === 1 ? "expiry" : "expiries"} selected` },
    { k: "NET GEX", v: fmtExp(c.net_gex), cls: cls(c.net_gex),
      s: `call ${fmtExp(c.call_gex)} · put ${fmtExp(c.put_gex)}` },
    { k: "NET DELTA", v: fmtExp(c.net_delta), cls: cls(c.net_delta),
      s: `call ${fmtExp(c.call_delta)} · put -${fmtExp(c.put_delta).replace("+", "")}` },
    { k: "MAX GAMMA", v: c.max_gamma_strike != null ? c.max_gamma_strike.toFixed(0) : "—",
      s: `call peak ${c.max_call_gamma_strike != null ? c.max_call_gamma_strike.toFixed(0) : "—"} · ` +
         `put peak ${c.max_put_gamma_strike != null ? c.max_put_gamma_strike.toFixed(0) : "—"}` },
    { k: "MAX DELTA", v: c.max_delta_strike != null ? c.max_delta_strike.toFixed(0) : "—",
      s: `zero γ ${good[0] && good[0].gamma_levels ? (good[0].gamma_levels.zero_gamma ?? "—") : "—"} (first expiry)` },
  ];
  box.innerHTML = tiles.map(t =>
    `<div class="tile"><div class="k">${t.k}</div>` +
    `<div class="v ${t.cls || ""}">${t.v}</div>` +
    `<div class="s">${t.s || ""}</div></div>`).join("");
}

function nearSpan(p) {
  const ems = (p.per_expiry || []).filter(e => e.available)
    .map(e => Number(e.expected_move && e.expected_move.expected_move_abs) || 0);
  const em = ems.length ? Math.max(...ems) : 0;
  const spot = p.spot;
  if (spot == null) return null;
  return Math.max(em * 1.5, spot * 0.02);
}

function drawChart(svgId, noteId, kind, p) {
  const svg = $(svgId);
  if (!svg) return;
  const c = p && p.combined;
  const bars = (c && (kind === "gamma" ? c.gamma_bars : c.delta_bars)) || [];
  const spot = p ? p.spot : null;
  const W = svg.clientWidth || 600, H = svg.clientHeight || 280;
  svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
  if (!bars.length) {
    svg.innerHTML = `<text x="12" y="24" fill="#8a8a8a" font-size="13">no data</text>`;
    return;
  }
  let plotted = bars;
  if (STATE.range === "near" && spot != null) {
    const span = nearSpan(p);
    if (span != null) {
      const near = bars.filter(b => b.strike >= spot - span && b.strike <= spot + span);
      if (near.length) plotted = near;
    }
  }
  const vals = plotted.map(b => {
    const calls = kind === "gamma" ? (b.calls || 0) : (b.calls || 0);
    const puts = kind === "gamma" ? (b.puts || 0) : -(b.puts || 0);   // delta puts are magnitudes
    return { strike: b.strike, calls, puts, total: b.total };
  });
  const lo = Math.min(...vals.map(v => v.strike));
  const hi = Math.max(...vals.map(v => v.strike));
  const spanX = Math.max(1e-6, hi - lo);
  const steps = vals.map(v => v.strike).sort((a, b) => a - b);
  let step = Infinity;
  for (let i = 1; i < steps.length; i++) step = Math.min(step, steps[i] - steps[i - 1]);
  if (!isFinite(step) || step <= 0) step = spanX / 20;
  const padL = 62, padR = 12, padT = 16, padB = 24;
  const plotW = Math.max(20, W - padL - padR), plotH = Math.max(20, H - padT - padB);
  const maxAbs = Math.max(1, ...vals.map(v => Math.max(Math.abs(v.calls), Math.abs(v.puts))));
  const y0 = padT + plotH / 2;
  const half = (plotH / 2) * 0.9;
  const xOf = s => padL + (s - lo) / spanX * plotW;
  const yOf = v => y0 - (v / maxAbs) * half;
  const bw = Math.max(1.5, Math.min(26, (plotW / spanX) * step * 0.78));
  const out = [];
  out.push(`<line x1="${padL}" y1="${y0.toFixed(1)}" x2="${padL + plotW}" y2="${y0.toFixed(1)}" stroke="#3a3a3a"/>`);
  for (const v of vals) {
    const x = xOf(v.strike);
    if (v.calls) {
      const yc = yOf(v.calls), top = Math.min(y0, yc), h = Math.max(1, Math.abs(yc - y0));
      out.push(`<rect x="${(x - bw / 2).toFixed(1)}" y="${top.toFixed(1)}" width="${bw.toFixed(1)}" height="${h.toFixed(1)}" fill="#7fc97f" opacity="0.85"/>`);
    }
    if (v.puts) {
      const yp = yOf(v.puts), top = Math.min(y0, yp), h = Math.max(1, Math.abs(yp - y0));
      out.push(`<rect x="${(x - bw / 2).toFixed(1)}" y="${top.toFixed(1)}" width="${bw.toFixed(1)}" height="${h.toFixed(1)}" fill="#e06c75" opacity="0.85"/>`);
    }
  }
  if (spot != null && spot >= lo && spot <= hi) {
    const sx = xOf(spot);
    out.push(`<line x1="${sx.toFixed(1)}" y1="${padT - 4}" x2="${sx.toFixed(1)}" y2="${(padT + plotH).toFixed(1)}" stroke="#e5c07b" stroke-dasharray="3 3"/>`);
    out.push(`<text x="${(sx + 4).toFixed(1)}" y="${(padT + 8).toFixed(1)}" fill="#e5c07b" font-size="10">Spot ${fmtNum(spot)}</text>`);
  }
  out.push(`<text x="${padL - 5}" y="${(padT + 9).toFixed(1)}" text-anchor="end" fill="#8a8a8a" font-size="10">+${fmtExp(maxAbs, true).replace("+", "")}</text>`);
  out.push(`<text x="${padL - 5}" y="${(padT + plotH).toFixed(1)}" text-anchor="end" fill="#8a8a8a" font-size="10">-${fmtExp(maxAbs, true).replace("+", "")}</text>`);
  const ticks = 6;
  for (let i = 0; i <= ticks; i++) {
    const s = lo + spanX * i / ticks;
    out.push(`<text x="${xOf(s).toFixed(1)}" y="${(padT + plotH + 15).toFixed(1)}" text-anchor="middle" fill="#8a8a8a" font-size="10">${s.toFixed(0)}</text>`);
  }
  svg.innerHTML = out.join("");
  svg._geom = { lo, hi, padL, plotW, padT, plotH, W, strikes: steps };
  if (noteId) {
    $(noteId).textContent = `${vals.length} strikes · ${STATE.range === "near" ? "near spot" : "all"}` +
      (p && p.selected && p.selected.length > 1 ? ` · ${p.selected.length} expiries summed` : "");
  }
  wireChartHover(svg);
}

function wireChartHover(svg) {
  if (svg._hoverWired) return;
  svg._hoverWired = true;
  svg.addEventListener("mousemove", ev => {
    const g = svg._geom, p = STATE.positioning;
    if (!g || !p) return;
    const rect = svg.getBoundingClientRect();
    const mx = (ev.clientX - rect.left) * (g.W / Math.max(1, rect.width));
    if (mx < g.padL || mx > g.padL + g.plotW) { hideTip(); return; }
    const s = g.lo + (mx - g.padL) / g.plotW * (g.hi - g.lo);
    let best = null, bd = Infinity;
    for (const x of g.strikes) {
      const d = Math.abs(x - s);
      if (d < bd) { bd = d; best = x; }
    }
    if (best == null) { hideTip(); return; }
    const m = mergeByStrike(p).get(best) || {};
    const putGamma = m.gp != null ? m.gp : null;
    const putDelta = m.dp != null ? -Math.abs(m.dp) : null;
    const tip = $("tip");
    tip.innerHTML =
      `<b>${best.toFixed(0)}</b>` +
      `<br>Γ call ${fmtExp(m.gc)} · put ${fmtExp(putGamma)} · net ${fmtExp(m.gt)}` +
      `<br>Δ call ${fmtExp(m.dc)} · put ${fmtExp(putDelta)} · net ${fmtExp(m.dt)}`;
    tip.classList.remove("hidden");
    const tw = tip.offsetWidth, th = tip.offsetHeight;
    let left = ev.clientX + 14, top = ev.clientY - th - 10;
    if (left + tw > window.innerWidth - 8) left = ev.clientX - tw - 14;
    if (top < 8) top = ev.clientY + 16;
    tip.style.left = Math.max(8, left) + "px";
    tip.style.top = Math.max(8, top) + "px";
  });
  svg.addEventListener("mouseleave", hideTip);
}
function hideTip() { const t = $("tip"); if (t) t.classList.add("hidden"); }

function renderCharts() {
  const p = STATE.positioning;
  drawChart("gamma-svg", "gamma-note", "gamma", p);
  drawChart("delta-svg", "delta-note", "delta", p);
}

function renderTable() {
  const p = STATE.positioning;
  const wrap = $("expiry-table-wrap");
  const note = $("table-note");
  if (!p || !(p.per_expiry || []).length) {
    wrap.innerHTML = `<div class="empty">no expiries selected</div>`;
    if (note) note.textContent = "";
    return;
  }
  if (note) note.textContent = "gamma/delta are vendor swing/gex per-expiry scope (all strikes, single expiry)";
  const head = `<thead><tr>` +
    ["Expiry", "DTE", "Net Γ", "Call Γ", "Put Γ", "Net Δ", "Call Δ", "Put Δ",
     "Max γ", "Zero γ", "Call wall", "Put wall", "Max pain", "EM ±", "IV%"]
      .map(h => `<th>${h}</th>`).join("") + `</tr></thead>`;
  const rows = (p.per_expiry || []).map(e => {
    if (!e.available) {
      return `<tr><td>${e.date || "—"}</td><td>${e.dte ?? "—"}</td>` +
        `<td colspan="13" class="dim">unavailable: ${escapeHtml(e.reason || "no data")}</td></tr>`;
    }
    const gl = e.gamma_levels || {};
    const lv = e.levels || {};
    const em = e.expected_move || {};
    return `<tr>` +
      `<td>${e.date}</td><td>${e.dte ?? "—"}</td>` +
      `<td class="${cls(e.net_gex)}">${fmtExp(e.net_gex)}</td>` +
      `<td class="${cls(e.call_gex)}">${fmtExp(e.call_gex)}</td>` +
      `<td class="${cls(e.put_gex)}">${fmtExp(e.put_gex)}</td>` +
      `<td class="${cls(e.net_delta)}">${fmtExp(e.net_delta)}</td>` +
      `<td class="${cls(e.call_delta)}">${fmtExp(e.call_delta)}</td>` +
      `<td class="down">-${fmtExp(e.put_delta).replace("+", "")}</td>` +
      `<td>${e.max_gamma_strike != null ? Number(e.max_gamma_strike).toFixed(0) : "—"}</td>` +
      `<td>${gl.zero_gamma != null ? Number(gl.zero_gamma).toFixed(0) : "—"}</td>` +
      `<td>${lv.call_wall != null ? Number(lv.call_wall).toFixed(0) : "—"}</td>` +
      `<td>${lv.put_wall != null ? Number(lv.put_wall).toFixed(0) : "—"}</td>` +
      `<td>${lv.max_pain != null ? Number(lv.max_pain).toFixed(0) : "—"}</td>` +
      `<td>${em.expected_move_abs != null ? "±" + Number(em.expected_move_abs).toFixed(1) : "—"}` +
      `${em.expected_move_percent != null ? " (" + Number(em.expected_move_percent).toFixed(2) + "%)" : ""}</td>` +
      `<td>${em.atm_iv_percent != null ? Number(em.atm_iv_percent).toFixed(1) : "—"}</td>` +
      `</tr>`;
  }).join("");
  wrap.innerHTML = `<table id="expiry-table">${head}<tbody>${rows}</tbody></table>`;
}

function escapeHtml(s) {
  return String(s ?? "").replace(/[&<>"']/g, c => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

// ── wiring ────────────────────────────────────────────────────────────────
function init() {
  initSymbols();
  $("presets").querySelectorAll("[data-preset]").forEach(b => {
    b.onclick = () => setPreset(b.dataset.preset);
  });
  $("range-group").querySelectorAll("[data-range]").forEach(b => {
    b.onclick = () => {
      STATE.range = b.dataset.range;
      $("range-group").querySelectorAll("[data-range]").forEach(x =>
        x.classList.toggle("active", x === b));
      renderCharts();
    };
  });
  $("refresh-btn").onclick = () => { loadCatalog(true); };
  let rz = null;
  window.addEventListener("resize", () => {
    if (rz) cancelAnimationFrame(rz);
    rz = requestAnimationFrame(() => { renderCharts(); });
  });
  loadCatalog();
  setInterval(() => { if (!document.hidden) loadPositioning(); }, 15000);
  setInterval(() => { if (!document.hidden) loadCatalog(); }, 300000);
}
init();
