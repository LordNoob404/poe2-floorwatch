import { apiJson, el, showToast } from "./api.js";
import { loadEvents, renderFeed } from "./feed.js";
import { fmtPctFraction } from "./format.js";
import { state, updateWatchlistState } from "./state.js";
import { buildWatchlistCard } from "./watchlist_card.js";

export function syncWatchlistFilterOptions() {
  const select = document.getElementById("filter-watchlist");
  if (!select) return;
  const currentValue = state.filterItemName ? "item:" + state.filterItemName : state.filterSearchId || "";
  while (select.firstChild) select.removeChild(select.firstChild);
  const allOpt = el("option", "", "All items");
  allOpt.value = "";
  select.appendChild(allOpt);

  // Group shared unique item names at the top
  const itemGroups = new Map();
  state.watchlists.forEach((wl) => {
    if (wl.item_group && String(wl.item_group).startsWith("unique:") && wl.item_name) {
      const key = String(wl.item_name);
      itemGroups.set(key, (itemGroups.get(key) || 0) + 1);
    }
  });
  if (itemGroups.size > 0) {
    const grpItems = el("optgroup", "", "");
    grpItems.label = "By Item Name (All Searches)";
    Array.from(itemGroups.entries())
      .sort((a, b) => a[0].localeCompare(b[0]))
      .forEach(([name, count]) => {
        const opt = el("option", "", count > 1 ? `${name} (All ${count} searches)` : `${name} (All searches)`);
        opt.value = "item:" + name;
        grpItems.appendChild(opt);
      });
    select.appendChild(grpItems);
  }

  const grpSearches = el("optgroup", "", "");
  grpSearches.label = "By Individual Search";
  state.watchlists.forEach((wl) => {
    const opt = el("option", "", wl.label || wl.search_id);
    opt.value = wl.search_id;
    grpSearches.appendChild(opt);
  });
  select.appendChild(grpSearches);

  const exists = !currentValue
    ? true
    : currentValue.startsWith("item:")
      ? itemGroups.has(currentValue.slice(5))
      : state.watchlists.some((wl) => wl.search_id === currentValue);
  select.value = exists ? currentValue : "";
  if (!exists && currentValue) {
    state.filterSearchId = "";
    state.filterItemName = "";
  }
}

export function makeThresholdInput(labelText, value, step) {
  const wrap = el("label", "input-label");
  wrap.appendChild(el("span", "", labelText));
  const input = el("input", "num-input");
  input.type = "number";
  input.step = step || "0.5";
  input.min = "0";
  input.value = String(value);
  wrap.appendChild(input);
  return { wrap, input };
}

export async function retrainWatchlist(searchId, btn) {
  if (btn) { btn.disabled = true; btn.textContent = "Training..."; }
  try {
    const res = await apiJson("/api/watchlists/" + encodeURIComponent(searchId) + "/retrain", { method: "POST" });
    const mdapeText = typeof res.cv_mdape === "number" && Number.isFinite(res.cv_mdape)
      ? `, MdAPE ${fmtPctFraction(res.cv_mdape)}`
      : "";
    if (res.promoted === false) {
      showToast(`Kept stronger champion model (${res.promotion_reason || "challenger regressed"})`, "warn");
    } else {
      showToast(`Retrained ${searchId}: ${res.model_mode} (${res.sample_count} samples${mdapeText})`, "ok");
    }
    await loadWatchlists();
  } catch (err) {
    showToast("Re-train failed: " + err.message, "err");
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "Re-Train"; }
  }
}

export async function deleteWatchlist(wl, btn) {
  const label = wl.label || wl.search_id;
  if (!window.confirm(`Delete watchlist "${label}" (${wl.search_id}) and its stored data?`)) return;
  if (btn) { btn.disabled = true; btn.textContent = "Deleting..."; }
  try {
    await apiJson("/api/watchlists/" + encodeURIComponent(wl.search_id), { method: "DELETE" });
    state.watchlists = state.watchlists.filter((item) => item.search_id !== wl.search_id);
    state.watchlistById.delete(wl.search_id);
    state.expandedBucketIds.delete(wl.search_id);
    if (state.bucketSort) delete state.bucketSort[wl.search_id];
    syncWatchlistFilterOptions();
    renderWatchlists();
    await loadEvents();
    showToast("Deleted watchlist " + label, "ok");
  } catch (err) {
    showToast("Delete failed: " + err.message, "err");
    if (btn) { btn.disabled = false; btn.textContent = "Delete"; }
  }
}

