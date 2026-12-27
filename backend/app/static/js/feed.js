import { apiJson, el, safeHttpUrl, showToast } from "./api.js";
import { buildDetailRow, DEAL_SCORE_TIP } from "./feed_detail.js";
import {
  hitMatchesAllFilters,
  renderActiveFilterChips,
  sortEvents,
  syncModFilterOptions,
  updateSortIndicators,
} from "./feed_filters.js";
import {
  dealScoreBadgeClass,
  fmtDealScore,
  fmtExalt,
  fmtListingAge,
  fmtPctFraction,
  fmtSignedExalt,
  fmtTimeShort,
  fmtTopPct,
} from "./format.js";
import { fmtModeLabel, fmtModeTitle } from "./humanize.js";
import { hitKey, MAX_FEED_EVENTS, pruneExpandedKeys, state } from "./state.js";

function clampLimit(val) {
  const n = Math.round(Number(val));
  return Number.isFinite(n) ? Math.max(20, Math.min(500, n)) : 100;
}

function dedupeInsert(list, hit, cap) {
  const key = hitKey(hit);
  const crossDedupe = !state.filterSearchId;
  const idx = list.findIndex((item) => {
    if (hitKey(item) === key) return true;
    return crossDedupe && item.listing_id && item.listing_id === hit.listing_id && item.listed_raw === hit.listed_raw;
  });
  if (idx >= 0) list.splice(idx, 1);
  list.unshift(hit);
  if (list.length > cap) list.length = cap;
}

export function updatePausedPill() {
  const pill = document.getElementById("paused-pill");
  const pauseBtn = document.getElementById("btn-pause-feed");
  const n = Array.isArray(state.pausedQueue) ? state.pausedQueue.length : 0;
  if (pill) {
    pill.hidden = !state.feedPaused || n === 0;
    pill.textContent = `${n} new — apply`;
  }
  if (pauseBtn) {
    pauseBtn.textContent = state.feedPaused ? "Resume" : "Pause";
    pauseBtn.setAttribute("aria-pressed", String(Boolean(state.feedPaused)));
    pauseBtn.classList.toggle("btn-active", Boolean(state.feedPaused));
  }
}

export function flushPausedQueue() {
  const queued = Array.isArray(state.pausedQueue) ? state.pausedQueue.slice().reverse() : [];
  state.pausedQueue = [];
  const cap = Math.max(MAX_FEED_EVENTS, clampLimit(state.filterLimit));
  queued.forEach((hit) => dedupeInsert(state.events, hit, cap));
  updatePausedPill();
  pruneExpandedKeys();
  syncModFilterOptions();
  renderFeed();
}

export function resolveHitLeague(hit) {
  if (!hit || !hit.search_id) {
    return "";
  }
  const wl = state.watchlistById.get(hit.search_id);
  return wl && wl.league ? String(wl.league).trim() : "";
}

export function syncLeagueFilterOptions() {
  const select = document.getElementById("filter-league");
  if (!select) {
    return false;
  }
  const wrap = document.getElementById("filter-league-wrap");
  const leagueDisplay = new Map();
  state.watchlists.forEach(function (wl) {
    const raw = wl && wl.league ? String(wl.league).trim() : "";
    if (!raw) {
      return;
    }
    const key = raw.toLowerCase();
    if (!leagueDisplay.has(key)) {
      leagueDisplay.set(key, raw);
    }
  });
  const leagues = Array.from(leagueDisplay.values()).sort(function (a, b) {
    return a.localeCompare(b);
  });
  const show = leagues.length > 1;
  const prev = state.filterLeague || "";
  const prevKey = prev.toLowerCase();

  while (select.firstChild) {
    select.removeChild(select.firstChild);
  }
  const allOpt = el("option", "", "All leagues");
  allOpt.value = "";
  select.appendChild(allOpt);
  leagues.forEach(function (lg) {
    const opt = el("option", "", lg);
    opt.value = lg;
    select.appendChild(opt);
  });

  let changed = false;
  if (show && prev && leagueDisplay.has(prevKey)) {
    select.value = leagueDisplay.get(prevKey);
    state.filterLeague = select.value;
  } else {
    select.value = "";
    if (prev) {
      state.filterLeague = "";
      changed = true;
    }
  }

  select.classList.toggle("hidden", !show);
  select.hidden = !show;
  if (wrap) {
    wrap.hidden = !show;
  }
  return changed;
}

export function eventMatchesFilter(hit) {
  return hitMatchesAllFilters(hit, resolveHitLeague);
}

