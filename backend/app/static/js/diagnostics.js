import { apiJson, el, showToast } from "./api.js";
import { fmtTimeShort } from "./format.js";

const MAX_LOG_BUFFER = 500;
const FETCH_LIMIT = 200;

const diag = {
  initialized: false, health: null, healthError: "", entries: [],
  seenKeys: new Set(), expandedKeys: new Set(), totalBuffered: 0,
  sseSubscribers: 0, errorCount: 0, filterLevel: "", filterScope: "", loading: false,
};

const normLvl = (raw) => {
  const s = String(raw || "info").toLowerCase();
  return s === "warning" ? "warn" : s;
};
const logKey = (e) => (e && e.id != null ? "id:" + e.id : `${e.ts || ""}|${e.level || ""}|${e.scope || ""}|${e.message || ""}`);
const hasMeta = (e) => Boolean(e && e.meta && typeof e.meta === "object" && Object.keys(e.meta).length > 0);
const matchesFilter = (e) => (!diag.filterLevel || normLvl(e.level) === diag.filterLevel) && (!diag.filterScope || String(e.scope || "") === diag.filterScope);
const lvlClass = (lvl) => (lvl === "error" || lvl === "warn" || lvl === "debug" ? "log-pill log-" + lvl : "log-pill log-info");

function sortNewestFirst(list) {
  return list.slice().sort(function (a, b) {
    if (typeof a.id === "number" && typeof b.id === "number" && a.id !== b.id) return b.id - a.id;
    return (Date.parse(b.ts || "") || 0) - (Date.parse(a.ts || "") || 0);
  });
}

function updateErrorBadge() {
  const badge = document.getElementById("diag-error-badge");
  if (!badge) return;
  badge.hidden = diag.errorCount <= 0;
  badge.textContent = diag.errorCount > 99 ? "99+" : String(Math.max(0, diag.errorCount));
  badge.title = diag.errorCount > 0 ? `${diag.errorCount} recent ${diag.errorCount === 1 ? "error" : "errors"}` : "";
}

function renderMetrics() {
  const box = document.getElementById("diag-metrics");
  if (!box) return;
  box.textContent = "";
  const h = diag.health;
  const backendOk = Boolean(h && String(h.status).toLowerCase() === "ok");
  const cards = [
    ["Backend Status", h ? String(h.status).toUpperCase() : "Offline", backendOk ? "ok" : "error", diag.healthError],
    ["FX Status", h ? (h.fx_stale ? "Stale" : "Fresh") : "—", h ? (h.fx_stale ? "warn" : "ok") : "neutral", ""],
    ["Active Watchlists", h && Number.isFinite(Number(h.watchlists)) ? String(h.watchlists) : "—", "neutral", ""],
    ["SSE Subscribers", String(diag.sseSubscribers), diag.sseSubscribers > 0 ? "ok" : "neutral", ""],
    ["Buffered Logs", String(diag.totalBuffered), "neutral", ""],
    ["Recent Errors", String(diag.errorCount), diag.errorCount > 0 ? "error" : "ok", ""],
  ];
  cards.forEach(function ([label, value, tone, tip]) {
    const card = el("div", "diag-metric-card tone-" + tone);
    card.appendChild(el("div", "diag-metric-label", label));
    const val = el("div", "diag-metric-value mono", value);
    if (tip) val.title = tip;
    card.appendChild(val);
    box.appendChild(card);
  });
}

function renderLogsTable() {
  const tbody = document.getElementById("diag-tbody");
  const countEl = document.getElementById("diag-log-count");
  const visible = diag.entries.filter(matchesFilter);
  if (countEl) countEl.textContent = `${visible.length} ${visible.length === 1 ? "log" : "logs"}`;
  if (!tbody) return;
  tbody.textContent = "";
  if (visible.length === 0) {
    const emptyTr = el("tr", "empty-row");
    const emptyTd = el("td", "", "No diagnostic logs match the current filter.");
    emptyTd.colSpan = 5;
    emptyTr.appendChild(emptyTd);
    tbody.appendChild(emptyTr);
    return;
  }
  visible.forEach(function (entry) {
    const key = logKey(entry);
    const lvl = normLvl(entry.level);
    const metaPresent = hasMeta(entry);
    const isExpanded = metaPresent && diag.expandedKeys.has(key);
    const tr = el("tr", `log-row${metaPresent ? " log-row-expandable" : ""}${lvl === "error" ? " log-row-error" : ""}`);
    const toggleMeta = function () {
      if (!metaPresent) return;
      if (diag.expandedKeys.has(key)) diag.expandedKeys.delete(key);
      else diag.expandedKeys.add(key);
      renderLogsTable();
    };
    if (metaPresent) tr.addEventListener("click", toggleMeta);

    const timeTd = el("td", "mono", fmtTimeShort(entry.ts));
    if (entry.ts) timeTd.title = String(entry.ts);
    const lvlTd = el("td");
    lvlTd.appendChild(el("span", lvlClass(lvl), lvl));
    const scopeTd = el("td");
    scopeTd.appendChild(el("span", "log-scope-chip mono", entry.scope || "general"));
    const searchText = entry.search_id ? String(entry.search_id) : "—";
    const searchTd = el("td", "mono log-search-cell", searchText);
    if (entry.search_id) searchTd.title = searchText;

    const msgTd = el("td");
    const line = el("div", "log-msg-line");
    line.appendChild(el("span", "log-msg-text", entry.message || ""));
    if (metaPresent) {
      const btn = el("button", "log-meta-toggle mono", isExpanded ? "Hide meta" : "Meta");
      btn.type = "button";
      btn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        toggleMeta();
      });
      line.appendChild(btn);
    }
    msgTd.appendChild(line);
    if (isExpanded) msgTd.appendChild(el("pre", "log-meta-pre mono", JSON.stringify(entry.meta, null, 2)));

    tr.append(timeTd, lvlTd, scopeTd, searchTd, msgTd);
    tbody.appendChild(tr);
  });
}

