/* Live context + GEX dashboard — native window, no browser.
 *
 * Layout top→bottom: macro/flow/calendar · headlines|read · moves · watchlist ·
 * horizontal GEX strike ladder (+ session scrubber) | GEX info · chart.
 * The chart is created ONCE; its interval is switchable. Pane sizes are
 * drag-resizable and each panel's text scales with its own A−/A+ control.
 */
"use strict";

const STATE_MS = 2000;
const BARS_MS = 30000;
const HIST_MS = 60000;    // ladder history + FLOW series; the server rebuilds every 60s in RTH
const POS = "#c678dd";  // +GEX (purple)
const NEG = "#61afef";  // −GEX (blue)

// ── ET time helpers (every label carries its date when not today) ─────────
const ET_PARTS = new Intl.DateTimeFormat("en-US", {
  timeZone: "America/New_York", hourCycle: "h23",
  year: "numeric", month: "2-digit", day: "2-digit",
  hour: "2-digit", minute: "2-digit", second: "2-digit", weekday: "short",
});
function partsOfDate(d) {
  const p = {};
  for (const { type, value } of ET_PARTS.formatToParts(d)) p[type] = value;
  return { year: +p.year, month: +p.month, day: +p.day, hour: +p.hour,
           minute: +p.minute, second: +p.second, weekday: p.weekday };
}
function etParts(iso) { if (!iso) return null; const d = new Date(iso); return isNaN(d) ? null : partsOfDate(d); }
function todayET() { return partsOfDate(new Date()); }
function pad(n) { return String(n).padStart(2, "0"); }
function hm(p) { return `${pad(p.hour)}:${pad(p.minute)}`; }
function headlineWhen(iso) {
  const p = etParts(iso);
  if (!p) return "time unknown";
  const t = todayET();
  return (p.year === t.year && p.month === t.month && p.day === t.day) ? hm(p) : `${pad(p.month)}-${pad(p.day)} ${hm(p)}`;
}
function readWhen(iso) {
  const p = etParts(iso);
  return p ? `${p.weekday} ${pad(p.month)}-${pad(p.day)} ${pad(p.hour)}:${pad(p.minute)}:${pad(p.second)} ET` : "unknown";
}
function clockET(iso) { const p = etParts(iso); return p ? `${pad(p.hour)}:${pad(p.minute)}:${pad(p.second)} ET` : "—"; }
function ageText(iso) {
  const p = etParts(iso);
  if (!p) return "unknown";
  const secs = (Date.now() - new Date(iso).getTime()) / 1000;
  return !isFinite(secs) ? "unknown" : secs < 90 ? `${secs.toFixed(0)}s ago` : `${(secs / 60).toFixed(0)}m ago`;
}
function eventWhen(dateIso, timeStr) {
  let label = "";
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(dateIso || ""));
  if (m) {
    const [, y, mo, d] = m.map(Number);
    const t = todayET();
    if (y === t.year && mo === t.month && d === t.day) label = "TODAY";
    else {
      const wd = new Intl.DateTimeFormat("en-US", { timeZone: "UTC", weekday: "short" })
        .format(new Date(Date.UTC(y, mo - 1, d)));
      label = `${wd.toUpperCase()} ${pad(mo)}-${pad(d)}`;
    }
  }
  return `${label} ${timeStr || ""}`.trim();
}
function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}
function signCls(v) { return v >= 0 ? "up" : "down"; }
function fmtPct(v) { return `${v >= 0 ? "+" : ""}${v.toFixed(2)}%`; }
function num(v, d = 2) { return v == null || !isFinite(v) ? "—" : v.toFixed(d); }
// ── preferences ───────────────────────────────────────────────────────────
// localStorage is keyed by ORIGIN, and the origin includes the port. The
// launcher derives a deterministic port per window but steps to the next free
// one when that port is busy, so a reopen can land on a fresh origin and show an
// empty store — the layout then looks like it "did not save". Every pref is
// therefore mirrored to the server per symbol; the local copy stays as a cache.
let SERVER_PREFS = null;
let _prefPushT = null;
function _prefSym() {
  // Namespace the server-side copy by MODE: a detached/section iframe and a
  // replay window share the per-ticker key names with the live window, so
  // mirroring them into the same file let the sections iframe overwrite the
  // context window's pane layout with defaults.
  const sym = (URL_SYM || "").toUpperCase();
  if (IS_REPLAY) return sym ? `replay_${sym}` : "replay";
  if (DETACHED) return sym ? `detach_${sym}` : "detach";
  return sym;
}
function _hydratePrefs() {
  if (SERVER_PREFS !== null) return SERVER_PREFS;
  SERVER_PREFS = {};
  try {
    const sym = _prefSym();
    const x = new XMLHttpRequest();
    x.open("GET", `/api/prefs${sym ? `?symbol=${sym}` : ""}`, false);   // local server, ~2 ms
    x.send(null);
    if (x.status === 200) {
      const d = JSON.parse(x.responseText) || {};
      SERVER_PREFS = d.prefs || {};
    }
  } catch (e) { /* offline: localStorage only */ }
  return SERVER_PREFS;
}
function _pushPrefs() {
  clearTimeout(_prefPushT);
  _prefPushT = setTimeout(() => {
    try {
      fetch("/api/prefs", {
        method: "POST", headers: { "content-type": "application/json" },
        body: JSON.stringify({ symbol: _prefSym(), prefs: _hydratePrefs() }),
      }).catch(() => { /* local copy already holds it */ });
    } catch (e) { /* ignore */ }
  }, 400);
}
function store(key, fallback) {
  let raw = null;
  try { raw = localStorage.getItem(key); } catch (e) { /* ignore */ }
  if (raw == null) {
    const prefs = _hydratePrefs();
    if (Object.prototype.hasOwnProperty.call(prefs, key)) {
      raw = JSON.stringify(prefs[key]);              // seed the local cache
      try { localStorage.setItem(key, raw); } catch (e) { /* ignore */ }
    }
  }
  try { return raw == null ? fallback : JSON.parse(raw); }
  catch (e) { return fallback; }
}
function save(key, value) {
  try { localStorage.setItem(key, JSON.stringify(value)); } catch (e) { /* ignore */ }
  _hydratePrefs()[key] = value;
  _pushPrefs();
}

// ── resizable pane stack ──────────────────────────────────────────────────
// Replay has a different pane structure (chart | strike history) and must not
// clobber the live window's layout, so it keeps its own key.
const IS_REPLAY = new URLSearchParams(location.search).get("replay") === "1";
// Preferences are kept PER TICKER for the live window, so SPX's interval, greek,
// scope, ladder style and pane sizes never bleed into QQQ (the symbol arrives in
// the window URL; without it the keys stay global). Replay keeps its OWN
// namespace so it never clobbers the live window and remembers how you left it.
const URL_SYM = (new URLSearchParams(location.search).get("symbol") || "").toUpperCase();
// A DETACHED window (opened from the panels menu) renders only the panels named
// in ?only=…, in that order, and keeps its own layout key so it never clobbers
// the main window's arrangement.
const DETACH_ONLY = (new URLSearchParams(location.search).get("only") || "")
  .split(",").map(s => s.trim()).filter(Boolean);
const DETACHED = !IS_REPLAY && DETACH_ONLY.length > 0;
// A section iframe (sections.html) may ask for a symbol the server was NOT
// started with (?symbol=X&only=...). Symbol-scoped data then comes from
// /api/section?symbol=X while the global panels keep using /api/state. Empty =>
// an ordinary single-symbol window (unchanged).
const WANT_SYM = URL_SYM;
let srvSym = "";        // the symbol THIS server is warm for (from /api/state)
let secCache = null, secCacheAt = 0, secCacheSym = "";   // /api/section throttle
let curSym = "";        // the symbol the ladder/bars currently hold
const SPREFIX = URL_SYM ? URL_SYM + "." : "";
const PKEY = k => (IS_REPLAY ? "replay." + k : SPREFIX + k);
const LAYOUT_KEY = IS_REPLAY ? "ctxweb.layout.replay.v1"
  : (DETACHED ? SPREFIX + "ctxweb.layout.detach" : SPREFIX + "ctxweb.layout.v5");
// Saved pane sizes. Per-ticker keys are new, so on first run fall back to the
// pre-per-ticker layout (`ctxweb.layout.v4`) once, keeping the arrangement the
// user had before the resize changed.
const weights = (() => {
  const own = store(LAYOUT_KEY, null);
  if (own) return own;
  const legacy = store("ctxweb.layout.v4", null);
  return legacy && !IS_REPLAY ? legacy : {};
})();
function saveLayout() { save(LAYOUT_KEY, weights); }
function axisOf(parent) { return parent.dataset.axis === "x" ? "x" : "y"; }
function panesOf(parent) {
  // Replay can hide tiles; live behaviour must stay exactly as before, so only
  // replay drops hidden panes from the pane math.
  return [...parent.children].filter(c =>
    c.classList.contains("pane") && !(IS_REPLAY && c.classList.contains("hidden")));
}
function paneKey(parent, el) {
  // Key by panel id: stable across reorder/hide so saved sizes never reshuffle.
  return el.id || `${parent.id}:${panesOf(parent).indexOf(el)}`;
}
function sizeOf(el, axis) { const r = el.getBoundingClientRect(); return axis === "x" ? r.width : r.height; }
// `data-min` is a pane's DEFAULT proportion (the initial sizing), not a wall: a
// pane may be squished down to PANE_FLOOR. Small panels (moves/watchlist) keep
// their own smaller floor. This is why dividers used to feel stuck at 440/420.
const PANE_FLOOR = 90;
function floorOf(el) { return Math.min(+(el.dataset.min || 60), PANE_FLOOR); }
function panePx(parent, axis, panes) {
  const avail = axis === "x" ? parent.clientWidth : parent.clientHeight;
  const cs = getComputedStyle(parent);
  const pad = axis === "x"
    ? parseFloat(cs.paddingLeft) + parseFloat(cs.paddingRight)
    : parseFloat(cs.paddingTop) + parseFloat(cs.paddingBottom);
  const gap = parseFloat(axis === "x" ? cs.columnGap : cs.rowGap) || 0;
  let fixed = 0;
  [...parent.children].forEach(c => { if (!c.classList.contains("pane")) fixed += sizeOf(c, axis); });
  const space = Math.max(0, avail - pad - fixed - gap * Math.max(0, parent.children.length - 1));
  const ws = panes.map(p => weights[paneKey(parent, p)] ?? +(p.dataset.min || 60));
  const sum = ws.reduce((a, b) => a + b, 0) || 1;
  return ws.map((w, i) => Math.max(floorOf(panes[i]), space * w / sum));
}
function applyLayout() {
  // Deterministic pixel sizes (flex-basis, grow 0/shrink 0). The old pure-grow
  // model was not proportional here (min-height clamping perturbed it), so a
  // divider touch rescaled the whole stack; pixels reproduce the layout exactly.
  document.querySelectorAll("[data-axis]").forEach(parent => {
    const axis = axisOf(parent);
    const panes = panesOf(parent);
    panes.forEach(el => {
      const min = floorOf(el);
      if (axis === "x") el.style.minWidth = `${min}px`; else el.style.minHeight = `${min}px`;
      const k = paneKey(parent, el);
      if (weights[k] == null) weights[k] = +(el.dataset.min || 60);
    });
    const px = panePx(parent, axis, panes);
    panes.forEach((el, i) => {
      el.style.flexGrow = "0";
      el.style.flexShrink = "0";
      el.style.flexBasis = `${px[i]}px`;
    });
  });
}
function beginDrag(ev, parent, axis, prev, next, handle) {
  ev.preventDefault();
  const panes = panesOf(parent);
  // Freeze every pane to its CURRENT pixel size and remember it. The drag grows
  // or shrinks `prev` and takes the difference from the OTHER panes nearest-first
  // instead of trading only with its neighbour — a pair-only clamp left a pane
  // stuck once both sides of a divider sat on their floor.
  const cur = new Map();
  panes.forEach(p => {
    const w = Math.max(1, sizeOf(p, axis));
    cur.set(p, w);
    p.style.flexGrow = "0";
    p.style.flexShrink = "0";
    p.style.flexBasis = `${w}px`;
  });
  const avail = [...cur.values()].reduce((a, b) => a + b, 0);
  const idx = panes.indexOf(prev);
  const others = [...panes.slice(idx + 1), ...panes.slice(0, idx).reverse()];
  const othersFloor = others.reduce((a, p) => a + floorOf(p), 0);
  const oSum0 = others.reduce((a, p) => a + cur.get(p), 0);
  const p0 = cur.get(prev);
  const start = axis === "x" ? ev.clientX : ev.clientY;
  try { handle.setPointerCapture(ev.pointerId); } catch (e) { /* older WebKit */ }
  const move = e2 => {
    const d = (axis === "x" ? e2.clientX : e2.clientY) - start;
    const np = Math.max(floorOf(prev), Math.min(avail - othersFloor, p0 + d));
    const rest = Math.max(0, avail - np);
    const target = new Map(others.map(p => [p, cur.get(p)]));
    let need = oSum0 - rest;                     // >0 shrink others, <0 grow them
    if (need <= 0) {
      target.set(others[0], cur.get(others[0]) + (-need));
    } else {
      for (const p of others) {
        const take = Math.min(target.get(p) - floorOf(p), need);
        target.set(p, target.get(p) - take);
        need -= take;
        if (need <= 1e-6) break;
      }
    }
    prev.style.flexBasis = `${np}px`;
    others.forEach(p => { p.style.flexBasis = `${Math.max(1, target.get(p))}px`; });
    layoutChanged();
  };
  const up = () => {
    window.removeEventListener("pointermove", move);
    window.removeEventListener("pointerup", up);
    panes.forEach(p => { weights[paneKey(parent, p)] = Math.max(1, sizeOf(p, axis)); });
    saveLayout();
    layoutChanged();
  };
  window.addEventListener("pointermove", move);
  window.addEventListener("pointerup", up);
}
// Double-click a divider to make the two panes it separates equal.
function equalizePair(parent, axis, prev, next) {
  const a = sizeOf(prev, axis), b = sizeOf(next, axis), tot = a + b;
  const lo = floorOf(prev), hi = tot - floorOf(next);
  if (hi < lo) return;
  const half = Math.max(lo, Math.min(hi, tot / 2));
  weights[paneKey(parent, prev)] = half;
  weights[paneKey(parent, next)] = tot - half;
  saveLayout();
  applyLayout();
  layoutChanged();
}
function initSplitters() {
  document.querySelectorAll(".split").forEach(handle => {
    if (handle.dataset.wired) return;
    const parent = handle.parentElement, axis = axisOf(parent), kids = [...parent.children];
    const i = kids.indexOf(handle);
    let prev = null, next = null;
    for (let j = i - 1; j >= 0; j--) if (kids[j].classList.contains("pane")) { prev = kids[j]; break; }
    for (let j = i + 1; j < kids.length; j++) if (kids[j].classList.contains("pane")) { next = kids[j]; break; }
    if (prev && next) {
      handle.dataset.wired = "1";
      handle.addEventListener("pointerdown", ev => beginDrag(ev, parent, axis, prev, next, handle));
      // double-click the divider to equalise the two panes it separates
      handle.addEventListener("dblclick", () => equalizePair(parent, axis, prev, next));
    }
  });
}

// ── panel layout engine: show/hide AND arrange tiles freely ────────────────
// The DOM in replay.html is the DEFAULT arrangement; a saved arrangement wins.
// Rows are arrays of panel ids. Reordering moves the existing DOM nodes (never
// recreates them) so chart instances survive; hidden panels are stashed so their
// state is kept. Works in both the live context window and the replay page —
// each has its own panel set, default arrangement and saved rows.
const REPLAY_PANELS = [
  ["ladder-panel", "GEX strike ladder"],
  ["gex-panel", "GEX"],
  ["chart-panel", "underlying chart"],
  ["optchart-panel", "option contract"],
  ["chain-panel", "options chain"],
  ["hist-panel", "strike history"],
  ["flow-panel", "FLOW · NDF vs price"],
];
const REPLAY_ROWS = [
  ["ladder-panel", "gex-panel"],
  ["chart-panel", "optchart-panel", "chain-panel"],
  ["flow-panel", "hist-panel"],
];
const LIVE_PANELS = [
  ["sec-top", "MACRO · FLOW · CALENDAR"],
  ["headlines-panel", "HEADLINES"],
  ["read-panel", "READ"],
  ["sec-moves", "MOVES ↔ NEWS"],
  ["sec-watch", "WATCHLIST"],
  ["ladder-panel", "GEX strike ladder"],
  ["ladder2-panel", "strike ladder 2 (expiry scope)"],
  ["gex-panel", "GEX"],
  ["chart-panel", "chart"],
  ["optchart-panel", "option contract"],
  ["sec-flow2", "FLOW · NDF/premium"],
  ["sec-alerts", "LEVEL ALERTS"],
  ["sec-symstate", "symbol levels"],
  ["sec-entry", "entry card"],
];
const LIVE_ROWS = [
  ["sec-top"],
  ["headlines-panel", "read-panel"],
  ["sec-moves"],
  ["sec-watch"],
  ["ladder-panel", "gex-panel"],
  ["chart-panel", "optchart-panel"],
  ["sec-flow2"],
];
const PANEL_DEFS = IS_REPLAY ? REPLAY_PANELS : LIVE_PANELS;
const KNOWN_PANELS = PANEL_DEFS.map(d => d[0]);
const LAYOUT_DEFAULT = IS_REPLAY ? REPLAY_ROWS : LIVE_ROWS;
const LAYOUT_ROWS_KEY = PKEY("ctxweb.rows");
let layoutRows = [];
function validRows(rows) {
  if (!Array.isArray(rows) || !rows.length) return false;
  const seen = new Set();
  for (const r of rows) {
    if (!Array.isArray(r)) return false;
    for (const id of r) {
      if (!KNOWN_PANELS.includes(id) || seen.has(id)) return false;
      seen.add(id);
    }
  }
  return true;
}
function saveRows() { save(LAYOUT_ROWS_KEY, layoutRows); }
function renderLayoutRows() {
  const layout = document.getElementById("layout");
  if (!layout) return;
  layoutRows = layoutRows.map(r => r.filter(id => KNOWN_PANELS.includes(id))).filter(r => r.length);
  if (!layoutRows.length) layoutRows = [["ladder-panel"]];
  const frag = document.createDocumentFragment();
  layoutRows.forEach((row, ri) => {
    const sec = document.createElement("section");
    sec.className = "pane row sec-row";
    sec.dataset.axis = "x";
    // A row can be no shorter than its tallest panel — using its real min keeps
    // the chart usable instead of collapsing every row to a flat 220px.
    let rowMin = 120;
    row.forEach(pid => {
      const el = document.getElementById(pid);
      if (el) rowMin = Math.max(rowMin, +(el.dataset.min || 60));
    });
    sec.dataset.min = String(rowMin);
    sec.id = `sec-row-${ri}`;
    row.forEach((pid, ci) => {
      const el = document.getElementById(pid);
      if (!el) return;
      if (ci > 0) {
        const s = document.createElement("div"); s.className = "split"; s.dataset.axis = "x";
        sec.appendChild(s);
      }
      el.classList.remove("hidden");
      sec.appendChild(el);
    });
    frag.appendChild(sec);
    if (ri < layoutRows.length - 1) {
      const s = document.createElement("div"); s.className = "split"; s.dataset.axis = "y";
      frag.appendChild(s);
    }
  });
  const stash = document.getElementById("panel-stash");
  const placed = new Set(layoutRows.flat());
  if (stash) KNOWN_PANELS.forEach(id => {
    if (placed.has(id)) return;
    const el = document.getElementById(id);
    if (el) { el.classList.add("hidden"); stash.appendChild(el); }
  });
  layout.replaceChildren(frag);
  initSplitters();
  applyLayout();
}
function panelRowIndex(id) { return layoutRows.findIndex(r => r.includes(id)); }
function commitLayout() { saveRows(); renderLayoutRows(); buildPanelsMenu(); layoutChanged(); }
function togglePanel(id, on) {
  const ri = panelRowIndex(id);
  if (on && ri < 0) {
    if (!layoutRows.length) layoutRows = [[]];
    layoutRows[layoutRows.length - 1].push(id);
  } else if (!on && ri >= 0) {
    const row = layoutRows[ri];
    row.splice(row.indexOf(id), 1);
    if (!row.length) layoutRows.splice(ri, 1);
  }
  commitLayout();
}
// ◀/▶ reorders inside the row; at a row edge it spills into the neighbouring row.
function movePanel(id, dir) {
  const ri = panelRowIndex(id);
  if (ri < 0) return;
  const row = layoutRows[ri], i = row.indexOf(id);
  if (i + dir < 0) {
    if (ri === 0) return;
    row.splice(i, 1);
    layoutRows[ri - 1].push(id);
    if (!row.length) layoutRows.splice(ri, 1);
  } else if (i + dir >= row.length) {
    if (ri === layoutRows.length - 1) return;
    row.splice(i, 1);
    layoutRows[ri + 1].unshift(id);
    if (!row.length) layoutRows.splice(ri, 1);
  } else {
    [row[i], row[i + dir]] = [row[i + dir], row[i]];
  }
  commitLayout();
}
function assignRow(id, val) {
  const ri = panelRowIndex(id);
  if (ri < 0) return;
  const row = layoutRows[ri];
  row.splice(row.indexOf(id), 1);
  if (!row.length) layoutRows.splice(ri, 1);
  if (val === "new") layoutRows.push([id]);
  else {
    let ti = Math.max(0, Math.min(layoutRows.length - 1, +val || 0));
    layoutRows[ti].push(id);
  }
  commitLayout();
}
function buildPanelsMenu() {
  const menu = document.getElementById("panels-menu");
  if (!menu) return;
  const body = PANEL_DEFS.map(([id, label]) => {
    const ri = panelRowIndex(id);
    const inL = ri >= 0;
    const opts = layoutRows.map((_, i) =>
      `<option value="${i}"${i === ri ? " selected" : ""}>row ${i + 1}</option>`).join("")
      + `<option value="new">new row</option>`;
    return `<div class="pm-row">` +
      `<input type="checkbox" data-on="${id}"${inL ? " checked" : ""} title="show panel">` +
      `<span class="pm-name">${esc(label)}</span>` +
      `<span class="pm-ctl">` +
      `<input type="checkbox" data-det="${id}" title="include this panel in a detached window">` +
      `<button data-mv="${id}:-1" title="move left / previous row"${inL ? "" : " disabled"}>◀</button>` +
      `<button data-mv="${id}:1" title="move right / next row"${inL ? "" : " disabled"}>▶</button>` +
      `<select data-row="${id}"${inL ? "" : " disabled"}>${opts}</select>` +
      `</span></div>`;
  }).join("");
  menu.innerHTML = '<div class="pm-head">panels — ✓ show · ⇱ detach · ◀▶ reorder · row to move</div>' + body +
    '<div class="pm-foot"><button data-detach="1">⇱ open detached window</button>' +
    '<button data-reset="1">reset layout</button>' +
    '<span class="pm-det-status dim small"></span></div>';
  menu.querySelectorAll("input[data-on]").forEach(cb => { cb.onchange = () => togglePanel(cb.dataset.on, cb.checked); });
  menu.querySelectorAll("button[data-mv]").forEach(b => {
    b.onclick = () => { const [id, d] = b.dataset.mv.split(":"); movePanel(id, +d); };
  });
  menu.querySelectorAll("select[data-row]").forEach(s => { s.onchange = () => assignRow(s.dataset.row, s.value); });
  const rst = menu.querySelector("[data-reset]");
  if (rst) rst.onclick = () => {
    layoutRows = LAYOUT_DEFAULT.map(r => r.slice());
    for (const k of Object.keys(weights)) delete weights[k];   // drop squished sizes
    saveLayout();
    commitLayout();
  };
  // Group the ticked panels into a new window (⇱), rendered by the same server.
  const dt = menu.querySelector("[data-detach]");
  if (dt) dt.onclick = () => {
    const ids = [...menu.querySelectorAll("input[data-det]:checked")].map(cb => cb.dataset.det);
    const st = menu.querySelector(".pm-det-status");
    if (!ids.length) { if (st) st.textContent = "tick ⇱ on the panels to detach"; return; }
    fetch("/api/detach", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ panels: ids, symbol: (lastState && lastState.symbol) || "" }),
    }).then(r => r.json())
      .then(j => { if (st) st.textContent = j && j.error ? j.error : `opened ${ids.length} panel(s)`; })
      .catch(() => { if (st) st.textContent = "detach failed"; });
  };
}
function initDetached() {
  // A detached window shows ONLY the panels named in ?only=…, stacked in that
  // order, with no panel menu and its own layout key (never clobbers the main
  // window's arrangement).
  const layout = document.getElementById("layout");
  if (!layout) return;
  document.body.classList.add("detached");   // sleeker chrome (CSS hides hints/fs)
  // The FLOW verdict column is cramped under the chart: once the panes are in
  // the DOM (next frame), move it BESIDE the ladder — the bullish/bearish rows
  // sit next to the king strike you're trading off.
  requestAnimationFrame(() => {
    const gex = document.getElementById("gex-panel");
    const read = document.getElementById("flow2-read");
    if (!gex || !read || gex.querySelector(".gex-row")) return;
    // Left column = everything the GEX panel already had (minus its title);
    // right column = the bullish/bearish verdict rows.
    const body = document.createElement("div");
    body.className = "gex-body";
    [...gex.children].forEach(c => {
      if (!c.classList.contains("panel-title")) body.appendChild(c);
    });
    const row = document.createElement("div");
    row.className = "gex-row";
    row.appendChild(body);
    row.appendChild(read);
    gex.appendChild(row);
  });
  const frag = document.createDocumentFragment();
  DETACH_ONLY.forEach(id => {
    const el = document.getElementById(id);
    if (!el) return;
    if (frag.childNodes.length) {
      const s = document.createElement("div");
      s.className = "split"; s.dataset.axis = "y";
      frag.appendChild(s);
    }
    el.classList.remove("hidden");
    frag.appendChild(el);
  });
  layout.replaceChildren(frag);
  KNOWN_PANELS.forEach(id => {
    if (DETACH_ONLY.includes(id)) return;
    const el = document.getElementById(id);
    if (el) el.classList.add("hidden");
  });
  const btn = document.getElementById("panels-btn");
  if (btn) btn.classList.add("hidden");
  initSplitters();
  applyLayout();
}
function initLayout() {
  if (!document.getElementById("layout")) return;
  if (DETACHED) return initDetached();
  const saved = store(LAYOUT_ROWS_KEY, null);
  layoutRows = validRows(saved) ? saved : LAYOUT_DEFAULT.map(r => r.slice());
  renderLayoutRows();
  const btn = document.getElementById("panels-btn");
  const menu = document.getElementById("panels-menu");
  if (btn && menu) {
    btn.onclick = e => { e.stopPropagation(); buildPanelsMenu(); menu.classList.toggle("hidden"); };
    menu.addEventListener("click", e => e.stopPropagation());
    document.addEventListener("click", () => menu.classList.add("hidden"));
  }
}

// Replay mode (?replay=1, served by src/web/replay_app.py): the page scrubs a
// stored session instead of polling live state. The live window never sets this.
const REPLAY = IS_REPLAY;
const REPLAY_SYMBOLS = ["QQQ", "SPY", "SPX", "NDX", "NVDA", "TSLA",
                        "AAPL", "MSFT", "AMZN", "GOOGL", "META"];
let replaySymbol = "QQQ", replayDate = "", replayPlaying = false, replayTimer = null;
let replayDex = null;

// ── chart (created once) ──────────────────────────────────────────────────
const chartEl = document.getElementById("chart");
const chart = LightweightCharts.createChart(chartEl, {
  layout: { background: { type: "solid", color: "#1a1a1a" }, textColor: "#8a8a8a" },
  grid: { vertLines: { color: "#222222" }, horzLines: { color: "#222222" } },
  crosshair: { mode: LightweightCharts.CrosshairMode.Normal },
  rightPriceScale: { borderColor: "#333333" },
  // Plain wheel scrolls the PAGE (the layout is taller than the window) — the
  // capture listener on #layout stops it before the chart sees it. Ctrl/⌘+wheel
  // is allowed through so the chart still zooms.
  handleScroll: {
    mouseWheel: true, pressedMouseMove: true, horzTouchDrag: true, vertTouchDrag: false,
  },
  handleScale: { mouseWheel: true, pinch: true },
  timeScale: {
    borderColor: "#333333", timeVisible: true, secondsVisible: false,
    tickMarkFormatter: t => { const p = partsOfDate(new Date(t * 1000)); return `${pad(p.hour)}:${pad(p.minute)}`; },
  },
  localization: {
    timeFormatter: t => { const p = partsOfDate(new Date(t * 1000)); return `${pad(p.month)}-${pad(p.day)} ${pad(p.hour)}:${pad(p.minute)} ET`; },
  },
});
const candles = chart.addCandlestickSeries({
  upColor: "#7fc97f", downColor: "#e06c75",
  wickUpColor: "#7fc97f", wickDownColor: "#e06c75",
  borderVisible: false, priceLineColor: "#ffffff",
});
// Replay charts the underlying's real Webull volume under the candles; the live
// window has no volume in /api/bars, so it gets none (kept untouched).
const volumeSeries = REPLAY
  ? chart.addHistogramSeries({ priceFormat: { type: "volume" }, priceScaleId: "" })
  : null;
if (volumeSeries) volumeSeries.priceScale().applyOptions({ scaleMargins: { top: 0.82, bottom: 0 } });
function resizeChart() { chart.applyOptions({ width: chartEl.clientWidth, height: chartEl.clientHeight }); }
new ResizeObserver(() => { resizeChart(); drawChartLabels(lastChartLevels); }).observe(chartEl);
chart.timeScale().subscribeVisibleLogicalRangeChange(() => drawChartLabels(lastChartLevels));

const priceLines = new Map();
let lastChartLevels = [];
function syncPriceLines(specs) {
  const seen = new Set();
  for (const s of specs) {
    seen.add(s.key);
    const sig = `${s.price}|${s.color}|${s.style}`;
    const cur = priceLines.get(s.key);
    if (cur && cur.sig === sig) continue;
    if (cur) candles.removePriceLine(cur.line);
    const line = candles.createPriceLine({
      price: s.price, color: s.color, lineWidth: 1,
      lineStyle: s.style ?? LightweightCharts.LineStyle.Dashed,
      axisLabelVisible: true,
      axisLabelColor: "#111111",       // dark box on the right price scale
      axisLabelTextColor: s.color,     // coloured value text
    });
    priceLines.set(s.key, { line, sig });
  }
  for (const [k, v] of priceLines) if (!seen.has(k)) { candles.removePriceLine(v.line); priceLines.delete(k); }
}

// Level NAME chips on the far left of each line (the value is on the right axis).
function drawChartLabels(levels) {
  lastChartLevels = levels || [];
  const box = document.getElementById("chart-labels");
  if (!box) return;
  const H = chartEl.clientHeight;
  const rows = [];
  for (const s of lastChartLevels) {
    if (s.price == null || !isFinite(s.price)) continue;
    let y = null;
    try { y = candles.priceToCoordinate(s.price); } catch (e) { y = null; }
    if (y == null || y < -10 || y > H + 10) continue;
    rows.push({ y, label: s.label, color: s.color });
  }
  rows.sort((a, b) => a.y - b.y);
  const ROW = 16;
  let prev = -Infinity;
  const html = [];
  for (const r of rows) {
    const yy = Math.max(r.y - ROW / 2, prev + ROW);
    if (yy > H - ROW) continue;
    prev = yy;
    html.push(`<div class="cl-chip" style="top:${yy.toFixed(0)}px;left:4px;` +
      `border-right-color:${r.color};color:${r.color}">${esc(r.label)}</div>`);
  }
  box.innerHTML = html.join("");
}

// When the chart is in replay/sync, its level lines come from a session frame.
let chartGexOverride = null;
function chartLevels() {
  const g = chartGexOverride || gexState;
  if (!g.available) return [];
  const stale = !!(g.stale || g.ladder_stale), sfx = stale ? " stale" : "";
  const ladder = g.ladder || [];
  const pos = ladder.filter(b => b.total > 0), neg = ladder.filter(b => b.total < 0);
  const out = [];
  const push = (key, price, name, color) => {
    if (price == null || !isFinite(price)) return;
    out.push({ key, price, color, label: `${name} ${price.toFixed(2)}${sfx}` });
  };
  push("cw", g.call_wall_gamma, "Call Wall", "#7fc97f");
  push("pw", g.put_wall_gamma, "Put Wall", "#e06c75");
  push("mg", g.max_gamma_strike, "Max Gamma", "#56b6c2");
  if (pos.length) { const b = pos.reduce((a, x) => x.total > a.total ? x : a); push("maxp", b.strike, "MAX +GEX", POS); }
  if (neg.length) { const b = neg.reduce((a, x) => x.total < a.total ? x : a); push("maxn", b.strike, "MAX −GEX", NEG); }
  push("flip", g.flip, "Gamma Flip", "#e5c07b");
  push("fep", g.fep, "FEP", "#8fbcbb");
  if (g.price != null) out.push({ key: "px", price: g.price, color: "#d8d8d8",
                                  style: LightweightCharts.LineStyle.Dotted,
                                  label: `price ${g.price.toFixed(2)}` });
  // Cluster nearby levels: drop any line within 0.6 pts of one already kept
  // (price always kept first), and cap the count, so the axis never stacks
  // eight labels inside three points.
  out.sort((a, b) => (a.key === "px" ? -1 : b.key === "px" ? 1 : 0));
  const kept = [];
  for (const s of out) {
    if (kept.length >= 6) break;
    if (kept.some(k => Math.abs(k.price - s.price) < 0.6)) continue;
    kept.push(s);
  }
  return kept;
}
function chartLines() {
  const levels = chartLevels();
  syncPriceLines(levels);
  drawChartLabels(levels);
}

