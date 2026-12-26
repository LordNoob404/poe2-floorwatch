import { apiJson, el, safeHttpUrl } from "./api.js";
import { fmtExalt } from "./format.js";
import { state } from "./state.js";

const pickerState = { initialized: false, lastFocused: null, debounceId: null, reqSeq: 0 };
const byId = (id) => document.getElementById(id);
const FOCUSABLE = 'a[href],button:not([disabled]),input:not([disabled]),select:not([disabled]),textarea:not([disabled]),[tabindex]:not([tabindex="-1"])';

function activeLeague() {
  if (state.fx && state.fx.league) return state.fx.league;
  return state.watchlists.length > 0 && state.watchlists[0].league ? state.watchlists[0].league : "";
}

function setStatus(message, isError) {
  const node = byId("picker-status");
  if (!node) return;
  node.textContent = message || "";
  node.className = "picker-status" + (isError ? " err" : "");
  node.hidden = !message;
}

function trendBadge(trendPct) {
  if (typeof trendPct !== "number" || !Number.isFinite(trendPct)) return null;
  const tone = trendPct > 0 ? "up" : trendPct < 0 ? "down" : "flat";
  const prefix = trendPct > 0 ? "+" : "";
  const pill = el("span", `mp-trend mono mp-trend-${tone}`, `${prefix}${trendPct.toFixed(1)}% 7d`);
  pill.title = "7-day poe.ninja trend";
  return pill;
}

function renderRow(item) {
  const row = el("div", "picker-row");
  const top = el("div", "picker-row-top");

  const info = el("div", "picker-item-info");
  info.appendChild(el("span", "picker-name", item.display_name || item.item_key));
  if (item.category) info.appendChild(el("span", "badge badge-neutral picker-cat", item.category));
  top.appendChild(info);

  const metrics = el("div", "picker-metrics");
  metrics.appendChild(el("span", "picker-price mono", fmtExalt(item.primary_exalt)));
  const trend = trendBadge(item.trend_7d_pct);
  if (trend) metrics.appendChild(trend);

  const mainHref = safeHttpUrl(item.trade_url);
  if (mainHref) {
    const link = el("a", "btn btn-primary btn-sm picker-open-link", "Open Trade \u2197");
    link.href = mainHref;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    metrics.appendChild(link);
  }
  top.appendChild(metrics);
  row.appendChild(top);

  const bands = Array.isArray(item.price_bands) ? item.price_bands : [];
  if (bands.length > 0) {
    const bandRow = el("div", "picker-bands");
    bands.forEach((band) => {
      const href = safeHttpUrl(band.trade_url);
      if (!href) return;
      const a = el("a", "picker-band-link", band.label || "Band");
      a.href = href;
      a.target = "_blank";
      a.rel = "noopener noreferrer";
      bandRow.appendChild(a);
    });
    if (bandRow.childNodes.length > 0) row.appendChild(bandRow);
  }
  return row;
}

function renderResults(items, query) {
  const list = byId("picker-list");
  if (!list) return;
  list.textContent = "";
  if (!Array.isArray(items) || items.length === 0) {
    setStatus(query ? `No cached poe.ninja uniques match "${query}".` : "No cached poe.ninja uniques found. Click Refresh Market first.", false);
    return;
  }
  setStatus(`Showing ${items.length} item${items.length === 1 ? "" : "s"}`, false);
  const frag = document.createDocumentFragment();
  items.forEach((item) => frag.appendChild(renderRow(item)));
  list.appendChild(frag);
}

async function fetchPicker(query) {
  const seq = ++pickerState.reqSeq;
  const params = new URLSearchParams({ limit: "30" });
  const league = activeLeague();
  if (league) params.set("league", league);
  const q = String(query || "").trim();
  if (q) params.set("q", q);
  setStatus("Searching cached poe.ninja uniques...", false);
  try {
    const items = await apiJson(`/api/market/picker?${params.toString()}`);
    if (seq !== pickerState.reqSeq) return;
    renderResults(items, q);
  } catch (err) {
    if (seq !== pickerState.reqSeq) return;
    const list = byId("picker-list");
    if (list) list.textContent = "";
    setStatus("Failed to load picker items: " + err.message, true);
  }
}

function onSearchInput(ev) {
  const q = ev.target ? ev.target.value : "";
  if (pickerState.debounceId !== null) window.clearTimeout(pickerState.debounceId);
  pickerState.debounceId = window.setTimeout(() => {
    pickerState.debounceId = null;
    fetchPicker(q);
  }, 180);
}

function onKeyDown(ev) {
  const modal = byId("picker-modal");
  if (!modal || modal.hidden) return;
  if (ev.key === "Escape") { ev.preventDefault(); closeItemPicker(); return; }
  if (ev.key !== "Tab") return;
  const focusable = Array.from(modal.querySelectorAll(FOCUSABLE)).filter((n) => n.getClientRects().length > 0);
  if (focusable.length === 0) return;
  const [first, last] = [focusable[0], focusable[focusable.length - 1]];
  if (ev.shiftKey && document.activeElement === first) { ev.preventDefault(); last.focus(); }
  else if (!ev.shiftKey && document.activeElement === last) { ev.preventDefault(); first.focus(); }
}

export function openItemPicker() {
  const modal = byId("picker-modal");
  if (!modal) return;
  pickerState.lastFocused = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  modal.hidden = false;
  const search = byId("picker-search");
  if (search) { search.focus(); search.select(); }
  fetchPicker(search ? search.value : "");
}

export function closeItemPicker() {
  const modal = byId("picker-modal");
  if (!modal || modal.hidden) return;
  if (pickerState.debounceId !== null) {
    window.clearTimeout(pickerState.debounceId);
    pickerState.debounceId = null;
  }
  modal.hidden = true;
  if (pickerState.lastFocused && typeof pickerState.lastFocused.focus === "function") pickerState.lastFocused.focus();
  pickerState.lastFocused = null;
}

export function initItemPicker() {
  if (pickerState.initialized) return;
  const modal = byId("picker-modal");
  if (!modal) return;
  pickerState.initialized = true;
  const closeBtn = byId("picker-close");
  const cancelBtn = byId("picker-cancel");
  const searchInput = byId("picker-search");
  if (closeBtn) closeBtn.addEventListener("click", closeItemPicker);
  if (cancelBtn) cancelBtn.addEventListener("click", closeItemPicker);
  if (searchInput) searchInput.addEventListener("input", onSearchInput);
  modal.addEventListener("click", (ev) => { if (ev.target === modal) closeItemPicker(); });
  document.addEventListener("keydown", onKeyDown);
}
