import { el, fetchEvents, safeHttpUrl, showToast } from "./api.js";
import { buildDetailRow, DEAL_SCORE_TIP, makeInfoTip } from "./feed_detail.js";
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
import { hitKey, MAX_FEED_EVENTS, pruneExpandedKeys, state } from "./state.js";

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
  if (state.filterLeague) {
    const hitLeague = resolveHitLeague(hit);
    if (hitLeague.toLowerCase() !== state.filterLeague.toLowerCase()) {
      return false;
    }
  }
  if (state.filterItemName) {
    if (String(hit.item_name || "").toLowerCase() !== state.filterItemName.toLowerCase()) {
      return false;
    }
  } else if (state.filterSearchId && hit.search_id !== state.filterSearchId) {
    return false;
  }
  if ((hit.tier || 0) < state.filterMinTier) {
    return false;
  }
  return true;
}

export function renderFeed() {
  const tbody = document.getElementById("feed-tbody");
  const countEl = document.getElementById("feed-count");
  const filtered = state.events.filter(eventMatchesFilter);

  countEl.textContent = filtered.length + (filtered.length === 1 ? " hit" : " hits");

  while (tbody.firstChild) {
    tbody.removeChild(tbody.firstChild);
  }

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
      nameLine.appendChild(makeInfoTip(DEAL_SCORE_TIP, "info-tip-down"));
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

    // Listed (raw + ex + optional net after rune value)
    const listedTd = el("td", "num");
    listedTd.appendChild(el("div", "listed-raw mono", hit.listed_raw || "—"));
    listedTd.appendChild(el("div", "listed-ex mono", fmtExalt(hit.listed_exalt)));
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
    modeTd.appendChild(
      el("span", "badge " + (mode === "dual" ? "badge-dual" : "badge-pareto"), mode)
    );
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
  if (!hit || typeof hit !== "object") {
    return;
  }
  if (state.filterLeague) {
    const hitLeague = resolveHitLeague(hit);
    if (hitLeague.toLowerCase() !== state.filterLeague.toLowerCase()) {
      return;
    }
  }
  const key = hitKey(hit);
  const crossDedupe = !state.filterSearchId;
  const existingIdx = state.events.findIndex(function (item) {
    if (hitKey(item) === key) {
      return true;
    }
    if (
      crossDedupe &&
      item.listing_id &&
      item.listing_id === hit.listing_id &&
      item.listed_raw === hit.listed_raw
    ) {
      return true;
    }
    return false;
  });
  if (existingIdx >= 0) {
    state.events.splice(existingIdx, 1);
  }
  state.events.unshift(hit);
  if (state.events.length > MAX_FEED_EVENTS) {
    state.events.length = MAX_FEED_EVENTS;
  }
  pruneExpandedKeys();
  renderFeed();
}

export async function loadEvents() {
  try {
    const data = await fetchEvents({
      searchId: state.filterSearchId,
      itemName: state.filterItemName,
      league: state.filterLeague,
      minTier: state.filterMinTier,
      limit: 100,
    });
    state.events = Array.isArray(data) ? data : [];
    pruneExpandedKeys();
    renderFeed();
  } catch (err) {
    showToast("Failed to load events: " + err.message, "err");
  }
}