// ── bars: interval switch + poll ──────────────────────────────────────────
let chartInterval = store(PKEY("ctxweb.interval"), "5m");
if (chartInterval !== "1m" && chartInterval !== "5m") chartInterval = "5m";
let barsSig = null, barsSession = "", barsRetry = 0, barsFitted = false;
let chartReplayT = null;      // epoch seconds; truncate candles at replay time
let chartReplayOn = false;    // chart has its own replay slider active
let syncOn = store(PKEY("ctxweb.chart_sync"), true);   // chart follows the ladder scrubber (default ON)
let lastBarsAll = [];         // full-session bars for the chart replay slider
let barsHM = {};              // "HH:MM" -> bar epoch (memoised; O(1) time lookup)
let mainBarsByT = new Map(), mainShownBars = [];   // underlying legend lookup/shown
let framesHM = {};            // "HH:MM" -> frame index (memoised)
let gexWasReplay = false;     // GEX panel is currently showing a replay frame
function markIntervalButtons() {
  document.querySelectorAll(".iv").forEach(b => b.classList.toggle("active", b.dataset.iv === chartInterval));
}
// Fetch the session's bars (network) and cache them. Cheap re-slicing below is
// what scrubbing/play use — never a network call per frame.
async function fetchBars() {
  try {
    const url = REPLAY
      ? `/api/replay/bars?symbol=${replaySymbol}&date=${replayDate}&interval=${chartInterval}`
      : `/api/bars?interval=${chartInterval}${WANT_SYM ? `&symbol=${WANT_SYM}` : ""}`;
    const data = await (await fetch(url)).json();
    const allBars = data.bars || [];
    lastBarsAll = allBars;
    barsHM = {};
    mainBarsByT = new Map();
    for (const b of allBars) { barsHM[clockFromEpoch(b.time)] = b.time; mainBarsByT.set(b.time, b); }
    if (data.session) barsSession = `${data.symbol || ""} · ${data.session}`;
    const cs = document.getElementById("cs-range");
    if (cs) cs.max = String(Math.max(0, allBars.length - 1));
    barsSig = null;                       // force a re-slice from the new cache
    applyChartSlice();
    const note = document.getElementById("chart-note");
    note.textContent = data.error ? "bars error" : (data.fetched_age_s != null ? `updated ${data.fetched_age_s}s ago` : "");
    note.classList.toggle("warn", !!data.error);
    if (!allBars.length && !data.error && barsRetry < 6) { barsRetry += 1; setTimeout(fetchBars, 2500); }
    else if (allBars.length) { barsRetry = 0; }
  } catch (e) { /* keep last frame */ }
}
// Truncate the cached bars at the replay time and hand them to the chart.
// No network, no JSON.stringify — cheap enough to run on every scrub/play tick.
function applyChartSlice() {
  applyOptSlice();          // the option chart truncates on the same time
  const all = lastBarsAll || [];
  const bars = chartReplayT != null ? all.filter(b => b.time <= chartReplayT) : all;
  const last = bars.length ? bars[bars.length - 1].time : 0;
  const sig = `${chartInterval}|${chartReplayT == null ? "live" : chartReplayT}|${bars.length}|${last}`;
  if (sig === barsSig) return;
  barsSig = sig;
  candles.setData(bars);
  mainShownBars = bars;
  if (volumeSeries) {
    volumeSeries.setData(bars.map(b => ({
      time: b.time, value: b.volume || 0,
      color: b.close >= b.open ? "#2c4a2c" : "#4a2c2c",
    })));
  }
  // Fit ONLY on the first load (or after an interval switch).
  if (bars.length && !barsFitted) { chart.timeScale().fitContent(); barsFitted = true; }
  drawChartLabels(lastChartLevels);
  paintLegend("chart-legend", mainShownBars[mainShownBars.length - 1] || null);
}

// Live index candle (iTick SPX): fold the forming minute into the chart on the
// fast state poll — no full-series refetch, no flicker.
function updateIndexCandle(s) {
  if (REPLAY) return;
  const c = s && s.index_candle;
  if (!c || c.time == null || c.close == null) return;
  try {
    candles.update({ time: c.time, open: c.open, high: c.high, low: c.low, close: c.close });
  } catch (e) { return; }
  const n = lastBarsAll.length;
  const bar = { time: c.time, open: c.open, high: c.high, low: c.low, close: c.close };
  if (n && lastBarsAll[n - 1].time === c.time) lastBarsAll[n - 1] = bar;
  else if (!n || lastBarsAll[n - 1].time < c.time) lastBarsAll.push(bar);
  paintLegend("chart-legend", c);
}
document.querySelectorAll(".iv").forEach(b => {
  b.onclick = () => {
    if (chartInterval === b.dataset.iv) return;
    chartInterval = b.dataset.iv; save(PKEY("ctxweb.interval"), chartInterval);
    markIntervalButtons(); barsSig = null; barsRetry = 0; barsFitted = false; fetchBars();
  };
});
markIntervalButtons();
// Debug hook (no UI effect): inspect/force chart state from the console.
window.__ctx = { chart, candles, fetchBars };

// ── vendor flow/FEP · greeks switcher · Webull option chart (live context) ──
let greeksMaps = null, flow2Series = [], flow2When = null;
let flow2Mode = store(PKEY("ctxweb.flow2_mode"), "ndf");   // ndf | prem
let flow2Hover = null;
let ladderGreek = store(PKEY("greek"), "gex");     // gex | dex | vanna | charm
let fepLineSeries = null, optcChart = null, optcCandles = null;
let optcRaw = null, optcInterval = "1m", optcFitted = false, optcDir = null, optcLast = 0;

function ensureFepLine() {
  if (fepLineSeries || REPLAY) return;
  try {
    fepLineSeries = chart.addLineSeries({
      color: "#56b6c2", lineWidth: 1, priceLineVisible: false,
      lastValueVisible: false, crosshairMarkerVisible: false,
      // FEP is a reference line, NOT price: keep it OUT of autoscale or it
      // stretches the y-axis to its value (a section whose FEP briefly came
      // from the server's symbol made the scale jump).
      autoscaleInfoProvider: () => null });
  } catch (e) { fepLineSeries = false; }
}

// Dynamic FEP: a continuous line over the candles + a Price−FEP spread header.
function fetchFlowSeries() {
  if (REPLAY) return;
  // Wait until the server's own symbol is known: an early fetch would use the
  // server symbol's flow for a section showing a different symbol.
  if (WANT_SYM && !srvSym) return;
  const over = WANT_SYM && srvSym && WANT_SYM !== srvSym;
  fetch(over ? `/api/section?symbol=${WANT_SYM}` : "/api/flow_series").then(r => r.json()).then(d => {
    flow2Series = d.series || []; flow2When = d.date || null;
    ensureFepLine();
    if (fepLineSeries) {
      // The chart shares ONE time axis across all series, and lightweight-charts
      // gives every distinct timestamp its own slot. The NDF feed arrives at
      // 5-25s resolution; plotting FEP at those raw times inflates the axis
      // (~240 extra slots) and pushes the 1m candles apart — the visible
      // "gaps between candles". Snap FEP to the minute grid the candles sit on
      // (keep the last value per minute) so both series share the same slots.
      // The FEP line shares the chart's ONE time axis, and lightweight-charts
      // gives every distinct timestamp its own slot. Snapping it to the MINUTE
      // is fine for 1m candles but on 5m candles it creates 4 extra slots
      // between bars — the visible gaps. Snap to the CHART INTERVAL instead.
      const step = (chartInterval === "5m" ? 5 : 1) * 60;
      const byMin = new Map();
      for (const f of flow2Series) {
        if (f.time != null && f.fep != null) byMin.set(Math.floor(f.time / step) * step, f.fep);
      }
      const pts = [...byMin.entries()].sort((a, b) => a[0] - b[0])
        .map(([time, value]) => ({ time, value }));
      fepLineSeries.setData(pts);
    }
    drawFlow2(); updateFlow2Banner(); renderFlow2Read(); updateFepSpread();
  }).catch(() => { /* keep last */ });
}

// FLOW read column: Δprice vs Δndf over each divergence window, labelled the
// same way replay labels it (BULLISH/BEARISH CONFIRM vs DIVERGENCE). Windows are
// resolved by TIME, not frame index, because the live series is not 1/min.
function flowWindowDelta(fr, minutes) {
  if (!fr.length) return [null, null, null, null];
  const a = fr[fr.length - 1];
  if (a.time == null) return [null, null, null, null];
  const want = a.time - minutes * 60;
  let j = -1;
  for (let i = fr.length - 1; i >= 0; i--) {
    if (fr[i].time != null && fr[i].time <= want) { j = i; break; }
  }
  if (j < 0) return [null, null, null, null];
  const b = fr[j];
  const diff = k => (a[k] != null && b[k] != null) ? a[k] - b[k] : null;
  const ck = flow2Mode === "allprem" ? "net_call_premium" : "net_call_premium_0dte";
  const pk = flow2Mode === "allprem" ? "net_put_premium" : "net_put_premium_0dte";
  return [diff("price"), diff("ndf"), diff(ck), diff(pk)];
}
function renderFlow2Read() {
  const el = document.getElementById("flow2-read");
  if (!el || REPLAY) return;
  const fr = flow2Series || [];
  if (!fr.length) { el.innerHTML = `<div class="dim small">collecting…</div>`; return; }
  const sel = +flowWin;
  const allPrem = flow2Mode === "allprem";
  const cTag = allPrem ? "C" : "0C", pTag = allPrem ? "P" : "0P";
  const fmtM = v => v == null ? "—" : `${v >= 0 ? "+" : ""}${(v / 1e6).toFixed(0)}M`;
  el.innerHTML = [1, 5, 10, 20, 30].map(m => {
    const [dp, dn, dc, dput] = flowWindowDelta(fr, m);
    const v = _flowVerdict(dp, dn);
    const pr = _premRead(dc, dput);
    const px = dp == null ? "—" : (dp >= 0 ? "+" : "") + dp.toFixed(2);
    const nd = fmtM(dn);
    const cCls = dc == null ? "dim" : (dc >= 0 ? "up" : "down");
    const pCls = dput == null ? "dim" : (dput >= 0 ? "down" : "up");
    return `<div class="fl-row${m === sel ? " sel" : ""}">` +
      `<span class="fl-w">${m}m</span>` +
      `<span class="fl-verdict" style="color:${_verdictColor(v)}">${v}</span>` +
      `<span class="fl-prem" title="${PREM_TIP[pr] || ''}" style="color:${_premColor(pr)}">${pr || "—"}</span>` +
      `<span class="fl-meta">Δpx ${px} · Δndf ${nd} · ` +
      `<span class="${cCls}">${cTag} ${fmtM(dc)}</span> · <span class="${pCls}">${pTag} ${fmtM(dput)}</span></span></div>`;
  }).join("");
}
function updateFepSpread() {
  const el = document.getElementById("chart-fep"); if (!el) return;
  const p = (gexState && gexState.available && gexState.price != null) ? gexState.price : null;
  const f = (gexState && gexState.fep != null) ? gexState.fep
    : (flow2Series.length ? flow2Series[flow2Series.length - 1].fep : null);
  if (p == null || f == null) { el.textContent = ""; return; }
  const d = p - f;
  el.innerHTML = `FEP ${f.toFixed(2)} · <span class="${d >= 0 ? "up" : "down"}">` +
    `${d >= 0 ? "+" : ""}${d.toFixed(2)}</span> ${d >= 0 ? "(above)" : "(below)"}`;
}

// FLOW panel: price + NDF (dashed thresholds) with 0DTE call/put net premium.
// FLOW x-axis: TIME, not frame index. The archive samples every 5s but the
// history is down-sampled (~1.6 min) and bucket edges are uneven, so an
// index axis bends the visual slope: two frames 2 min apart looked as wide as
// two 30 s apart. Slopes are only readable against real minutes.
function _flowTimes(fr) {
  const tm = fr.map(f => _mins(f.t));
  if (!tm.length || tm.some(v => v == null)) return null;
  return tm[tm.length - 1] > tm[0] ? tm : null;
}
function flowX(fr, i, padL, plotW, tm) {
  const t = tm || _flowTimes(fr);
  if (!t) return padL + (fr.length <= 1 ? 0 : i / (fr.length - 1) * plotW);
  return padL + ((t[i] - t[0]) / (t[t.length - 1] - t[0])) * plotW;
}
function flowIdxAtX(fr, x, padL, plotW) {
  const frac = Math.max(0, Math.min(1, (x - padL) / plotW));
  const tm = _flowTimes(fr);
  if (!tm) return Math.round(frac * (fr.length - 1));
  const want = tm[0] + frac * (tm[tm.length - 1] - tm[0]);
  let best = 0, bd = Infinity;
  tm.forEach((v, i) => { const d = Math.abs(v - want); if (d < bd) { bd = d; best = i; } });
  return best;
}

function drawFlow2() {
  const svg = document.getElementById("flow2-svg"); if (!svg) return;
  const fr = flow2Series || [];
  if (!fr.length) { svg.innerHTML = ""; return; }
  const W = svg.clientWidth || 600, H = svg.clientHeight || 140;
  if (W < 80 || H < 40) return;
  svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
  const price = fr.map(f => f.price), ndf = fr.map(f => f.ndf);
  const allPrem = flow2Mode === "allprem";
  const premOnly = flow2Mode === "prem" || allPrem;
  const call = fr.map(f => allPrem ? f.net_call_premium : f.net_call_premium_0dte);
  const put = fr.map(f => allPrem ? f.net_put_premium : f.net_put_premium_0dte);
  const find = k => { for (const f of fr) if (f[k] != null) return f[k]; return null; };
  const thrL = premOnly ? null : find("threshold_long"), thrS = premOnly ? null : find("threshold_short");
  const padL = 52, padR = 58, padT = 8, padB = 16;
  const plotW = Math.max(10, W - padL - padR), plotH = Math.max(10, H - padT - padB);
  const xOf = i => flowX(fr, i, padL, plotW);
  const nums = a => a.filter(v => v != null);
  const pv = nums(price);
  // In "0DTE Prem" mode, scale ONLY to call/put premiums so NDF (billions)
  // doesn't squash the 0DTE premium lines (tens of millions) flat at zero.
  const rv = premOnly
    ? [...nums(call), ...nums(put), 0]
    : [...nums(ndf), ...nums(call), ...nums(put), 0];
  const pMin = pv.length ? Math.min(...pv) : 0, pMax = pv.length ? Math.max(...pv) : 1;
  const rMin = Math.min(...rv), rMax = Math.max(...rv);
  const yP = v => padT + plotH - ((v - pMin) / ((pMax - pMin) || 1)) * plotH;
  const yR = v => padT + plotH - ((v - rMin) / ((rMax - rMin) || 1)) * plotH;
  const line = (arr, color, y, width) => {
    const pts = arr.map((v, i) => v == null ? null : `${xOf(i).toFixed(1)},${y(v).toFixed(1)}`).filter(Boolean);
    return pts.length ? `<polyline points="${pts.join(" ")}" fill="none" stroke="${color}" stroke-width="${width}"/>` : "";
  };
  const out = [];
  if (premOnly) {
    out.push(`<line x1="${padL}" y1="${yR(0).toFixed(1)}" x2="${padL + plotW}" y2="${yR(0).toFixed(1)}" stroke="#555555" stroke-dasharray="3 3" opacity="0.7"/>`);
  }
  if (thrL != null) out.push(`<line x1="${padL}" y1="${yR(thrL).toFixed(1)}" x2="${padL + plotW}" y2="${yR(thrL).toFixed(1)}" stroke="#7fc97f" stroke-dasharray="3 3" opacity="0.6"/>`);
  if (thrS != null) out.push(`<line x1="${padL}" y1="${yR(-thrS).toFixed(1)}" x2="${padL + plotW}" y2="${yR(-thrS).toFixed(1)}" stroke="#e06c75" stroke-dasharray="3 3" opacity="0.6"/>`);
  out.push(line(call, "#7fc97f", yR, premOnly ? 1.6 : 1.1));
  out.push(line(put, "#e06c75", yR, premOnly ? 1.6 : 1.1));
  if (!premOnly) out.push(line(ndf, "#56b6c2", yR, 1.4));
  out.push(line(price, "#38bdf8", yP, 2.0));
  // Sync cursor when scrubbing the ladder in live context (yellow dashed).
  const cf = !isLiveFrame() ? currentFrame() : null;
  if (cf && cf.t) {
    const want = _mins(cf.t);
    let si = -1, bd = Infinity;
    if (want != null) fr.forEach((f, idx) => {
      const m = _mins(f.t);
      if (m == null) return;
      const d = Math.abs(m - want);
      if (d < bd) { bd = d; si = idx; }
    });
    if (si >= 0 && bd <= 2) {
      out.push(`<line x1="${xOf(si).toFixed(1)}" y1="${padT}" x2="${xOf(si).toFixed(1)}" y2="${(padT + plotH).toFixed(1)}" stroke="#e5c07b" stroke-dasharray="3 3" opacity="0.85"/>`);
      if (price[si] != null) out.push(`<circle cx="${xOf(si).toFixed(1)}" cy="${yP(price[si]).toFixed(1)}" r="3" fill="#e6e6e6"/>`);
    }
  }
  if (flow2Hover != null && flow2Hover >= 0 && flow2Hover < fr.length) {
    const hi = flow2Hover;
    out.push(`<line x1="${xOf(hi).toFixed(1)}" y1="${padT}" x2="${xOf(hi).toFixed(1)}" y2="${(padT + plotH).toFixed(1)}" stroke="#8a8a8a" stroke-dasharray="2 2" opacity="0.8"/>`);
    if (price[hi] != null) out.push(`<circle cx="${xOf(hi).toFixed(1)}" cy="${yP(price[hi]).toFixed(1)}" r="3" fill="#e5c07b"/>`);
  }
  out.push(`<text x="${padL - 4}" y="${padT + 9}" text-anchor="end" fill="#e6e6e6" font-size="9">${pMax.toFixed(0)}</text>`);
  out.push(`<text x="${padL - 4}" y="${(padT + plotH).toFixed(1)}" text-anchor="end" fill="#e6e6e6" font-size="9">${pMin.toFixed(0)}</text>`);
  const bn = v => (v / 1e6).toFixed(0) + "M";
  out.push(`<text x="${(padL + plotW + 4).toFixed(1)}" y="${padT + 9}" fill="#56b6c2" font-size="9">${bn(rMax)}</text>`);
  out.push(`<text x="${(padL + plotW + 4).toFixed(1)}" y="${(padT + plotH).toFixed(1)}" fill="#56b6c2" font-size="9">${bn(rMin)}</text>`);
  const tmAxis = _flowTimes(fr);
  for (let k = 0; k <= 4; k++) {
    const frac = k / 4;
    let i = Math.round(frac * (fr.length - 1));
    if (tmAxis) {   // even label spacing on the TIME axis, not on frame index
      const want = tmAxis[0] + frac * (tmAxis[tmAxis.length - 1] - tmAxis[0]);
      let bd = Infinity;
      tmAxis.forEach((v, j) => { const d = Math.abs(v - want); if (d < bd) { bd = d; i = j; } });
    }
    out.push(`<text x="${xOf(i).toFixed(1)}" y="${(padT + plotH + 12).toFixed(1)}" text-anchor="middle" fill="#8a8a8a" font-size="9">${fr[i].t || ""}</text>`);
  }
  svg.innerHTML = out.join("");
}

// Strike-aware confirmation / divergence banner + suggested 0DTE pocket.
function flowAt(back, key, fr) {
  const j = Math.max(0, fr.length - 1 - back); const a = fr[fr.length - 1], b = fr[j];
  return (a && b && a[key] != null && b[key] != null) ? a[key] - b[key] : null;
}
function updateFlow2Banner() {
  const el = document.getElementById("flow2-banner"); if (!el) return;
  const fr = flow2Series || [];
  const tag = (cls, label, detail) => {
    el.className = `flow2-banner ${cls}`;
    el.innerHTML = `<span class="fb-tag">${esc(label)}</span> <span class="fb-detail">${esc(detail)}</span>`;
  };
  document.getElementById("flow2-banner"); // (element exists)
  if (!fr.length) { tag("", "collecting…", ""); return; }
  const g = (gexState && gexState.available) ? gexState : {};
  const last = fr[fr.length - 1];
  const price = g.price != null ? g.price : last.price;
  const fep = g.fep != null ? g.fep : last.fep;
  const ndf = g.ndf != null ? g.ndf : last.ndf;
  const dp5 = flowAt(5, "price", fr), dn5 = flowAt(5, "ndf", fr);
  const dp10 = flowAt(10, "price", fr);
  const maxg = g.max_gamma_strike, cw = g.call_wall_gamma, pw = g.put_wall_gamma, flip = g.flip;
  const near = (lvl, pct) => lvl != null && price != null && Math.abs(price - lvl) <= (pct || 0.0015) * price;
  const pocket = (dir) => {
    const strikes = (g.ladder || []).map(b => b.strike).sort((a, b) => a - b);
    if (!strikes.length || price == null) return "";
    const atm = strikes.reduce((a, s) => Math.abs(s - price) < Math.abs(a - price) ? s : a, strikes[0]);
    if (dir === "call") {
      const cap = (maxg != null && cw != null) ? Math.min(maxg, cw) : (maxg != null ? maxg : cw);
      const step = (strikes[1] ? strikes[1] - strikes[0] : 1);
      const s = (cap != null && atm + step > cap) ? atm : atm + step;
      return `0DTE CALL ${s} (${s < atm ? "ATM" : "+1 toward " + (cap != null ? cap : "wall")}${cap != null ? ", ≤ wall " + cap : ""})`;
    }
    const step = (strikes[1] ? strikes[1] - strikes[0] : 1);
    const floor = pw != null ? pw : null;
    const s = (floor != null && atm - step < floor) ? atm : atm - step;
    return `0DTE PUT ${s} (${s > atm ? "ATM" : "−1 toward " + (floor != null ? floor : "wall")}${floor != null ? ", ≥ wall " + floor : ""})`;
  };
  const chop = (near(maxg) || near(flip)) && ndf != null && g.threshold_long != null && g.threshold_short != null
    && ndf <= g.threshold_long && ndf >= -g.threshold_short;
  let side = null;
  if (dp5 == null || dn5 == null) {
    tag("", "collecting…", "");
  } else if (dp5 > 0 && dn5 > 0 && price != null && fep != null && price > fep
      && (maxg == null || price < maxg)) {
    tag("bull", "BULLISH CONFIRMATION", `price & flow up, above FEP — ${pocket("call")}`);
    side = "call";
  } else if (dp5 < 0 && dn5 < 0 && price != null && fep != null && price < fep
             && (pw == null || price > pw)) {
    tag("bear", "BEARISH CONFIRMATION", `price & flow down, below FEP — ${pocket("put")}`);
    side = "put";
  } else if (dp10 != null && dp10 < 0 && dn5 > 0 && near(pw)) {
    tag("watch-bull", "BULLISH DIVERGENCE (WATCH)", `price down at put wall while flow rises — watch a put squeeze`);
  } else if (dp10 != null && dp10 > 0 && dn5 < 0 && (near(maxg) || near(cw))) {
    tag("watch-bear", "BEARISH EXHAUSTION (WATCH)", `price up into the wall while flow falls — watch a fade`);
  } else if (chop) {
    tag("chop", "AT MAJOR STRIKE / CHOP", `price at max-γ/flip with NDF inside thresholds — no edge`);
  } else {
    tag("", "NO GO · WAIT", "price/flow not aligned at a level");
  }
  // Never leave the OPTION pane blank: with no confirmed side, follow where
  // price sits on the ladder (above Max Gamma -> call wall side -> put,
  // below -> call). maybeFetchOption throttles, so this is safe every tick.
  maybeFetchOption(side != null ? side
    : ((maxg != null && price != null && price > maxg) ? "put" : "call"));
}

// ENTRY CARD: write the plan BEFORE the order (trigger / invalidation / target /
// exit rule / size), store it on the server and optionally forward it to the
// vendor journal. Nothing here is predictive; it exists so the loss is defined
// when the position is opened.
let entrySide = "";
function initEntryCard() {
  if (REPLAY || !document.getElementById("sec-entry")) return;
  const el = id => document.getElementById(id);
  document.querySelectorAll("#entry-side-grp [data-es]").forEach(b => {
    b.onclick = () => {
      entrySide = b.dataset.es;
      document.querySelectorAll("#entry-side-grp [data-es]").forEach(x =>
        x.classList.toggle("active", x.dataset.es === entrySide));
      entryMath();
    };
  });
  const num = v => { const n = parseFloat(v); return Number.isFinite(n) ? n : null; };
  function entryMath() {
    const t = num(el("entry-trigger").value), inv = num(el("entry-inval").value);
    const t1 = num(el("entry-target1").value);
    const out = el("entry-math");
    if (!out) return;
    if (t == null || inv == null || t === inv) { out.textContent = ""; return; }
    const risk = Math.abs(t - inv);
    const r = t1 != null ? (Math.abs(t1 - t) / risk) : null;
    out.innerHTML = `risk <b>${risk.toFixed(2)}</b>` +
      (r != null ? ` · R <b>${r.toFixed(2)}</b>` : "");
  }
  ["entry-trigger", "entry-inval", "entry-target1"].forEach(id => {
    const e = el(id); if (e) e.oninput = entryMath;
  });
  function prefill() {
    const t = el("entry-trigger");
    if (t && !t.value) {
      const px = lastState?.gex?.spot;
      if (px != null) t.value = Number(px).toFixed(2);
    }
    const s = el("entry-sym");
    if (s) s.textContent = (WANT_SYM || srvSym || lastState?.symbol || "");
    entryMath();
  }
  async function post(noRemote) {
    const trigger = num(el("entry-trigger").value);
    const inval = num(el("entry-inval").value);
    const st = el("entry-status");
    if (!entrySide) { if (st) st.textContent = "pick CALL or PUT"; return; }
    if (trigger == null || inval == null) {
      if (st) st.textContent = "trigger + invalidation required"; return;
    }
    const body = {
      symbol: WANT_SYM || srvSym || lastState?.symbol,
      side: entrySide,
      setup: el("entry-setup").value,
      trigger, invalidation: inval,
      target1: num(el("entry-target1").value),
      contract: el("entry-contract").value,
      size: num(el("entry-size").value),
      risk_usd: num(el("entry-riskusd").value),
      exit_rule: el("entry-exit").value,
      spot: lastState?.gex?.spot ?? null,
      no_remote: !!noRemote,
    };
    try {
      const d = await (await fetch("/api/entry_card", {
        method: "POST", headers: { "content-type": "application/json" },
        body: JSON.stringify(body) })).json();
      if (!d.ok) { if (st) st.textContent = d.error || "save failed"; return; }
      const rem = d.remote || {};
      if (st) st.textContent = rem.error ? `saved · vendor: ${rem.error}`
        : (rem.status ? `saved · vendor ${rem.status}` : "saved locally");
      loadEntryCards();
    } catch (e) { if (st) st.textContent = "save failed"; }
  }
  async function loadEntryCards() {
    const box = el("entry-list");
    if (!box) return;
    try {
      const d = await (await fetch("/api/entry_cards")).json();
      const cards = (d.cards || []).slice(-8).reverse();
      box.innerHTML = cards.map(c => {
        const r = c.r_target1 != null ? ` · R ${c.r_target1}` : "";
        return `<div class="entry-card-row"><span class="entry-card-side ${c.side}">${c.side}</span>` +
          `<span>${c.symbol}</span><span>${c.trigger} → ${c.invalidation}</span>` +
          `<span class="dim small">${(c.ts_et || "").slice(11, 16)}${r}</span>` +
          `<span class="dim small">${c.contract || c.setup || ""}</span></div>`;
      }).join("") || `<div class="dim small">no cards today</div>`;
    } catch (e) { box.innerHTML = `<div class="dim small">—</div>`; }
  }
  el("entry-save").onclick = () => post(true);
  el("entry-send").onclick = () => post(false);
  prefill();
  loadEntryCards();
  // The panel opens with an empty trigger; fill it once the first state arrives.
  setTimeout(prefill, 2500);
}

// BACKFILL button (GEX panel): repair a session the collector missed.
// It recovers the AGGREGATE ladder + NDF/premiums from the vendor history. The
// 0DTE/week expiry matrix has NO vendor history endpoint (the MCP heatmap tools
// take only a ticker), so those frames are collector-only — the button says so.
function initBackfillButton() {
  if (REPLAY) return;
  const btn = document.getElementById("gex-backfill");
  const out = document.getElementById("gex-backfill-status");
  if (!btn) return;
  async function poll() {
    try {
      const d = await (await fetch("/api/backfill")).json();
      if (d.running) {
        out.textContent = `backfilling ${d.symbol || ""} · last ${d.days || 3}d…`;
        setTimeout(poll, 2000);
        return;
      }
      if (d.ok === true) {
        const line = (d.output || "").split("\n").filter(Boolean).pop() || "done";
        out.textContent = `✓ ${line.replace(/^\\s+/, "").slice(0, 46)}`;
      } else if (d.ok === false) {
        out.textContent = `backfill failed: ${((d.output || "").split("\n").pop() || "").slice(0, 46)}`;
      } else {
        out.textContent = "";
      }
    } catch (e) { /* leave the last status */ }
  }
  btn.onclick = async () => {
    btn.disabled = true;
    out.textContent = "starting…";
    try {
      const d = await (await fetch("/api/backfill", {
        method: "POST", headers: { "content-type": "application/json" },
        body: JSON.stringify({ days: 3 }),
      })).json();
      out.textContent = d.ok ? "starting…" : (d.error || "failed");
      if (d.ok) setTimeout(poll, 800);
    } catch (e) {
      out.textContent = "failed";
    } finally {
      btn.disabled = false;
    }
  };
  poll();   // a job started from another window is still reported here
}

// 4-greek ladder switcher (GEX | DEX | VANNA | CHARM) from /api/greeks.
function fetchGreeks() {
  if (REPLAY) return;
  // A sections iframe must ask for ITS symbol: the server's background poll only
  // keeps its own symbol, so a SPX section was drawing QQQ's greek bars.
  const q = WANT_SYM ? `?symbol=${WANT_SYM}` : "";
  fetch(`/api/greeks${q}`).then(r => r.json()).then(d => {
    greeksMaps = d.maps || null; renderStrikeLadder();
  }).catch(() => { /* keep */ });
}
function markGreekButtons() {
  document.querySelectorAll(".gk").forEach(b => b.classList.toggle("active", b.dataset.gk === ladderGreek));
}
function wireGreekButtons() {
  document.querySelectorAll(".gk").forEach(b => {
    b.onclick = () => {
      ladderGreek = b.dataset.gk; save(PKEY("greek"), ladderGreek);
      markGreekButtons(); ladderCenter = null;
      if (REPLAY && ladderGreek !== "gex") {
        // Replay reads the greek ladder from the vendor history endpoint.
        renderStrikeLadder();
        fetchReplayGreek(ladderGreek).then(() => { renderStrikeLadder(); updateLadderWhen(); });
        return;
      }
      renderStrikeLadder();
    };
  });
  markGreekButtons();
}

