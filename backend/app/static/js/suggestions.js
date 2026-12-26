import { apiJson, el, safeHttpUrl, showToast } from "./api.js";
import { fmtExalt, fmtNum, fmtPctFraction } from "./format.js";
import { humanizeBucketKey } from "./humanize.js";
import { focusStatCurve, initStatCurve, loadStatCurve } from "./stat_curve_chart.js";
import { loadWatchlists } from "./watchlists.js";

const sugState = { initialized: false, statusFilter: "pending", items: [], pendingCount: 0, loading: false };

function fmtDiffVal(val, kind) {
  if (typeof val !== "number" || !Number.isFinite(val)) return "—";
  if (kind === "pct") return val <= 1.0 ? fmtPctFraction(val) : val.toFixed(1) + "%";
  return fmtExalt(val);
}

function updateBadge() {
  const badge = document.getElementById("suggestions-badge");
  if (!badge) return;
  const n = Math.max(0, sugState.pendingCount);
  badge.hidden = n <= 0;
  badge.textContent = n > 99 ? "99+" : String(n);
  badge.title = n > 0 ? `${n} pending config ${n === 1 ? "suggestion" : "suggestions"}` : "";
}

function readNested(obj, key) {
  if (!obj || typeof obj !== "object") return undefined;
  return key in obj ? obj[key] : (obj.tiers && typeof obj.tiers === "object" ? obj.tiers[key] : undefined);
}

function extractDiffRows(sug) {
  const ds = (sug && sug.diff_summary && typeof sug.diff_summary === "object") ? sug.diff_summary : {};
  const tiers = (sug && sug.suggested_tiers && typeof sug.suggested_tiers === "object") ? sug.suggested_tiers : {};
  const beforeObj = ds.before || ds.current || null;
  const afterObj = ds.after || ds.suggested || null;
  const specs = [
    ["t3_discount_pct", "T3 Jackpot Discount", "pct", tiers.t3_discount_pct],
    ["t2_discount_pct", "T2 Great Discount", "pct", tiers.t2_discount_pct],
    ["t1_discount_pct", "T1 Notable Discount", "pct", tiers.t1_discount_pct],
    ["min_savings_exalt", "Min Savings", "ex", sug ? sug.suggested_min_savings_exalt : undefined],
  ];
  return specs.map(([key, label, kind, fallbackAfter]) => {
    let before;
    let after;
    const entry = ds[key] || (ds.tiers && ds.tiers[key]);
    if (entry && typeof entry === "object" && ("before" in entry || "after" in entry || "old" in entry || "new" in entry)) {
      before = entry.before !== undefined ? entry.before : entry.old;
      after = entry.after !== undefined ? entry.after : entry.new;
    } else if (beforeObj || afterObj) {
      before = readNested(beforeObj, key);
      after = readNested(afterObj, key);
    } else {
      before = ds["old_" + key];
      after = ds["new_" + key];
    }
    return { label, kind, before, after: after === undefined || after === null ? fallbackAfter : after };
  });
}

function buildRationale(sug) {
  const sig = typeof sug.oof_sigma === "number" && Number.isFinite(sug.oof_sigma) ? sug.oof_sigma : null;
  const p20 = sug.p20_exalt;
  const parts = [];
  if (sig !== null) {
    if (sig >= 0.75) parts.push("High market price variance — wider discount gates filter out noise.");
    else if (sig <= 0.25) parts.push("Tight, predictable market — sharper discount gates catch smaller flips.");
    else parts.push("Moderate market spread — balanced discount gates calibrated from recent listings.");
  }
  if (typeof p20 === "number" && Number.isFinite(p20)) {
    parts.push(`Floor sits near ${fmtExalt(p20)}.`);
  }
  return parts.join(" ");
}

function buildDriverChips(sug) {
  const drivers = sug && sug.top_drivers;
  const wrap = el("div", "sug-drivers");
  if (!Array.isArray(drivers) || drivers.length === 0) {
    wrap.appendChild(el("span", "desired-empty", "No dominant price drivers reported."));
    return wrap;
  }
  drivers.slice(0, 6).forEach((d) => {
    if (!d || typeof d !== "object") {
      wrap.appendChild(el("span", "sug-driver-chip mono", String(d)));
      return;
    }
    const statHash = d.stat_hash || d.target || "";
    const chip = el("button", "sug-driver-chip sug-driver-btn");
    chip.type = "button";
    chip.title = "Click to inspect this stat's price & corruption curve above";
    chip.appendChild(el("span", "", d.label || d.name || statHash || d.feature || "mod"));
    const metric = d.spearman_r ?? d.corr ?? d.rho ?? d.weight ?? d.importance ?? d.score;
    if (typeof metric === "number" && Number.isFinite(metric)) {
      const signed = d.spearman_r !== undefined || d.corr !== undefined || d.rho !== undefined;
      chip.appendChild(el("span", "sug-driver-metric mono", `${signed && metric > 0 ? "+" : ""}${metric.toFixed(2)}`));
    }
    if (sug.source_search_id && statHash) {
      chip.addEventListener("click", () => focusStatCurve(sug.source_search_id, statHash));
    }
    wrap.appendChild(chip);
  });
  return wrap;
}

