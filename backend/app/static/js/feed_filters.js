import { el } from "./api.js";
import { isHitFlaggedOutlier } from "./humanize.js";
import { resetFeedFilters, saveUiPrefs, state } from "./state.js";

const NUMERIC_SORT_COLS = new Set([
  "listed_exalt", "pareto_floor_exalt", "model_floor_exalt", "effective_floor_exalt",
  "discount_pct", "abs_savings_exalt", "roll_top_pct", "tier",
]);
const DEFAULT_ASC_COLS = new Set(["item_name", "mode"]);
let lastModOptionSig = "";
let debounceTimer = null;

const clampLimit = (v) => (Number.isFinite(Math.round(Number(v))) ? Math.max(20, Math.min(500, Math.round(Number(v)))) : 100);
const parseOptNum = (v) => { const s = String(v ?? "").trim(); const n = s ? Number(s) : NaN; return Number.isFinite(n) ? n : null; };
const isNum = (v) => typeof v === "number" && Number.isFinite(v);

function resolveAgeHours(hit) {
  if (hit && hit.indexed_at) {
    const ms = Date.parse(hit.indexed_at);
    if (Number.isFinite(ms)) return Math.max(0, (Date.now() - ms) / 3600000);
  }
  return hit && isNum(hit.listing_age_hours) ? Math.max(0, hit.listing_age_hours) : null;
}

export function hitMatchesAllFilters(hit, resolveHitLeague) {
  if (!hit || typeof hit !== "object") return false;
  if (state.filterLeague) {
    const lg = typeof resolveHitLeague === "function" ? resolveHitLeague(hit) : "";
    if (lg.toLowerCase() !== state.filterLeague.toLowerCase()) return false;
  }
  if (state.filterItemName) {
    if (String(hit.item_name || "").toLowerCase() !== state.filterItemName.toLowerCase()) return false;
  } else if (state.filterSearchId && hit.search_id !== state.filterSearchId) return false;
  if ((Number(hit.tier) || 0) < state.filterMinTier) return false;

  const q = String(state.filterQuery || "").trim().toLowerCase();
  if (q && ![hit.item_name, hit.base_type, hit.account_name, hit.listing_id, hit.bucket_key]
    .some((v) => String(v || "").toLowerCase().includes(q))) return false;
  if (state.filterDealsOnly && (!isNum(hit.discount_pct) || hit.discount_pct <= 0)) return false;
  if (state.filterFlaggedOnly && !isHitFlaggedOutlier(hit)) return false;

  if (state.filterCorruption === "clean" && (hit.identified === false || hit.corrupted)) return false;
  if (state.filterCorruption === "corrupted" && !hit.corrupted) return false;
  if (state.filterCorruption === "unid" && hit.identified !== false) return false;
  if (state.filterMinSockets > 0 && (Number(hit.socket_count) || 0) < state.filterMinSockets) return false;

  if (state.filterPriceMin !== null && (!isNum(hit.listed_exalt) || hit.listed_exalt < state.filterPriceMin)) return false;
  if (state.filterPriceMax !== null && (!isNum(hit.listed_exalt) || hit.listed_exalt > state.filterPriceMax)) return false;
  if (state.filterMinDealScore !== null && (!isNum(hit.deal_score) || hit.deal_score < state.filterMinDealScore)) return false;
  if (state.filterMinFitScore !== null && (!isNum(hit.player_fit_score) || hit.player_fit_score < state.filterMinFitScore)) return false;
  if (state.filterMaxRollTop !== null && (!isNum(hit.roll_top_pct) || hit.roll_top_pct > state.filterMaxRollTop)) return false;
  if (state.filterMaxAgeHours !== null) {
    const age = resolveAgeHours(hit);
    if (age === null || age > state.filterMaxAgeHours) return false;
  }
  if (state.filterModHash && state.filterModMin !== null) {
    const mods = Array.isArray(hit.mod_summary) ? hit.mod_summary : [];
    if (!mods.some((m) => m && m.stat_hash === state.filterModHash && Number.isFinite(Number(m.value)) && Number(m.value) >= state.filterModMin)) {
      return false;
    }
  }
  return true;
}