// Webull OPRA live option chart for the suggested contract.
function initOptcChart() {
  const el = document.getElementById("optc-chart");
  if (!el || optcChart || REPLAY) return;
  optcChart = LightweightCharts.createChart(el, {
    layout: { background: { type: "solid", color: "#1a1a1a" }, textColor: "#8a8a8a" },
    grid: { vertLines: { color: "#222222" }, horzLines: { color: "#222222" } },
    crosshair: { mode: LightweightCharts.CrosshairMode.Normal },
    rightPriceScale: { borderColor: "#333333" },
    handleScroll: {
      mouseWheel: true, pressedMouseMove: true, horzTouchDrag: true, vertTouchDrag: false,
    },
    handleScale: { mouseWheel: true, pinch: true },
    timeScale: { borderColor: "#333333", timeVisible: true, secondsVisible: false,
      tickMarkFormatter: t => { const p = partsOfDate(new Date(t * 1000)); return `${pad(p.hour)}:${pad(p.minute)}`; } },
    localization: { timeFormatter: t => { const p = partsOfDate(new Date(t * 1000)); return `${pad(p.month)}-${pad(p.day)} ${pad(p.hour)}:${pad(p.minute)} ET`; } },
  });
  optcCandles = optcChart.addCandlestickSeries({ upColor: "#7fc97f", downColor: "#e06c75",
    wickUpColor: "#7fc97f", wickDownColor: "#e06c75", borderVisible: false });
  new ResizeObserver(() => {
    if (optcChart && el.clientWidth) optcChart.applyOptions({ width: el.clientWidth, height: el.clientHeight });
  }).observe(el);
  optcChart.applyOptions({ width: el.clientWidth, height: el.clientHeight });
  optcChart.subscribeCrosshairMove(param => {
    if (param && param.time != null && optcRaw && optcRaw.bars) {
      const b = optcRaw.bars.find(x => x.time === param.time);
      if (b) document.getElementById("optc-legend").innerHTML = `${pad(partsOfDate(new Date(b.time*1000)).month)}-${pad(partsOfDate(new Date(b.time*1000)).day)} ${pad(partsOfDate(new Date(b.time*1000)).hour)}:${pad(partsOfDate(new Date(b.time*1000)).minute)} O ${b.open} H ${b.high} L ${b.low} C ${b.close}`;
    }
  });
}
function applyOptcBars() {
  if (!optcCandles) return;
  const bars = (optcRaw && optcRaw.bars) || [];
  optcCandles.setData(bars);
  if (bars.length && !optcFitted) { optcChart.timeScale().fitContent(); optcFitted = true; }
  const t = document.getElementById("optc-title");
  if (t) t.textContent = optcRaw && optcRaw.raw
    ? `${optcRaw.strike ?? "?"}${optcRaw.right || ""} · ${String(optcRaw.raw).trim()}`
    : "—";
  const note = document.getElementById("optc-note");
  if (note) note.textContent = optcRaw && optcRaw.raw && optcRaw.last != null
    ? `last ${optcRaw.last} · ${optcRaw.bid ?? "—"}/${optcRaw.ask ?? "—"} · OI ${optcRaw.oi ?? "—"} · IV ${optcRaw.iv ?? "—"}`
    : "";
}
async function fetchOptionContract(dir) {
  if (REPLAY) return;
  const g = gexState || {};
  const sym = (lastState && lastState.symbol) || "";
  const strikes = (g.ladder || []).map(b => b.strike).sort((a, b) => a - b);
  if (!sym || !strikes.length || g.price == null) return;
  const atm = strikes.reduce((a, s) => Math.abs(s - g.price) < Math.abs(a - g.price) ? s : a, strikes[0]);
  const step = strikes[1] ? strikes[1] - strikes[0] : 1;
  let strike = atm;
  if (dir === "call" && g.max_gamma_strike != null && atm + step <= g.max_gamma_strike) strike = atm + step;
  if (dir === "put" && g.put_wall_gamma != null && atm - step >= g.put_wall_gamma) strike = atm - step;
  try {
    const url = `/api/option_contract?symbol=${encodeURIComponent(sym)}` +
      `&strike=${strike}&dir=${dir}&interval=${optcInterval}`;
    optcRaw = await (await fetch(url)).json();
    applyOptcBars();
  } catch (e) { /* ignore */ }
}
function maybeFetchOption(dir) {
  if (!dir || REPLAY) return;
  const now = Date.now();
  if (dir === optcDir && now - optcLast < 30000) return;
  optcDir = dir; optcLast = now;
  fetchOptionContract(dir);
}
function initVendorPanels() {
  if (REPLAY) return;
  wireGreekButtons();
  initOptcChart();
  initEntryCard();
  initBackfillButton();
  const fw2 = document.getElementById("flow2-win");
  if (fw2) {
    fw2.value = String(flowWin);
    fw2.onchange = () => {
      flowWin = fw2.value; save(PKEY("ctxweb.flow_win"), flowWin); renderFlow2Read();
    };
  }
  document.querySelectorAll("#flow2-mode-grp [data-fm]").forEach(b => {
    b.classList.toggle("active", b.dataset.fm === flow2Mode);
    b.onclick = () => {
      flow2Mode = b.dataset.fm;
      save(PKEY("ctxweb.flow2_mode"), flow2Mode);
      document.querySelectorAll("#flow2-mode-grp [data-fm]").forEach(x =>
        x.classList.toggle("active", x.dataset.fm === flow2Mode));
      drawFlow2();
      renderFlow2Read();
    };
  });
  const f2svg = document.getElementById("flow2-svg");
  if (f2svg && !f2svg.dataset.hoverWired) {
    f2svg.dataset.hoverWired = "1";
    const fmtM = v => v == null ? "—" : `${v >= 0 ? "+" : ""}${(v / 1e6).toFixed(0)}M`;
    f2svg.addEventListener("mousemove", e => {
      const fr = flow2Series || [];
      if (!fr.length) return;
      const r = f2svg.getBoundingClientRect();
      const padL = 52, padR = 58, plotW = Math.max(10, r.width - padL - padR);
      const idx = flowIdxAtX(fr, e.clientX - r.left, padL, plotW);
      if (flow2Hover === idx) return;
      flow2Hover = idx;
      const f = fr[idx];
      const info = document.getElementById("flow2-diverge");
      if (info && f) {
        info.textContent = `${f.t || ""} · px ${num(f.price, 2)} · NDF ${fmtM(f.ndf)} · 0C ${fmtM(f.net_call_premium_0dte)} · 0P ${fmtM(f.net_put_premium_0dte)}`;
      }
      drawFlow2();
    });
    f2svg.addEventListener("mouseleave", () => {
      flow2Hover = null;
      const info = document.getElementById("flow2-diverge");
      if (info) info.textContent = "";
      drawFlow2();
    });
  }
  fetchGreeks(); fetchFlowSeries();
  document.querySelectorAll(".oiv").forEach(b => {
    b.onclick = () => {
      optcInterval = b.dataset.oiv; optcFitted = false;
      document.querySelectorAll(".oiv").forEach(x => x.classList.toggle("active", x === b));
      if (optcRaw) fetchOptionContract(optcRaw.right === "P" ? "put" : "call");
    };
  });
  setInterval(fetchFlowSeries, 10000);
  setInterval(fetchGreeks, 30000);
}


// ── GEX state + panel ─────────────────────────────────────────────────────
let gexState = { available: false };
let gexSpan = (() => {
  const v = store(PKEY("ctxweb.gexspan"), 8);
  if (v === "all") return v;
  return (typeof v === "number" && isFinite(v) && v > 0) ? v : 8;
})();   // points around spot; "all" = every strike
let prevFlip = null, flipMove = null;
function kv(k, v) { return `<span class="kv"><span class="k">${k}</span> ${v}</span>`; }
function kvw(k, v) { return `<span class="kv kv-wide"><span class="k">${k}</span> ${v}</span>`; }

function gexLevels(g) {
  const ladder = g.ladder || [];
  const pos = ladder.filter(b => b.total > 0), neg = ladder.filter(b => b.total < 0);
  return [
    ["Price", g.price],
    ["Call Wall", g.call_wall_gamma],
    // Max Gamma = the LARGEST |net gamma| bar (which is what the vendor's own
    // dashboard shows as "Max γ" and what its MCP returns). The WS's
    // max_gamma_strike is a DIFFERENT granular computation and can land on a
    // strike with far less mass (SPY 12-16: WS 694 @+4.3bn vs ladder 690 @-9.8bn),
    // so it is exposed separately (max_gamma_strike_stream) and NOT used here.
    ["Max Gamma", g.max_gamma_strike],
    ["Gamma Flip", g.flip],
    ["Put Wall", g.put_wall_gamma],
    ["FEP", g.fep],
    ["MAX +GEX", pos.length ? pos.reduce((a, x) => x.total > a.total ? x : a).strike : null],
    ["MAX −GEX", neg.length ? neg.reduce((a, x) => x.total < a.total ? x : a).strike : null],
  ];
}
const MAXGEX_COLOR = "#e6c766";   // matches the ladder's king-strike highlight
const LEVEL_COLORS = { "Call Wall": "#7fc97f", "Put Wall": "#e06c75", "Max Gamma": MAXGEX_COLOR,
  "Gamma Flip": "#e5c07b", "FEP": "#8fbcbb", "MAX +GEX": POS, "MAX −GEX": NEG };

// ── WS max-gamma vs SPOT: side, dwell, confirmed cross ────────────────────
// GEXfocus recommends the WebSocket for granular intraday tracking. What has
// shown informational value is NOT the strike's magnitude but WHICH SIDE of
// spot it sits on and when it flips (12-16 SPY: WS 690 -> 694 crossed above
// spot at 11:39, price then travelled 690 -> 693.4 while the ladder only
// repriced ~4 min later). A side change is confirmed after TWO consecutive
// readings, so a one-tick flicker is shown as unconfirmed. ADVISORY/UNVALIDATED.
let wsHist = [];
// Sticky WS max: the stream can drop the field for a poll (and 0DTE frames carry
// no max_gamma_strike at all), so remember the last value and keep drawing it —
// dimmed with a '*' once it is no longer fresh.
let wsLast = null;
function wsTrack(g) {
  const k = (g && g.max_gamma_strike_stream != null) ? g.max_gamma_strike_stream : null;
  const px = (g && g.price != null) ? g.price : null;
  if (k == null || px == null || g.stream_maxg_stale) return;   // stale: don't extend the dwell
  wsHist.push({ ms: Date.now(), k, side: k >= px ? 1 : -1 });
  const cut = Date.now() - 20 * 60 * 1000;                 // keep ~20 min
  while (wsHist.length && wsHist[0].ms < cut) wsHist.shift();
}
function wsReadLine() {
  if (!wsHist.length) return null;
  const last = wsHist[wsHist.length - 1];
  const unconfirmed = wsHist.length > 1 && wsHist[wsHist.length - 2].side !== last.side;
  let j = wsHist.length - 1;
  while (j > 0 && wsHist[j - 1].side === last.side) j--;
  const mins = Math.max(0, Math.round((last.ms - wsHist[j].ms) / 60000));
  const hhmm = t => { const p = partsOfDate(new Date(t)); return `${pad(p.hour)}:${pad(p.minute)}`; };
  const sideTxt = last.side > 0 ? "above spot" : "below spot";
  const cross = (!unconfirmed && j > 0)
    ? ` (crossed ${last.side > 0 ? "up" : "down"} ${hhmm(wsHist[j].ms)})` : "";
  return `WS max ${last.k.toFixed(0)} · ${sideTxt} · ${mins}m${unconfirmed ? " (unconfirmed)" : cross}`
    + " — advisory";
}
// The GEX panel shows the LADDER YOU ARE VIEWING. On aggregate that is the
// vendor stream context; on 0DTE/week it is that scope's own net-gamma ladder —
// walls/flip/FEP are stream-only and DO NOT EXIST there, so they show "—"
// instead of silently borrowing the aggregate's numbers.
function livePanelG() {
  if (ladderScope === "aggregate") return gexState;
  const z = zeroDte || {};
  const live = scopeLiveLadder(ladderScope);
  const lad = (live && live.ladder) || [];
  if (!lad.length) return { available: false };
  let net = 0, king = null, kv = -1;
  for (const b of lad) {
    const t = b.total;
    if (t == null) continue;
    net += t;
    if (Math.abs(t) > kv) { kv = Math.abs(t); king = b.strike; }
  }
  // CALL/PUT PREM here ARE the 0DTE per-side flows (stream-carried; the matrix
  // has no premiums). The aggregate-only fields stay null => "unavailable".
  return { available: true, ladder: lad, net_gex: net / 1e9,
           price: live.spot != null ? live.spot : gexState.price,
           max_gamma_strike: king, flip: null, call_wall_gamma: null,
           put_wall_gamma: null, fep: null,
           net_call_premium: gexState.net_call_premium_0dte,
           net_put_premium: gexState.net_put_premium_0dte,
           net_premium_0dte: gexState.net_premium_0dte,
           stale: !!(live && live.stale), ladder_stale: !!(live && live.stale) };
}
function planLines(p) {
  if (!p) return [];
  const L = [];
  const bits = [];
  if (p.expected_move != null) {
    const rng = (p.range_min != null && p.range_max != null)
      ? ` (${p.range_min.toFixed(0)}–${p.range_max.toFixed(0)})` : "";
    bits.push(`EM(1σ) ±${p.expected_move.toFixed(1)}${rng}`);
  }
  if (p.iv_atm_pct != null) bits.push(`IV ${p.iv_atm_pct.toFixed(1)}%`);
  if (p.pcr_vol != null || p.pcr_oi != null) {
    bits.push(`PCR ${p.pcr_vol != null ? p.pcr_vol.toFixed(2) : "—"}/${p.pcr_oi != null ? p.pcr_oi.toFixed(2) : "—"}`);
  }
  if (p.max_pain != null) bits.push(`MaxPain ${p.max_pain.toFixed(0)}`);
  if (p.put_wall_oi != null || p.call_wall_oi != null) {
    bits.push(`OI ${p.put_wall_oi != null ? p.put_wall_oi.toFixed(0) : "—"}/${p.call_wall_oi != null ? p.call_wall_oi.toFixed(0) : "—"}`);
  }
  if (bits.length) L.push(bits.join(" · "));
  // Show WHEN the structure was captured (ET) and flag a retained copy: the
  // plan is refreshed every 60 s in RTH, and without this a stale/retained
  // plan looks indistinguishable from a live one.
  let when = "";
  if (p.as_of) {
    const t = new Date(p.as_of);
    if (!isNaN(t)) when = ` · as of ${t.toLocaleTimeString("en-US", {
      hour12: false, timeZone: "America/New_York" }).slice(0, 5)} ET`;
  }
  L.push(`MCP PLAN [${p.regime || "?"}]${when}${p.retained ? " · retained" : ""}` +
         ` — mechanical read, not edge`);
  if (p.bull) L.push(`  BULL: ${p.bull}`);
  if (p.bear) L.push(`  BEAR: ${p.bear}`);
  if (p.lateral && p.lateral !== "—") L.push(`  RANGE: ${p.lateral}`);
  // Vendor wording, quoted verbatim: its phrasing can disagree with the
  // geometry (it called a call wall BELOW spot "resistance" on 2026-12-17).
  if (p.summary) L.push(`  MCP(vendor): ${p.summary}`);
  return L;
}
function renderGex(s) {
  gexState = s.gex || { available: false };
  zeroDte = s.zero_dte || { available: false };
  if ((zeroDte.available_expiries || []).length) noteAvailableExps(zeroDte.available_expiries);
  noteCpSnapshot();
  document.getElementById("chart-session").textContent = barsSession;
  if (!gexState.available) {
    rebuild("gex-summary", "unavailable", `<span class="warn">gex_live unavailable — start watch --symbol ${esc(s.symbol)}</span>`);
    rebuild("gex-levels", "none", ""); rebuild("gex-read", "none", "");
    document.getElementById("gex-stale").classList.add("hidden");
    renderStrikeLadder();
    renderLadder2();
    return;
  }
  wsTrack(gexState);
  const wsl = wsReadLine();
  const pl = planLines(gexState.intraday_plan);
  renderGexPanel(livePanelG(), { replay: false,
    readLines: (s.gex_read || []).concat(wsl ? [wsl] : []).concat(pl), symbol: s.symbol });
  renderStrikeLadder();
  renderLadder2();
}
// Shared GEX-panel painter for live state AND a replay frame (same layout).
function renderGexPanel(g, o) {
  o = o || {};
  const replay = !!o.replay;
  document.getElementById("gex-stale").classList.toggle("hidden", replay || !(g.stale || g.ladder_stale));
  const flipNow = g.flip;
  if (!replay) {
    if (flipNow != null && prevFlip != null && Math.abs(flipNow - prevFlip) >= 0.01) flipMove = flipNow - prevFlip;
    if (flipNow != null) prevFlip = flipNow;
  }
  const bits = [];
  if (replay) bits.push(kvw("REPLAY", `<span class="warn">${o.scope && o.scope !== "aggregate" ? esc(o.scope + " ") : ""}${esc(o.t || "")}</span>`));
  bits.push(kv("PRICE", `<b>${num(g.price)}</b>`));
  bits.push(kv("NET", g.net_gex != null ? `<span class="${signCls(g.net_gex)}">${g.net_gex >= 0 ? "+" : ""}${gexM(g.net_gex * 1e9)}</span>` : "—"));
  bits.push(kv("FLIP", g.flip != null ? `${g.flip.toFixed(2)}${flipMove != null ? ` <span class="dim">(${flipMove >= 0 ? "+" : ""}${flipMove.toFixed(2)})</span>` : ""}` : "unavailable"));
  // Stream-derived flow lives here (the top FLOW panel is macro rotation only).
  bits.push(kv("NDF", g.ndf != null ? `<span class="${signCls(g.ndf)}">${bnS(g.ndf)}</span>` +
    (replay ? "" : ` <span class="dim">flow ${ageText(g.flow_as_of)}${g.flow_stale ? " [stale]" : ""}</span>`) : "—"));
  // Every field is ALWAYS rendered (— when missing) so the fixed grid never
  // reflows when one value is unavailable.
  bits.push(kv("CALL PREM", g.net_call_premium != null ? `<span class="${signCls(g.net_call_premium)}">${bnS(g.net_call_premium)}</span>` : "—"));
  bits.push(kv("PUT PREM", g.net_put_premium != null ? `<span class="${signCls(g.net_put_premium)}">${bnS(g.net_put_premium)}</span>` : "—"));
  bits.push(kv("0DTE PREM", g.net_premium_0dte != null ? `<span class="${signCls(g.net_premium_0dte)}">${bnS(g.net_premium_0dte)}</span>` : "—"));
  if (g.structure_scope) bits.push(kvw("WALLS/FLIP", `<span class="dim">MCP ${esc(g.structure_scope)} · vendor intraday ladder</span>`));
  rebuild("gex-summary", JSON.stringify(bits), bits.join(""));

  // Level rows ordered by PRICE, HIGHEST at the top (descending), with the Price
  // row sitting in its own slot. Levels with no value (—) go to the bottom.
  const ordered = (() => {
    const all = gexLevels(g);
    const px = all.find(r => r[0] === "Price");
    const has = r => r != null && r[1] != null && isFinite(r[1]);
    const rest = all.filter(r => r !== px);
    const known = rest.filter(has).sort((a, b) => b[1] - a[1]);
    const unknown = rest.filter(r => !has(r));
    if (px) {
      if (has(px)) {
        const i = known.findIndex(r => r[1] < px[1]);   // first row below the price
        known.splice(i < 0 ? known.length : i, 0, px);
      } else {
        unknown.unshift(px);
      }
    }
    return known.concat(unknown);
  })();
  const levels = ordered;
  rebuild("gex-levels", JSON.stringify(levels), levels.map(([lbl, v]) => {
    const ok = v != null && isFinite(v);
    const pct = (ok && lbl !== "Price" && isFinite(g.price)) ? ((v - g.price) / g.price * 100) : null;
    return `<div class="lvl-row${ok ? "" : " lvl-off"}"><span class="dot" style="background:${LEVEL_COLORS[lbl] || "#8a8a8a"}"></span>` +
      `<span class="lbl">${lbl}</span><span class="val">${ok ? num(v, 2) : "—"}</span>` +
      `<span class="pct">${pct == null ? "" : (pct >= 0 ? "+" : "") + pct.toFixed(2) + "%"}</span></div>`;
  }).join(""));

  const rl = o.readLines || [];
  const read = rl.map(l => `<div class="l">${esc(l)}</div>`).join("");
  rebuild("gex-read", JSON.stringify(rl), read);
}

// ── horizontal GEX strike ladder + session scrubber ───────────────────────
let ladderHist = { frames: [], max_abs: 0, strike_min: null, strike_max: null, date: null };
let ladderFetchSeq = 0;     // latest scope-history request wins (chip clicks can race)
// AGGREGATE frames, kept for one job: the WS max-gamma field lives only on the
// aggregate series. The 0DTE/week history (the expiry matrix) has no such field,
// so non-aggregate frames borrow the aggregate frame at the same minute.
let aggFrames = null, aggFramesLoading = false;
function ensureAggFrames() {
  if (aggFrames || aggFramesLoading) return;
  aggFramesLoading = true;
  const url = REPLAY
    ? `/api/replay/frames?symbol=${replaySymbol}&date=${replayDate}&scope=aggregate`
    : "/api/ladder_history?scope=aggregate";
  fetch(url).then(r => r.json()).then(d => {
    if (d && (d.frames || []).length) aggFrames = d.frames;
  }).catch(() => { /* keep null */ }).finally(() => { aggFramesLoading = false; });
}
function _mins(t) {
  const m = /^(\d{2}):(\d{2})/.exec(t || "");
  return m ? (+m[1]) * 60 + (+m[2]) : null;
}
// The two series are sampled DIFFERENTLY (aggregate 240 frames, 0DTE 375), so an
// exact HH:MM match failed on roughly every other frame — that is why the dot
// appeared intermittently and the flow marker fell back to the end. Match by
// NEAREST minute instead.
function aggFrameAt(t) {
  if (!aggFrames) { ensureAggFrames(); return null; }
  const want = _mins(t);
  if (want == null) return null;
  let best = null, bd = Infinity;
  for (const f of aggFrames) {
    const m = _mins(f.t);
    if (m == null) continue;
    const d = Math.abs(m - want);
    if (d < bd) { bd = d; best = f; }
  }
  return (best && bd <= 2) ? best : null;
}
function aggDotAt(t) {
  const m = aggFrameAt(t);
  return (m && m.max_gamma_strike != null) ? m.max_gamma_strike : null;
}
let ladderIdx = 0;
let ladderFollow = true;   // "live" = follow the newest frame (never drifts)
let ladderCurve = store(PKEY("ctxweb.ladder_curve"), "mag");   // mag | signs | signed | off
// LIVE defaults to the 0DTE ladder — the expiry you actually trade; the aggregate
// is context (longer-dated walls). Replay keeps aggregate (richer archive scope).
// New pref key: a one-time reset so an old saved "aggregate" cannot pin the
// window to the wrong scope after this change.
// DEFAULT = aggregate: the vendor-confirmed INTRADAY ladder (/trading/greeks/last
// — spot-weighted, refined with NDF and delta flow, published at each minute
// close) and the one the web dashboard draws. The 0DTE option stays one click
// away: it is the SINGLE-EXPIRY slice of the gamma map, a generalized calc.
const SCOPE_KEY = PKEY("ctxweb.ladder_scope3");     // one-time reset to aggregate
const CUSTOM_SCOPE_KEY = PKEY("ctxweb.ladder_custom");   // remembered custom exp: selection
// Expiry-scope grammar (mirrors src/data/ladder_history.parse_expiry_scope):
//   aggregate | 0dte | 1dte | Ndte | dte:0,1 | week | exp:YYYY-MM-DD,...
// `exp:` (empty) is the transient "nothing picked yet" state used while the
// user toggles expiry chips: deselecting the last chip must NOT snap to 0DTE
// (which would re-select today's expiry).
function validScope(s) {
  return typeof s === "string" && (
    s === "aggregate" || s === "week" ||
    /^\d+dte$/.test(s) ||
    /^dte:\d+(,\d+)*$/.test(s) ||
    /^exp:(\d{4}-\d{2}-\d{2}(,\d{4}-\d{2}-\d{2})*)?$/.test(s)
  );
}
function scopeLabel(scope) {
  if (scope === "aggregate") return "aggregate";
  if (scope === "week") return "this week";
  if (scope === "0dte") return "0DTE";
  if (scope === "1dte") return "1DTE";
  if (scope === "exp:") return "pick expiries";
  let m = /^(\d+)dte$/.exec(scope);
  if (m) return `${m[1]}DTE`;
  if (scope.startsWith("dte:")) {
    return scope.slice(4).split(",").map(n => n === "0" ? "0DTE" : `${n}DTE`).join("+");
  }
  if (scope.startsWith("exp:")) {
    return scope.slice(4).split(",").map(d => d.slice(5)).join(" + ");
  }
  return scope;
}
let ladderScope = store(SCOPE_KEY, "aggregate");
if (!validScope(ladderScope)) ladderScope = "aggregate";
let ladderSplit = store(PKEY("ctxweb.ladder_split"), "net");        // net | cp (live aggregate only)
if (ladderSplit !== "cp") ladderSplit = "net";
let ladderSep = store(PKEY("ctxweb.ladder_sep"), "gap");            // solid | gap | line
if (!["solid", "gap", "line"].includes(ladderSep)) ladderSep = "gap";
let zeroDte = { available: false };
// Live expiry scopes fetched on demand from /api/expiry_ladder (1DTE, dte:0,1,
// exp:...; 0DTE/week also come from /api/state's zero_dte). `availableExps` is
// the expiry list of the latest matrix, used by the picker chips.
const expiryLive = {};
const ladder2Live = {};     // second ladder's /api/expiry_ladder payloads
let availableExps = [];
let availExpsSig = "";
// Update the expiry chip list; re-render the pickers only when it changes (the
// state poll calls this every 2 s — rebuilding DOM each time would flicker).
function noteAvailableExps(list) {
  if (!list || !list.length) return;
  const sig = list.join(",");
  if (sig === availExpsSig) return;
  availExpsSig = sig;
  availableExps = list;
  if (typeof renderLadderSettings === "function") renderLadderSettings();
  if (typeof renderLadder2Scope === "function") renderLadder2Scope();
}
function scopeLiveLadder(scope) {
  const z = zeroDte || {};
  const e = expiryLive[scope];
  if (e && e.available && (e.ladder || []).length) return e;
  if (scope === "0dte" && z.available && (z.ladder || []).length) {
    return { available: true, ladder: z.ladder, spot: z.spot, source_ts: z.source_ts,
             stale: z.stale, age_s: z.age_s, expiry: z.expiry,
             expiries: z.expiry ? [z.expiry] : [],
             available_expiries: z.available_expiries || availableExps };
  }
  if (scope === "week" && z.available && (z.week_ladder || []).length) {
    return { available: true, ladder: z.week_ladder, spot: z.spot, source_ts: z.source_ts,
             stale: z.stale, age_s: z.age_s, week_through: z.week_through,
             expiries: z.available_expiries || availableExps,
             available_expiries: z.available_expiries || availableExps };
  }
  return null;
}
// Which expiry dates does the current scope include? (chips highlight)
function scopeSelectedExps(scope) {
  const z = zeroDte || {};
  if (scope === "aggregate") return [];
  if (scope.startsWith("exp:")) return scope.slice(4).split(",").filter(Boolean);
  const e = expiryLive[scope] || ladder2Live[scope];
  if (e && (e.expiries || []).length) return e.expiries;
  const live = scopeLiveLadder(scope);
  if (live && (live.expiries || []).length) return live.expiries;
  if (scope === "0dte" && z.expiry) return [z.expiry];
  if (scope === "week" && z.week_through) {
    return (availableExps || []).filter(d => d <= z.week_through);
  }
  return [];
}
async function fetchExpiryLive(scope, opts) {
  if (REPLAY || !scope || scope === "aggregate") return null;
  const sym = (opts && opts.symbol) || (WANT_SYM && srvSym && WANT_SYM !== srvSym
    ? WANT_SYM : (srvSym || (lastState && lastState.symbol) || ""));
  try {
    const url = `/api/expiry_ladder?scope=${encodeURIComponent(scope)}` +
      (sym ? `&symbol=${encodeURIComponent(sym)}` : "");
    const d = await (await fetch(url)).json();
    if (d && d.scope) {
      expiryLive[scope] = d;
      if ((d.available_expiries || []).length) noteAvailableExps(d.available_expiries);
      return d;
    }
  } catch (e) { /* keep the previous payload */ }
  return null;
}
let ladderCenter = null;             // x-centre: spot at load/recenter, then frozen; drag pans
const ladderSvg = document.getElementById("ladder-svg");
const ladderTip = document.getElementById("ladder-tip");
let ladderGeom = null;
let pinnedStrike = null;            // strike whose tooltip is pinned (clicked)
const dismissedStrikes = new Set(); // strikes whose "rapid gain" blink was clicked away
// Rolling call/put snapshots (~6 min) so the cp view can blink the specific
// side that gained vs ~5 min ago. The archive stores net only, so per-side
// history has to be kept client-side from the live polls.
let cpHist = [];
function noteCpSnapshot() {
  if (!gexState.available) return;
  const now = Date.now();
  cpHist.push({ t: now, map: new Map((gexState.ladder || [])
    .map(b => [b.strike, { calls: b.calls, puts: b.puts }])) });
  while (cpHist.length && now - cpHist[0].t > 6 * 60 * 1000) cpHist.shift();
}
function cpAgo(minutes) {
  const ref = Date.now() - minutes * 60 * 1000;
  let best = null;
  for (const s of cpHist) { if (s.t <= ref) best = s; else break; }
  return best ? best.map : null;
}
// Display units: millions with separators; bn only at >=1,000M. The 0DTE
// ladder lives in the 1–300M range, where two-decimal bn rounded away detail.
function gexM(v) {
  if (v == null || !isFinite(v)) return "—";
  const m = v / 1e6;
  if (Math.abs(m) >= 1000) return (m / 1000).toFixed(2) + "bn";
  return Math.round(m).toLocaleString("en-US") + "M";
}
function bnS(v) { return v == null || !isFinite(v) ? "—" : (v >= 0 ? "+" : "") + gexM(v); }
function frameMinutes(t) { const m = /^(\d{2}):(\d{2})/.exec(t || ""); return m ? (+m[1]) * 60 + (+m[2]) : null; }
function nearestFrameByT(t) {
  const frames = ladderHist.frames || [];
  const want = frameMinutes(t);
  let best = 0, bd = Infinity;
  frames.forEach((f, i) => {
    const fm = frameMinutes(f.t);
    if (fm == null) return;
    const d = Math.abs(fm - want);
    if (d < bd) { bd = d; best = i; }
  });
  return best;
}
function nowMinutes() { const p = partsOfDate(new Date()); return p.hour * 60 + p.minute; }
function todayIso() { const p = todayET(); return `${p.year}-${pad(p.month)}-${pad(p.day)}`; }
function agoIndex(idx, minutes) {
  const frames = ladderHist.frames || [];
  let ref;
  const scrubbing = !ladderFollow && idx < frames.length;
  if (scrubbing) ref = frameMinutes(frames[idx].t);
  else {
    // live frame: only comparable to frames from the same session
    if (ladderHist.date && ladderHist.date !== todayIso()) return null;
    ref = nowMinutes();
  }
  if (ref == null) return null;
  let best = null;
  for (let j = 0; j < Math.min(idx, frames.length); j++) {
    const fm = frameMinutes(frames[j].t);
    if (fm != null && fm <= ref - minutes) best = j;
  }
  return best;
}
function pctDelta(d, base) {
  return (base != null && Math.abs(base) >= 1e8)
    ? ` <span class="dim">(${d >= 0 ? "+" : ""}${(d / Math.abs(base) * 100).toFixed(0)}%)</span>` : "";
}