export function renderFeed() {
  const tbody = document.getElementById("feed-tbody");
  const countEl = document.getElementById("feed-count");
  const filtered = sortEvents(state.events.filter(eventMatchesFilter));

  updateSortIndicators();
  renderActiveFilterChips(renderFeed);

  const label = filtered.length === 1 ? " hit" : " hits";
  countEl.textContent = filtered.length !== state.events.length
    ? `${filtered.length} / ${state.events.length}${label}` : `${filtered.length}${label}`;
  countEl.title = `${state.events.length} loaded in memory`;

  while (tbody.firstChild) tbody.removeChild(tbody.firstChild);

  if (filtered.length === 0) {
    const emptyTr = el("tr", "empty-row");
    const emptyTd = el("td", "", "No hits match the current filter.");
    emptyTd.colSpan = 11;
    emptyTr.appendChild(emptyTd);
    tbody.appendChild(emptyTr);
    return;
  }

  filtered.forEach(function (hit) {
    const key = hitKey(hit);
    const tier = Math.max(0, Math.min(3, Number(hit.tier) || 0));
    const isExpanded = state.expandedKeys.has(key);

    const tr = el("tr", `hit-row tier-${tier}${isExpanded ? " expanded" : ""}`);
    tr.addEventListener("click", function () {
      if (state.expandedKeys.has(key)) {
        state.expandedKeys.delete(key);
      } else {
        state.expandedKeys.add(key);
      }
      renderFeed();
    });

    // Time / Listed
    const timeTd = el("td", "mono");
    timeTd.appendChild(el("div", "", fmtTimeShort(hit.received_at)));
    const rowAge = fmtListingAge(hit.indexed_at, hit.listing_age_hours);
    if (rowAge.text !== "—") {
      const ageLine = el("div", "age-sub " + rowAge.cls, "Listed " + rowAge.text);
      if (hit.indexed_at) {
        ageLine.title = "Indexed at: " + hit.indexed_at;
      }
      timeTd.appendChild(ageLine);
    }
    tr.appendChild(timeTd);

    // Item + Base
    const itemTd = el("td");
    const itemCell = el("div", "item-cell");
    const nameLine = el("div", "item-name-line");
    nameLine.appendChild(el("span", "item-name", hit.item_name || "Unknown Item"));
    if (hit.identified === false) {
      nameLine.appendChild(el("span", "badge badge-unid", "UNID"));
    }
    if (hit.corrupted) {
      nameLine.appendChild(el("span", "badge badge-corr", "CORR"));
    }
    if (typeof hit.deal_score === "number" && Number.isFinite(hit.deal_score)) {
      const dsBadge = el(
        "span",
        "badge mono " + dealScoreBadgeClass(hit.deal_score),
        fmtDealScore(hit.deal_score)
      );
      dsBadge.title = "Deal Score — " + DEAL_SCORE_TIP;
      dsBadge.setAttribute("aria-label", "Deal Score " + fmtDealScore(hit.deal_score) + ". " + DEAL_SCORE_TIP);
      nameLine.appendChild(dsBadge);
    }
    if (typeof hit.player_fit_score === "number" && Number.isFinite(hit.player_fit_score)) {
      const fitVal = Math.round(hit.player_fit_score);
      const fitCls = fitVal >= 75 ? "badge-fit-high" : fitVal >= 45 ? "badge-fit-mid" : "badge-fit-low";
      const fitBadge = el("span", "badge mono " + fitCls, "Fit " + fitVal);
      const minNote = typeof hit.meets_desired_mins === "boolean"
        ? (hit.meets_desired_mins ? " (mins pass)" : " (mins fail)")
        : "";
      fitBadge.title = `Player Fit Score: ${fitVal}/100${minNote}`;
      nameLine.appendChild(fitBadge);
    }
    if (typeof hit.confidence_score === "number" && Number.isFinite(hit.confidence_score)) {
      const cVal = Math.round(hit.confidence_score);
      const cBand = hit.confidence_band || (cVal >= 70 ? "high" : cVal >= 45 ? "medium" : "low");
      const cCls = cBand === "high" ? "badge-fit-high" : cBand === "medium" ? "badge-fit-mid" : "badge-fit-low";
      const cBadge = el("span", "badge mono " + cCls, `Conf ${cVal}%`);
      const reasons = Array.isArray(hit.confidence_reasons) && hit.confidence_reasons.length > 0 ? " — " + hit.confidence_reasons.join("; ") : "";
      cBadge.title = `Estimate Confidence: ${cVal}% (${cBand})${reasons}`;
      nameLine.appendChild(cBadge);
    }
    if (hit.focus_mode_active) {
      const fBadge = el("span", "badge badge-dual", "FOCUS");
      fBadge.title = "Dominant-Stat Focus Mode: Pareto and roll percentiles scored only on pinned desired stats.";
      nameLine.appendChild(fBadge);
    }
    if (hit.new_market_high_roll) {
      nameLine.appendChild(el("span", "badge badge-high-roll", "NEW HIGH"));
    }
    if (hit.fx_status && hit.fx_status !== "ok") {
      nameLine.appendChild(el("span", "badge badge-warn", hit.fx_status));
    }
    const rowWl = state.watchlistById.get(hit.search_id);
    const rowFindUrl = safeHttpUrl(hit.direct_trade_url) || (rowWl ? safeHttpUrl(rowWl.search_url) : null);
    if (rowFindUrl) {
      const findLink = el("a", "find-link", "Find ↗");
      findLink.href = rowFindUrl;
      findLink.target = "_blank";
      findLink.rel = "noopener noreferrer";
      findLink.title = hit.direct_trade_url
        ? "Open direct seller/item search on PoE2 Trade"
        : "Open watchlist search on PoE2 Trade";
      findLink.addEventListener("click", function (ev) {
        ev.stopPropagation();
      });
      nameLine.appendChild(findLink);
    }
    itemCell.appendChild(nameLine);
    itemCell.appendChild(el("span", "item-base", hit.base_type || ""));
    itemTd.appendChild(itemCell);
    tr.appendChild(itemTd);

    // Listed (raw + ex + optional net after rune value + price-cut badge)
    const listedTd = el("td", "num");
    listedTd.appendChild(el("div", "listed-raw mono", hit.listed_raw || "—"));
    listedTd.appendChild(el("div", "listed-ex mono", fmtExalt(hit.listed_exalt)));
    if (hit.price_drops_count > 0 && typeof hit.price_cut_pct === "number" && hit.price_cut_pct > 0) {
      const cutPct = Math.round(hit.price_cut_pct);
      const cutBadge = el("span", "badge badge-price-cut mono", `Cut -${cutPct}%`);
      const fromTxt = typeof hit.initial_price_exalt === "number" ? ` from ${fmtExalt(hit.initial_price_exalt)}` : "";
      cutBadge.title = `Motivated seller: ${hit.price_drops_count} price drop(s), -${hit.price_cut_pct.toFixed(1)}%${fromTxt}`;
      listedTd.appendChild(cutBadge);
    }
    if (
      typeof hit.net_price_exalt === "number" &&
      Number.isFinite(hit.net_price_exalt) &&
      hit.socketed_value_exalt > 0
    ) {
      const netLine = el("div", "listed-net mono", "net " + fmtExalt(hit.net_price_exalt));
      netLine.title = `Net price after socketed rune value (-${fmtExalt(hit.socketed_value_exalt)})`;
      listedTd.appendChild(netLine);
    }
    tr.appendChild(listedTd);

    // Floors
    tr.appendChild(el("td", "num mono", fmtExalt(hit.pareto_floor_exalt)));
    tr.appendChild(el("td", "num mono", fmtExalt(hit.model_floor_exalt)));
    tr.appendChild(el("td", "num mono", fmtExalt(hit.effective_floor_exalt)));

    // Discount %
    const discClass =
      typeof hit.discount_pct === "number"
        ? hit.discount_pct > 0
          ? "num mono discount-pos"
          : hit.discount_pct < 0
            ? "num mono discount-neg"
            : "num mono"
        : "num mono";
    tr.appendChild(el("td", discClass, fmtPctFraction(hit.discount_pct)));

    // Savings & Roll Top %
    tr.appendChild(el("td", "num mono", fmtSignedExalt(hit.abs_savings_exalt)));
    tr.appendChild(el("td", "num mono", fmtTopPct(hit.roll_top_pct)));

    // Mode badge
    const modeTd = el("td");
    const mode = hit.mode || "pareto_only";
    const modeBadge = el("span", "badge " + (mode === "dual" ? "badge-dual" : "badge-pareto"), fmtModeLabel(mode));
    modeBadge.title = fmtModeTitle(mode);
    modeTd.appendChild(modeBadge);
    tr.appendChild(modeTd);

    // Tier badge
    const tierTd = el("td");
    tierTd.appendChild(el("span", "badge badge-tier-" + tier, "T" + tier));
    tr.appendChild(tierTd);

    tbody.appendChild(tr);

    if (isExpanded) {
      tbody.appendChild(buildDetailRow(hit));
    }
  });
}