function getSortValue(hit, col) {
  if (col === "received_at") {
    const ms = hit.received_at ? Date.parse(hit.received_at) : NaN;
    return Number.isFinite(ms) ? ms : null;
  }
  if (NUMERIC_SORT_COLS.has(col)) return isNum(hit[col]) ? hit[col] : null;
  if (col === "item_name" || col === "mode") {
    const v = hit[col];
    return v === null || v === undefined || v === "" ? null : String(v).toLowerCase();
  }
  return null;
}

export function sortEvents(list) {
  const col = state.sortCol || "received_at";
  const dir = state.sortDir === "asc" ? 1 : -1;
  return (Array.isArray(list) ? list : [])
    .map((item, idx) => ({ item, idx }))
    .sort((a, b) => {
      const va = getSortValue(a.item, col);
      const vb = getSortValue(b.item, col);
      if (va === null && vb === null) return a.idx - b.idx;
      if (va === null) return 1;
      if (vb === null) return -1;
      const cmp = typeof va === "string" && typeof vb === "string"
        ? va.localeCompare(vb) : (va < vb ? -1 : va > vb ? 1 : 0);
      return cmp !== 0 ? cmp * dir : a.idx - b.idx;
    })
    .map((e) => e.item);
}

export function syncModFilterOptions() {
  const select = document.getElementById("filter-mod-select");
  if (!select) return;
  const modMap = new Map();
  state.events.forEach((hit) => {
    if (state.filterItemName) {
      if (String(hit.item_name || "").toLowerCase() !== state.filterItemName.toLowerCase()) return;
    } else if (state.filterSearchId && hit.search_id !== state.filterSearchId) return;
    (Array.isArray(hit.mod_summary) ? hit.mod_summary : []).forEach((m) => {
      if (m && m.stat_hash && !modMap.has(m.stat_hash)) modMap.set(m.stat_hash, m.label || m.stat_hash);
    });
  });
  const cur = state.filterModHash || "";
  if (cur && !modMap.has(cur)) modMap.set(cur, cur);
  const entries = Array.from(modMap.entries()).sort((a, b) => String(a[1]).localeCompare(String(b[1])));
  const sig = entries.map(([h, l]) => `${h}:${l}`).join("|");
  if (sig !== lastModOptionSig) {
    lastModOptionSig = sig;
    while (select.firstChild) select.removeChild(select.firstChild);
    const anyOpt = el("option", "", "Any stat");
    anyOpt.value = "";
    select.appendChild(anyOpt);
    entries.forEach(([h, l]) => { const o = el("option", "", l); o.value = h; select.appendChild(o); });
  }
  select.value = cur;
}

function getModLabel(hash) {
  const sel = document.getElementById("filter-mod-select");
  const opt = sel && Array.from(sel.options).find((o) => o.value === hash);
  return (opt && opt.textContent) || hash;
}