async function fetchLadderHistory() {
  try {
    const seq = ++ladderFetchSeq;
    const scope0 = ladderScope;                 // ignore a response if a newer scope load started
    const over = WANT_SYM && srvSym && WANT_SYM !== srvSym;
    const scopeQ = encodeURIComponent(scope0);
    // A section for a DIFFERENT symbol must pass its symbol through: without it
    // the expiry scopes fell back to the server's symbol (a SPY ladder drawing
    // QQQ's 0DTE matrix). The publisher collects the matrix for every streamed
    // symbol, so the data is there.
    const url = REPLAY
      ? `/api/replay/frames?symbol=${replaySymbol}&date=${replayDate}&scope=${scopeQ}`
      : (over && scope0 === "aggregate"
         ? `/api/section?symbol=${WANT_SYM}&scope=aggregate`
         : `/api/ladder_history?scope=${scopeQ}${over ? `&symbol=${WANT_SYM}` : ""}`);
    const raw = await (await fetch(url)).json();
    if (seq !== ladderFetchSeq || ladderScope !== scope0) return;
    // An overridden section gets its frames from the section payload; the
    // expiry-matrix scopes stay server-symbol-only (an archive is per symbol).
    const h = (over && scope0 === "aggregate") ? (raw.ladder_history || {}) : raw;
    if (h && (h.available_expiries || []).length) noteAvailableExps(h.available_expiries);
    // A transient empty response must not wipe already-loaded frames.
    if (h && (h.frames || []).length) ladderHist = h;
    else if (!(ladderHist.frames || []).length) ladderHist = h && h.frames ? h : { frames: [] };
    if (scope0 === "aggregate" && (ladderHist.frames || []).length) aggFrames = ladderHist.frames;
    else ensureAggFrames();     // non-aggregate scope: fetch the aggregate once for the dot
    // Live expiry ladder (newest matrix snapshot) for the active scope: the
    // history is minute-sampled, and custom scopes have no /api/state field.
    if (!REPLAY && scope0 !== "aggregate") {
      await fetchExpiryLive(scope0, over ? { symbol: WANT_SYM } : undefined);
      if (seq !== ladderFetchSeq || ladderScope !== scope0) return;
    }
    framesHM = {};   // rebuild the minute->index map (O(1) frame lookup)
    {
      const fr = ladderHist.frames || [];
      for (let i = 0; i < fr.length; i++) if (!(fr[i].t in framesHM)) framesHM[fr[i].t] = i;
    }
    // Liveness is tracked by ladderFollow, not a fixed index (which drifted
    // when more frames arrived or was 0 if the history wasn't ready yet —
    // silently dropping the view into "history").
    if (ladderFollow) ladderIdx = (ladderHist.frames || []).length;
    syncSlider();
    renderStrikeLadder();
    updateLadderWhen();
    renderLadderSettings();
    if (!(ladderHist.frames || []).length) setTimeout(fetchLadderHistory, 5000);
  } catch (e) { /* keep last */ }
}
function currentFrame() {
  const frames = ladderHist.frames || [];
  if (!ladderFollow && ladderIdx < frames.length) return frames[ladderIdx];
  if (ladderScope === "aggregate") {
    const g = gexState;
    if (!g.available) return frames.length ? frames[frames.length - 1] : null;
    return { t: "live", spot: g.price, ladder: (g.ladder || []).map(b => [b.strike, b.total]) };
  }
  // Any expiry scope: live values come from the cached expiry-map read (0DTE /
  // week via /api/state, the rest via /api/expiry_ladder); the scrubber frames
  // are the same source, sampled.
  const live = scopeLiveLadder(ladderScope);
  if (live && (live.ladder || []).length) {
    return { t: "live", spot: live.spot != null ? live.spot : (gexState.available ? gexState.price : null),
             ladder: live.ladder.map(b => Array.isArray(b) ? b : [b.strike, b.total]) };
  }
  return frames.length ? frames[frames.length - 1] : null;
}
function ladderDomain() {
  const lo0 = ladderHist.strike_min, hi0 = ladderHist.strike_max;
  if (gexSpan === "all") return [lo0 ?? 0, hi0 ?? 1];
  // Centre on the spot once (load / recenter / scope change), then FREEZE so
  // the strikes stay put while the spot line moves; dragging pans the centre.
  if (ladderCenter == null) {
    const f = currentFrame();
    ladderCenter = (f && f.spot != null) ? f.spot
      : (gexState.available ? gexState.price : null);
  }
  if (ladderCenter == null) return [lo0 ?? 0, hi0 ?? 1];
  return [ladderCenter - gexSpan, ladderCenter + gexSpan];
}
// Replay has NO live slot: ladderFollow can leak true there (chart-slider end),
// which silently switched the GEX panel off, pinned the WS dot to the live value
// and printed "· live". One source of truth:
function isLiveFrame() { return ladderFollow && !REPLAY; }
function greekKey(gk) { return gk === "dex" ? "delta" : gk; }   // button label -> vendor greek name
function ladderValues(frame) {
  // History is now scope-specific (archive for aggregate, expiry maps for
  // 0dte/week), so the frame itself always carries the right scope.
  // The 4-greek switcher (DEX/VANNA/CHARM) replaces the bars with that greek's
  // per-strike values: LIVE from the /greeks/last poll; REPLAY from the vendor
  // history for this session (aligned to the scrubbed minute).
  const gk = (typeof ladderGreek !== "undefined") ? ladderGreek : "gex";
  if (gk !== "gex") {
    if (REPLAY) {
      const rg = replayGreekAt(gk, frame);
      return { pairs: (rg && rg.bars) || [], source: gk };
    }
    const gm = (typeof greeksMaps !== "undefined") && greeksMaps ? greeksMaps[greekKey(gk)] : null;
    if (gm && (gm.bars || []).length) {
      return { pairs: gm.bars, source: gk };
    }
  }
  return { pairs: (frame && frame.ladder) || [], source: ladderScope };
}
function buildCurves(bars, lo, span, sigma, N) {
  const res = [];
  for (let i = 0; i <= N; i++) {
    const s = lo + span * i / N;
    let mag = 0, magD = 0, sg = 0, sgD = 0, pos = 0, posD = 0, neg = 0, negD = 0;
    for (const [st, v] of bars) {
      const d = st - s;
      if (Math.abs(d) > sigma * 3) continue;
      const k = Math.exp(-(d * d) / (2 * sigma * sigma));
      mag += k * Math.abs(v); magD += k;
      sg += k * v; sgD += k;
      if (v > 0) { pos += k * v; posD += k; } else if (v < 0) { neg += k * v; negD += k; }
    }
    res.push({ s, mag: magD ? mag / magD : 0, signed: sgD ? sg / sgD : 0,
               pos: posD ? pos / posD : 0, neg: negD ? neg / negD : 0 });
  }
  return res;
}
function renderStrikeLadder() {
  if (!ladderSvg) return;
  // A section's panes start at a PROVISIONAL size: the first render bails on the
  // tiny box and nothing redraws it, so the ladder stays blank. Re-render once
  // the pane actually has a size (the observer body changes no layout, so it
  // cannot loop).
  if (!ladderSvg._ro && typeof ResizeObserver !== "undefined") {
    ladderSvg._ro = new ResizeObserver(() => renderStrikeLadder());
    ladderSvg._ro.observe(ladderSvg);
  }
  const r = ladderSvg.getBoundingClientRect();
  const W = r.width, H = r.height;
  if (W < 80 || H < 50) {
    ladderSvg.innerHTML = `<text x="10" y="18" fill="#8a8a8a" font-size="11">` +
      `ladder pane too small (drag a divider)</text>`;
    return;
  }
  ladderSvg.setAttribute("viewBox", `0 0 ${W} ${H}`);
  const frame = currentFrame();
  const readEl = document.getElementById("ladder-read");
  const vals = ladderValues(frame);
  if (!vals.pairs.length) {
    const msg = ladderScope === "exp:" ? "pick expiry dates (⚙ → scope)"
      : (ladderGreek !== "gex" && REPLAY ? `loading ${ladderGreek.toUpperCase()}…` : "no ladder data yet");
    ladderSvg.innerHTML = `<text x="10" y="20" fill="#8a8a8a" font-size="13">${msg}</text>`;
    if (readEl) readEl.textContent = "";
    return;
  }
  const padL = 34, padR = 10, padT = 26, padB = 20;   // was 72: the ±labels ate the left margin
  const plotW = Math.max(20, W - padL - padR), plotH = Math.max(20, H - padT - padB);
  const [lo, hi] = ladderDomain();                 // fixed ⇒ the strikes do not move
  const span = Math.max(1e-6, hi - lo);
  const xOf = s => padL + (s - lo) / span * plotW;
  const y0 = padT + plotH / 2;
  const bars = vals.pairs.filter(([s]) => s >= lo - 0.01 && s <= hi + 0.01)
                          .sort((a, b) => a[0] - b[0]);
  // Call/put split: only the LIVE aggregate carries per-strike calls/puts
  // (the archive and the expiry matrix are net-only). Two bars per strike:
  // calls left, puts right — offsetting concentrations stay visible.
  const cp = ladderSplit === "cp" && ladderScope === "aggregate" && isLiveFrame()
    && ladderGreek === "gex";
  const cpMap = cp ? new Map((gexState.ladder || []).map(b => [b.strike, b])) : null;
  // Scale to THIS frame, not the session max: a replayed frame fills the box
  // even when its gamma was much smaller than the session's peak. The printed
  // ±max labels carry the actual magnitude, so heights are never comparable
  // across scopes by eye alone.
  let maxAbs = 0, kingS = null;      // kingS = the largest |γ| bar (highlighted)
  for (const [s, t] of bars) {
    const a0 = Math.abs(t);
    if (a0 > maxAbs) { maxAbs = a0; kingS = s; }
    if (cp) {
      const b = cpMap.get(s) || {};
      maxAbs = Math.max(maxAbs, Math.abs(b.calls || 0), Math.abs(b.puts || 0));
    }
  }
  maxAbs = maxAbs || 1;
  // GOLD BAR = the VENDOR's max-gamma value when it belongs to the dataset on
  // screen. On the aggregate scope that value IS the intraday strike ladder's
  // (MCP intraday_structure, falling back to the NDF stream field) — the same
  // source the dashboard draws, so the highlight reflects the vendor, not us.
  // 0DTE/week keep the largest bar of THAT column (a different dataset), and a
  // missing or off-screen field falls back to the largest visible bar.
  // A non-GEX greek ladder (DEX/VANNA/CHARM) must NOT be highlighted with the
  // GEX max-gamma strike: its king bar is the largest |bar| of that greek.
  if (ladderScope === "aggregate" && ladderGreek === "gex") {
    // Prefer the granular stream value (vendor: use the WS for intraday
    // tracking); the ladder's is normalized/smoothed. Scrubbed frames already
    // carry the archived stream value.
    // Same rule as the panel: the ladder/MCP value (== the largest bar), not the
    // WS field, so the gold bar and the "Max Gamma" row always agree.
    // ONLY the live frame may borrow gexState: while scrubbing, falling back to
    // the live value pinned today's king strike onto every past frame, so the
    // highlight never moved with the slider. A frame without the field keeps
    // the largest bar of THAT frame.
    const vk = (frame && frame.max_gamma_strike != null) ? frame.max_gamma_strike
      : (isLiveFrame() && gexState && gexState.max_gamma_strike != null
         ? gexState.max_gamma_strike : null);
    if (vk != null && isFinite(vk) && vk >= lo - 0.01 && vk <= hi + 0.01) kingS = vk;
  }
  window.__king = kingS;             // debug hook: which strike is highlighted
  const half = (plotH / 2) * 0.84;   // headroom so the curve is not flush to the edge
  const yOf = v => y0 - (v / maxAbs) * half;
  // Bar width from the ACTUAL strike pitch in pixels. The domain spans missing
  // strikes too, so width-from-count made boxes wider than their true spacing
  // and they overlapped when zoomed. Pitch = pixels per minimum strike step.
  let step = Infinity;
  for (let i = 1; i < bars.length; i++) step = Math.min(step, bars[i][0] - bars[i - 1][0]);
  if (!isFinite(step) || step <= 0) step = 1;
  const spacing = (plotW / span) * step;
  // Separator modes: "solid" = contiguous mass; "gap" = a small proportional
  // slot gap (scales with zoom); "line" = touching boxes split by outline.
  const gap = ladderSep === "gap" ? Math.max(1.5, spacing * 0.12) : 0;
  const bw = Math.max(1, spacing - gap);
  const overlap = ladderSep === "solid" ? 0.5 : 0;
  // Thin crisp outline per strike so each box reads as a defined block.
  const OUT_POS = "#e2b7f2", OUT_NEG = "#a8d4f7";
  const MAXGEX = "#e6c766";          // max-|GEX| ("king") strike highlight
  const out = [];
  out.push(`<line x1="${padL}" y1="${y0}" x2="${(padL + plotW)}" y2="${y0}" stroke="#3a3a3a"/>`);
  // Abnormally fast gain vs 5 min ago = likely dealer repositioning → blink red.
  const agoIdx = agoIndex(ladderIdx, 5);
  const agoFrame = agoIdx == null ? null : (ladderHist.frames || [])[agoIdx];
  const rapidThr = Math.max(0.1 * maxAbs, ladderScope === "aggregate" ? 0.1e9 : 1e6);
  const agoCp = cp ? cpAgo(5) : null;
  const geomBars = [];
  const deltaMoves = [];          // per-strike 5m γ change, labelled after the loop
  for (const [s, t] of bars) {
    const x = xOf(s), yv = yOf(t);
    const pinCls = s === pinnedStrike ? "lad-pinned" : "";
    if (cp) {
      // Per-side blink: alert the CALL or PUT block that is rapidly gaining,
      // not the net (which can stay flat while both sides move).
      const b = cpMap.get(s) || {};
      const ago = agoCp ? agoCp.get(s) : null;
      // Calls and puts are mirrored at the SAME strike x (calls up, puts down)
      // so a strike's call and put blocks line up with each other and with the
      // strike tick — not offset into left/right halves.
      for (const [v, col, key] of [[b.calls, POS, "calls"], [b.puts, NEG, "puts"]]) {
        if (v == null || !isFinite(v) || v === 0) continue;
        let c = pinCls;
        if (ago && !dismissedStrikes.has(s)) {
          const av = ago[key];
          if (av != null && (Math.abs(v) - Math.abs(av)) >= rapidThr) {
            c += (c ? " " : "") + "lad-blink";
          }
        }
        const yc = yOf(v), top = Math.min(y0, yc);
        // Min 2px so small-but-real sides stay visible instead of vanishing
        // into the zero line (the cp scale is set by the largest single side).
        const h = Math.max(2, Math.abs(yc - y0));
        out.push(`<rect${c ? ` class="${c}"` : ""} x="${(x - bw / 2 - overlap / 2).toFixed(1)}" y="${top.toFixed(1)}" width="${(bw + overlap).toFixed(1)}" height="${h.toFixed(1)}" fill="${col}" stroke="${col === POS ? OUT_POS : OUT_NEG}" stroke-width="1" shape-rendering="crispEdges"/>`);
      }
    } else {
      let cls = pinCls;
      const ago = agoFrame ? valueAt(agoFrame, s) : null;
      if (agoFrame && !dismissedStrikes.has(s)) {
        if (ago != null && (Math.abs(t) - Math.abs(ago)) >= rapidThr) {
          cls += (cls ? " " : "") + "lad-blink";
        }
      }
      // 5-minute ghost: a dim tick at this strike's value ~5 min ago. The gap
      // between it and the bar tip IS the per-strike Δ5m — visible without
      // hovering. The biggest movers get a numeric label below.
      if (ago != null && isFinite(ago)) {
        const ya = yOf(ago);
        out.push(`<line x1="${(x - bw / 2).toFixed(1)}" y1="${ya.toFixed(1)}" x2="${(x + bw / 2).toFixed(1)}" y2="${ya.toFixed(1)}" stroke="#d0d0d0" stroke-width="2" opacity="0.6"/>`);
        deltaMoves.push({ s, x, d: t - ago, y: yv });
      }
      const top = Math.min(y0, yv), h = Math.max(1, Math.abs(yv - y0));
      const isKing = s === kingS;
      out.push(`<rect${cls ? ` class="${cls}"` : ""} x="${(x - bw / 2 - overlap / 2).toFixed(1)}" y="${top.toFixed(1)}" width="${(bw + overlap).toFixed(1)}" height="${h.toFixed(1)}" fill="${t >= 0 ? POS : NEG}" stroke="${isKing ? MAXGEX : (t >= 0 ? OUT_POS : OUT_NEG)}" stroke-width="${isKing ? 2 : 1}" shape-rendering="crispEdges"/>`);
    }
    geomBars.push({ s, x, y: yv });
  }
  // Label the strikes whose 5-minute γ moved most — the exact numbers are
  // otherwise only in the hover tooltip.
  deltaMoves.sort((a, b) => Math.abs(b.d) - Math.abs(a.d));
  const lblThr = ladderScope === "aggregate" ? 10e6 : 0.2e6;
  for (const m of deltaMoves.slice(0, 6)) {
    if (Math.abs(m.d) < lblThr) continue;
    const dy = m.d >= 0 ? -5 : 12;
    out.push(`<text x="${m.x.toFixed(1)}" y="${(m.y + dy).toFixed(1)}" text-anchor="middle" fill="${m.d >= 0 ? "#7fc97f" : "#e06c75"}" font-size="9">${bnS(m.d)}</text>`);
  }
  // Smoothed "weight" curve(s): a Gaussian kernel over strikes. `mag` = |GEX|
  // envelope; `signs` = separate +weight (purple) and −weight (blue) curves;
  // `signed` = one net curve. Scaled to fill ~95% of the half-box so it reads.
  if (!cp && ladderCurve !== "off" && bars.length) {
    const sigma = Math.max(1.5, span / 40);
    const N = Math.max(40, Math.floor(plotW / 2));
    const cur = buildCurves(bars, lo, span, sigma, N);
    let peak = 0;
    for (const c of cur) {
      if (ladderCurve === "mag") peak = Math.max(peak, Math.abs(c.mag));
      else if (ladderCurve === "signed") peak = Math.max(peak, Math.abs(c.signed));
      else peak = Math.max(peak, Math.abs(c.pos), Math.abs(c.neg));
    }
    const gain = Math.max(1, (0.95 * maxAbs) / (peak || maxAbs));
    const yc = v => Math.max(padT, Math.min(padT + plotH, y0 - (v * gain / maxAbs) * half));
    const path = key => cur.map(c => `${xOf(c.s).toFixed(1)},${yc(c[key]).toFixed(1)}`).join(" ");
    if (ladderCurve === "mag") {
      out.push(`<polyline points="${path("mag")}" fill="none" stroke="#7fb2d9" stroke-width="1.6" opacity="0.95"/>`);
    } else if (ladderCurve === "signed") {
      out.push(`<polyline points="${path("signed")}" fill="none" stroke="#56b6c2" stroke-width="1.6" opacity="0.95"/>`);
    } else {
      out.push(`<polyline points="${path("pos")}" fill="none" stroke="${POS}" stroke-width="1.6" opacity="0.95"/>`);
      out.push(`<polyline points="${path("neg")}" fill="none" stroke="${NEG}" stroke-width="1.6" opacity="0.95"/>`);
    }
  }
  // Centre of mass of |GEX| (the weighted mean strike) — watch it drift.
  // Net-based, so it is hidden in call/put mode where net is not the display.
  let wsum = 0, msum = 0;
  for (const [s, t] of bars) { const w = Math.abs(t); wsum += w; msum += s * w; }
  const com = cp ? null : (wsum ? msum / wsum : null);
  if (com != null && com >= lo && com <= hi) {
    out.push(`<line x1="${xOf(com).toFixed(1)}" y1="${padT - 6}" x2="${xOf(com).toFixed(1)}" y2="${padT + plotH}" stroke="#56b6c2" stroke-width="1" opacity="0.85"/>`);
  }
  // Flip (vendor portfolio repricing level) — an AGGREGATE-scope estimate.
  // Drawing it over a 0DTE/week ladder would mix scopes, so it is hidden there.
  const flip = ladderScope !== "aggregate" ? null
    : isLiveFrame() ? (gexState.available ? gexState.flip : null)
    : (frame ? frame.flip : null);
  let flipX = null;
  if (flip != null && isFinite(flip) && flip >= lo && flip <= hi) {
    flipX = xOf(flip);
    out.push(`<line x1="${flipX.toFixed(1)}" y1="${padT - 6}" x2="${flipX.toFixed(1)}" y2="${padT + plotH}" stroke="#ff9e64" stroke-width="1.2"/>`);
  }
  // Spot (moves; the strikes stay put) — yellow dashed.
  const spot = frame ? frame.spot : null;
  let spotX = null;
  if (spot != null && spot >= lo && spot <= hi) {
    spotX = xOf(spot);
    out.push(`<line x1="${spotX.toFixed(1)}" y1="${padT - 6}" x2="${spotX.toFixed(1)}" y2="${padT + plotH}" stroke="#e5c07b" stroke-dasharray="3 3"/>`);
  }
  // Keep Flip and Spot on the TOP header row (padT - 7) so neither drops into
  // the bars / WS dot / Δ5m labels. When they sit close (< 120px), anchor the
  // left one to the left of its line (end) and the right one to the right
  // (start) so they never overlap each other either.
  if (flipX != null && spotX != null && Math.abs(flipX - spotX) < 120) {
    const flipLeft = flipX <= spotX;
    out.push(`<text x="${(flipX + (flipLeft ? -4 : 4)).toFixed(1)}" y="${(padT - 7).toFixed(1)}" text-anchor="${flipLeft ? "end" : "start"}" fill="#ff9e64" font-size="11">Flip ${flip.toFixed(1)}</text>`);
  } else if (flipX != null) {
    out.push(`<text x="${(flipX + 4).toFixed(1)}" y="${(padT - 7).toFixed(1)}" fill="#ff9e64" font-size="11">Flip ${flip.toFixed(1)}</text>`);
  }
  // Vendor walls on a NON-aggregate ladder: dashed, faint and LABELLED
  // "(intraday)" because they are computed over the vendor's intraday blend,
  // NOT over this expiry. Context — never part of this ladder's structure.
  if (ladderScope !== "aggregate" && gexState && gexState.available) {
    for (const [nm, lv, col] of [["Call Wall", gexState.call_wall_gamma, "#7fc97f"],
                                 ["Put Wall", gexState.put_wall_gamma, "#e06c75"]]) {
      if (lv == null || !isFinite(lv) || lv < lo || lv > hi) continue;
      const wx = xOf(lv);
      out.push(`<line x1="${wx.toFixed(1)}" y1="${padT - 6}" x2="${wx.toFixed(1)}" y2="${(padT + plotH).toFixed(1)}" stroke="${col}" stroke-width="1" stroke-dasharray="2 3" opacity="0.5"/>`);
      out.push(`<text x="${(wx + 3).toFixed(1)}" y="${(padT + plotH - 4).toFixed(1)}" fill="${col}" font-size="10" opacity="0.8">${nm} ${lv.toFixed(1)} (intraday)</text>`);
    }
  }
  // NDF stream's GRANULAR max-gamma strike (vendor: the WS is finer for intraday
  // tracking). A gold CIRCLE at that strike — above the bars when it sits above
  // spot, below when below — so it never competes with the gold BAR that marks
  // the ladder's own max gamma. Two markers, two meanings.
  // Per-FRAME value when scrubbing (the archive stores the WS max_gamma_strike on
  // every frame), so the dot moves with the slider instead of pinning to the
  // live reading. Live frame carries no field => fall back to the stream value.
  const wsf = (frame && frame.max_gamma_strike != null) ? frame.max_gamma_strike : null;
  const wsl = (gexState && gexState.max_gamma_strike_stream != null)
    ? gexState.max_gamma_strike_stream : null;
  let wsVal = null, wsStale = false, wsAgeS = null;
  if (isLiveFrame()) {
    // LIVE: the stream value; if a poll drops it, keep the last known (dimmed) so
    // the marker cannot flicker away. The server keeps its own sticky copy, so a
    // reload during a stream gap still gets the dot (flagged, with its age).
    if (wsl != null && isFinite(wsl)) {
      const srvStale = !!(gexState && gexState.stream_maxg_stale);
      if (!srvStale) wsLast = { k: wsl, ms: Date.now() };
      wsVal = wsl;
      wsStale = srvStale;
      if (srvStale) wsAgeS = gexState.stream_maxg_age_s ?? null;
    }
    else if (wsf != null && isFinite(wsf)) { wsLast = { k: wsf, ms: Date.now() }; wsVal = wsf; }
    else if (wsLast) { wsVal = wsLast.k; wsStale = true; wsAgeS = (Date.now() - wsLast.ms) / 1000; }
  } else {
    // SCRUBBED frame: that frame's own stored value first — never the live
    // stream value (that is what pinned the dot during replay). The 0DTE/week
    // history carries no WS field, so borrow the AGGREGATE frame at the same
    // minute: the WS max is an aggregate quantity, and live 0DTE shows it the
    // same way (from the stream).
    wsVal = wsf;
    if (wsVal == null && frame && frame.t) wsVal = aggDotAt(frame.t);
  }
  if (wsVal != null && isFinite(wsVal)) {
    const wsx = xOf(wsVal);
    const op = wsStale ? 0.55 : 1;
    // '*' + the age: a retained value must never look like a live one.
    const ageTxt = (wsStale && wsAgeS != null) ? ` ${Math.max(1, Math.round(wsAgeS / 60))}m` : "";
    const tag = `WS ${wsVal.toFixed(0)}${wsStale ? "*" : ""}${ageTxt}`;
    if (wsVal >= lo - 0.01 && wsVal <= hi + 0.01) {
      // Just past the bar TIP: ABOVE a POSITIVE bar, BELOW a NEGATIVE one (same
      // convention as the red/green Δ text), clear of that text.
      const pair = bars.find(b => b[0] === wsVal);
      const wv = pair ? pair[1] : 0;
      let cy = wv >= 0 ? yOf(wv) - 16 : yOf(wv) + 16;
      cy = Math.max(padT + 5, Math.min(padT + plotH - 5, cy));
      out.push(`<circle cx="${wsx.toFixed(1)}" cy="${cy.toFixed(1)}" r="4" fill="${MAXGEX}" stroke="#0f0f0f" stroke-width="1" opacity="${op}"/>`);
      out.push(`<text x="${(wsx + 6).toFixed(1)}" y="${(cy + 3).toFixed(1)}" fill="${MAXGEX}" font-size="9" opacity="${op}">${tag}</text>`);
    } else {
      // Off-window: an edge marker instead of vanishing.
      const left = wsVal < lo;
      const ex = left ? padL + 4 : padL + plotW - 4;
      out.push(`<text x="${ex.toFixed(1)}" y="${(padT + 12).toFixed(1)}" text-anchor="${left ? "start" : "end"}" fill="${MAXGEX}" font-size="10" opacity="${op}">${left ? "◂" : "▸"} ${tag}</text>`);
    }
  }
  if (spotX != null) {
    const near = flipX != null && Math.abs(flipX - spotX) < 120;
    const spotLeft = near && spotX < flipX;
    out.push(`<text x="${(spotX + (spotLeft ? -4 : 4)).toFixed(1)}" y="${(padT - 7).toFixed(1)}" text-anchor="${spotLeft ? "end" : "start"}" fill="#e5c07b" font-size="11">Spot ${spot.toFixed(2)}</text>`);
  }
  // y labels (0 / ±max) and x labels
  out.push(`<text x="${padL - 6}" y="${(y0 + 3).toFixed(1)}" text-anchor="end" fill="#8a8a8a" font-size="12">0</text>`);
  // ONE compact magnitude label: the scale is symmetric, so +X and −X are the
  // same number and a second label adds nothing. Drawn INSIDE the plot.
  out.push(`<text x="${(padL + 4).toFixed(1)}" y="${(padT + 9).toFixed(1)}" fill="#8a8a8a" font-size="10">±${gexM(maxAbs)}</text>`);
  const ticks = 6;
  for (let i = 0; i <= ticks; i++) {
    const s = lo + (hi - lo) * i / ticks;
    out.push(`<text x="${xOf(s).toFixed(1)}" y="${(padT + plotH + 12).toFixed(1)}" text-anchor="middle" fill="#8a8a8a" font-size="12">${s.toFixed(0)}</text>`);
  }
  ladderSvg.innerHTML = out.join("");
  ladderGeom = { bars: geomBars, lo, hi, plotW, padL };
  updateLadderRead(frame, bars, com, maxAbs, vals.source, cp);
  refreshPinnedTip();
  renderStrikeHistory();
  renderFlowPanel();
}

// Session graph of the biggest strikes: which deepened / grew over the day.
// Focus follows the pinned strike (click) or can be moved with ↑/↓ (replay).
let focusStrike = null;
// Per-session cache (series + the total ±gamma overlay) so scrubbing/play only
// redraw — never recompute all strikes × all frames on every tick.
let histCache = { sig: null };
function buildHistCache(frames, sig) {
  const series = new Map();
  for (const f of frames) for (const p of (f.ladder || [])) {
    if (!series.has(p[0])) series.set(p[0], new Array(frames.length).fill(null));
  }
  frames.forEach((f, i) => {
    for (const p of (f.ladder || [])) { const a = series.get(p[0]); if (a) a[i] = p[1]; }
  });
  const posTot = new Array(frames.length).fill(null);
  const negTot = new Array(frames.length).fill(null);
  let ovMax = 0;
  for (let i = 0; i < frames.length; i++) {
    let p = 0, n = 0, any = false;
    for (const arr of series.values()) {
      const v = arr[i];
      if (v == null) continue;
      any = true;
      if (v > 0) p += v; else if (v < 0) n += v;
    }
    if (any) { posTot[i] = p; negTot[i] = n; ovMax = Math.max(ovMax, p, -n); }
  }
  const spot = frames.map(f => (f.spot == null ? null : f.spot));
  const flip = frames.map(f => (f.flip == null ? null : f.flip));
  let pMin = Infinity, pMax = -Infinity;
  for (const v of spot.concat(flip)) {
    if (v != null) { pMin = Math.min(pMin, v); pMax = Math.max(pMax, v); }
  }
  if (!isFinite(pMin) || !isFinite(pMax) || pMin === pMax) { pMin = 0; pMax = 1; }
  return { sig, series, posTot, negTot, ovMax: ovMax || 1, spot, flip, pMin, pMax };
}
function renderStrikeHistory() {
  const svg = document.getElementById("strike-history-svg");
  if (!svg) return;
  const frames = ladderHist.frames || [];
  const note = document.getElementById("hist-note");
  if (!frames.length) { svg.innerHTML = ""; if (note) note.textContent = ""; return; }
  if (pinnedStrike != null) focusStrike = pinnedStrike;
  const W = svg.clientWidth || 300, H = svg.clientHeight || 150;
  if (W < 40 || H < 30) return;
  svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
  const cur = ladderFollow ? frames.length - 1 : Math.min(ladderIdx, frames.length - 1);
  // The signature MUST identify the SESSION, not just its frame count/time:
  // QQQ and SPX both open at 09:30 and share a frame count, so a count/time-only
  // key reused QQQ's strike series for SPX — series.get(SPX strike) was
  // undefined and threw, which aborted the scrub handler (stuck timestamp,
  // frozen GEX panel). Symbol + date (or "live") is now part of the key.
  const sess = REPLAY ? `${replaySymbol}|${replayDate}` : "live";
  const sig = `${sess}|${frames.length}|${frames[0] ? frames[0].t : ""}|`
    + `${frames[frames.length - 1] ? frames[frames.length - 1].t : ""}|${ladderScope}`;
  if (histCache.sig !== sig) histCache = buildHistCache(frames, sig);
  const series = histCache.series;
  const ranked = [...series.entries()]
    .map(([s, arr]) => ({ s, arr, max: Math.max(...arr.map(v => Math.abs(v || 0))) }))
    .sort((a, b) => b.max - a.max);
  if (focusStrike == null) focusStrike = ranked[0] ? ranked[0].s : null;
  // Session-biggest strikes AND the current frame's biggest (so what the ladder
  // shows is present here), deduped and capped.
  const curTop = ((frames[cur] && frames[cur].ladder) || [])
    .slice().sort((a, b) => Math.abs(b[1]) - Math.abs(a[1])).slice(0, 6).map(p => p[0]);
  const pickSet = new Set(ranked.slice(0, 7).map(x => x.s).concat(curTop));
  if (focusStrike != null && series.has(focusStrike)) pickSet.add(focusStrike);
  const pick = [...pickSet].slice(0, 9);
  let maxAbs = 0;
  for (const s of pick) { const a = series.get(s); if (!a) continue;
    for (const v of a) maxAbs = Math.max(maxAbs, Math.abs(v || 0)); }
  maxAbs = maxAbs || 1;
  const padL = 42, padR = 86, padT = 18, padB = 26;   // tag (top) + time axis (bottom)
  const plotW = Math.max(10, W - padL - padR), plotH = Math.max(10, H - padT - padB);
  const xOf = i => padL + (frames.length <= 1 ? 0 : i / (frames.length - 1) * plotW);
  const y0 = padT + plotH / 2, half = plotH / 2 * 0.9;
  const yOf = v => y0 - (v / maxAbs) * half;
  const out = [];
  out.push(`<line x1="${padL}" y1="${y0}" x2="${(padL + plotW)}" y2="${y0}" stroke="#3a3a3a"/>`);
  // Overall weightage overlay: total +gamma (green) and total -gamma (red)
  // across ALL strikes, on its own scale, faint behind the strike lines.
  // Computed once per session in buildHistCache (not per scrub tick).
  const posTot = histCache.posTot, negTot = histCache.negTot, ovMax = histCache.ovMax;
  const yOv = v => y0 - (v / ovMax) * half;
  const area = (vals, col) => {
    const top = vals.map((v, i) => v == null ? null : `${xOf(i).toFixed(1)},${yOv(v).toFixed(1)}`).filter(Boolean);
    if (!top.length) return;
    const x0 = top[0].split(",")[0], x1 = top[top.length - 1].split(",")[0];
    out.push(`<polygon points="${top.join(" ")} ${x1},${y0.toFixed(1)} ${x0},${y0.toFixed(1)}" fill="${col}" opacity="0.13"/>`);
  };
  area(posTot, "#7fc97f");   // green: total positive gamma
  area(negTot, "#e06c75");   // red: total negative gamma
  out.push(`<line x1="${xOf(cur).toFixed(1)}" y1="${padT}" x2="${xOf(cur).toFixed(1)}" y2="${(padT + plotH)}" stroke="#e5c07b" stroke-dasharray="3 3" opacity="0.7"/>`);
  // Focus drawn last (on top); the selected strike gets a boxed value tag.
  const order = pick.filter(s => s !== focusStrike);
  if (pick.includes(focusStrike)) order.push(focusStrike);
  for (const s of order) {
    const arr = series.get(s);
    if (!arr) continue;
    const pts = arr.map((v, i) => v == null ? null : `${xOf(i).toFixed(1)},${yOf(v).toFixed(1)}`).filter(Boolean).join(" ");
    if (!pts) continue;
    const lastV = [...arr].reverse().find(v => v != null) || 0;
    const col = lastV >= 0 ? POS : NEG;
    const hi = s === focusStrike;
    out.push(`<polyline points="${pts}" fill="none" stroke="${col}" stroke-width="${hi ? 2.4 : 1.2}" opacity="${hi ? 1 : 0.45}"/>`);
    if (hi) {
      const curV = arr[cur];
      if (curV != null) {
        out.push(`<circle cx="${xOf(cur).toFixed(1)}" cy="${yOf(curV).toFixed(1)}" r="4.6" fill="${col}" stroke="#0f0f0f" stroke-width="1.5"/>`);
      }
    } else {
      out.push(`<text x="${(padL + plotW + 2).toFixed(1)}" y="${(yOf(lastV) + 3).toFixed(1)}" fill="${col}" font-size="9">${s}</text>`);
    }
  }
  // Selected strike: a FIXED tag at the top-left (does not move/jump with its
  // value); the moving marker is the thick dot on its line at the current frame.
  if (pick.includes(focusStrike) && series.get(focusStrike)) {
    const arr = series.get(focusStrike);
    const curV = arr[cur] != null ? arr[cur] : ([...arr].reverse().find(v => v != null) || 0);
    const col = curV >= 0 ? POS : NEG;
    const t = frames[cur] ? frames[cur].t : "";
    const txt = `${focusStrike}  ${curV >= 0 ? "+" : ""}${(curV / 1e9).toFixed(2)}bn  @ ${t}`;
    out.push(`<rect x="${(padL + 2).toFixed(1)}" y="${(padT - 15).toFixed(1)}" width="184" height="15" rx="2" fill="#0f0f0f" stroke="${col}"/>`);
    out.push(`<text x="${(padL + 6).toFixed(1)}" y="${(padT - 5).toFixed(1)}" fill="${col}" font-size="10" font-weight="bold">${txt}</text>`);
  }
  // X axis: time ticks so the session reads clearly.
  const ticks = 6;
  for (let k = 0; k <= ticks; k++) {
    const i = Math.round(k / ticks * (frames.length - 1));
    out.push(`<text x="${xOf(i).toFixed(1)}" y="${(padT + plotH + 13).toFixed(1)}" text-anchor="middle" fill="#8a8a8a" font-size="9">${frames[i].t}</text>`);
  }
  out.push(`<text x="${padL - 4}" y="${padT + 8}" text-anchor="end" fill="#8a8a8a" font-size="9">+${(maxAbs / 1e9).toFixed(1)}</text>`);
  out.push(`<text x="${padL - 4}" y="${(padT + plotH)}" text-anchor="end" fill="#8a8a8a" font-size="9">-${(maxAbs / 1e9).toFixed(1)}</text>`);
  svg.innerHTML = out.join("");
  if (note) {
    note.textContent = `focus ${focusStrike} · overlay total ±gamma (own scale) · `
      + `${frames.length} frames · ↑/↓ strike, ←/→ frame`;
  }
}