function renderAll() {
  renderMetrics();
  renderLogsTable();
  updateErrorBadge();
}

export async function loadDiagnostics() {
  if (diag.loading) return;
  diag.loading = true;
  const refreshBtn = document.getElementById("btn-diag-refresh");
  if (refreshBtn) refreshBtn.disabled = true;
  const params = new URLSearchParams();
  if (diag.filterLevel) params.set("level", diag.filterLevel);
  if (diag.filterScope) params.set("scope", diag.filterScope);
  params.set("limit", String(FETCH_LIMIT));

  try {
    const [healthRes, logsRes] = await Promise.allSettled([
      apiJson("/api/health"),
      apiJson("/api/logs?" + params.toString()),
    ]);
    if (healthRes.status === "fulfilled") {
      diag.health = healthRes.value;
      diag.healthError = "";
    } else {
      diag.health = null;
      diag.healthError = healthRes.reason ? healthRes.reason.message : "Health check failed";
    }
    if (logsRes.status === "fulfilled" && logsRes.value) {
      const data = logsRes.value;
      diag.entries = sortNewestFirst(Array.isArray(data.entries) ? data.entries : []);
      diag.seenKeys = new Set(diag.entries.map(logKey));
      diag.totalBuffered = Number.isFinite(Number(data.total)) ? Number(data.total) : diag.entries.length;
      diag.sseSubscribers = Number.isFinite(Number(data.sse_subscribers)) ? Number(data.sse_subscribers) : 0;
      if (!diag.filterLevel && !diag.filterScope) {
        diag.errorCount = diag.entries.filter((item) => normLvl(item.level) === "error").length;
      }
      diag.expandedKeys.forEach((k) => { if (!diag.seenKeys.has(k)) diag.expandedKeys.delete(k); });
    } else if (logsRes.status === "rejected") {
      showToast("Failed to load logs: " + (logsRes.reason ? logsRes.reason.message : "error"), "err");
    }
    renderAll();
  } finally {
    diag.loading = false;
    if (refreshBtn) refreshBtn.disabled = false;
  }
}

async function clearLogs() {
  const btn = document.getElementById("btn-diag-clear");
  if (btn) btn.disabled = true;
  try {
    await apiJson("/api/logs", { method: "DELETE" });
    diag.entries = [];
    diag.seenKeys.clear();
    diag.expandedKeys.clear();
    diag.totalBuffered = 0;
    diag.errorCount = 0;
    renderAll();
    showToast("Diagnostic logs cleared", "ok");
  } catch (err) {
    showToast("Clear logs failed: " + err.message, "err");
  } finally {
    if (btn) btn.disabled = false;
  }
}

function exportVisibleJson() {
  const visible = diag.entries.filter(matchesFilter);
  const stamp = new Date().toISOString().replace(/[:.]/g, "-").slice(0, 19);
  const url = URL.createObjectURL(new Blob([JSON.stringify(visible, null, 2)], { type: "application/json" }));
  const link = document.createElement("a");
  link.href = url;
  link.download = `floorwatch-logs-${stamp}.json`;
  document.body.appendChild(link);
  link.click();
  document.body.removeChild(link);
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  showToast(`Exported ${visible.length} log entries`, "ok");
}

export function appendLogEvent(entry) {
  if (!entry || typeof entry !== "object") return;
  const key = logKey(entry);
  if (diag.seenKeys.has(key)) return;
  diag.seenKeys.add(key);
  diag.entries.unshift(entry);
  if (diag.entries.length > MAX_LOG_BUFFER) {
    const removed = diag.entries.pop();
    if (removed) {
      diag.seenKeys.delete(logKey(removed));
      diag.expandedKeys.delete(logKey(removed));
    }
  }
  diag.totalBuffered += 1;
  if (normLvl(entry.level) === "error") diag.errorCount += 1;
  updateErrorBadge();
  const diagView = document.getElementById("view-diagnostics");
  if (diagView && !diagView.hidden) {
    renderMetrics();
    renderLogsTable();
  }
}

export function initDiagnostics() {
  if (diag.initialized) return loadDiagnostics();
  diag.initialized = true;
  const bind = (id, evName, fn) => {
    const node = document.getElementById(id);
    if (node) node.addEventListener(evName, fn);
  };
  bind("diag-filter-level", "change", (ev) => { diag.filterLevel = ev.target.value || ""; loadDiagnostics(); });
  bind("diag-filter-scope", "change", (ev) => { diag.filterScope = ev.target.value || ""; loadDiagnostics(); });
  bind("btn-diag-refresh", "click", loadDiagnostics);
  bind("btn-diag-clear", "click", clearLogs);
  bind("btn-diag-export", "click", exportVisibleJson);
  renderAll();
  return loadDiagnostics();
}