function buildDiffTable(sug) {
  const wrap = el("div", "sug-diff-wrap");
  const table = el("table", "sug-diff-table");
  const thead = document.createElement("thead");
  const hr = document.createElement("tr");
  [["Setting", ""], ["Current", "num"], ["", "sug-diff-arrow"], ["Suggested", "num"]].forEach(([t, cls]) => hr.appendChild(el("th", cls, t)));
  thead.appendChild(hr);
  const tbody = document.createElement("tbody");
  extractDiffRows(sug).forEach((row) => {
    const tr = document.createElement("tr");
    tr.append(
      el("td", "", row.label),
      el("td", "num mono", fmtDiffVal(row.before, row.kind)),
      el("td", "sug-diff-arrow", "→"),
      el("td", "num mono sug-diff-after", fmtDiffVal(row.after, row.kind)),
    );
    tbody.appendChild(tr);
  });
  table.append(thead, tbody);
  wrap.appendChild(table);
  return wrap;
}

async function runSuggestionAction(sug, action, btn) {
  const key = sug.suggestion_key;
  if (!key) return;
  if (btn) btn.disabled = true;
  try {
    const res = await apiJson(`/api/suggestions/${encodeURIComponent(key)}/${action}`, { method: "POST" });
    if (action === "apply") {
      const n = Array.isArray(res.updated_search_ids) ? res.updated_search_ids.length : 0;
      showToast(`Applied suggestion for ${sug.item_name || key}${n > 0 ? ` (${n} updated)` : ""}`, "ok");
      await loadWatchlists();
    } else {
      showToast(`Dismissed suggestion for ${sug.item_name || key}`, "ok");
    }
    if (sug.status === "pending" && sugState.pendingCount > 0) {
      sugState.pendingCount -= 1;
      updateBadge();
    }
    await loadSuggestions();
  } catch (err) {
    showToast(`Failed to ${action} suggestion: ${err.message}`, "err");
    if (btn) btn.disabled = false;
  }
}

function formatSpreadLabel(sigma) {
  if (typeof sigma !== "number" || !Number.isFinite(sigma)) return "—";
  if (sigma <= 0.25) return `Tight (${fmtNum(sigma, 2)})`;
  if (sigma <= 0.70) return `Medium (${fmtNum(sigma, 2)})`;
  return `Wide (${fmtNum(sigma, 2)})`;
}

function buildSuggestionCard(sug) {
  const status = String(sug.status || "pending").toLowerCase();
  const card = el("article", `sug-card status-${status}`);
  const header = el("div", "sug-header");
  const titleBox = el("div");
  titleBox.appendChild(el("h3", "sug-title", sug.item_name || sug.item_group || "Suggestion"));
  const sub = el("div", "sug-sub");
  const bktLabel = !sug.bucket_key || sug.bucket_key === "__pool__"
    ? "All Pool Listings"
    : humanizeBucketKey(sug.bucket_key).label;
  const bktChip = el("span", "chip", bktLabel);
  if (sug.bucket_key && sug.bucket_key !== "__pool__") bktChip.title = sug.bucket_key;
  sub.append(el("span", "", sug.league || "—"), bktChip);
  titleBox.appendChild(sub);
  header.append(titleBox, el("span", `badge sug-status-${status}`, status));

  const stats = el("div", "sug-stats");
  [
    ["Samples", String(sug.sample_count ?? 0)],
    ["Floor (P20)", fmtExalt(sug.p20_exalt)],
    ["Typical (P50)", fmtExalt(sug.p50_exalt)],
    ["Spread", formatSpreadLabel(sug.oof_sigma)],
  ].forEach(([l, v]) => {
    const box = el("div", "stat-box");
    box.append(el("span", "meta-label", l), el("span", "stat-val mono", v));
    stats.appendChild(box);
  });

  const rationaleText = buildRationale(sug);
  const rationaleEl = rationaleText ? el("div", "sug-rationale", rationaleText) : null;

  const driversBox = el("div");
  driversBox.append(el("div", "sug-section-label", "Top Price Drivers (click to graph)"), buildDriverChips(sug));
  const diffBox = el("div");
  diffBox.append(el("div", "sug-section-label", "Recommended Alert Thresholds"), buildDiffTable(sug));

  const actions = el("div", "sug-actions");
  const safeTradeUrl = safeHttpUrl(sug.trade_url);
  if (safeTradeUrl) {
    const link = el("a", "trade-link", "Open Narrowed Search ↗");
    link.href = safeTradeUrl; link.target = "_blank"; link.rel = "noopener noreferrer";
    actions.appendChild(link);
  } else {
    actions.appendChild(el("span", "item-base", sug.price_max_exalt ? `Max ${fmtExalt(sug.price_max_exalt)}` : ""));
  }
  const btns = el("div", "sug-btn-group");
  if (status !== "dismissed") {
    const dBtn = el("button", "btn btn-secondary btn-sm", "Dismiss");
    dBtn.type = "button"; dBtn.addEventListener("click", () => runSuggestionAction(sug, "dismiss", dBtn));
    btns.appendChild(dBtn);
  }
  if (status !== "applied") {
    const aBtn = el("button", "btn btn-primary btn-sm", "Apply Thresholds");
    aBtn.type = "button"; aBtn.addEventListener("click", () => runSuggestionAction(sug, "apply", aBtn));
    btns.appendChild(aBtn);
  }
  actions.appendChild(btns);
  card.append(header, stats);
  if (rationaleEl) card.appendChild(rationaleEl);
  card.append(driversBox, diffBox, actions);
  return card;
}