// ── FLOW: NDF vs price — does price move with or without flow support? ──────
let replayAgg = null;
let flowWin = store(PKEY("ctxweb.flow_win"), "5");   // selected divergence window
async function fetchReplayFlow() {
  replayAgg = null;
  try {
    const d = await (await fetch(
      `/api/replay/frames?symbol=${replaySymbol}&date=${replayDate}&scope=aggregate`)).json();
    if (d && (d.frames || []).length) replayAgg = d;
  } catch (e) { /* leave null */ }
}
function _flowVerdict(dp, dn) {
  if (dp == null || dn == null) return "flat";
  if (dp > 0 && dn > 0) return "BULLISH CONFIRM";
  if (dp < 0 && dn < 0) return "BEARISH CONFIRM";
  if (dp > 0 && dn < 0) return "BEARISH DIVERGENCE";
  if (dp < 0 && dn > 0) return "BULLISH DIVERGENCE";
  return "flat";
}
function _verdictColor(v) {
  return v.includes("BULL") ? "#7fc97f" : v.includes("BEAR") ? "#e06c75" : "#8a8a8a";
}
// Premium-side read: names WHO paid in the window and which side the dealer is
// then carrying. Customers net BUYING a side leaves the dealer SHORT those
// options, i.e. short gamma: the dealer must trade WITH the move to stay
// delta-neutral (buy strength / sell weakness) and only unwinds when that flow
// stalls. Customers net SELLING leaves the dealer LONG the options (long gamma),
// which dampens instead. So CALL CHASE and PUT BID are amplification while the
// flow runs, and both mark exhaustion once it stops — descriptive only, read
// against structure.
function _premRead(dc, dp) {
  if (dc == null || dp == null) return null;
  if (dc > 0 && dp < 0) return "CALL CHASE";
  if (dc < 0 && dp > 0) return "PUT BID";
  if (dc > 0 && dp > 0) return "TWO-WAY";
  return "UNWIND";
}
function _premColor(v) {
  return v === "CALL CHASE" ? "#e06c75" : v === "PUT BID" ? "#56b6c2"
    : v === "TWO-WAY" ? "#c678dd" : "#8a8a8a";
}
// Hover text spells out the dealer side, because the mechanics are the opposite
// of the textbook "calls up, puts down = bullish" reading.
const PREM_TIP = {
  "CALL CHASE": "customers net buying calls / selling puts -> dealers SHORT calls (short gamma): " +
    "they buy futures into strength while call buying continues, then unwind the hedges once flow stalls",
  "PUT BID": "customers net buying puts / selling calls -> dealers SHORT puts (short gamma): " +
    "they sell futures into the drop, then buy those hedges back once the dip holds / IV compresses",
  "TWO-WAY": "both sides net bought -> dealers short both (negative gamma both ways): " +
    "hedging amplifies whichever way price moves — widen stops or stand aside",
  "UNWIND": "customers net selling -> dealers buy the options back (long gamma): " +
    "they sell strength / buy weakness, which dampens the move (pin-friendly)",
};
function renderFlowPanel() {
  const svg = document.getElementById("flow-svg");
  if (!svg) return;
  const read = document.getElementById("flow-read");
  const frames = (replayAgg && replayAgg.frames) || [];
  if (!frames.length) { svg.innerHTML = ""; if (read) read.innerHTML = ""; return; }
  const W = svg.clientWidth || 500, H = svg.clientHeight || 130;
  if (W < 60 || H < 40) return;
  svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
  const ndf = frames.map(f => (f.ndf == null ? null : f.ndf));
  const price = frames.map(f => (f.spot == null ? null : f.spot));
  const cf = currentFrame();
  let ci = frames.length - 1;
  if (cf && cf.t) {
    let k = frames.findIndex(f => f.t === cf.t);
    if (k < 0) {                       // differently-sampled series: nearest minute
      const want = _mins(cf.t);
      let bd = Infinity;
      if (want != null) frames.forEach((f, i) => {
        const m = _mins(f.t);
        if (m == null) return;
        const d = Math.abs(m - want);
        if (d < bd) { bd = d; k = i; }
      });
      if (bd > 2) k = -1;
    }
    if (k >= 0) ci = k;
  }
  const padL = 48, padR = 50, padT = 8, padB = 16;
  const plotW = Math.max(10, W - padL - padR), plotH = Math.max(10, H - padT - padB);
  const xOf = i => padL + (frames.length <= 1 ? 0 : i / (frames.length - 1) * plotW);
  const pVals = price.filter(v => v != null), nVals = ndf.filter(v => v != null);
  const pMin = pVals.length ? Math.min(...pVals) : 0;
  const pMax = pVals.length ? Math.max(...pVals) : 1;
  const nMin = Math.min(0, ...(nVals.length ? nVals : [0]));
  const nMax = Math.max(0, ...(nVals.length ? nVals : [1]));
  const yP = v => padT + plotH - ((v - pMin) / ((pMax - pMin) || 1)) * plotH;
  const yN = v => padT + plotH - ((v - nMin) / ((nMax - nMin) || 1)) * plotH;
  const out = [];
  const nPts = ndf.map((v, i) => v == null ? null : `${xOf(i).toFixed(1)},${yN(v).toFixed(1)}`).filter(Boolean);
  if (nPts.length) {
    out.push(`<polygon points="${nPts.join(" ")} ${xOf(frames.length - 1).toFixed(1)},${(padT + plotH).toFixed(1)} `
      + `${padL},${(padT + plotH).toFixed(1)}" fill="#56b6c2" opacity="0.16"/>`);
    out.push(`<polyline points="${nPts.join(" ")}" fill="none" stroke="#56b6c2" stroke-width="1.3"/>`);
  }
  const pPts = price.map((v, i) => v == null ? null : `${xOf(i).toFixed(1)},${yP(v).toFixed(1)}`).filter(Boolean).join(" ");
  if (pPts) out.push(`<polyline points="${pPts}" fill="none" stroke="#e6e6e6" stroke-width="1.2"/>`);
  out.push(`<line x1="${xOf(ci).toFixed(1)}" y1="${padT}" x2="${xOf(ci).toFixed(1)}" y2="${(padT + plotH)}" stroke="#e5c07b" stroke-dasharray="3 3" opacity="0.8"/>`);
  if (price[ci] != null) out.push(`<circle cx="${xOf(ci).toFixed(1)}" cy="${yP(price[ci]).toFixed(1)}" r="3" fill="#e6e6e6"/>`);
  out.push(`<text x="${padL - 4}" y="${padT + 9}" text-anchor="end" fill="#e6e6e6" font-size="9">${pMax.toFixed(1)}</text>`);
  out.push(`<text x="${padL - 4}" y="${(padT + plotH).toFixed(1)}" text-anchor="end" fill="#e6e6e6" font-size="9">${pMin.toFixed(1)}</text>`);
  out.push(`<text x="${(padL + plotW + 4).toFixed(1)}" y="${padT + 9}" fill="#56b6c2" font-size="9">${(nMax / 1e6).toFixed(0)}M</text>`);
  out.push(`<text x="${(padL + plotW + 4).toFixed(1)}" y="${(padT + plotH).toFixed(1)}" fill="#56b6c2" font-size="9">${(nMin / 1e6).toFixed(0)}M</text>`);
  for (let k = 0; k <= 5; k++) {
    const i = Math.round(k / 5 * (frames.length - 1));
    out.push(`<text x="${xOf(i).toFixed(1)}" y="${(padT + plotH + 12).toFixed(1)}" text-anchor="middle" fill="#8a8a8a" font-size="9">${frames[i].t}</text>`);
  }
  svg.innerHTML = out.join("");
  // Verdicts live in their own right-hand column: one row per divergence window.
  if (read) {
    const wins = [1, 5, 10, 20, 30].filter(m => m <= Math.max(1, frames.length - 1));
    const sel = wins.includes(+flowWin) ? +flowWin : wins[wins.length - 1] || 5;
    read.innerHTML = wins.map(m => {
      const j = Math.max(0, ci - m);
      const dp = (price[ci] != null && price[j] != null) ? price[ci] - price[j] : null;
      const dn = (ndf[ci] != null && ndf[j] != null) ? ndf[ci] - ndf[j] : null;
      const v = _flowVerdict(dp, dn);
      const px = dp == null ? "—" : (dp >= 0 ? "+" : "") + dp.toFixed(2);
      const nd = dn == null ? "—" : (dn >= 0 ? "+" : "") + (dn / 1e6).toFixed(0) + "M";
      return `<div class="fl-row${m === sel ? " sel" : ""}">` +
        `<span class="fl-w">${m}m</span>` +
        `<span class="fl-verdict" style="color:${_verdictColor(v)}">${v}</span>` +
        `<span class="fl-meta">Δpx ${px} · Δndf ${nd}</span></div>`;
    }).join("");
  }
}
function updateLadderRead(frame, bars, com, maxAbs, source, cp) {
  // The line is drawn INSIDE the plot now (bottom-left), so it costs no extra
  // row and the panel gains that height back.
  const el = document.getElementById("ladder-read");
  if (el) el.textContent = "";
  const spot = frame ? frame.spot : null;
  let aMag = 0, bMag = 0, aNet = 0, bNet = 0;
  for (const [s, t] of bars) {
    const w = Math.abs(t);
    if (spot != null && s > spot) { aMag += w; aNet += t; }
    else if (spot != null && s < spot) { bMag += w; bNet += t; }
  }
  const parts = [];
  const tot = aMag + bMag;
  if (tot) parts.push(`mass above ${(aMag / tot * 100).toFixed(0)}% / below ${(bMag / tot * 100).toFixed(0)}%`);
  if (spot != null) parts.push(`net ↑ ${bnS(aNet)} · ↓ ${bnS(bNet)}`);
  if (com != null && spot != null) parts.push(`CoM ${com.toFixed(2)} (${com - spot >= 0 ? "+" : ""}${(com - spot).toFixed(2)} vs spot)`);
  const greekSrc = source === "dex" || source === "vanna" || source === "charm";
  parts.push(cp ? `max |call/put| ${gexM(maxAbs)}`
    : greekSrc ? `${source.toUpperCase()} max ${gexM(maxAbs)}`
    : `${source === "0dte" ? "0DTE" : source === "week" ? "week" : "frame"} max ${gexM(maxAbs)}${source === "aggregate" ? "" : " ($γ1%)"}`);
  const svg = document.getElementById("ladder-svg");
  if (!svg) return;
  const H = svg.getBoundingClientRect().height || 200;
  const x = ((ladderGeom && ladderGeom.padL) || 34) + 4;
  // INSIDE the plot, clear of the strike-axis labels (padT 26 + padB 20 = 46),
  // which is why the line was overlapping the tick numbers.
  const y = Math.max(14, H - 46 - 4);
  // SVG needs a NAMESPACED node: insertAdjacentHTML here makes an HTML <text>
  // that the SVG renderer ignores (which is why the line did not appear).
  const NS = "http://www.w3.org/2000/svg";
  const t = document.createElementNS(NS, "text");
  t.setAttribute("x", String(x));
  t.setAttribute("y", y.toFixed(1));
  t.setAttribute("fill", "#9a9a9a");
  t.setAttribute("font-size", "11");
  t.textContent = parts.join("  ·  ");
  svg.appendChild(t);
}
// Shared expiry-scope picker: preset buttons + one chip per expiry in the
// latest matrix (click chips to combine several expiries into one ladder).
function renderScopePicker(el, current, onPick) {
  if (!el) return;
  const presets = [["aggregate", "aggregate"], ["0dte", "0DTE"], ["1dte", "1DTE"], ["week", "week"]];
  const sel = new Set(scopeSelectedExps(current));
  const chips = (availableExps || []).map(d =>
    `<button class="sr-chip${sel.has(d) ? " active" : ""}" data-exp="${esc(d)}" title="combine expiry ${esc(d)}">${esc(d.slice(5))}</button>`).join("");
  el.innerHTML = presets.map(([m, l]) =>
    `<button class="curve-btn${current === m ? " active" : ""}" data-scope="${m}">${l}</button>`).join("") +
    (chips ? `<span class="sr-chips">${chips}</span>` : "") +
    `<span class="sr-cur dim">${esc(scopeLabel(current))}</span>`;
  el.querySelectorAll("[data-scope]").forEach(b => { b.onclick = () => onPick(b.dataset.scope); });
  el.querySelectorAll("[data-exp]").forEach(b => {
    b.onclick = () => {
      const cur = new Set(scopeSelectedExps(current));
      const d = b.dataset.exp;
      if (cur.has(d)) cur.delete(d); else cur.add(d);
      // Empty selection stays an explicit empty exp: scope — never snap to
      // 0DTE, which would silently re-add today's expiry.
      onPick(cur.size ? `exp:${[...cur].sort().join(",")}` : "exp:");
    };
  });
}
async function setLadderScope(scope) {
  if (!validScope(scope) || ladderScope === scope) return;
  // Keep the TIME you were at (not the end): remember it, reload the new
  // scope's frames, then jump to the frame nearest that time.
  const prevT = currentFrame() ? currentFrame().t : null;
  const wasFollow = ladderFollow;
  ladderScope = scope; save(SCOPE_KEY, ladderScope);
  // Remember the last real custom combination so it can be restored with one
  // click after visiting a preset (week/aggregate/...).
  if (scope.startsWith("exp:") && scope !== "exp:") save(CUSTOM_SCOPE_KEY, scope);
  ladderCenter = null; pinnedStrike = null; hideLadderTip();
  // Clear the previous scope's frames: otherwise a scope with no data (e.g.
  // the transient empty exp: while picking chips) kept drawing the old ladder.
  ladderHist = { frames: [], max_abs: 0, strike_min: null, strike_max: null, date: null };
  renderLadderSettings();
  ladderFollow = false;                 // don't jump to the end on load
  await fetchLadderHistory();
  if (ladderScope !== scope) return;    // superseded by a newer scope pick
  const frames = ladderHist.frames || [];
  let idx = frames.length ? frames.length - 1 : 0;
  if (prevT) {
    const exact = frames.findIndex(f => f.t === prevT);
    idx = exact >= 0 ? exact : nearestFrameByT(prevT);
  }
  if (!REPLAY && wasFollow) { ladderFollow = true; ladderIdx = frames.length; }
  else { ladderFollow = false; ladderIdx = Math.max(0, Math.min(frames.length - 1, idx)); }
  syncSlider(); renderStrikeLadder(); updateLadderWhen(); applyReplay(); renderLadderSettings();
}
function renderLadderSettings() {
  const ov = document.getElementById("set-overlay");
  if (ov) {
    const modes = [["mag", "|GEX|"], ["signs", "± split"], ["signed", "signed"], ["off", "off"]];
    ov.innerHTML = modes.map(([m, l]) =>
      `<button class="curve-btn${ladderCurve === m ? " active" : ""}" data-curve="${m}">${l}</button>`).join("");
    ov.querySelectorAll(".curve-btn").forEach(b => {
      b.onclick = () => { ladderCurve = b.dataset.curve; save(PKEY("ctxweb.ladder_curve"), ladderCurve); renderLadderSettings(); renderStrikeLadder(); };
    });
  }
  const sc = document.getElementById("set-scope");
  if (sc) renderScopePicker(sc, ladderScope, scope => setLadderScope(scope));
  // Inline scope switcher in the ladder title bar (one click, like the
  // GEX|DEX|VANNA|CHARM group). Custom multi-expiry selections show as an
  // active chip that opens the full picker in ⚙ → scope.
  const ig = document.getElementById("scope-group");
  if (ig) {
    const presets = [["aggregate", "agg"], ["0dte", "0DTE"], ["1dte", "1DTE"], ["week", "week"]];
    let html = presets.map(([m, l]) =>
      `<button class="sk${ladderScope === m ? " active" : ""}" data-scope="${m}" ` +
      `title="${m === "aggregate" ? "aggregate intraday ladder (spot-weighted, NDF/delta)" : "expiry scope: " + m}">${l}</button>`).join("");
    const isPreset = presets.some(([m]) => m === ladderScope);
    if (!isPreset) {
      const lbl = ladderScope === "exp:" ? "pick expiries" : scopeLabel(ladderScope);
      const tip = ladderScope === "exp:"
        ? "no expiry selected — click to pick dates in ⚙ → scope"
        : "custom expiry selection — click to edit in ⚙ → scope";
      html += `<button class="sk custom active" id="scope-custom" title="${tip}">${esc(lbl)}</button>`;
    } else {
      const remembered = store(CUSTOM_SCOPE_KEY, "");
      if (remembered && remembered !== "exp:" && validScope(remembered)) {
        html += `<button class="sk custom" id="scope-custom-restore" ` +
          `title="restore your custom expiries: ${esc(scopeLabel(remembered))}">${esc(scopeLabel(remembered))}</button>`;
      }
    }
    ig.innerHTML = html;
    ig.querySelectorAll("[data-scope]").forEach(b => { b.onclick = () => setLadderScope(b.dataset.scope); });
    const restore = document.getElementById("scope-custom-restore");
    if (restore) restore.onclick = () => setLadderScope(store(CUSTOM_SCOPE_KEY, ""));
    const cust = document.getElementById("scope-custom");
    if (cust) cust.onclick = ev => {
      ev.stopPropagation();
      const panel = document.getElementById("ls-settings");
      const setEl = document.getElementById("set-scope");
      if (panel) {
        if (setEl) renderScopePicker(setEl, ladderScope, scope => setLadderScope(scope));
        panel.classList.remove("hidden");
      }
    };
  }
  const sp = document.getElementById("set-split");
  if (sp) {
    const modes = [["net", "net"], ["cp", "call/put"]];
    sp.innerHTML = modes.map(([m, l]) =>
      `<button class="curve-btn${ladderSplit === m ? " active" : ""}" data-split="${m}">${l}</button>`).join("") +
      (ladderScope === "aggregate" ? (isLiveFrame() ? "" : ` <span class="dim">live only</span>`) : ` <span class="dim">net only (matrix)</span>`);
    sp.querySelectorAll(".curve-btn").forEach(b => {
      b.onclick = () => { ladderSplit = b.dataset.split; save(PKEY("ctxweb.ladder_split"), ladderSplit); renderLadderSettings(); renderStrikeLadder(); };
    });
  }
  const se = document.getElementById("set-sep");
  if (se) {
    const modes = [["gap", "gap"], ["line", "line"], ["solid", "solid"]];
    se.innerHTML = modes.map(([m, l]) =>
      `<button class="curve-btn${ladderSep === m ? " active" : ""}" data-sep="${m}">${l}</button>`).join("");
    se.querySelectorAll(".curve-btn").forEach(b => {
      b.onclick = () => { ladderSep = b.dataset.sep; save(PKEY("ctxweb.ladder_sep"), ladderSep); renderLadderSettings(); renderStrikeLadder(); };
    });
  }
  const rg = document.getElementById("set-range");
  if (rg) {
    const presets = [1, 2, 5, 8, 10, 20, 50, "all"];
    rg.innerHTML = presets.map(p =>
      `<button class="curve-btn${gexSpan === p ? " active" : ""}" data-span="${p}">${p === "all" ? "all" : "±" + p}</button>`).join("");
    rg.querySelectorAll(".curve-btn").forEach(b => {
      b.onclick = () => { gexSpan = b.dataset.span === "all" ? "all" : +b.dataset.span; save(PKEY("ctxweb.gexspan"), gexSpan); renderLadderSettings(); renderStrikeLadder(); renderLadder2(); };
    });
  }
}

