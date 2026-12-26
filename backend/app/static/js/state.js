export const MAX_FEED_EVENTS = 250;
export const BROWSER_ALERTS_KEY = "poe2_floorwatch_browser_alerts";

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

export const state = {
  watchlists: [],
  watchlistById: new Map(),
  events: [],
  filterSearchId: "",
  filterItemName: "",
  filterLeague: "",
  filterMinTier: 0,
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