export function renderActiveFilterChips(onChange) {
  const wrap = document.getElementById("active-filter-chips");
  if (!wrap) return;
  const specs = [
    [state.filterQuery.trim(), `Text: "${state.filterQuery.trim()}"`, () => { state.filterQuery = ""; }],
    [state.filterLeague, `League: ${state.filterLeague}`, () => { state.filterLeague = ""; }],
    [state.filterItemName, `Item: ${state.filterItemName}`, () => { state.filterItemName = ""; }],
    [!state.filterItemName && state.filterSearchId, `Search: ${state.filterSearchId}`, () => { state.filterSearchId = ""; }],
    [state.filterMinTier > 0, `Tier: ${state.filterMinTier}+`, () => { state.filterMinTier = 0; }],
    [state.filterDealsOnly, "Deals only", () => { state.filterDealsOnly = false; }],
    [state.filterFlaggedOnly, "Flagged only", () => { state.filterFlaggedOnly = false; }],
    [state.filterCorruption && state.filterCorruption !== "any", `Status: ${state.filterCorruption}`, () => { state.filterCorruption = "any"; }],
    [state.filterMinSockets > 0, `Sockets: ${state.filterMinSockets}+`, () => { state.filterMinSockets = 0; }],
    [state.filterPriceMin !== null, `Min: ${state.filterPriceMin} ex`, () => { state.filterPriceMin = null; }],
    [state.filterPriceMax !== null, `Max: ${state.filterPriceMax} ex`, () => { state.filterPriceMax = null; }],
    [state.filterMinDealScore !== null, `Score >= ${state.filterMinDealScore}`, () => { state.filterMinDealScore = null; }],
    [state.filterMinFitScore !== null, `Fit >= ${state.filterMinFitScore}`, () => { state.filterMinFitScore = null; }],
    [state.filterMaxRollTop !== null, `Top <= ${state.filterMaxRollTop}%`, () => { state.filterMaxRollTop = null; }],
    [state.filterMaxAgeHours !== null, `Age <= ${state.filterMaxAgeHours}h`, () => { state.filterMaxAgeHours = null; }],
    [state.filterModHash && state.filterModMin !== null, `${getModLabel(state.filterModHash)} >= ${state.filterModMin}`, () => { state.filterModHash = ""; state.filterModMin = null; }],
  ].filter(([on]) => Boolean(on));

  while (wrap.firstChild) wrap.removeChild(wrap.firstChild);
  wrap.hidden = specs.length === 0;
  specs.forEach(([, label, clearFn]) => {
    const node = el("span", "filter-chip");
    node.appendChild(el("span", "", label));
    const btn = el("button", "filter-chip-x", "×");
    btn.type = "button";
    btn.setAttribute("aria-label", `Remove filter ${label}`);
    btn.addEventListener("click", () => { clearFn(); saveUiPrefs(); syncSidebarInputsFromState(); onChange?.(); });
    node.appendChild(btn);
    wrap.appendChild(node);
  });
}

export function syncSidebarInputsFromState() {
  const vals = {
    "filter-search-text": state.filterQuery, "filter-league": state.filterLeague,
    "filter-watchlist": state.filterItemName ? "item:" + state.filterItemName : state.filterSearchId,
    "filter-corruption": state.filterCorruption || "any", "filter-sockets": state.filterMinSockets || 0,
    "filter-price-min": state.filterPriceMin, "filter-price-max": state.filterPriceMax,
    "filter-min-score": state.filterMinDealScore, "filter-min-fit": state.filterMinFitScore,
    "filter-max-roll": state.filterMaxRollTop, "filter-max-age": state.filterMaxAgeHours,
    "filter-mod-select": state.filterModHash, "filter-mod-min": state.filterModMin,
    "filter-limit": clampLimit(state.filterLimit),
  };
  Object.entries(vals).forEach(([id, v]) => { const n = document.getElementById(id); if (n) n.value = v ?? ""; });
  [["chk-deals-only", state.filterDealsOnly], ["chk-flagged-only", state.filterFlaggedOnly]]
    .forEach(([id, v]) => { const n = document.getElementById(id); if (n) n.checked = Boolean(v); });
  const tg = document.getElementById("filter-tier-group");
  if (tg) tg.querySelectorAll(".seg-btn").forEach((b) => b.classList.toggle("active", Number(b.getAttribute("data-min-tier") || "0") === state.filterMinTier));
}

export function applyLayoutPrefs() {
  document.getElementById("monitor-layout")?.classList.toggle("sidebar-collapsed", Boolean(state.sidebarCollapsed));
  const tb = document.getElementById("btn-toggle-sidebar");
  if (tb) { tb.setAttribute("aria-expanded", String(!state.sidebarCollapsed)); tb.classList.toggle("btn-active", !state.sidebarCollapsed); }
  document.getElementById("feed-table")?.classList.toggle("feed-compact", Boolean(state.compactRows));
  const db = document.getElementById("btn-density");
  if (db) { db.setAttribute("aria-pressed", String(Boolean(state.compactRows))); db.classList.toggle("btn-active", Boolean(state.compactRows)); }
}

export function updateSortIndicators() {
  document.querySelectorAll("#feed-table thead th.sortable[data-sort]").forEach((th) => {
    const active = th.getAttribute("data-sort") === state.sortCol;
    th.classList.toggle("sorted", active);
    th.setAttribute("aria-sort", active ? (state.sortDir === "asc" ? "ascending" : "descending") : "none");
    const ind = th.querySelector(".sort-ind");
    if (ind) ind.textContent = active ? (state.sortDir === "asc" ? "▲" : "▼") : "";
  });
}