// ── STRIKE LADDER 2: a second expiry-scope ladder ─────────────────────────
// Lets the main ladder stay on its default (e.g. aggregate) while a second
// panel shows 0DTE / 1DTE / combined expiries side by side. Compact: live value
// only (no scrubber). Same colours / domain conventions as the main ladder.
let ladder2Scope = store(PKEY("ctxweb.ladder2_scope"), "0dte");
if (!validScope(ladder2Scope)) ladder2Scope = "0dte";
let ladder2Hist = { frames: [], date: null };
async function fetchLadder2() {
  if (!document.getElementById("ladder2-svg")) return;
  const scope = ladder2Scope;
  const over = WANT_SYM && srvSym && WANT_SYM !== srvSym;
  const sym = over ? WANT_SYM : (srvSym || (lastState && lastState.symbol) || "");
  try {
    const scopeQ = encodeURIComponent(scope);
    const url = REPLAY
      ? `/api/replay/frames?symbol=${replaySymbol}&date=${replayDate}&scope=${scopeQ}`
      : `/api/ladder_history?scope=${scopeQ}${sym ? `&symbol=${encodeURIComponent(sym)}` : ""}`;
    const d = await (await fetch(url)).json();
    if (d) ladder2Hist = d;
    if (d && (d.available_expiries || []).length) noteAvailableExps(d.available_expiries);
    if (!REPLAY && scope !== "aggregate") {
      const e = await (await fetch(`/api/expiry_ladder?scope=${scopeQ}` +
        (sym ? `&symbol=${encodeURIComponent(sym)}` : ""))).json();
      if (e && e.scope) {
        ladder2Live[scope] = e;
        if ((e.available_expiries || []).length) noteAvailableExps(e.available_expiries);
      }
    }
  } catch (e) { /* keep the last ladder */ }
  renderLadder2();
  renderLadder2Scope();
}
function ladder2Frame() {
  const scope = ladder2Scope;
  if (scope === "aggregate") {
    const over = WANT_SYM && srvSym && WANT_SYM !== srvSym;
    if (!over && gexState && gexState.available && (gexState.ladder || []).length) {
      return { t: "live", spot: gexState.price,
               ladder: (gexState.ladder || []).map(b => [b.strike, b.total]) };
    }
    const fr = ladder2Hist.frames || [];
    return fr.length ? fr[fr.length - 1] : null;
  }
  const live = ladder2Live[scope];
  if (live && live.available && (live.ladder || []).length) {
    return { t: "live", spot: live.spot,
             ladder: live.ladder.map(b => [b.strike, b.total]),
             source_ts: live.source_ts, stale: live.stale, age_s: live.age_s,
             expiries: live.expiries || [] };
  }
  const fr = ladder2Hist.frames || [];
  return fr.length ? fr[fr.length - 1] : null;
}
function renderLadder2Scope() {
  const el = document.getElementById("ladder2-scope");
  if (!el) return;
  renderScopePicker(el, ladder2Scope, async scope => {
    if (!validScope(scope) || ladder2Scope === scope) return;
    ladder2Scope = scope;
    save(PKEY("ctxweb.ladder2_scope"), ladder2Scope);
    renderLadder2Scope();
    await fetchLadder2();
    renderLadder2Scope();
  });
}
function renderLadder2() {
  const svg = document.getElementById("ladder2-svg");
  if (!svg) return;
  if (!svg._ro && typeof ResizeObserver !== "undefined") {
    // Defer to rAF: redrawing inside the RO callback itself can trigger the
    // "ResizeObserver loop completed with undelivered notifications" warning.
    svg._ro = new ResizeObserver(() => {
      if (renderLadder2._raf) return;
      renderLadder2._raf = requestAnimationFrame(() => {
        renderLadder2._raf = 0;
        renderLadder2();
      });
    });
    svg._ro.observe(svg);
  }
  const r = svg.getBoundingClientRect();
  const W = r.width, H = r.height;
  if (W < 80 || H < 50) {
    svg.innerHTML = `<text x="10" y="18" fill="#8a8a8a" font-size="11">ladder 2 pane too small (drag a divider)</text>`;
    return;
  }
  svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
  const scope = ladder2Scope;
  const fr = ladder2Frame();
  const readEl = document.getElementById("ladder2-read");
  const whenEl = document.getElementById("ladder2-when");
  const tagEl = document.getElementById("ladder2-scope-tag");
  if (whenEl) {
    if (fr && fr.t && fr.t !== "live") {
      whenEl.textContent = `${fr.t}${ladder2Hist.date ? " · " + ladder2Hist.date : ""}`;
    } else {
      const p = partsOfDate(new Date());
      whenEl.textContent = `${pad(p.hour)}:${pad(p.minute)}`;
    }
  }
  if (tagEl) {
    tagEl.textContent = scopeLabel(scope);
    tagEl.title = `second ladder scope: ${scopeLabel(scope)}`;
  }
  if (!fr || !(fr.ladder || []).length) {
    svg.innerHTML = `<text x="10" y="20" fill="#8a8a8a" font-size="13">no ${esc(scopeLabel(scope))} ladder data yet</text>`;
    if (readEl) readEl.textContent = "";
    return;
  }
  const pairs = (fr.ladder || [])
    .map(p => Array.isArray(p) ? p : [p.strike, p.total])
    .filter(p => Array.isArray(p) && isFinite(p[0]) && isFinite(p[1]));
  if (!pairs.length) { svg.innerHTML = ""; return; }
  let lo0 = Infinity, hi0 = -Infinity;
  for (const [s] of pairs) { if (s < lo0) lo0 = s; if (s > hi0) hi0 = s; }
  const spot = fr.spot != null ? fr.spot : (gexState.available ? gexState.price : null);
  let lo = lo0, hi = hi0;
  if (gexSpan !== "all" && spot != null && isFinite(gexSpan)) { lo = spot - gexSpan; hi = spot + gexSpan; }
  const span = Math.max(1e-6, hi - lo);
  const padL = 34, padR = 10, padT = 26, padB = 20;
  const plotW = Math.max(20, W - padL - padR), plotH = Math.max(20, H - padT - padB);
  const xOf = s => padL + (s - lo) / span * plotW;
  const y0 = padT + plotH / 2;
  const bars = pairs.filter(([s]) => s >= lo - 0.01 && s <= hi + 0.01).sort((a, b) => a[0] - b[0]);
  let maxAbs = 0, kingS = null;
  for (const [s, t] of bars) { const a = Math.abs(t); if (a > maxAbs) { maxAbs = a; kingS = s; } }
  maxAbs = maxAbs || 1;
  const half = (plotH / 2) * 0.84;
  const yOf = v => y0 - (v / maxAbs) * half;
  let step = Infinity;
  for (let i = 1; i < bars.length; i++) step = Math.min(step, bars[i][0] - bars[i - 1][0]);
  if (!isFinite(step) || step <= 0) step = 1;
  const spacing = (plotW / span) * step;
  const gap = Math.max(1.5, spacing * 0.12);
  const bw = Math.max(1, spacing - gap);
  const OUT_POS = "#e2b7f2", OUT_NEG = "#a8d4f7", MAXGEX = "#e6c766";
  const out = [];
  out.push(`<line x1="${padL}" y1="${y0}" x2="${(padL + plotW)}" y2="${y0}" stroke="#3a3a3a"/>`);
  for (const [s, t] of bars) {
    const x = xOf(s), yv = yOf(t);
    const top = Math.min(y0, yv), h = Math.max(1, Math.abs(yv - y0));
    const isKing = s === kingS;
    out.push(`<rect x="${(x - bw / 2).toFixed(1)}" y="${top.toFixed(1)}" width="${bw.toFixed(1)}" height="${h.toFixed(1)}" fill="${t >= 0 ? POS : NEG}" stroke="${isKing ? MAXGEX : (t >= 0 ? OUT_POS : OUT_NEG)}" stroke-width="${isKing ? 2 : 1}" shape-rendering="crispEdges"/>`);
  }
  if (spot != null && spot >= lo && spot <= hi) {
    const sx = xOf(spot);
    out.push(`<line x1="${sx.toFixed(1)}" y1="${padT - 6}" x2="${sx.toFixed(1)}" y2="${padT + plotH}" stroke="#e5c07b" stroke-dasharray="3 3"/>`);
    out.push(`<text x="${(sx + 4).toFixed(1)}" y="${(padT - 7).toFixed(1)}" fill="#e5c07b" font-size="11">Spot ${spot.toFixed(2)}</text>`);
  }
  out.push(`<text x="${padL - 6}" y="${(y0 + 3).toFixed(1)}" text-anchor="end" fill="#8a8a8a" font-size="12">0</text>`);
  out.push(`<text x="${padL + 4}" y="${(padT + 9).toFixed(1)}" fill="#8a8a8a" font-size="10">±${gexM(maxAbs)}</text>`);
  const ticks = 6;
  for (let i = 0; i <= ticks; i++) {
    const s = lo + (hi - lo) * i / ticks;
    out.push(`<text x="${xOf(s).toFixed(1)}" y="${(padT + plotH + 12).toFixed(1)}" text-anchor="middle" fill="#8a8a8a" font-size="12">${s.toFixed(0)}</text>`);
  }
  svg.innerHTML = out.join("");
  if (readEl) {
    let net = 0, kv = 0, king = null;
    for (const [s, t] of bars) { net += t; if (Math.abs(t) > Math.abs(kv)) { kv = t; king = s; } }
    const expTxt = (fr.expiries && fr.expiries.length) ? fr.expiries.join(" + ") : "";
    const stale = fr.stale ? " · STALE" : "";
    readEl.innerHTML = `net <b>${bnS(net)}</b>` +
      (king != null ? ` · max <b>${king.toFixed(0)}</b> (${bnS(kv)})` : "") +
      (expTxt ? ` · ${esc(expTxt)}` : "") + stale;
  }
}
function initLadder2() {
  if (!document.getElementById("ladder2-panel")) return;
  renderLadder2Scope();
  renderLadder2();
  fetchLadder2();
}
function valueAt(frame, strike) {
  if (!frame || !frame.ladder) return null;
  const row = frame.ladder.find(b => Math.abs(b[0] - strike) < 1e-6);
  return row ? row[1] : null;
}
function ladderTipHTML(strike) {
  const frame = currentFrame();
  const vals = ladderValues(frame);
  const map = new Map(vals.pairs.map(b => [b[0], b[1]]));
  const v = map.has(strike) ? map.get(strike) : null;
  const spot = frame ? frame.spot : null;
  const frames = ladderHist.frames || [];
  const openV = valueAt(frames[0], strike);    // ~09:30 session open
  const agoIdx = agoIndex(ladderIdx, 5);
  const agoV = agoIdx == null ? null : valueAt(frames[agoIdx], strike);
  const dOpen = (v != null && openV != null) ? v - openV : null;
  const d5 = (v != null && agoV != null) ? v - agoV : null;
  let tag = "";
  const pos = vals.pairs.filter(b => b[1] > 0), neg = vals.pairs.filter(b => b[1] < 0);
  if (pos.length && Math.abs(pos.reduce((a, b) => b[1] > a[1] ? b : a)[0] - strike) < 1e-6) tag = "MAX +GEX";
  else if (neg.length && Math.abs(neg.reduce((a, b) => b[1] < a[1] ? b : a)[0] - strike) < 1e-6) tag = "MAX −GEX";
  else if (spot != null && Math.abs(strike - spot) < 0.51) tag = "nearest to spot";
  const from = spot != null
    ? ` <span class="dim">(${strike - spot >= 0 ? "+" : ""}${(strike - spot).toFixed(2)} from spot)</span>` : "";
  const scopeLine = ladderScope === "aggregate"
    ? `<div class="dim">aggregate · vendor expiry scope undocumented</div>`
    : (() => {
        const sl = scopeLiveLadder(ladderScope) || {};
        const exp = (sl.expiries || []).length ? ` ${esc(sl.expiries.join(" + "))}` : "";
        const note = ladderScope === "week" && sl.week_through ? ` thru ${esc(sl.week_through)}` : "";
        return `<div class="dim">${esc(scopeLabel(ladderScope))}${exp}${note} · src ${ageText(sl.source_ts)}${sl.stale ? " · STALE" : ""}</div>`;
      })();
  const cp = ladderSplit === "cp" && ladderScope === "aggregate" && isLiveFrame()
    && ladderGreek === "gex";
  const cpb = cp ? (gexState.ladder || []).find(b => b.strike === strike) : null;
  const cago = cp ? (cpAgo(5) || new Map()).get(strike) : null;
  const sideD = (cur, ago) => (cur != null && ago != null)
    ? ` <span class="dim">Δ5m ${bnS(cur - ago)}</span>` : "";
  return `<span class="tt">${strike}${from}</span>` +
    `<div>GEX ${bnS(v)}</div>` +
    (cpb ? `<div>calls ${bnS(cpb.calls)}${sideD(cpb.calls, cago && cago.calls)}</div>` +
           `<div>puts ${bnS(cpb.puts)}${sideD(cpb.puts, cago && cago.puts)}</div>` : "") +
    scopeLine +
    (dOpen != null ? `<div>Δ 9:30 ${bnS(dOpen)}${pctDelta(dOpen, openV)}</div>` : "") +
    (d5 != null ? `<div>Δ 5m ${bnS(d5)}${pctDelta(d5, agoV)}</div>` : "") +
    (tag ? `<div class="dim">${tag}</div>` : "") +
    `<div class="dim" style="font-size:10px">click again to unpin${isLiveFrame() ? " · live" : ""}</div>`;
}
function showLadderTip(x, y, strike) {
  if (!ladderTip) return;
  ladderTip.innerHTML = ladderTipHTML(strike);
  ladderTip.classList.remove("hidden");
  const tr = ladderTip.getBoundingClientRect();
  let left = x + 14, top = y - tr.height - 10;
  if (left + tr.width > window.innerWidth - 8) left = x - tr.width - 14;
  if (top < 8) top = y + 16;
  ladderTip.style.left = `${Math.max(8, left)}px`;
  ladderTip.style.top = `${top}px`;
}
function hideLadderTip() { if (ladderTip) ladderTip.classList.add("hidden"); }
function refreshPinnedTip() {
  if (pinnedStrike == null) return;
  const b = ladderGeom && ladderGeom.bars.find(x => x.s === pinnedStrike);
  if (!b) { hideLadderTip(); return; }
  const sr = ladderSvg.getBoundingClientRect();
  showLadderTip(sr.left + b.x, sr.top + b.y, pinnedStrike);
}
function ladderBarAt(clientX) {
  // The whole strike slot is clickable: pick the nearest strike to the cursor
  // anywhere in the plot. (A small positional tolerance made clicks miss when
  // zoomed out and bars/thin slots were only a few pixels wide.)
  const g = ladderGeom;
  if (!g || !g.bars.length) return null;
  const mx = clientX - ladderSvg.getBoundingClientRect().left;
  if (mx < (g.padL ?? 0) - 6 || mx > (g.padL ?? 0) + g.plotW + 6) return null;
  let best = null, bd = Infinity;
  for (const b of g.bars) { const dd = Math.abs(b.x - mx); if (dd < bd) { bd = dd; best = b; } }
  return best;
}
function recenterLadder() {
  const f = currentFrame();
  const spot = (f && f.spot != null) ? f.spot
    : (gexState.available ? gexState.price : null);
  if (spot != null) { ladderCenter = spot; renderStrikeLadder(); }
}
function initLadderHover() {
  if (!ladderSvg) return;
  let drag = null;
  // No hover tooltip: details appear only on click (pin), so moving the mouse
  // across the ladder never pops a floating card.
  ladderSvg.addEventListener("mouseleave", () => {
    if (pinnedStrike == null) hideLadderTip(); else refreshPinnedTip();
  });
  // Drag pans the strike axis (labels move with it); a plain click pins a bar.
  ladderSvg.addEventListener("pointerdown", e => {
    if (e.button !== 0) return;
    const g = ladderGeom;
    drag = { x: e.clientX, center: ladderCenter, moved: false,
             span: g ? (g.hi - g.lo) : 0, plotW: g ? g.plotW : 0 };
    try { ladderSvg.setPointerCapture(e.pointerId); } catch (err) { /* ignore */ }
  });
  ladderSvg.addEventListener("pointermove", e => {
    if (!drag) return;
    const dx = e.clientX - drag.x;
    if (!drag.moved && Math.abs(dx) < 4) return;
    drag.moved = true;
    ladderSvg.classList.add("lad-dragging");
    if (gexSpan === "all" || !drag.plotW || drag.center == null) return;
    ladderCenter = drag.center - dx * (drag.span / drag.plotW);
    hideLadderTip();
    renderStrikeLadder();
  });
  ladderSvg.addEventListener("pointerup", e => {
    const wasDrag = drag && drag.moved;
    drag = null;
    ladderSvg.classList.remove("lad-dragging");
    if (wasDrag) return;
    e.stopPropagation();
    const b = ladderBarAt(e.clientX);
    if (!b || pinnedStrike === b.s) { pinnedStrike = null; hideLadderTip(); renderStrikeLadder(); return; }
    pinnedStrike = b.s;
    dismissedStrikes.add(b.s);   // clicking also clears its blink
    renderStrikeLadder();
  });
  // The pin is set on pointerup; the follow-up `click` event must NOT reach the
  // document handler below, or it would immediately unpin the just-clicked bar.
  ladderSvg.addEventListener("click", e => e.stopPropagation());
  ladderSvg.addEventListener("dblclick", recenterLadder);
  // Wheel zooms the strike window about the frozen centre (up = in, down = out).
  ladderSvg.addEventListener("wheel", e => {
    // Plain wheel scrolls the page (the layout is taller than the window);
    // hold Ctrl/⌘ to zoom the strike window.
    if (!(e.ctrlKey || e.metaKey)) return;
    e.preventDefault();
    let span = gexSpan;
    if (span === "all") {
      const [lo, hi] = ladderDomain();
      span = Math.max(1, (hi - lo) / 2);
    }
    gexSpan = Math.max(0.5, Math.min(200, span * (e.deltaY < 0 ? 1 / 1.2 : 1.2)));
    save(PKEY("ctxweb.gexspan"), gexSpan);
    renderLadderSettings();
    renderStrikeLadder();
  }, { passive: false });
  document.addEventListener("click", e => {
    if (ladderSvg.contains(e.target)) return;   // clicks on the ladder keep the pin
    if (pinnedStrike != null) { pinnedStrike = null; hideLadderTip(); renderStrikeLadder(); }
  });
}
function updateLadderWhen() {
  const n = (ladderHist.frames || []).length;
  const el = document.getElementById("ladder-when");
  const pos = document.getElementById("ls-pos");
  const tagEl = document.getElementById("ladder-scope-tag");
  const live = ladderFollow && !REPLAY;   // replay never shows "· live"
  const frame = currentFrame();
  if (live) {
    const p = partsOfDate(new Date());            // current ET time, green = live
    el.textContent = `${pad(p.hour)}:${pad(p.minute)}`;
  } else {
    el.textContent = frame ? `${frame.t}${ladderHist.date ? " · " + ladderHist.date : ""}` : "";
  }
  el.style.color = live ? "#7fc97f" : "#e5c07b";  // green live / stale-yellow replay
  if (tagEl) {
    const name = scopeLabel(ladderScope);
    if (ladderScope === "aggregate") {
      if (REPLAY) {
        tagEl.textContent = "agg · replay";
        tagEl.title = "aggregate intraday ladder (spot-weighted, NDF/delta)";
        tagEl.style.color = "";
      } else {
        tagEl.textContent = `agg · ${ageText(gexState.ladder_as_of)}` +
          (gexState.ladder_stale ? " [STALE]" : "");
        tagEl.title = "scope aggregate · intraday ladder (spot-weighted, NDF/delta)";
        tagEl.style.color = gexState.ladder_stale ? "#e5c07b" : "";
      }
    } else if (ladderScope === "exp:") {
      tagEl.textContent = "pick expiries";
      tagEl.title = "no expiry selected — pick dates in ⚙ → scope";
      tagEl.style.color = "#e5c07b";
    } else if (!live) {
      tagEl.textContent = `${name} · history`;
      tagEl.title = `scope ${name} · history`;
      tagEl.style.color = "#e5c07b";
    } else {
      const sl = scopeLiveLadder(ladderScope);
      if (!sl || !(sl.ladder || []).length) {
        const meta = expiryLive[ladderScope] || zeroDte || {};
        tagEl.textContent = `${name} · ${meta.reason || "unavailable"}`;
        tagEl.title = `scope ${name}`;
        tagEl.style.color = "#e5c07b";
      } else {
        let expTxt = "";
        if (ladderScope === "week") expTxt = `thru ${sl.week_through || zeroDte.week_through || "?"}`;
        else if ((sl.expiries || []).length) expTxt = sl.expiries.map(d => d.slice(5)).join("+");
        const fresh = sl.stale
          ? ` · STALE${sl.age_s != null ? " " + sl.age_s + "s" : ""}`
          : ` · ${ageText(sl.source_ts)}`;
        tagEl.textContent = `${name}${expTxt ? " " + expTxt : ""}${fresh}`;
        tagEl.title = `scope ${name} · expiries ${(sl.expiries || []).join(", ") || "—"} · ` +
          `matrix net gamma per strike (separate from the aggregate)`;
        tagEl.style.color = sl.stale ? "#e5c07b" : "#c678dd";
      }
    }
  }
  if (pos) pos.textContent = n ? `${live ? n + 1 : ladderIdx + 1}/${n + 1}${live ? " · live" : ""}`
                               : (live ? "live" : "");
}
function syncSlider() {
  const range = document.getElementById("ls-range");
  if (!range) return;
  const n = (ladderHist.frames || []).length;
  if (REPLAY) {               // replay: no "live" slot; clamp to the last frame
    range.max = String(Math.max(0, n - 1));
    range.disabled = !n;
    range.value = String(Math.min(Math.max(0, ladderIdx), Math.max(0, n - 1)));
    return;
  }
  range.max = String(n);
  range.disabled = !n;      // no history yet: don't show a misleading thumb
  range.value = String(ladderFollow ? n : Math.min(ladderIdx, n));
}
function initLadderSlider() {
  const range = document.getElementById("ls-range");
  if (!range) return;
  range.addEventListener("input", () => {
    const n = (ladderHist.frames || []).length;
    const v = +range.value;
    if (REPLAY) { ladderFollow = false; ladderIdx = Math.min(v, Math.max(0, n - 1)); }
    else if (v >= n) { ladderFollow = true; } else { ladderFollow = false; ladderIdx = v; }
    renderStrikeLadder(); updateLadderWhen(); applyReplay();
  });
  document.getElementById("ls-prev").onclick = () => stepLadder(-1);
  document.getElementById("ls-center").onclick = recenterLadder;
  document.getElementById("ls-next").onclick = () => stepLadder(1);
  document.getElementById("ls-live").onclick = () => {
    if (REPLAY) { ladderFollow = false; ladderIdx = Math.max(0, (ladderHist.frames || []).length - 1); }
    else ladderFollow = true;
    syncSlider(); renderStrikeLadder(); updateLadderWhen(); applyReplay();
  };
  // Chart replay slider + sync toggle.
  const cs = document.getElementById("cs-range");
  // rAF-throttled: one chart update per animation frame, not per drag pixel.
  // Sync stays ON, so dragging the chart also moves the ladder (bidirectional).
  if (cs) cs.addEventListener("input", scheduleChartReplay);
  const cl = document.getElementById("cs-live");
  if (cl) cl.onclick = () => { syncOn = false; chartReplayOn = false; chartReplayT = null; chartGexOverride = null;
    const r = document.getElementById("cs-range"); if (r) r.value = r.max;
    markChartReplay(); applyChartSlice(); chartLines(); document.getElementById("cs-when").textContent = "live"; };
  const sy = document.getElementById("chart-sync");
  if (sy) sy.onclick = () => {
    syncOn = !syncOn; markChartReplay();
    save(PKEY("ctxweb.chart_sync"), syncOn);
    if (syncOn) { applyReplay(); }          // adopt the ladder's current time
    else { chartReplayOn = false; chartReplayT = null; chartGexOverride = null;
      const r = document.getElementById("cs-range"); if (r) r.value = r.max;
      document.getElementById("cs-when").textContent = "live"; applyChartSlice(); chartLines(); }
  };
  const gear = document.getElementById("ls-gear");
  const panel = document.getElementById("ls-settings");
  if (gear && panel) {
    gear.onclick = e => { e.stopPropagation(); panel.classList.toggle("hidden"); };
    panel.addEventListener("click", e => e.stopPropagation());
    document.addEventListener("click", e => {
      if (!panel.classList.contains("hidden") && e.target !== gear) panel.classList.add("hidden");
    });
  }
  // Arrow keys scrub the session in the LIVE window too (replay has its own
  // handler). Skip when a control has focus so typing in a select still works.
  if (!REPLAY) {
    document.addEventListener("keydown", e => {
      const tag = ((e.target && e.target.tagName) || "").toLowerCase();
      if (tag === "input" || tag === "select" || tag === "textarea") return;
      if (e.key === "ArrowLeft") { e.preventDefault(); stepLadder(-1); }
      else if (e.key === "ArrowRight") { e.preventDefault(); stepLadder(1); }
    });
  }
  renderLadderSettings();
  initLadderHover();
}
function stepLadder(d) {
  // Drop button focus so the arrow keys keep scrubbing after a click.
  if (document.activeElement && document.activeElement.tagName === "BUTTON") {
    document.activeElement.blur();
  }
  const n = (ladderHist.frames || []).length;
  let idx = ladderFollow ? n : ladderIdx;
  idx = Math.max(0, Math.min(n, idx + d));
  if (REPLAY) { ladderFollow = false; ladderIdx = Math.max(0, Math.min(n - 1, idx)); }
  else if (idx >= n) { ladderFollow = true; } else { ladderFollow = false; ladderIdx = idx; }
  syncSlider(); renderStrikeLadder(); updateLadderWhen(); applyReplay();
}

// ── replay: drive GEX panel (+ chart when synced) from the scrubbed frame ───
// Bar timestamps are already correct epoch (server converts ET->epoch), so use
// them as the time source of truth instead of re-deriving ET offsets client-side.
function epochOfHM(hm) {
  // O(1) via the bars map; only fall back to a scan if it is missing.
  if (hm in barsHM) return barsHM[hm];
  for (const b of (lastBarsAll || [])) if (clockFromEpoch(b.time) === hm) return b.time;
  return null;
}
function frameEpoch(f) {
  if (!f) return null;
  // 0dte/week frames carry the vendor source clock; aggregate frames only HH:MM.
  const iso = f.source_ts || f.ts;
  if (iso) { const t = Date.parse(iso); if (!isNaN(t)) return Math.round(t / 1000); }
  return epochOfHM(f.t);
}
function nearestBarIndex(T) {
  const all = lastBarsAll || [];
  let bi = -1, bd = Infinity;
  for (let i = 0; i < all.length; i++) { const d = Math.abs(all[i].time - T); if (d < bd) { bd = d; bi = i; } }
  return bi;
}
function nearestFrameIndex(T) {
  if (T == null) return -1;
  const hm = clockFromEpoch(T);
  if (hm in framesHM) return framesHM[hm];      // exact minute: O(1)
  const frames = ladderHist.frames || [];
  let bi = -1, bd = Infinity;
  for (let i = 0; i < frames.length; i++) { const e = epochOfHM(frames[i].t); if (e == null) continue;
    const d = Math.abs(e - T); if (d < bd) { bd = d; bi = i; } }
  return bi;
}
function replayGexFromFrame(f, scope) {
  const pairs = (f.ladder || []).map(p => ({ strike: p[0], total: p[1] }));
  const g = {
    available: true, price: f.price ?? f.spot, net_gex: f.net_gex ?? f.net,
    flip: f.flip, ndf: f.ndf, gex_calls: f.gex_calls, gex_puts: f.gex_puts,
    call_wall_gamma: f.call_wall_gamma, put_wall_gamma: f.put_wall_gamma,
    max_gamma_strike: f.max_gamma_strike, fep: f.fep,
    net_call_premium: f.net_call_premium, net_put_premium: f.net_put_premium,
    net_premium_0dte: f.net_premium_0dte, regime: f.regime,
    stale: false, ladder_stale: false, ladder: pairs,
  };
  if (scope && scope !== "aggregate") {
    // 0dte/week frames carry only the NET gamma ladder. Only net-derived
    // metrics are meaningful: net GEX and the max-|net| strike. Call/put walls,
    // flip and FEP need call-side/put-side data the matrix does NOT have, so
    // they are left unavailable rather than faked from net (which made them
    // jump every frame — the "flicker" you saw on the call wall).
    let mg = null, gmax = -Infinity, net = 0;
    for (const b of pairs) {
      const v = b.total || 0;
      net += v;
      if (Math.abs(v) > gmax) { gmax = Math.abs(v); mg = b.strike; }
    }
    g.call_wall_gamma = null; g.put_wall_gamma = null;
    g.max_gamma_strike = mg; g.net_gex = net / 1e9;
    g.scope_caveat = `${scope} matrix = NET gamma by strike only; `
      + "call/put walls, flip and FEP need the aggregate scope";
  }
  return g;
}
function compactRead(g, scope) {
  const L = [];
  if (g.net_gex != null && isFinite(g.net_gex)) {
    const tag = scope === "aggregate" ? "AGGREGATE" : `${scopeLabel(scope)} NET`.toUpperCase();
    L.push(`${tag}     ${g.net_gex >= 0 ? "+" : ""}${g.net_gex.toFixed(2)}bn (net gamma, this scope); separate from other scopes`);
  }
  if (g.scope_caveat) L.push(`SCOPE       ${g.scope_caveat}`);
  const price = g.price, lad = g.ladder || [];
  if (price != null && lad.length) {
    for (const [above, label] of [[true, "POS ABOVE"], [false, "POS BELOW"]]) {
      const rows = lad.filter(b => b.total >= 1e9 && (above ? b.strike > price : b.strike < price));
      if (rows.length) {
        const b = rows.reduce((a, x) => Math.abs(x.strike - price) < Math.abs(a.strike - price) ? x : a);
        L.push(`${label.padEnd(12)}${b.strike.toFixed(2)} ${(b.total / 1e6 >= 0 ? "+" : "") + Math.round(b.total / 1e6).toLocaleString("en-US")}M (${(b.strike - price >= 0 ? "+" : "") + (b.strike - price).toFixed(2)} pts) — potential obstacle, not guaranteed`);
      } else L.push(`${label.padEnd(12)}No >=1bn in supplied ladder; not proof of open space`);
    }
  }
  return L;
}
// Called after any ladder scrub/step/live change.
function applyReplay() {
  const f = currentFrame();
  const replay = !!f && !isLiveFrame();   // replay: any frame is a replayed frame
  // Replay the GEX panel in EVERY scope (aggregate frames carry the vendor
  // scalars; 0dte/week frames derive levels from their net-gamma ladder).
  if (replay) {
    let g = replayGexFromFrame(f, ladderScope);
    if (ladderScope !== "aggregate") {
      // 0DTE/week: the panel's call/put premiums are the 0DTE per-side flows,
      // which live on the AGGREGATE frame (the matrix carries no premiums).
      const af = aggFrameAt(f.t);
      if (af) g = { ...g, net_call_premium: af.net_call_premium_0dte,
                        net_put_premium: af.net_put_premium_0dte,
                        net_premium_0dte: af.net_premium_0dte };
    }
    renderGexPanel(g, { replay: true, t: f.t, scope: ladderScope,
                        readLines: compactRead(g, ladderScope).concat(dexLines()) });
    gexWasReplay = true;
  } else if (gexWasReplay && lastState) {
    // Return to the live panel once, when leaving replay (pollState renders it
    // every tick anyway, so don't re-render on every poll).
    renderGex(lastState);
    gexWasReplay = false;
  }
  if (syncOn) {
    const T = replay ? frameEpoch(f) : null;
    chartReplayT = T;
    chartReplayOn = T != null;
    chartGexOverride = replay ? replayGexFromFrame(f, ladderScope) : null;
    const cs = document.getElementById("cs-range");
    if (cs) cs.value = T != null ? String(Math.max(0, nearestBarIndex(T))) : cs.max;
    document.getElementById("cs-when").textContent = T != null ? clockFromEpoch(T) : "live";
    markChartReplay(); applyChartSlice(); chartLines();
  }
  updateChainATM();          // the chain's ATM highlight follows the scrubbed spot
  if (!REPLAY) drawFlow2();  // keep the FLOW cursor synced with ladder scrub
}
let chartRaf = null;
function scheduleChartReplay() {
  if (chartRaf) return;
  chartRaf = requestAnimationFrame(() => { chartRaf = null; applyChartReplay(); });
}
// Chart's own replay slider (independent of the ladder unless synced).
function applyChartReplay() {
  const range = document.getElementById("cs-range");
  const n = +range.max;
  const v = +range.value;
  chartReplayOn = v < n;
  if (!chartReplayOn) { chartReplayT = null; chartGexOverride = null; }
  else {
    const all = (lastBarsAll || []);
    const bar = all[Math.min(v, all.length - 1)];
    chartReplayT = bar ? bar.time : null;
    chartGexOverride = frameAtEpoch(chartReplayT);
  }
  markChartReplay(); applyChartSlice(); chartLines();
  document.getElementById("cs-when").textContent = chartReplayOn && chartReplayT != null
    ? clockFromEpoch(chartReplayT) : "live";
  // Bidirectional sync: dragging the CHART also moves the ladder + GEX panel.
  if (syncOn) {
    if (!chartReplayOn) { ladderFollow = !REPLAY; }   // replay has no "live" slot
    else {
      const fi = nearestFrameIndex(chartReplayT);
      if (fi >= 0) { ladderFollow = false; ladderIdx = fi; }
    }
    syncSlider(); renderStrikeLadder(); updateLadderWhen();
    const f = currentFrame();
    if (!ladderFollow && f) {
      const g = replayGexFromFrame(f, ladderScope);
      renderGexPanel(g, { replay: true, t: f.t, scope: ladderScope,
                          readLines: compactRead(g, ladderScope).concat(dexLines()) });
      gexWasReplay = true;
    } else if (gexWasReplay && lastState) {
      renderGex(lastState);
      gexWasReplay = false;
    }
  }
}
function frameAtEpoch(T) {
  if (T == null) return null;
  const i = nearestFrameIndex(T);
  const frames = ladderHist.frames || [];
  return i >= 0 ? replayGexFromFrame(frames[i], ladderScope) : null;
}
function clockFromEpoch(T) { const p = partsOfDate(new Date(T * 1000)); return `${pad(p.hour)}:${pad(p.minute)}`; }
function markChartReplay() {
  const b = document.getElementById("cs-live");
  if (b) b.classList.toggle("active", !chartReplayOn);
  const s = document.getElementById("chart-sync");
  if (s) s.classList.toggle("active", syncOn);
}

// ── panels ────────────────────────────────────────────────────────────────
const sigs = {};
function rebuild(id, sig, html) {
  if (sigs[id] === sig) return;
  sigs[id] = sig;
  document.getElementById(id).innerHTML = html;
}

function renderMacro(state) {
  const labels = { ES: "ES", NQ: "NQ", VIX: "VIX", TNX: "10Y", "2Y": "2Y", "30Y": "30Y" };
  const cells = Object.entries(labels).filter(([k]) => state.macro[k] != null).map(([k, label]) => {
    const v = state.macro[k];
    return `<div class="macro-cell"><span class="k">${label}</span><span class="v ${signCls(v)}">${fmtPct(v)}</span></div>`;
  }).join("");
  rebuild("macro", JSON.stringify(state.macro), cells || '<span class="dim">collecting…</span>');
  const flow = state.flow || {};
  const row = (tag, cls, rows) => `<div><span class="${cls}">${tag}</span> ` +
    ((rows || []).map(([n, v]) => `${esc(n)} <span class="${signCls(v)}">${fmtPct(v)}</span>`).join(" &nbsp; ") || "—") + "</div>";
  rebuild("flow", JSON.stringify(flow), row("IN ", "tag-in", flow.in) + row("OUT", "tag-out", flow.out));
  rebuild("rotation", JSON.stringify(state.rotation), esc((state.rotation || {}).note || ""));
}