export function upsertEvent(hit) {
  if (!hit || typeof hit !== "object") return;
  if (state.filterLeague && resolveHitLeague(hit).toLowerCase() !== state.filterLeague.toLowerCase()) return;
  if (state.feedPaused) {
    if (!Array.isArray(state.pausedQueue)) state.pausedQueue = [];
    dedupeInsert(state.pausedQueue, hit, 500);
    updatePausedPill();
    return;
  }
  dedupeInsert(state.events, hit, Math.max(MAX_FEED_EVENTS, clampLimit(state.filterLimit)));
  pruneExpandedKeys();
  syncModFilterOptions();
  renderFeed();
}

export async function loadEvents() {
  try {
    const params = new URLSearchParams();
    if (state.filterItemName) params.set("item_name", state.filterItemName);
    else if (state.filterSearchId) params.set("search_id", state.filterSearchId);
    const league = state.filterLeague ? String(state.filterLeague).trim() : "";
    if (league) params.set("league", league);
    params.set("min_tier", String(state.filterMinTier ?? 0));
    params.set("limit", String(clampLimit(state.filterLimit)));
    const data = await apiJson("/api/events?" + params.toString());
    state.events = Array.isArray(data) ? data : [];
    pruneExpandedKeys();
    syncModFilterOptions();
    renderFeed();
  } catch (err) {
    showToast("Failed to load events: " + err.message, "err");
  }
}