export function bindFeedSorting(onSortChange) {
  document.querySelector("#feed-table thead")?.addEventListener("click", (ev) => {
    const th = ev.target.closest("th.sortable[data-sort]");
    const col = th?.getAttribute("data-sort");
    if (!col) return;
    state.sortDir = state.sortCol === col ? (state.sortDir === "asc" ? "desc" : "asc") : (DEFAULT_ASC_COLS.has(col) ? "asc" : "desc");
    state.sortCol = col;
    saveUiPrefs();
    updateSortIndicators();
    onSortChange?.();
  });
  updateSortIndicators();
}

export function bindSidebarControls({ onFilterChange = () => {}, onLimitChange = () => {}, onReset = () => {} } = {}) {
  const sched = () => { if (debounceTimer) clearTimeout(debounceTimer); debounceTimer = setTimeout(() => onFilterChange({ reload: false }), 120); };
  const bindIn = (id, fn) => document.getElementById(id)?.addEventListener("input", (e) => { fn(e.target.value); sched(); });
  const bindCh = (id, fn, reload = false) => document.getElementById(id)?.addEventListener("change", (e) => { fn(e.target.value); saveUiPrefs(); onFilterChange({ reload }); });
  const bindCk = (id, fn) => document.getElementById(id)?.addEventListener("change", (e) => { fn(Boolean(e.target.checked)); saveUiPrefs(); onFilterChange({ reload: false }); });

  bindIn("filter-search-text", (v) => { state.filterQuery = v || ""; });
  bindCh("filter-league", (v) => { state.filterLeague = v || ""; }, true);
  bindCh("filter-watchlist", (v) => {
    state.filterItemName = v.startsWith("item:") ? v.slice(5) : "";
    state.filterSearchId = v.startsWith("item:") ? "" : (v || "");
    syncModFilterOptions();
  }, true);
  bindCk("chk-deals-only", (v) => { state.filterDealsOnly = v; });
  bindCk("chk-flagged-only", (v) => { state.filterFlaggedOnly = v; });
  bindCh("filter-corruption", (v) => { state.filterCorruption = v || "any"; });
  bindCh("filter-sockets", (v) => { state.filterMinSockets = Math.max(0, Number(v) || 0); });
  bindIn("filter-price-min", (v) => { state.filterPriceMin = parseOptNum(v); });
  bindIn("filter-price-max", (v) => { state.filterPriceMax = parseOptNum(v); });
  bindIn("filter-min-score", (v) => { state.filterMinDealScore = parseOptNum(v); });
  bindIn("filter-min-fit", (v) => { state.filterMinFitScore = parseOptNum(v); });
  bindIn("filter-max-roll", (v) => { state.filterMaxRollTop = parseOptNum(v); });
  bindCh("filter-max-age", (v) => { state.filterMaxAgeHours = parseOptNum(v); });
  bindCh("filter-mod-select", (v) => { state.filterModHash = v || ""; });
  bindIn("filter-mod-min", (v) => { state.filterModMin = parseOptNum(v); });

  const tg = document.getElementById("filter-tier-group");
  tg?.addEventListener("click", (ev) => {
    const btn = ev.target.closest(".seg-btn");
    if (!btn) return;
    const next = Number(btn.getAttribute("data-min-tier") || "0");
    state.filterMinTier = Number.isFinite(next) ? next : 0;
    tg.querySelectorAll(".seg-btn").forEach((n) => n.classList.toggle("active", n === btn));
    saveUiPrefs();
    onFilterChange({ reload: true });
  });
  document.getElementById("filter-limit")?.addEventListener("change", (e) => {
    state.filterLimit = clampLimit(e.target.value);
    saveUiPrefs();
    onLimitChange();
  });
  document.getElementById("btn-reset-filters")?.addEventListener("click", () => {
    if (debounceTimer) clearTimeout(debounceTimer);
    resetFeedFilters();
    syncSidebarInputsFromState();
    syncModFilterOptions();
    onReset();
  });
}