// ── weekly calendar + per-event mechanism read ───────────────────────────
const calTip = document.getElementById("cal-tip");
let calPinned = false, calPinnedBtn = null;
let calWeekOffset = 0;   // shift in MARKET days: 0 = window starts today (or Monday on a weekend)
// Five market days (Mon–Fri) starting at today, shifted by `off` market days.
function calWeekDays(off) {
  const t = todayET();
  const isWeekend = d => { const w = new Date(d).getUTCDay(); return w === 0 || w === 6; };
  let cur = Date.UTC(t.year, t.month - 1, t.day);
  while (isWeekend(cur)) cur += 86400000;                  // weekend -> next Monday
  const step = off >= 0 ? 86400000 : -86400000;
  let left = Math.abs(off);
  while (left > 0) {
    cur += step;
    if (!isWeekend(cur)) left -= 1;
  }
  const out = [];
  let d = cur;
  while (out.length < 5) {
    if (!isWeekend(d)) out.push(new Date(d).toISOString().slice(0, 10));
    d += 86400000;
  }
  return out;
}
function calDayLabel(dateIso) {
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(dateIso || ""));
  if (!m) return { label: dateIso || "?", today: false };
  const [, y, mo, d] = m.map(Number);
  const wd = new Intl.DateTimeFormat("en-US", { timeZone: "UTC", weekday: "short" })
    .format(new Date(Date.UTC(y, mo - 1, d)));
  const t = todayET();
  return { label: `${wd} ${pad(mo)}-${pad(d)}`,
           today: (y === t.year && mo === t.month && d === t.day) };
}
function calTipHTML(ev) {
  const imp = (ev.impact || "").toLowerCase();
  const when = `${eventWhen(ev.date, (ev.time || "").replace(" ET", ""))} ET`;
  const parts = [`<span class="tt">${esc(ev.name || "")}</span>`,
    `<div><span class="k">when</span> ${esc(when)} · <span class="k">impact</span> ${esc(imp.toUpperCase())}</div>`];
  const np = [];
  if (ev.forecast) np.push(`forecast ${esc(ev.forecast)}`);
  if (ev.previous) np.push(`prev ${esc(ev.previous)}`);
  if (ev.actual) np.push(`actual ${esc(ev.actual)}`);
  if (np.length) parts.push(`<div><span class="k">numbers</span> ${np.join(" · ")}</div>`);
  const n = ev.note || {};
  if (n.affects) parts.push(`<div class="row"><span class="k">affects</span> ${esc(n.affects)}</div>`);
  if (n.watch) parts.push(`<div class="row"><span class="k">watch</span> ${esc(n.watch)}</div>`);
  parts.push(`<div class="row mech">${esc(n.mechanism || "No mechanism note for this release — it is not in the curated list. Treat it as scheduled event risk, not a trade signal.")}</div>`);
  parts.push('<div class="row dim" style="font-size:10px">mechanism, not a direction or a trade signal</div>');
  return parts.join("");
}
function showCalTip(btn, ev) {
  calTip.innerHTML = calTipHTML(ev);
  calTip.classList.remove("hidden");
  const r = btn.getBoundingClientRect();
  const tr = calTip.getBoundingClientRect();
  const left = Math.min(r.left, window.innerWidth - tr.width - 8);
  let top = r.bottom + 6;
  if (top + tr.height > window.innerHeight - 8) top = Math.max(8, r.top - tr.height - 6);
  calTip.style.left = `${Math.max(8, left)}px`;
  calTip.style.top = `${top}px`;
}
function hideCalTip() { calTip.classList.add("hidden"); }
for (const [id, d] of [["cal-prev", -1], ["cal-next", 1]]) {   // one MARKET day per click
  const b = document.getElementById(id);
  if (b) b.onclick = () => { calWeekOffset += d; if (lastState) renderCalendar(lastState); };
}
const calNow = document.getElementById("cal-now");
if (calNow) calNow.onclick = () => { calWeekOffset = 0; if (lastState) renderCalendar(lastState); };
// Collapse the calendar to its title line (persisted per ticker).
const calCollapseBtn = document.getElementById("cal-collapse");
let calCollapsed = store(PKEY("ctxweb.cal_collapsed"), false);
function applyCalCollapsed() {
  const col = document.querySelector(".top-cal");
  const body = document.getElementById("calendar");
  if (col) col.classList.toggle("cal-collapsed", !!calCollapsed);
  if (body) body.classList.toggle("hidden", !!calCollapsed);
  if (calCollapseBtn) calCollapseBtn.textContent = calCollapsed ? "▸" : "▾";
}
if (calCollapseBtn) calCollapseBtn.onclick = () => {
  calCollapsed = !calCollapsed;
  save(PKEY("ctxweb.cal_collapsed"), calCollapsed);
  applyCalCollapsed();
};
applyCalCollapsed();
document.addEventListener("click", () => {
  calPinned = false; calPinnedBtn = null; hideCalTip();
  document.querySelectorAll(".cal-ev.pinned").forEach(b => b.classList.remove("pinned"));
});
// LEVEL ALERTS: the level scanner's live setups and recent events.
// A read-only view of `scanner` (:8765), mirrored into the dashboard every 5 s.
function alrTime(ts) {
  if (ts == null || ts === "") return "—";
  const p = partsOfDate(new Date(ts));
  return `${pad(p.hour)}:${pad(p.minute)}`;
}
function renderAlerts(s) {
  if (REPLAY) return;
  const box = document.getElementById("alerts-body");
  if (!box) return;
  // In a section/detached iframe every pane is a single ticker, so default the
  // scope to it — "all" repeated the same list in all three sections.
  const scope = store(PKEY("ctxweb.alerts_scope"), DETACHED ? "symbol" : "all");
  const sym = String(s.symbol || "").toUpperCase();
  const btn = document.getElementById("alerts-scope");
  if (btn) {
    btn.textContent = scope === "all" ? "all" : sym;
    if (!btn.dataset.wired) {
      btn.dataset.wired = "1";
      btn.onclick = () => {
        save(PKEY("ctxweb.alerts_scope"), scope === "all" ? "symbol" : "all");
        renderAlerts(lastState || s);
      };
    }
  }
  const sc = s.scanner || {};
  const note = document.getElementById("alerts-status");
  if (!sc.ok) {
    if (note) note.textContent = "scanner offline";
    box.innerHTML = `<div class="dim alr-empty">no scanner running · start it in a terminal with ` +
      `<b>scanner</b> and this panel fills in on its own</div>`;
    return;
  }
  const keep = t => scope === "all" || String(t || "").toUpperCase() === sym;
  const stale = (sc.status && sc.status.symbols) || {};
  const order = { BREAK_RETEST_REJECT: 0, BREAK_RETEST_HOLD: 0, RETESTED: 1, BROKEN: 2, APPROACHING: 3 };
  const setups = ((sc.alerts && sc.alerts.setups) || []).filter(x => keep(x.ticker))
    .sort((a, b) => (order[a.setup_state] ?? 9) - (order[b.setup_state] ?? 9));
  const events = (sc.events || []).filter(e => keep(e.ticker)).slice(-14).reverse();
  if (note) {
    const live = sc.alerts && sc.alerts.in_session ? "live" : "outside RTH";
    note.textContent = `${live} · ${setups.length} active`;
  }
  const rowHtml = x => {
    const hot = x.setup_state === "BREAK_RETEST_REJECT" || x.setup_state === "BREAK_RETEST_HOLD";
    const dir = x.direction === "PUT" ? "down" : x.direction === "CALL" ? "up" : "dim";
    const tag = stale[x.ticker] && stale[x.ticker].stale ? ` <span class="warn">stale</span>` : "";
    const conv = x.conviction_tag === "CONFIRMED" ? "up"
      : x.conviction_tag === "LOW_CONVICTION_DIVERGENCE" ? "down" : "dim";
    return `<div class="alr-row${hot ? " alr-hot" : ""}">` +
      `<span class="alr-tk">${esc(x.ticker)}${tag}</span>` +
      `<span>${num(x.trigger_level, 2)}</span>` +
      `<span class="alr-st ${dir}">${esc(x.setup_state)}${x.direction ? " " + esc(x.direction) : ""}</span>` +
      `<span>${num(x.spot, 2)}</span>` +
      `<span class="dim">→ ${num(x.next_target_level, 2)}</span>` +
      `<span class="dim">✕ ${num(x.invalidation_level, 2)}</span>` +
      `<span class="${conv}">${esc(x.conviction_tag || "")}</span></div>`;
  };
  const evHtml = e => {
    const k = e.kind;
    const cls = (k === "BREAK_RETEST_REJECT" || k === "BREAK_RETEST_HOLD") ? "alr-hot"
      : (k === "INVALIDATED" || k === "EXPIRED") ? "dim" : "";
    return `<div class="alr-ev ${cls}"><span class="dim">${alrTime(e.timestamp)}</span> ` +
      `<span class="alr-tk">${esc(e.ticker)}</span> ${esc(k)} ` +
      `<span class="dim">${num(e.trigger_level, 2)} · spot ${num(e.spot, 2)}</span></div>`;
  };
  const head = `<div class="alr-head"><span>TICKER</span><span>LEVEL</span><span>STATE</span>` +
    `<span>SPOT</span><span>TARGET</span><span>INVAL</span><span>CONVICTION</span></div>`;
  box.innerHTML =
    (setups.length
      ? head + setups.map(rowHtml).join("")
      : `<div class="dim alr-empty">no active setups${scope === "all" ? "" : " for " + esc(sym)}</div>`) +
    `<div class="alr-sep dim small">recent</div>` +
    (events.map(evHtml).join("") || `<div class="dim small">no events yet</div>`) +
    `<div class="dim small alr-foot">UNVALIDATED monitor, not signals · ` +
    `NDF_UNAVAILABLE means no feed, not zero</div>`;
}
// SYMBOL LEVELS: the `scanner` read for THIS window's symbol only — whether
// price is approaching, retesting or has fired at a level, plus the nearest
// levels and their distance. Distinct from LEVEL ALERTS (all tickers, events).
function renderSymbolState(s) {
  if (REPLAY) return;
  const box = document.getElementById("symstate-body");
  if (!box) return;
  const sym = String(s.symbol || "").toUpperCase();
  const symEl = document.getElementById("symstate-sym");
  if (symEl) symEl.textContent = sym;
  const note = document.getElementById("symstate-status");
  const sc = s.scanner || {};
  if (!sc.ok) {
    if (note) note.textContent = "scanner offline";
    box.innerHTML = `<div class="dim alr-empty">no scanner running · start it in a terminal with ` +
      `<b>scanner</b> — this panel then shows ${esc(sym)}'s levels and whether price is ` +
      `approaching or retesting them</div>`;
    return;
  }
  const st = ((sc.status && sc.status.symbols) || {})[sym] || {};
  const setups = ((sc.alerts && sc.alerts.setups) || [])
    .filter(x => String(x.ticker || "").toUpperCase() === sym);
  const levels = sc.levels || [];
  if (note) note.textContent = (sc.alerts && sc.alerts.in_session ? "live" : "outside RTH");
  const spot = st.spot != null ? st.spot : (setups.length ? setups[0].spot : null);
  const dist = lv => (spot == null || lv == null) ? "—"
    : `${lv - spot >= 0 ? "+" : ""}${(lv - spot).toFixed(2)} (${((lv - spot) / spot * 100).toFixed(2)}%)`;
  const mm = v => v == null ? "—" : `${v >= 0 ? "+" : ""}${(v / 1e6).toFixed(0)}M`;
  const cls = v => v == null ? "dim" : (v >= 0 ? "up" : "down");
  const head = `<div class="sym-head"><b>${esc(sym)}</b>` +
    `<span>spot ${num(spot, 2)}</span>` +
    `<span class="${cls(st.ndf_5m)}">NDF 5m ${mm(st.ndf_5m)}</span>` +
    `<span class="${cls(st.ndf_15m)}">15m ${mm(st.ndf_15m)}</span>` +
    (st.stale ? `<span class="warn">stale</span>` : "") + `</div>`;
  const rows = setups.map(x => {
    const hot = x.setup_state === "BREAK_RETEST_REJECT" || x.setup_state === "BREAK_RETEST_HOLD";
    const dir = x.direction === "PUT" ? "down" : x.direction === "CALL" ? "up" : "dim";
    return `<div class="sym-row${hot ? " alr-hot" : ""}">` +
      `<span class="alr-tk">${esc(x.level_name || x.ticker)}</span>` +
      `<span class="sym-st ${dir}">${esc(x.setup_state)}${x.direction ? " " + esc(x.direction) : ""}</span>` +
      `<span>${num(x.trigger_level, 2)}</span>` +
      `<span class="sym-meta">vs spot ${dist(x.trigger_level)} · target ${num(x.next_target_level, 2)}` +
      ` · inval ${num(x.invalidation_level, 2)}` +
      `${x.retests ? " · " + x.retests + " retests" : ""} · ${esc(x.conviction_tag || "")}</span></div>`;
  }).join("");
  // Nearest levels even with no active setup: an APPROACHING read needs the grid.
  const near = levels.filter(l => l.price != null)
    .map(l => ({ ...l, d: spot == null ? null : Math.abs(l.price - spot) }))
    .sort((a, b) => (a.d ?? 1e9) - (b.d ?? 1e9)).slice(0, 6);
  const lvRows = near.map(l => {
    const pct = (spot && l.d != null) ? (l.d / spot * 100) : null;
    const appr = pct != null && pct <= 0.2;
    return `<div class="sym-row${appr ? " alr-hot" : ""}">` +
      `<span class="alr-tk">${esc(l.kind || "level")}</span>` +
      `<span>${num(l.price, 2)}</span>` +
      `<span class="dim">${appr ? "APPROACHING" : ""}</span>` +
      `<span class="sym-meta">${esc(l.name || "")} · ${dist(l.price)}</span></div>`;
  }).join("");
  box.innerHTML = head +
    (rows || `<div class="dim small" style="padding:3px 2px">no active setup on ${esc(sym)}</div>`) +
    `<div class="alr-sep dim small">nearest levels</div>` +
    (lvRows || `<div class="dim small">no levels yet for ${esc(sym)}</div>`) +
    `<div class="dim small alr-foot">UNVALIDATED monitor, not signals · ` +
    `APPROACHING = within 0.20% of a level</div>`;
}
function renderCalendar(state) {
  const events = (state.calendar_week && state.calendar_week.length ? state.calendar_week : (state.calendar || []));
  const note = document.getElementById("cal-note");
  note.textContent = state.calendar_week_age_s != null
    ? `updated ${Math.round(state.calendar_week_age_s / 60)}m ago` : "";
  const byDay = new Map();
  for (const e of events) {
    const d = e.date || "?";
    if (!byDay.has(d)) byDay.set(d, []);
    byDay.get(d).push(e);
  }
  // Always a full Mon–Fri row (empty days stay visible) instead of only the
  // days that happen to have events, which left the strip looking half empty.
  const days = calWeekDays(calWeekOffset);
  const wkNote = document.getElementById("cal-week");
  if (wkNote) wkNote.textContent = `${days[0].slice(5)} → ${days[4].slice(5)}`;
  const inFeed = days.some(d => byDay.has(d));
  if (!inFeed) note.textContent = "no vendor calendar data for these days (feed covers the current week only)";
  const html = days.map(d => {
    const { label, today } = calDayLabel(d);
    // Empty weekdays are shown on purpose; they have no entry in byDay.
    const evs = (byDay.get(d) || []).slice().sort((a, b) => String(a.time).localeCompare(String(b.time)));
    // One colour-coded square per event; click (or hover) for the detail card.
    const chips = evs.map(e => {
      const imp = (e.impact || "low").toLowerCase();
      const hhmm = (e.time || "").replace(" ET", "").slice(0, 5);
      const tick = e.actual ? "●" : e.forecast ? "○" : "";
      return `<button class="cal-ev ${imp}" data-day="${esc(d)}" data-name="${esc(e.name)}" ` +
        `title="${esc(hhmm + " " + e.name)}">${esc(hhmm)}${tick}</button>`;
    }).join("") || '<div class="dim small" style="padding:2px 3px">—</div>';
    return `<div class="cal-col"><div class="cal-col-head${today ? " today" : ""}">${label}</div>` +
      `<div class="cal-chips">${chips}</div></div>`;
  }).join("");
  rebuild("calendar", JSON.stringify(events) + days.join(), html || '<div class="dim">no USD events this week</div>');
  if (calPinnedBtn && !calPinnedBtn.isConnected) { calPinned = false; calPinnedBtn = null; hideCalTip(); }
  document.querySelectorAll(".cal-ev").forEach(btn => {
    const ev = events.find(e => e.date === btn.dataset.day && e.name === btn.dataset.name);
    if (!ev) return;
    btn.onmouseenter = () => showCalTip(btn, ev);
    btn.onmouseleave = () => { if (!calPinned) hideCalTip(); };
    btn.onclick = e => {
      e.stopPropagation();
      document.querySelectorAll(".cal-ev.pinned").forEach(b => b.classList.remove("pinned"));
      if (calPinned && calPinnedBtn === btn) { calPinned = false; calPinnedBtn = null; hideCalTip(); return; }
      calPinned = true; calPinnedBtn = btn; btn.classList.add("pinned"); showCalTip(btn, ev);
    };
  });
}

function renderHeadlines(state) {
  const cov = state.news_status || {};
  const failed = Object.keys(cov.failed_sources || {});
  const collected = (state.source_fetched_at || {}).headlines;
  const covEl = document.getElementById("hl-coverage");
  covEl.textContent = `collected ${collected ? clockET(collected) : "not yet"}` + (failed.length ? ` · failed: ${failed.join(", ")}` : "");
  covEl.classList.toggle("warn", failed.length > 0);
  const html = (state.headlines || []).map(h => {
    const impact = (h.impact || "").toUpperCase();
    const affects = (h.affects || []).join("/");
    const age = typeof h.age_minutes === "number" ? ` · ${h.age_minutes.toFixed(0)}m` : "";
    const meta = `${h.new_to_feed ? '<span class="hl-new">NEW</span> ' : ""}` +
      `${esc(headlineWhen(h.published))} ET · ${esc((h.source || "").slice(0, 14))}` +
      (impact ? ` · ${esc(impact)}→${esc(affects)}` : "") + age;
    return `<div class="hl-block"><div class="hl-meta${impact === "HIGH" ? " high" : ""}">${meta}</div>` +
      `<div class="hl-title">${esc(h.title || "")}</div>` +
      (h.why ? `<div class="hl-why">↳ ${esc(h.why)}</div>` : "") + "</div>";
  }).join("");
  rebuild("headlines", JSON.stringify(state.headlines) + collected, html || '<div class="dim" style="padding:6px">collecting headlines…</div>');
}

// ── watchlist ─────────────────────────────────────────────────────────────
function fmtAge(min) {
  if (min == null || !isFinite(min)) return "";
  return min < 60 ? `${Math.max(0, Math.round(min))}m` : `${(min / 60).toFixed(1)}h`;
}
function renderWatchlist(state) {
  const rows = state.watchlist || [];
  const note = document.getElementById("watch-note");
  const sess = rows[0] && rows[0].session ? ` · session ${rows[0].session}` : "";
  note.textContent = (state.watchlist_age_s != null
    ? `updated ${Math.round(state.watchlist_age_s)}s ago` : "") + sess;
  if (!rows.length) {
    rebuild("watchlist", "empty", '<div class="dim small" style="padding:4px">collecting quotes + company headlines…</div>');
    return;
  }
  const html = rows.slice(0, 12).map(w => {
    const chg = w.chg_pct;
    const heads = w.headlines || [];
    const h = heads[0];
    const fresh = !!(h && h.age_minutes != null && h.age_minutes <= 15);
    const mv = w.move_since, atr = w.atr_5m || 0;
    const mvTxt = mv
      ? `${mv.points >= 0 ? "+" : ""}${mv.points.toFixed(2)} pts ` +
        `(${atr ? (Math.abs(mv.points) / atr).toFixed(1) + "×ATR" : "—"}) since ${mv.from}`
      : "";
    const headTxt = h
      ? `<span class="wl-age">${fmtAge(h.age_minutes)}</span>${esc(h.title)} ` +
        `<span class="dim">${esc((h.source || "").slice(0, 18))}</span>`
      : '<span class="dim">no company-specific headline today</span>';
    const title = h ? `${h.title}\n${(h.source || "")} · ${headlineWhen(h.published)} ET\n${h.url || ""}` : "";
    return `<div class="wl-row${fresh ? " fresh" : ""}" title="${esc(title)}">` +
      `<span class="wl-sym">${esc(w.symbol)}</span>` +
      `<span class="wl-chg ${chg == null ? "" : signCls(chg)}">${chg == null ? "—" : (chg >= 0 ? "+" : "") + chg.toFixed(2) + "%"}</span>` +
      `<span class="wl-move">${esc(mvTxt)}</span>` +
      `<span class="wl-head${fresh ? " mover" : ""}">${headTxt}</span></div>`;
  }).join("");
  rebuild("watchlist", JSON.stringify(rows.slice(0, 12)), html);
}

// ── READ with history navigation ─────────────────────────────────────────
let readSel = null, readDay = null, readNote = "";
let readHistoryCache = [], readHistoryLoaded = false;
let readHistorySignal = null, readHistoryBusy = false;
const hourSel = document.getElementById("read-hour"), minSel = document.getElementById("read-min");
for (let h = 0; h < 24; h++) hourSel.add(new Option(pad(h), h));
for (let m = 0; m < 60; m++) minSel.add(new Option(pad(m), m));
hourSel.value = 9; minSel.value = 30;
function refreshReadHistory(state) {
  // /api/read_history is large (all past READs); fetch it once and again only
  // when the latest captured_at changes, instead of every 2 s in /api/state.
  const cap = (state && state.read && state.read.captured_at) || "";
  if (readHistoryLoaded && cap === readHistorySignal) return;
  if (readHistoryBusy) return;
  readHistoryBusy = true;
  const requestCap = cap;
  fetch("/api/read_history").then(r => r.ok ? r.json() : null).then(d => {
    if (d && Array.isArray(d.history)) {
      readHistoryCache = d.history;
      readHistoryLoaded = true;
      readHistorySignal = requestCap;
      if (lastState) renderRead(lastState);
    }
  }).catch(() => {}).finally(() => { readHistoryBusy = false; });
}
function readDays(history) {
  const days = new Set();
  for (const e of history) { const p = etParts(e.captured_at); if (p) days.add(`${p.year}-${pad(p.month)}-${pad(p.day)}`); }
  return [...days].sort();
}
function renderRead(state) {
  const history = readHistoryCache;
  const days = readDays(history);
  if (!days.length) readDay = null; else if (!days.includes(readDay)) readDay = days[days.length - 1];
  document.getElementById("read-day").textContent = readDay || "—";
  const posEl = document.getElementById("read-pos"), textEl = document.getElementById("read-text");
  const countEl = document.getElementById("read-count");
  if (!history.length) {
    textEl.textContent = state.read && state.read.text ? state.read.text : "(collecting market/news context for AI…)";
    posEl.textContent = ""; if (countEl) countEl.textContent = ""; return;
  }
  let idx = history.length - 1;
  if (readSel !== null) { const i = history.findIndex(e => e.captured_at === readSel); if (i >= 0) idx = i; else readSel = null; }
  const entry = history[idx];
  const following = readSel === null && idx === history.length - 1;
  let status = "";
  if (!following) status = "viewing history (not current)";
  else if (state.ai_error) status = "AI unavailable; previous read retained";
  else if (state.ai_pending) status = "updates pending";
  // Title: just the capture time — green when following live, stale-yellow when not.
  posEl.textContent = readWhen(entry.captured_at);
  posEl.style.color = following ? "#7fc97f" : "#e5c07b";
  // Bottom-right: the frame count + any status note.
  if (countEl) {
    countEl.textContent = `${idx + 1}/${history.length}`
      + (status ? ` · ${status}` : "") + readNote;
    countEl.style.color = (status || readNote) ? "#e5c07b" : "";
  }
  const sig = entry.captured_at + "|" + (entry.text || "");
  if (sigs["read-text"] !== sig) { sigs["read-text"] = sig; textEl.textContent = entry.text || ""; }
}
function stepRead(d) {
  const history = readHistoryCache;
  if (!history.length) return;
  let idx = history.length - 1;
  if (readSel !== null) { const i = history.findIndex(e => e.captured_at === readSel); if (i >= 0) idx = i; }
  idx = Math.max(0, Math.min(history.length - 1, idx + d));
  readNote = ""; readSel = idx === history.length - 1 ? null : history[idx].captured_at;
  if (lastState) renderRead(lastState);
}
function jumpReadTime() {
  const history = readHistoryCache;
  if (!history.length || !readDay) return;
  const target = (+hourSel.value) * 60 + (+minSel.value);
  const onDay = [];
  for (const e of history) {
    const p = etParts(e.captured_at);
    if (p && `${p.year}-${pad(p.month)}-${pad(p.day)}` === readDay) onDay.push([e, p]);
  }
  if (!onDay.length) return;
  let chosen = null;
  for (const [e, p] of onDay) if (p.hour * 60 + p.minute <= target) chosen = e;
  readNote = "";
  if (!chosen) {
    chosen = onDay[0][0]; const f = onDay[0][1];
    readNote = ` · no read before ${pad(+hourSel.value)}:${pad(+minSel.value)}; first is ${pad(f.hour)}:${pad(f.minute)}:${pad(f.second)}`;
  }
  const latest = history[history.length - 1];
  readSel = (chosen.captured_at === latest.captured_at && !readNote) ? null : chosen.captured_at;
  if (lastState) renderRead(lastState);
}
function stepDay(d) {
  const days = readDays(readHistoryCache);
  if (!days.length) return;
  if (!days.includes(readDay)) readDay = days[days.length - 1];
  readDay = days[Math.max(0, Math.min(days.length - 1, days.indexOf(readDay) + d))];
  jumpReadTime();
}
// Guarded: the replay page (?replay=1) has no READ panel, and an unguarded
// `getElementById(...).onclick` would throw at load and abort the whole script.
const _on = (id, fn) => { const el = document.getElementById(id); if (el) el.onclick = fn; };
_on("read-prev", () => stepRead(-1));
_on("read-next", () => stepRead(1));
_on("read-live", () => { readSel = null; readNote = ""; if (lastState) renderRead(lastState); });
_on("day-prev", () => stepDay(-1));
_on("day-next", () => stepDay(1));
_on("read-go", jumpReadTime);

function renderMoves(state) {
  if (!state.prices_ready) {
    const err = (state.source_errors || {}).prices;
    rebuild("moves", "waiting" + (err || ""), `<div class="${err ? "warn" : "dim"}" style="padding:6px">${esc(err || "collecting today's bars for move detection…")}</div>`);
    return;
  }
  const moves = state.moves || [];
  if (!moves.length) { rebuild("moves", "none", '<div class="dim" style="padding:6px">No sharp move today (≥0.5× 5m ATR over 15 min, RTH).</div>'); return; }
  const html = moves.slice(0, 4).map(m => {
    const cls = m.direction === "down" ? "down" : "up";
    const head = `${esc(m.symbol || "")} ${esc(headlineWhen(m.start))}→${esc(headlineWhen(m.end))} ET ` +
      `${(m.points >= 0 ? "+" : "") + (m.points || 0).toFixed(2)} pts (${(m.atr_multiple || 0).toFixed(1)}×ATR) · low ${(m.low || 0).toFixed(2)} · high ${(m.high || 0).toFixed(2)}`;
    const near = m.headlines || [];
    const lines = near.slice(0, 3).map(h => `<div class="move-hl"><span class="meta">${esc(headlineWhen(h.published))} (${(h.offset_min >= 0 ? "+" : "") + (h.offset_min || 0).toFixed(0)}m vs start) · ${esc((h.source || "").slice(0, 14))}</span> ${esc(h.title || "")}</div>`).join("");
    return `<div class="move-block"><div class="move-head ${cls}">${head}</div>` + (lines || '<div class="move-none">no headline in ±15 min — may be flow/positioning, not news</div>') + "</div>";
  }).join("");
  rebuild("moves", JSON.stringify(moves), html);
}

// ── per-panel text size (A− / A+) ─────────────────────────────────────────
const FS_KEY = "ctxweb.fontsize.v1";
const FS_MIN = 9, FS_MAX = 22, FS_DEFAULT = 12;
// Denser panels start larger; A−/A+ step from the panel's own default.
const FS_PANEL_DEFAULT = { "gex-panel": 14, "ladder-panel": 14 };
const fontSizes = store(FS_KEY, {});
function applyFontSizes() {
  document.querySelectorAll(".panel").forEach(p => {
    if (!p.id) return;
    const fs = fontSizes[p.id];
    if (fs) p.style.setProperty("--fs", fs + "px");
    else p.style.removeProperty("--fs");
  });
  const cfs = fontSizes["chart-panel"];
  chart.applyOptions({ layout: { fontSize: cfs ? Math.max(8, cfs - 1) : 11 } });
}
function initFontControls() {
  document.querySelectorAll(".panel").forEach(panel => {
    if (!panel.id) return;
    const title = panel.querySelector(".panel-title");
    if (!title || title.querySelector(".fs-ctrl")) return;
    const group = document.createElement("span");
    group.className = "fs-ctrl";
    group.innerHTML = '<button class="fs-btn" data-d="-1" title="smaller text">A−</button>' +
                      '<button class="fs-btn" data-d="1" title="larger text">A+</button>';
    title.appendChild(group);
    group.querySelectorAll(".fs-btn").forEach(btn => {
      btn.onclick = () => {
        const cur = fontSizes[panel.id] || FS_PANEL_DEFAULT[panel.id] || FS_DEFAULT;
        fontSizes[panel.id] = Math.max(FS_MIN, Math.min(FS_MAX, cur + (+btn.dataset.d)));
        save(FS_KEY, fontSizes);
        applyFontSizes();
        drawChartLabels(lastChartLevels);
      };
    });
  });
}

// ── MCP chat (persisted per ET day) ───────────────────────────────────────
// The browser only sends text; the server holds the MCP + model keys, runs the
// tool loop, and stores each turn so past trading days can be reopened.
let chatToday = todayIso();
let chatDay = chatToday;
let chatDaysList = [chatToday];
let chatViewed = [];           // messages of the currently viewed day
let chatBusy = false;
const chatLogEl = document.getElementById("chat-log");
function chatAppend(cls, text, tools) {
  if (!chatLogEl) return;
  const div = document.createElement("div");
  div.className = `msg ${cls}`;
  div.textContent = text;
  chatLogEl.appendChild(div);
  if (tools && tools.length) {
    const t = document.createElement("div");
    t.className = "tools";
    t.textContent = `used: ${[...new Set(tools)].join(", ")}`;
    chatLogEl.appendChild(t);
  }
  chatLogEl.scrollTop = chatLogEl.scrollHeight;
}
function renderChat(messages) {
  chatViewed = messages || [];
  if (!chatLogEl) return;
  chatLogEl.innerHTML = "";
  for (const m of chatViewed) {
    chatAppend(m.role === "user" ? "user" : "assistant", m.content || "", m.tools);
  }
}
function updateChatHeader(isToday) {
  if (isToday === undefined) isToday = true;   // never lock the box on a bad load
  const dayEl = document.getElementById("chat-day");
  if (dayEl) dayEl.textContent = (isToday ? "today · " : "") + chatDay;
  const input = document.getElementById("chat-input");
  if (input) {
    input.disabled = !isToday;
    input.placeholder = isToday ? "ask the GEXfocus MCP… (Enter to send)"
                                : "viewing history — click now to chat";
  }
  const send = document.getElementById("chat-send");
  if (send) send.disabled = !isToday;
}
async function loadChat(day) {
  try {
    const resp = await fetch(day ? `/api/chat/history?day=${day}` : "/api/chat/history");
    const d = resp.ok ? await resp.json() : null;
    if (d && (d.today || d.messages)) {
      chatToday = d.today || chatToday;
      chatDay = d.day || chatToday;
      chatDaysList = (d.days || []).map(x => x.day);
      if (!chatDaysList.includes(chatToday)) chatDaysList.push(chatToday);
      chatDaysList.sort();
      renderChat(d.messages || []);
      updateChatHeader(d.is_today !== false);
    } else {
      // History endpoint unavailable (older server / transient error): keep the
      // box usable so the chat itself still works.
      renderChat([]);
      updateChatHeader(true);
    }
  } catch (e) {
    renderChat([]);
    updateChatHeader(true);
  }
}
async function chatSend() {
  const input = document.getElementById("chat-input");
  const q = (input.value || "").trim();
  if (!q || chatBusy) return;
  if (chatDay !== chatToday) await loadChat(chatToday);   // send lands on today
  input.value = "";
  chatAppend("user", q);
  chatBusy = true;
  const working = document.createElement("div");
  working.className = "msg working";
  working.textContent = "…thinking";
  chatLogEl.appendChild(working); chatLogEl.scrollTop = chatLogEl.scrollHeight;
  const history = chatViewed.filter(m => m.role === "user" || m.role === "assistant")
                            .slice(-8).map(m => ({ role: m.role, content: m.content }));
  try {
    const resp = await fetch("/api/chat", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message: q, history }),
    });
    let r = {};
    try { r = await resp.json(); } catch (e) { r = {}; }
    working.remove();
    const txt = r.answer || r.detail
      || (resp.ok ? "(no answer returned — check the server log)" : `HTTP ${resp.status}`);
    chatAppend((r.error || !resp.ok) ? "err" : "assistant", txt, r.tools);
    chatViewed.push({ role: "user", content: q });
    if (r.answer) chatViewed.push({ role: "assistant", content: r.answer });
  } catch (e) {
    working.remove();
    chatAppend("err", "request failed");
  } finally { chatBusy = false; }
}
function chatStep(d) {
  if (!chatDaysList.length) return;
  let i = chatDaysList.indexOf(chatDay);
  if (i < 0) i = chatDaysList.length - 1;
  i = Math.max(0, Math.min(chatDaysList.length - 1, i + d));
  loadChat(chatDaysList[i]);
}
function initChat() {
  const input = document.getElementById("chat-input");
  if (!input) return;                    // chat panel removed from the live window
  const send = document.getElementById("chat-send");
  if (send) send.onclick = chatSend;
  if (input) input.addEventListener("keydown", e => {
    if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); chatSend(); }
  });
  const clr = document.getElementById("chat-clear");
  if (clr) clr.onclick = async () => {
    await fetch(`/api/chat/history?day=${chatDay}`, { method: "DELETE" });
    loadChat(chatDay);
  };
  const prev = document.getElementById("chat-prev");
  if (prev) prev.onclick = () => chatStep(-1);
  const next = document.getElementById("chat-next");
  if (next) next.onclick = () => chatStep(1);
  const now = document.getElementById("chat-now");
  if (now) now.onclick = () => loadChat(chatToday);
  loadChat();
}

// ── main poll ─────────────────────────────────────────────────────────────
let lastState = null;
let layoutRaf = null;
function layoutChanged() {
  if (layoutRaf) return;
  layoutRaf = requestAnimationFrame(() => {
    layoutRaf = null;
    resizeChart();
    resizeOptChart();
    drawChartLabels(lastChartLevels);
    renderStrikeLadder();
  });
}
async function pollState() {
  try {
    const s = await (await fetch("/api/state")).json();
    srvSym = (s.symbol || "").toUpperCase();
    // Section iframe for a symbol this server was not started with: overlay the
    // symbol-scoped fields from /api/section, keep the global panels as-is.
    if (WANT_SYM && WANT_SYM !== srvSym) {
      // /api/section rebuilds the symbol's ladder history server-side, so it is
      // NOT a 2 s endpoint: cache the payload for 10 s (the server caches 15 s)
      // and re-apply it on the in-between polls.
      const nowMs = Date.now();
      if (!secCache || secCacheSym !== WANT_SYM || nowMs - secCacheAt > 10000) {
        try {
          const sec = await (await fetch(`/api/section?symbol=${WANT_SYM}`)).json();
          if (sec && sec.symbol) { secCache = sec; secCacheAt = nowMs; secCacheSym = WANT_SYM; }
        } catch (e) { /* keep the previous section payload */ }
      }
      const sec = secCache;
      if (sec && sec.symbol) {
        s.gex = sec.gex; s.gex_changes = sec.gex_changes || {};
        s.gex_read = sec.gex_read || []; s.zero_dte = sec.zero_dte;
        s.symbol = sec.symbol;
        // The level grid is per SYMBOL: without this the section's SYMBOL LEVELS
        // panel printed the server symbol's levels under this section's header.
        if (sec.levels) s.scanner = { ...(s.scanner || {}), levels: sec.levels };
      }
    }
    lastState = s;
    refreshReadHistory(s);
    document.title = `Live Context · ${s.symbol}`;
    document.getElementById("hdr-title").textContent = `LIVE CONTEXT · ${s.symbol}`;
    document.getElementById("hdr-clock").textContent = s.server_time_et || "";
    document.getElementById("hdr-model").textContent = (s.read && s.read.model) || "";
    const cm = document.getElementById("chat-model");
    if (cm) cm.textContent = s.chat_model || "";
    // One panel's failure must not blank the panels after it in the poll.
    const safe = (name, fn) => { try { fn(); } catch (err) { console.error(name, err); } };
    // The resolved symbol can differ from the one the server started with (a
    // sections.html iframe). The init-time ladder/bars fetch ran before that was
    // known, so (re)load them now — otherwise the ladder keeps the server
    // symbol's strike range while the GEX panel shows the right symbol.
    const effSym = String(s.symbol || "").toUpperCase();
    if (effSym && effSym !== curSym) {
      curSym = effSym;
      safe("sym-refetch", () => {
        // The ladder centre is frozen on its spot; a new symbol has a different
        // price range, so re-centre (else its bars fall outside the domain).
        ladderCenter = null; pinnedStrike = null;
        fetchLadderHistory(); fetchBars(); fetchFlowSeries();
      });
    }
    safe("gex", () => renderGex(s));
    safe("replay", () => applyReplay());     // re-assert replay frame over the live GEX panel
    safe("macro", () => renderMacro(s));
    safe("calendar", () => renderCalendar(s));
    safe("alerts", () => renderAlerts(s));
    safe("symstate", () => renderSymbolState(s));
    safe("watchlist", () => renderWatchlist(s));
    safe("headlines", () => renderHeadlines(s));
    safe("read", () => renderRead(s));
    safe("moves", () => renderMoves(s));
    safe("chart", () => chartLines());
    safe("index", () => updateIndexCandle(s));
    safe("fep", () => updateFepSpread());
    safe("ladder-when", () => updateLadderWhen());
    const cov = s.news_status || {};
    const ok = (cov.successful_sources || []).length, failed = Object.keys(cov.failed_sources || {}).length;
    document.getElementById("footer").textContent =
      `RSS ${ok} OK / ${failed} failed · polling, not a live wire · ladder purple +GEX / blue −GEX ≠ buy/sell · ` +
      `ghost tick = value 5m ago (bar-tip − tick = Δ5m) · drag dividers to resize · UNVALIDATED context, not signals`;
  } catch (e) { /* keep last frame */ }
}

// ── replay OPTIONS: local Databento OPRA chain + per-contract chart ────────
// Replay-only: the live window has no #chain-list / #optchart. The chain panel
// lists every downloaded 0DTE contract for the session as a paired strike
// ladder (calls left, puts right); clicking a side charts that contract's
// OHLCV. The option chart truncates on the SAME scrub time as the underlying
// chart, so the ladder, GEX, underlying and the contract all stay in sync.
let opraOverview = null, opraContracts = [], chainRows = new Map();
let optRaw = null, optMeta = null, optBarsAll = [], optSig = null, optFitted = false;
let optInterval = store(PKEY("opra.interval"), "1m");
if (!["1m", "5m", "15m"].includes(optInterval)) optInterval = "1m";
let optRthOnly = store(PKEY("opra.rth"), false);
let optVolOn = store(PKEY("opra.vol"), true);
let optLink = store(PKEY("opra.link"), false);
let optSideFilter = "", optFind = "";
let optChart = null, optCandles = null, optVolume = null;
let optBarsByT = new Map(), optShownBars = [];
let rgSync = false, rgRaf = null, rangesLinked = false;
let chainStrikeEls = [], lastAtm = null;
let chainDl = { state: "idle", estimate_usd: null, log_tail: [] }, dlTimer = null;

