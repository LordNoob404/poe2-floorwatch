export const MAX_FEED_EVENTS = 250;
export const BROWSER_ALERTS_KEY = "poe2_floorwatch_browser_alerts";
export const UI_PREFS_KEY = "poe2_floorwatch_ui_prefs_v1";

export function loadBrowserAlertsPref() {
  try {
    return window.localStorage.getItem(BROWSER_ALERTS_KEY) === "1";
  } catch (_err) {
    return false;
  }
}

export function saveBrowserAlertsPref(enabled) {
  try {
    window.localStorage.setItem(BROWSER_ALERTS_KEY, enabled ? "1" : "0");
  } catch (_err) {
    // ignore storage errors
  }
}

function clampLimit(val) {
  const n = Math.round(Number(val));
  if (!Number.isFinite(n)) return 100;
  return Math.max(20, Math.min(500, n));
}

export const state = {
  watchlists: [],
  watchlistById: new Map(),
  events: [],
  filterSearchId: "",
  filterItemName: "",
  filterLeague: "",
  filterMinTier: 0,
  filterLimit: 100,
  sortCol: "received_at",
  sortDir: "desc",
  filterDealsOnly: false,
  filterFlaggedOnly: false,
  filterCorruption: "any",
  filterMinSockets: 0,
  filterPriceMin: null,
  filterPriceMax: null,
  filterMinDealScore: null,
  filterMinFitScore: null,
  filterMaxRollTop: null,
  filterMaxAgeHours: null,
  filterModHash: "",
  filterModMin: null,
  filterQuery: "",
  feedPaused: false,
  pausedQueue: [],
  compactRows: false,
  sidebarCollapsed: false,
  bucketSort: {},
  expandedKeys: new Set(),
  expandedBucketIds: new Set(),
  muted: false,
  browserAlerts: loadBrowserAlertsPref(),
  audioCtx: null,
  fx: null,
  sse: null,
  reconnectTimer: null,
  reconnectAttempt: 0,
};

export function loadUiPrefs() {
  try {
    const raw = window.localStorage.getItem(UI_PREFS_KEY);
    if (!raw) return;
    const p = JSON.parse(raw);
    if (!p || typeof p !== "object") return;
    if (p.filterLimit !== undefined) state.filterLimit = clampLimit(p.filterLimit);
    if (typeof p.sortCol === "string" && p.sortCol) state.sortCol = p.sortCol;
    if (p.sortDir === "asc" || p.sortDir === "desc") state.sortDir = p.sortDir;
    if (typeof p.compactRows === "boolean") state.compactRows = p.compactRows;
    if (typeof p.sidebarCollapsed === "boolean") state.sidebarCollapsed = p.sidebarCollapsed;
    if (typeof p.filterDealsOnly === "boolean") state.filterDealsOnly = p.filterDealsOnly;
    if (typeof p.filterFlaggedOnly === "boolean") state.filterFlaggedOnly = p.filterFlaggedOnly;
    if (typeof p.filterCorruption === "string") state.filterCorruption = p.filterCorruption;
    if (Number.isFinite(Number(p.filterMinSockets))) state.filterMinSockets = Math.max(0, Number(p.filterMinSockets));
    if (typeof p.filterMinTier === "number") state.filterMinTier = Math.max(0, Math.min(3, p.filterMinTier));
  } catch (_err) {
    // ignore corrupt prefs
  }
}

export function saveUiPrefs() {
  try {
    window.localStorage.setItem(
      UI_PREFS_KEY,
      JSON.stringify({
        filterLimit: clampLimit(state.filterLimit),
        sortCol: state.sortCol,
        sortDir: state.sortDir,
        compactRows: state.compactRows,
        sidebarCollapsed: state.sidebarCollapsed,
        filterDealsOnly: state.filterDealsOnly,
        filterFlaggedOnly: state.filterFlaggedOnly,
        filterCorruption: state.filterCorruption,
        filterMinSockets: state.filterMinSockets,
        filterMinTier: state.filterMinTier,
      })
    );
  } catch (_err) {
    // ignore storage errors
  }
}

export function resetFeedFilters() {
  state.filterSearchId = "";
  state.filterItemName = "";
  state.filterLeague = "";
  state.filterMinTier = 0;
  state.filterDealsOnly = false;
  state.filterFlaggedOnly = false;
  state.filterCorruption = "any";
  state.filterMinSockets = 0;
  state.filterPriceMin = null;
  state.filterPriceMax = null;
  state.filterMinDealScore = null;
  state.filterMinFitScore = null;
  state.filterMaxRollTop = null;
  state.filterMaxAgeHours = null;
  state.filterModHash = "";
  state.filterModMin = null;
  state.filterQuery = "";
  saveUiPrefs();
}

export function hitKey(hit) {
  return `${hit.search_id || ""}:${hit.listing_id || ""}:${hit.listed_raw || ""}`;
}

export function updateWatchlistState(updated) {
  if (!updated || !updated.search_id) {
    return;
  }
  const idx = state.watchlists.findIndex(function (item) {
    return item.search_id === updated.search_id;
  });
  if (idx >= 0) {
    state.watchlists[idx] = updated;
  } else {
    state.watchlists.push(updated);
  }
  state.watchlistById.set(updated.search_id, updated);
}

export function pruneExpandedKeys() {
  const validKeys = new Set();
  state.events.forEach(function (item) {
    validKeys.add(hitKey(item));
  });
  state.expandedKeys.forEach(function (k) {
    if (!validKeys.has(k)) {
      state.expandedKeys.delete(k);
    }
  });
}