function renderSuggestions() {
  const grid = document.getElementById("suggestions-grid");
  const countEl = document.getElementById("suggestions-count");
  if (countEl) countEl.textContent = `${sugState.items.length} ${sugState.items.length === 1 ? "suggestion" : "suggestions"}`;
  if (!grid) return;
  grid.textContent = "";
  if (sugState.items.length === 0) {
    grid.appendChild(
      el(
        "div",
        "empty-state",
        sugState.statusFilter
          ? `No ${sugState.statusFilter} suggestions yet. Click "Generate Suggestions" to analyze watchlists with 200+ listings.`
          : 'No suggestions generated yet. Click "Generate Suggestions" to calibrate thresholds from your pools.'
      )
    );
    return;
  }
  sugState.items.forEach((sug) => grid.appendChild(buildSuggestionCard(sug)));
}

export async function generateSuggestionsNow(btn) {
  if (btn) {
    btn.disabled = true;
    btn.textContent = "Generating...";
  }
  try {
    const created = await apiJson("/api/suggestions/generate", { method: "POST" });
    const n = Array.isArray(created) ? created.length : 0;
    showToast(n > 0 ? `Generated ${n} auto-tuned suggestion${n === 1 ? "" : "s"}` : "No watchlists met the 200-sample threshold yet", n > 0 ? "ok" : "warn");
    await loadSuggestions();
  } catch (err) {
    showToast("Failed to generate suggestions: " + err.message, "err");
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "Generate Suggestions";
    }
  }
}

export async function loadSuggestions() {
  if (sugState.loading) return;
  sugState.loading = true;
  const refreshBtn = document.getElementById("btn-sug-refresh");
  if (refreshBtn) refreshBtn.disabled = true;
  const url = sugState.statusFilter ? "/api/suggestions?status=" + encodeURIComponent(sugState.statusFilter) : "/api/suggestions";
  try {
    const data = await apiJson(url);
    const list = Array.isArray(data) ? data : (data && Array.isArray(data.suggestions) ? data.suggestions : []);
    sugState.items = list;
    if (sugState.statusFilter === "pending") sugState.pendingCount = list.length;
    else if (!sugState.statusFilter) sugState.pendingCount = list.filter((s) => s && s.status === "pending").length;
    updateBadge();
    renderSuggestions();
    loadStatCurve();
  } catch (err) {
    showToast("Failed to load suggestions: " + err.message, "err");
  } finally {
    sugState.loading = false;
    if (refreshBtn) refreshBtn.disabled = false;
  }
}

export function initSuggestions() {
  if (sugState.initialized) return loadSuggestions();
  sugState.initialized = true;
  const select = document.getElementById("sug-filter-status");
  if (select) {
    sugState.statusFilter = select.value;
    select.addEventListener("change", (ev) => { sugState.statusFilter = ev.target.value || ""; loadSuggestions(); });
  }
  const btn = document.getElementById("btn-sug-refresh");
  if (btn) btn.addEventListener("click", loadSuggestions);
  const genBtn = document.getElementById("btn-sug-generate");
  if (genBtn) genBtn.addEventListener("click", () => generateSuggestionsNow(genBtn));
  initStatCurve();
  return loadSuggestions();
}