function optTheme() {
  return {
    layout: { background: { type: "solid", color: "#1a1a1a" }, textColor: "#8a8a8a" },
    grid: { vertLines: { color: "#222222" }, horzLines: { color: "#222222" } },
    crosshair: { mode: LightweightCharts.CrosshairMode.Normal },
    rightPriceScale: { borderColor: "#333333" },
    timeScale: { borderColor: "#333333", timeVisible: true, secondsVisible: false,
      tickMarkFormatter: t => { const p = partsOfDate(new Date(t * 1000)); return `${pad(p.hour)}:${pad(p.minute)}`; } },
    localization: { timeFormatter: t => { const p = partsOfDate(new Date(t * 1000)); return `${pad(p.month)}-${pad(p.day)} ${pad(p.hour)}:${pad(p.minute)} ET`; } },
  };
}
function resizeOptChart() {
  const el = document.getElementById("optchart");
  if (optChart && el) optChart.applyOptions({ width: el.clientWidth, height: el.clientHeight });
}
// Optional: keep the option chart's clock window aligned with the main chart.
// rAF-throttled and re-entrancy guarded so panning one never ping-pongs the other.
function linkChartRanges() {
  if (!optChart || rangesLinked) return;
  rangesLinked = true;
  const push = (src, dst) => src.timeScale().subscribeVisibleTimeRangeChange(r => {
    if (!r || rgSync || !optLink) return;
    if (rgRaf) cancelAnimationFrame(rgRaf);
    rgRaf = requestAnimationFrame(() => {
      rgRaf = null; rgSync = true;
      try { dst.timeScale().setVisibleRange(r); } catch (e) { /* no data yet */ }
      rgSync = false;
    });
  });
  push(chart, optChart); push(optChart, chart);
}
function initOptChart() {
  const el = document.getElementById("optchart");
  if (!el || optChart) return;
  optChart = LightweightCharts.createChart(el, optTheme());
  optCandles = optChart.addCandlestickSeries({ upColor: "#7fc97f", downColor: "#e06c75",
    wickUpColor: "#7fc97f", wickDownColor: "#e06c75", borderVisible: false, priceLineColor: "#ffffff" });
  optVolume = optChart.addHistogramSeries({ priceFormat: { type: "volume" }, priceScaleId: "" });
  optVolume.priceScale().applyOptions({ scaleMargins: { top: 0.82, bottom: 0 } });
  new ResizeObserver(() => resizeOptChart()).observe(el);
  resizeOptChart();
  attachChartLegend(optChart, "optchart-legend", () => optBarsByT, () => optShownBars);
  if (optLink) linkChartRanges();
}
function fmtK(n) {
  if (n == null || !isFinite(n)) return "—";
  const a = Math.abs(n);
  if (a >= 1e6) return (n / 1e6).toFixed(2) + "M";
  if (a >= 1e3) return (n / 1e3).toFixed(1) + "k";
  return String(Math.round(n));
}
// Crosshair / last-bar readout: time + O/H/L/C (+ volume where available).
function barLegendHTML(b) {
  if (!b) return '<span class="cl-t">—</span>';
  const p = partsOfDate(new Date(b.time * 1000));
  const t = `${pad(p.month)}-${pad(p.day)} ${pad(p.hour)}:${pad(p.minute)}`;
  const up = b.close >= b.open;
  const kv = (k, v) => `<span class="cl-k">${k}</span> ${v}`;
  return `<span class="cl-t">${t}</span>` +
    kv("O", b.open.toFixed(2)) + "&nbsp; " +
    kv("H", b.high.toFixed(2)) + "&nbsp; " +
    kv("L", b.low.toFixed(2)) + "&nbsp; " +
    `<span class="${up ? "cl-up" : "cl-dn"}">${kv("C", b.close.toFixed(2))}</span>` +
    (b.volume != null ? "&nbsp; " + kv("V", fmtK(b.volume)) : "");
}
function paintLegend(elId, bar) {
  const el = document.getElementById(elId);
  if (el) el.innerHTML = barLegendHTML(bar);
}
// Charts draw the bar under the cursor; when the cursor leaves, the last shown
// (i.e. current replay) bar stays.
function attachChartLegend(chartObj, elId, byTime, shown) {
  if (!chartObj || !document.getElementById(elId)) return;
  const latest = () => shown()[shown().length - 1] || null;
  paintLegend(elId, latest());
  chartObj.subscribeCrosshairMove(param => {
    const bar = param && param.time != null ? byTime().get(param.time) : null;
    paintLegend(elId, bar || latest());
  });
}
// Jump the replay to another local OPRA session (used by the day chips).
function selectReplayDate(date) {
  if (!date || date === replayDate) return;
  replayDate = date;
  const sel = document.getElementById("replay-date");
  if (sel && [...sel.options].some(o => o.value === date)) sel.value = date;
  replayStop();
  ladderFollow = false; ladderIdx = 0;     // new session starts at the open
  fetchReplayDex().then(loadReplay);
}
function renderChainDays() {
  const el = document.getElementById("chain-days");
  if (!el) return;
  const ss = (opraOverview && opraOverview.sessions) || [];
  if (ss.length <= 1) { el.innerHTML = ""; el.classList.add("hidden"); return; }
  el.classList.remove("hidden");
  el.innerHTML = ss.map(s =>
    `<button class="chain-day${s.date === replayDate ? " active" : ""}" data-date="${esc(s.date)}" ` +
    `title="${s.contracts} contracts · ${fmtK(s.volume)} vol · ${esc(s.first || "?")}–${esc(s.last || "?")} ET">` +
    `${esc(s.date.slice(5))}</button>`).join("");
  el.querySelectorAll(".chain-day").forEach(b => { b.onclick = () => selectReplayDate(b.dataset.date); });
}
function chainGrouped() {
  const by = new Map();
  for (const c of opraContracts) {
    if (c.strike == null) continue;
    let r = by.get(c.strike);
    if (!r) { r = { strike: c.strike, C: null, P: null }; by.set(c.strike, r); }
    if (c.right === "C") r.C = c; else if (c.right === "P") r.P = c;
  }
  return [...by.values()].sort((a, b) => a.strike - b.strike);
}
function cell3(c, base, order) {
  if (!c) return `<span class="${base} unused">·</span>`.repeat(3);
  const spec = {
    vol: { cls: "chain-vol", txt: fmtK(c.volume), title: `volume ${c.volume}` },
    oi: { cls: "chain-oi", txt: fmtK(c.oi), title: `open interest ${c.oi}` },
    last: { cls: "chain-last", txt: c.last == null ? "—" : c.last.toFixed(2), title: `last ${c.last}` },
  };
  return order.map(k => {
    const v = spec[k];
    return `<span class="${base} ${v.cls}" data-raw="${esc(c.raw)}" title="${esc(v.title)}">${v.txt}</span>`;
  }).join("");
}
function renderChain() {
  if (!REPLAY) return;
  const list = document.getElementById("chain-list");
  if (!list) return;
  renderChainDays();
  const when = document.getElementById("chain-when");
  const note = document.getElementById("chain-note");
  if (!opraContracts.length) {
    chainRows = new Map();
    chainStrikeEls = []; lastAtm = null;
    list.innerHTML =
      `<div class="dim" style="padding:6px 0">No local OPRA options for ` +
      `${esc(replaySymbol)}${replayDate ? " " + esc(replayDate) : ""}.</div>` +
      `<div class="chain-dl-row">` +
      `<span class="dim small">fetch date</span>` +
      `<input type="date" id="chain-dl-date" class="chain-dl-date" value="${esc(replayDate)}"` +
      ` title="which session to download — past dates are historical; today needs a live license">` +
      `<button id="chain-dl" title="fetch that session's 0DTE chain from Databento">` +
      `⤓ download options chain</button>` +
      `<button id="chain-wb" title="cache that session's 0DTE chain from Webull — works for the current session too">` +
      `⌁ cache from Webull</button></div>` +
      `<div id="chain-dl-status" class="dim small"></div>` +
      `<div id="chain-dl-log" class="chain-dl-log dim small"></div>`;
    if (when) when.textContent = "";
    if (note) note.textContent = "";
    const b = document.getElementById("chain-dl");
    if (b) b.onclick = () => startOptDownload();
    const wb = document.getElementById("chain-wb");
    if (wb) wb.onclick = () => cacheFromWebull();
    const di = document.getElementById("chain-dl-date");
    if (di) di.onchange = () => {           // a new date invalidates the estimate
      chainDl = { state: "idle", estimate_usd: null, log_tail: [] };
      renderChainDl();
    };
    renderChainDl();
    return;
  }
  if (when) when.textContent = `${replaySymbol} · ${replayDate}`;
  if (note) {
    const ss = (opraOverview && opraOverview.sessions) || [];
    const s = ss.find(x => x.date === replayDate) || {};
    note.textContent = `${opraContracts.length} contracts · ${fmtK(s.volume)} vol · ` +
      `${s.first || "?"}–${s.last || "?"} ET · ${ss.length} sessions local`;
  }
  const find = optFind.trim();
  const rows = chainGrouped().filter(r => {
    if (optSideFilter === "C" && !r.C) return false;
    if (optSideFilter === "P" && !r.P) return false;
    if (find && !String(r.strike).includes(find)) return false;
    return true;
  });
  if (!rows.length) {
    chainRows = new Map();
    chainStrikeEls = []; lastAtm = null;
    list.innerHTML = `<div class="dim" style="padding:6px">no strike matches ${esc(find)}</div>`;
    return;
  }
  const head = `<div class="chain-head">` +
    `<span class="chain-call">cVol</span><span class="chain-call">cOI</span><span class="chain-call">cLast</span>` +
    `<span class="chain-strike">strike</span>` +
    `<span class="chain-put">pLast</span><span class="chain-put">pOI</span><span class="chain-put">pVol</span></div>`;
  const body = rows.map(r => `<div class="chain-row">` +
    cell3(r.C, "chain-call", ["vol", "oi", "last"]) +
    `<span class="chain-strike" data-strike="${r.strike}">${r.strike}</span>` +
    cell3(r.P, "chain-put", ["last", "oi", "vol"]) + "</div>").join("");
  list.innerHTML = head + body;
  chainRows = new Map(rows.map(r => [r.strike, r]));
  chainStrikeEls = [...list.querySelectorAll(".chain-strike")].map(el => ({ strike: +el.dataset.strike, el }));
  lastAtm = null;
  list.querySelectorAll("[data-raw]").forEach(el => { el.onclick = () => selectContract(el.dataset.raw); });
  markChainSelection();
  updateChainATM();
}
function markChainSelection() {
  document.querySelectorAll("#chain-list [data-raw]").forEach(el => {
    el.classList.toggle("sel", el.dataset.raw === optRaw);
  });
}
// Highlight the strike nearest the currently scrubbed spot (moves with time).
// Cached nodes + a last-value guard so a scrub/play tick touches the DOM only
// when the ATM strike actually changes, not on every frame.
function updateChainATM() {
  if (!REPLAY || !chainStrikeEls.length) return;
  const f = currentFrame();
  const spot = f ? (f.spot != null ? f.spot : f.price) : null;
  let atm = null;
  if (spot != null) {
    let bd = Infinity;
    for (const s of chainRows.keys()) { const d = Math.abs(s - spot); if (d < bd) { bd = d; atm = s; } }
  }
  if (atm === lastAtm) return;
  for (const r of chainStrikeEls) r.el.classList.toggle("atm", r.strike === atm);
  lastAtm = atm;
}

// ── download this session's OPRA chain (Databento) from the replay window ──
// Two steps: `estimate` runs the fetch without --download and returns the cost;
// then `download` pulls it. Both run as a server-side subprocess the UI polls.
async function startOptDownload() {
  const d = dlDateValue();
  if (!d) return;
  // A date change invalidates a previous estimate; only the matching "ready"
  // estimate lets the next click download.
  const action = (chainDl.state === "ready" && chainDl.date === d) ? "download" : "estimate";
  chainDl = { ...chainDl, symbol: replaySymbol, date: d, state: "starting" };
  renderChainDl();
  try {
    await fetch(`/api/opra/${replaySymbol}/${d}/download?action=${action}`,
                { method: "POST" });
  } catch (e) { /* ignore */ }
  if (dlTimer) clearInterval(dlTimer);
  dlTimer = setInterval(pollOptDownload, 1500);
  pollOptDownload();
}
function dlDateValue() {
  const inp = document.getElementById("chain-dl-date");
  return String((inp && inp.value) || replayDate || "").slice(0, 10);
}
async function pollOptDownload() {
  const sym = chainDl.symbol || replaySymbol;
  const d = chainDl.date || replayDate;
  let j = null;
  try { j = await (await fetch(`/api/opra/${sym}/${d}/download`)).json(); }
  catch (e) { return; }
  chainDl = { ...chainDl, ...(j || {}) };
  renderChainDl();
  if (chainDl.state === "done") {
    if (dlTimer) { clearInterval(dlTimer); dlTimer = null; }
    if (d === replayDate) await fetchOpra();
    else selectReplayDate(d);         // jump the window to the session just fetched
  } else if (chainDl.state === "ready" || chainDl.state === "error") {
    if (dlTimer) { clearInterval(dlTimer); dlTimer = null; }
  }
}
function renderChainDl() {
  const btn = document.getElementById("chain-dl");
  if (!btn) return;
  const st = document.getElementById("chain-dl-status");
  const log = document.getElementById("chain-dl-log");
  const s = chainDl.state || "idle";
  const est = chainDl.estimate_usd;
  if (s === "estimating" || s === "starting") {
    btn.disabled = true; btn.textContent = "⤓ estimating cost…";
  } else if (s === "downloading") {
    btn.disabled = true; btn.textContent = "⤓ downloading…";
  } else if (s === "ready") {
    btn.disabled = false;
    btn.textContent = est != null ? `⤓ download (est $${est.toFixed(2)})` : "⤓ download now";
  } else {
    btn.disabled = false; btn.textContent = "⤓ download options chain";
  }
  if (st) {
    if (s === "ready") st.textContent = "cost estimated — click to download from Databento";
    else if (s === "downloading") st.textContent = "downloading from Databento…";
    else if (s === "error") {
      const tail = (chainDl.log_tail || []).join(" ");
      st.textContent = /live data license|license_not_found/i.test(tail)
        ? "today's session needs a Databento live license — pick a past date (older days are historical)"
        : "download failed — see log below";
    } else st.textContent = "";
  }
  if (log) {
    log.textContent = s === "error" ? (chainDl.log_tail || []).slice(-8).join("\n") : "";
  }
}
async function cacheFromWebull() {
  if (!REPLAY) return;
  const di = document.getElementById("chain-dl-date");
  const d = (di && di.value) || replayDate;
  const st = document.getElementById("chain-dl-status");
  const btn = document.getElementById("chain-wb");
  if (btn) { btn.disabled = true; btn.textContent = "⌁ caching…"; }
  if (st) st.textContent = `caching ${replaySymbol} ${d} 0DTE chain from Webull…`;
  try {
    const j = await (await fetch(
      `/api/opra/${encodeURIComponent(replaySymbol)}/${d}/webull`, { method: "POST" })).json();
    if (st) st.textContent = j && j.error ? `Webull: ${j.error}`
      : `cached ${(j && j.contracts) || 0} contracts — pick that date to open it`;
  } catch (e) {
    if (st) st.textContent = "Webull cache failed";
  }
  if (btn) { btn.disabled = false; btn.textContent = "⌁ cache from Webull"; }
  fetchOpra();
}
async function fetchOpra() {
  if (!REPLAY) return;
  opraContracts = []; optSig = null;
  try { opraOverview = await (await fetch(`/api/opra/${replaySymbol}/overview`)).json(); }
  catch (e) { opraOverview = null; }
  try {
    const ch = await (await fetch(`/api/opra/${replaySymbol}/${replayDate}/chain`)).json();
    opraContracts = ch.contracts || [];
  } catch (e) { opraContracts = []; }
  if (optRaw && !opraContracts.some(c => c.raw === optRaw)) optRaw = null;
  renderChain();
  if (!optRaw && opraContracts.length) {
    // Default to the most-traded contract so the chart is never blank.
    const def = opraContracts.slice().sort((a, b) => (b.volume || 0) - (a.volume || 0))[0];
    if (def) { optRaw = def.raw; markChainSelection(); }
  }
  await fetchOptBars();
}
async function fetchOptBars() {
  optBarsAll = []; optMeta = null; optSig = null; optFitted = false;
  if (optRaw) {
    try {
      const u = `/api/opra/${replaySymbol}/${replayDate}/contract?raw=${encodeURIComponent(optRaw)}` +
        `&interval=${optInterval}&rth=${optRthOnly}`;
      optMeta = await (await fetch(u)).json();
      optBarsAll = optMeta.bars || [];
    } catch (e) { optBarsAll = []; }
  }
  optBarsByT = new Map();
  for (const b of optBarsAll) optBarsByT.set(b.time, b);
  applyOptSlice(true);
}
// Truncate the option bars at the shared scrub time. Cheap + idempotent (sig).
function applyOptSlice(force) {
  if (!optCandles) return;
  const all = optBarsAll || [];
  const bars = chartReplayT != null ? all.filter(b => b.time <= chartReplayT) : all;
  const last = bars.length ? bars[bars.length - 1].time : 0;
  const sig = `${optRaw}|${optInterval}|${optRthOnly}|${chartReplayT == null ? "live" : chartReplayT}|${bars.length}|${last}`;
  if (!force && sig === optSig) return;
  optSig = sig;
  optCandles.setData(bars.map(b => ({ time: b.time, open: b.open, high: b.high, low: b.low, close: b.close })));
  if (optVolume) {
    optVolume.setData(optVolOn
      ? bars.map(b => ({ time: b.time, value: b.volume || 0, color: b.close >= b.open ? "#2c4a2c" : "#4a2c2c" }))
      : []);
  }
  optShownBars = bars;
  if (bars.length && !optFitted) { optChart.timeScale().fitContent(); optFitted = true; }
  paintLegend("optchart-legend", optShownBars[optShownBars.length - 1] || null);
  updateOptTitle();
}
function updateOptTitle() {
  const el = document.getElementById("optchart-title");
  if (!el) return;
  if (!optRaw) { el.textContent = opraContracts.length ? "select a strike →" : "no contract"; return; }
  const m = optMeta || {};
  const bits = [`${m.strike != null ? m.strike : "?"}${m.right || ""} · ${replaySymbol} ${replayDate}`];
  if (m.oi != null) bits.push(`OI ${fmtK(m.oi)}`);
  if (m.error) bits.push(m.error);
  el.textContent = bits.join(" · ");
}
async function selectContract(raw) {
  if (!raw) return;
  optRaw = raw;
  markChainSelection();
  await fetchOptBars();
}
function markOptIntervalButtons() {
  document.querySelectorAll(".oiv").forEach(b => b.classList.toggle("active", b.dataset.oiv === optInterval));
}
function syncOptToggleButtons() {
  const r = document.getElementById("opt-rth"); if (r) r.classList.toggle("active", optRthOnly);
  const v = document.getElementById("opt-vol"); if (v) v.classList.toggle("active", optVolOn);
  const l = document.getElementById("opt-link"); if (l) l.classList.toggle("active", optLink);
}
function initOpra() {
  if (!REPLAY) return;
  initOptChart();
  markOptIntervalButtons();
  syncOptToggleButtons();
  document.querySelectorAll(".oiv").forEach(b => {
    b.onclick = () => {
      optInterval = b.dataset.oiv; save(PKEY("opra.interval"), optInterval);
      markOptIntervalButtons(); optFitted = false; fetchOptBars();
    };
  });
  const rth = document.getElementById("opt-rth");
  if (rth) rth.onclick = () => {
    optRthOnly = !optRthOnly; save(PKEY("opra.rth"), optRthOnly);
    syncOptToggleButtons(); optFitted = false; fetchOptBars();
  };
  const vol = document.getElementById("opt-vol");
  if (vol) vol.onclick = () => {
    optVolOn = !optVolOn; save(PKEY("opra.vol"), optVolOn); syncOptToggleButtons(); applyOptSlice(true);
  };
  const link = document.getElementById("opt-link");
  if (link) link.onclick = () => {
    optLink = !optLink; save(PKEY("opra.link"), optLink); syncOptToggleButtons();
    if (optLink) linkChartRanges(); else rgSync = false;
  };
  const side = document.getElementById("chain-side");
  if (side) side.onchange = () => { optSideFilter = side.value; renderChain(); };
  const find = document.getElementById("chain-find");
  if (find) find.oninput = () => { optFind = find.value; renderChain(); };
}
// Debug hook (no UI effect): inspect replay/option legend + data state.
window.__replayDbg = () => ({
  mainBars: mainShownBars.length,
  optBars: optShownBars.length,
  mainLegend: (document.getElementById("chart-legend") || {}).textContent,
  optLegend: (document.getElementById("optchart-legend") || {}).textContent,
  title: (document.getElementById("optchart-title") || {}).textContent,
  chainRows: document.querySelectorAll("#chain-list .chain-row").length,
});

// ── replay mode (?replay=1) ────────────────────────────────────────────────
function replayPlayLabel() {
  const b = document.getElementById("replay-play");
  if (b) b.textContent = replayPlaying ? "⏸ pause" : "▶ play";
}
function replayStop() {
  replayPlaying = false;
  if (replayTimer) { clearInterval(replayTimer); replayTimer = null; }
  replayPlayLabel();
}
function replayStart() {
  if (replayPlaying) return;
  const n = (ladderHist.frames || []).length;
  if (!n) return;
  if (!ladderFollow && ladderIdx >= n - 1) ladderIdx = 0;   // restart from the open
  replayPlaying = true; replayPlayLabel();
  const sp = +(document.getElementById("replay-speed")?.value || 1);
  const ms = Math.max(30, Math.round(350 / sp));
  replayTimer = setInterval(() => {
    const m = (ladderHist.frames || []).length;
    if (ladderIdx >= m - 1) {
      ladderIdx = Math.max(0, m - 1); syncSlider(); renderStrikeLadder();
      updateLadderWhen(); applyReplay(); replayStop(); return;
    }
    stepLadder(1);
  }, ms);
}
function wireReplayControls() {
  const play = document.getElementById("replay-play");
  if (play) play.onclick = () => (replayPlaying ? replayStop() : replayStart());
  const sp = document.getElementById("replay-speed");
  if (sp) sp.onchange = () => { if (replayPlaying) { replayStop(); replayStart(); } };
}
// ── replay backfill: repair a session the live collector missed ────────────
// POST /api/replay/backfill runs scripts/gex_backfill.py --merge for ONE
// session (vendor per-minute aggregate ladder + NDF/premiums merged under the
// local archive). When it finishes, the frames for THIS session are reloaded
// in place; the scrub position is preserved by time where possible.
function initReplayBackfill() {
  const btn = document.getElementById("replay-backfill");
  const out = document.getElementById("replay-backfill-status");
  if (!btn) return;
  btn.onclick = async () => {
    if (!replayDate) { if (out) out.textContent = "pick a date first"; return; }
    const wantSym = replaySymbol, wantDate = replayDate;
    btn.disabled = true;
    if (out) out.textContent = `backfilling ${wantSym} ${wantDate}…`;
    try {
      const d = await (await fetch(`/api/replay/backfill?symbol=${encodeURIComponent(wantSym)}&date=${encodeURIComponent(wantDate)}`, { method: "POST" })).json();
      if (!d.ok) { if (out) out.textContent = d.error || "backfill failed"; return; }
      let st = d;
      while (st && st.state === "running") {
        await new Promise(res => setTimeout(res, 1500));
        st = await (await fetch(`/api/replay/backfill?symbol=${encodeURIComponent(wantSym)}&date=${encodeURIComponent(wantDate)}`)).json();
      }
      if (!st || st.state !== "done") {
        if (out) out.textContent = (st && (st.error || st.state)) || "backfill failed";
        return;
      }
      if (out) out.textContent = `✓ ${(st.note || "backfilled").slice(0, 64)}`;
      // Still looking at the same session? Reload its frames in place.
      if (replaySymbol === wantSym && replayDate === wantDate) {
        const prevT = (currentFrame() || {}).t;
        aggFrames = null;
        replayAgg = null;
        await fetchLadderHistory();
        await fetchReplayFlow();
        const fr = ladderHist.frames || [];
        if (fr.length) {
          ladderFollow = false;
          const exact = prevT ? fr.findIndex(f => f.t === prevT) : -1;
          ladderIdx = exact >= 0 ? exact : Math.max(0, Math.min(ladderIdx, fr.length - 1));
        }
        syncSlider(); renderStrikeLadder(); updateLadderWhen(); applyReplay();
        renderFlowPanel();
      }
    } catch (e) {
      if (out) out.textContent = "backfill request failed";
    } finally {
      btn.disabled = false;
    }
  };
}
// ── replay greek exposure ladders (DEX / VANNA / CHARM) ───────────────────
// Replay has no live feed: each greek ladder is fetched once per session from
// /api/replay/greeks (vendor history) and aligned to the scrubbed frame minute.
const replayGreekCache = {};
function replayGreekKey(gk) { return `${replaySymbol}|${replayDate}|${gk}`; }
async function fetchReplayGreek(gk) {
  if (!REPLAY || gk === "gex") return null;
  const key = replayGreekKey(gk);
  if (replayGreekCache[key]) return replayGreekCache[key];
  try {
    const d = await (await fetch(`/api/replay/greeks?symbol=${replaySymbol}&date=${replayDate}&greek=${greekKey(gk)}`)).json();
    replayGreekCache[key] = d || { available: false };
  } catch (e) {
    replayGreekCache[key] = { available: false };
  }
  return replayGreekCache[key];
}
function replayGreekAt(gk, frame) {
  const d = replayGreekCache[replayGreekKey(gk)];
  if (!d || !d.available || !(d.frames || []).length) return null;
  const want = frame && frame.t ? _mins(frame.t) : null;
  if (want == null) return d.frames[d.frames.length - 1];
  let best = d.frames[0], bd = Infinity;
  for (const f of d.frames) {
    const m = _mins(f.t);
    if (m == null) continue;
    const dd = Math.abs(m - want);
    if (dd < bd) { bd = dd; best = f; }
  }
  return best;
}
async function loadReplay() {
  replayStop();
  // ladderIdx is NOT reset here: this runs seconds after the symbol/date
  // change (the refresh chain awaits dates+dex first), so a reset at this
  // point would yank a scrub the user already made. The jump-to-open belongs
  // to the change handlers (see initReplay / selectReplayDate); here we only
  // clamp once the frames for THIS session are known.
  await fetchLadderHistory();
  if (ladderGreek !== "gex") await fetchReplayGreek(ladderGreek);
  await fetchBars();
  await fetchReplayFlow();                  // NDF vs price for THIS session
  // Do NOT re-zero ladderIdx here: the session load takes seconds (OPRA chain,
  // bars), and a scrub landing during it must survive. Just clamp to the range
  // now that the frames are known (a shorter session must not leave an index
  // past the end).
  const n = (ladderHist.frames || []).length;
  ladderIdx = Math.max(0, Math.min(ladderIdx, Math.max(0, n - 1)));
  const cs = document.getElementById("chart-session");
  if (cs) cs.textContent = `${replaySymbol} · ${replayDate}`;
  syncSlider(); renderStrikeLadder(); updateLadderWhen(); applyReplay();
  await fetchOpra();                        // local options chain for this session
}
async function fetchReplayDex() {
  replayDex = null;
  try {
    const d = await (await fetch(`/api/replay/dex?symbol=${replaySymbol}&date=${replayDate}`)).json();
    if (d && d.available) replayDex = d;
  } catch (e) { /* leave null */ }
}
function fmtDex(v) {
  if (v == null || !isFinite(v)) return "—";
  return (v / 1e6).toFixed(0).replace(/\B(?=(\d{3})+(?!\d))/g, ",") + "M";
}
function dexLines() {
  const L = [];
  if (!replayDex || !replayDex.available) return L;
  if (replayDex.net != null) L.push(`DEX NET     ${(replayDex.net >= 0 ? "+" : "") + fmtDex(replayDex.net)}`);
  for (const b of (replayDex.top_positive || []).slice(0, 3)) {
    L.push(`DEX +       ${b.strike} ${(b.value >= 0 ? "+" : "") + fmtDex(b.value)} — largest +delta`);
  }
  for (const b of (replayDex.top_negative || []).slice(0, 3)) {
    L.push(`DEX −       ${b.strike} ${fmtDex(b.value)} — largest −delta`);
  }
  if (replayDex.as_of) {
    L.push(`DEX as of   ${(replayDex.as_of || "").slice(11, 16)} (aggregate, all expiries)`);
  }
  return L;
}
async function refreshReplay() {
  // Re-spot the ladder for the symbol we're switching to (its price range is
  // wildly different — QQQ ~640 vs SPX ~7200 — so a frozen centre is useless).
  ladderCenter = null; pinnedStrike = null; hideLadderTip();
  const title = document.getElementById("replay-title");
  if (title) title.textContent = `GEX REPLAY · ${replaySymbol}`;
  const sel = document.getElementById("replay-date");
  try {
    const d = await (await fetch(`/api/replay/dates?symbol=${replaySymbol}`)).json();
    const dates = d.dates || [];
    if (sel) {
      sel.innerHTML = dates.map(x => `<option value="${x}">${x}</option>`).join("");
      if (!replayDate || !dates.includes(replayDate)) replayDate = dates[0] || "";
      sel.value = replayDate;
      sel.onchange = () => selectReplayDate(sel.value);
    } else if (!replayDate) {
      replayDate = dates[0] || "";
    }
  } catch (e) { /* leave date empty */ }
  await fetchReplayDex();
  await loadReplay();                       // loadReplay refreshes the flow too
  fetchLadder2();
}
async function initReplay() {
  const p = new URLSearchParams(location.search);
  replaySymbol = (p.get("symbol") || "QQQ").toUpperCase();
  replayDate = p.get("date") || "";
  const symSel = document.getElementById("replay-symbol");
  if (symSel) {
    const opts = REPLAY_SYMBOLS.slice();
    if (!opts.includes(replaySymbol)) opts.unshift(replaySymbol);
    symSel.innerHTML = opts.map(s => `<option value="${s}">${s}</option>`).join("");
    symSel.value = replaySymbol;
    symSel.onchange = () => {
      replaySymbol = symSel.value; replayDate = ""; replayStop();
      ladderFollow = false; ladderIdx = 0;   // new symbol starts at the open
      refreshReplay();
    };
  }
  const fw = document.getElementById("flow-win");
  if (fw) {
    fw.value = String(flowWin);
    fw.onchange = () => { flowWin = fw.value; save(PKEY("ctxweb.flow_win"), flowWin); renderFlowPanel(); };
  }
  wireReplayControls();
  initReplayBackfill();                     // ⤓ backfill for THIS replay session
  wireGreekButtons();                       // GEX | DEX | VANNA | CHARM (replay history)
  initOpra();                               // options chart + chain controls
  window.addEventListener("keydown", replayKey);
  refreshReplay();
}
function replayKey(e) {
  const tag = ((e.target && e.target.tagName) || "").toLowerCase();
  if (tag === "input" || tag === "select" || tag === "textarea") return;
  if (e.key === "ArrowLeft") { e.preventDefault(); stepLadder(-1); return; }
  if (e.key === "ArrowRight") { e.preventDefault(); stepLadder(1); return; }
  if (e.key === "ArrowUp" || e.key === "ArrowDown") {
    e.preventDefault();
    const f = currentFrame();
    const strikes = ((f && f.ladder) || []).map(p => p[0]).sort((a, b) => a - b);
    if (!strikes.length) return;
    let i = strikes.indexOf(focusStrike);
    if (i < 0) i = strikes.length - 1;
    i = Math.max(0, Math.min(strikes.length - 1, i + (e.key === "ArrowUp" ? 1 : -1)));
    focusStrike = strikes[i];
    pinnedStrike = null;              // arrow selection wins over a stale pin
    renderStrikeHistory();
  }
}

requestAnimationFrame(() => {
  initLayout();                             // render saved/default tiles + splitters
  // The layout is taller than the window; a plain wheel must scroll the PAGE.
  // Charts/ladder consume the wheel (zoom), so intercept in the capture phase:
  // Ctrl / ⌘ still zooms, otherwise the event is stopped before the chart sees it.
  const layoutEl = document.getElementById("layout");
  if (layoutEl) layoutEl.addEventListener("wheel", e => {
    if (e.ctrlKey || e.metaKey) return;
    e.stopPropagation();
  }, { capture: true, passive: true });
  attachChartLegend(chart, "chart-legend", () => mainBarsByT, () => mainShownBars);
  initVendorPanels();                       // fep/flow/greeks/option panes (live only)
  initLadderSlider();
  initLadder2();
  initChat();
  applyFontSizes();
  initFontControls();
  resizeChart();
  if (REPLAY) initReplay();
});
// Panes are pixel-sized (applyLayout), so they must be recomputed on window
// resize to stay proportional.
let resizeJob = null;
window.addEventListener("resize", () => {
  if (resizeJob) clearTimeout(resizeJob);
  resizeJob = setTimeout(() => { applyLayout(); layoutChanged(); }, 80);
});

if (!REPLAY) {
  pollState();
  fetchBars();
  fetchLadderHistory();
  setInterval(pollState, STATE_MS);
  setInterval(fetchBars, BARS_MS);
  setInterval(fetchLadderHistory, HIST_MS);
  setInterval(fetchLadder2, 15000);
}