export async function toggleModPolarity(hit, mod, btn) {
  const wl = state.watchlistById.get(hit.search_id);
  if (!wl || !mod.stat_hash) return;
  const existing = (wl.config || {}).polarity_overrides || {};
  const nextPolarity = existing[mod.stat_hash] === "lower" ? "higher" : "lower";
  const merged = Object.assign({}, existing, { [mod.stat_hash]: nextPolarity });
  btn.disabled = true;
  try {
    const updated = await apiJson("/api/watchlists/" + encodeURIComponent(hit.search_id) + "/config", {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ polarity_overrides: merged }),
    });
    updateWatchlistState(updated);
    renderWatchlists();
    renderFeed();
    showToast(`Set ${mod.label || mod.stat_hash} polarity to ${nextPolarity}`, "ok", {
      label: "Retrain now",
      onClick: () => retrainWatchlist(hit.search_id, null),
    });
  } catch (err) {
    showToast("Failed to update polarity: " + err.message, "err");
    btn.disabled = false;
  }
}

function pickPrimaryWatchlist(items) {
  const sorted = items.slice().sort((a, b) => {
    const countDiff = (Number(b.listing_count) || 0) - (Number(a.listing_count) || 0);
    if (countDiff !== 0) return countDiff;
    const tA = a.last_bootstrapped_at ? Date.parse(a.last_bootstrapped_at) || 0 : 0;
    const tB = b.last_bootstrapped_at ? Date.parse(b.last_bootstrapped_at) || 0 : 0;
    if (tB !== tA) return tB - tA;
    return String(a.search_id || "").localeCompare(String(b.search_id || ""));
  });
  return { primary: sorted[0], siblings: sorted.slice(1) };
}

export function renderWatchlists() {
  const grid = document.getElementById("watchlists-grid");
  const countEl = document.getElementById("watchlist-count");
  countEl.textContent = state.watchlists.length + (state.watchlists.length === 1 ? " watchlist" : " watchlists");
  while (grid.firstChild) grid.removeChild(grid.firstChild);
  if (state.watchlists.length === 0) {
    grid.appendChild(el("div", "empty-state", "No watchlists bootstrapped yet. Open a PoE2 trade search with the extension to begin."));
    return;
  }

  const grouped = new Map();
  state.watchlists.forEach((wl) => {
    const isShared = Boolean(wl.item_group && String(wl.item_group).startsWith("unique:"));
    const gKey = isShared ? (wl.league || "") + "|" + wl.item_group : "solo|" + wl.search_id;
    if (!grouped.has(gKey)) {
      grouped.set(gKey, {
        shared: isShared,
        itemName: wl.item_name || "",
        league: wl.league || "",
        poolCount: typeof wl.pool_listing_count === "number" ? wl.pool_listing_count : wl.listing_count || 0,
        items: [],
      });
    }
    const entry = grouped.get(gKey);
    entry.items.push(wl);
    if (typeof wl.pool_listing_count === "number" && wl.pool_listing_count > entry.poolCount) {
      entry.poolCount = wl.pool_listing_count;
    }
  });

  const deps = { makeThresholdInput, retrainWatchlist, deleteWatchlist, onSaved: renderWatchlists };
  grouped.forEach((group) => {
    if (group.shared && group.itemName) {
      const banner = el("div", "wl-group-banner");
      const searchWord = group.items.length === 1 ? "search" : "searches";
      banner.append(
        el("strong", "wl-group-title", group.itemName),
        el("span", "wl-group-meta mono", `${group.league || "—"} · ${group.poolCount} pooled unique listings across ${group.items.length} ${searchWord}`)
      );
      grid.appendChild(banner);
    }
    if (group.shared && group.items.length > 1) {
      const { primary, siblings } = pickPrimaryWatchlist(group.items);
      grid.appendChild(buildWatchlistCard(primary, deps));
      const sibDrawer = el("details", "wl-siblings-drawer");
      sibDrawer.appendChild(el("summary", "wl-siblings-summary", `Sibling searches sharing this pool (${siblings.length})`));
      const sibGrid = el("div", "wl-siblings-grid");
      siblings.forEach((wl) => sibGrid.appendChild(buildWatchlistCard(wl, deps)));
      sibDrawer.appendChild(sibGrid);
      grid.appendChild(sibDrawer);
    } else {
      group.items.forEach((wl) => grid.appendChild(buildWatchlistCard(wl, deps)));
    }
  });
}

export async function loadWatchlists() {
  try {
    const data = await apiJson("/api/watchlists");
    state.watchlists = Array.isArray(data) ? data : [];
    state.watchlistById = new Map();
    state.watchlists.forEach((wl) => state.watchlistById.set(wl.search_id, wl));
    syncWatchlistFilterOptions();
    renderWatchlists();
  } catch (err) {
    showToast("Failed to load watchlists: " + err.message, "err");
  }
}
