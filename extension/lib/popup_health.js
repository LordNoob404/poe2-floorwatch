(function (root) {
  "use strict";

  const STATUS_LABELS = {
    connected: "Connected", idle: "Idle", reconnecting: "Reconnecting",
    stale: "Stale", disconnected: "Disconnected", error: "Error", backend_offline: "Backend Offline",
  };
  const WS_BADGES = {
    connected: { label: "WS Live", cls: "lh-ws-connected" },
    reconnecting: { label: "WS Reconnecting", cls: "lh-ws-reconnecting" },
    disconnected: { label: "WS Disconnected", cls: "lh-ws-disconnected" },
  };
  const WS_STYLE_ID = "lh-ws-styles";

  function formatWsBadge(wsState) {
    return typeof wsState === "string" && WS_BADGES[wsState] ? { ...WS_BADGES[wsState] } : null;
  }

  function ensureWsStyles() {
    if (typeof document === "undefined" || typeof document.getElementById !== "function" || document.getElementById(WS_STYLE_ID)) return;
    const host = document.head || document.documentElement;
    if (!host || typeof document.createElement !== "function") return;
    const style = document.createElement("style");
    style.id = WS_STYLE_ID;
    style.textContent = [
      ".lh-reconnecting { background: rgba(245, 158, 11, 0.18); color: #fcd34d; border: 1px solid rgba(245, 158, 11, 0.45); }",
      ".lh-disconnected { background: rgba(239, 68, 68, 0.2); color: #fca5a5; border: 1px solid rgba(239, 68, 68, 0.45); }",
      ".lh-tabs { display: flex; flex-direction: column; gap: 3px; margin-bottom: 6px; }",
      ".lh-tab-row { display: flex; align-items: center; justify-content: space-between; gap: 6px; font-size: 10.5px; color: #cbd5e1; }",
      ".lh-tab-label { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-family: ui-monospace, SFMono-Regular, Consolas, monospace; color: #94a3b8; }",
      ".lh-ws-badge { font-size: 9.5px; font-weight: 700; padding: 1px 6px; border-radius: 999px; white-space: nowrap; letter-spacing: 0.02em; }",
      ".lh-ws-connected { background: rgba(16, 185, 129, 0.18); color: #6ee7b7; border: 1px solid rgba(16, 185, 129, 0.4); }",
      ".lh-ws-reconnecting { background: rgba(245, 158, 11, 0.18); color: #fcd34d; border: 1px solid rgba(245, 158, 11, 0.4); }",
      ".lh-ws-disconnected { background: rgba(239, 68, 68, 0.22); color: #fca5a5; border: 1px solid rgba(239, 68, 68, 0.5); }",
    ].join("\n");
    host.appendChild(style);
  }

  function formatAge(ageMs) {
    if (typeof ageMs !== "number" || !Number.isFinite(ageMs) || ageMs < 0) return "none";
    const sec = Math.floor(ageMs / 1000);
    if (sec < 60) return `${sec}s ago`;
    const min = Math.floor(sec / 60);
    return min < 60 ? `${min}m ago` : `${Math.floor(min / 60)}h ${min % 60}m ago`;
  }

  function createController() {
    if (typeof document === "undefined") return null;
    const ext = root.browser || root.chrome || null;
    const el = (id) => document.getElementById(id);
    const pillEl = el("lh-status-pill"), lastHitEl = el("lh-last-hit"), queueEl = el("lh-queue");
    const errorsEl = el("lh-errors"), flushBtn = el("lh-flush-btn"), cbEl = el("lh-autorefresh-cb");
    const hintEl = el("lh-autorefresh-hint"), logsEl = el("lh-logs");
    const verifyBtn = el("verify-sold-btn"), verifyMsgEl = el("verify-sold-msg");
    if (!pillEl || !logsEl) return null;
    ensureWsStyles();

    let tabsEl = el("lh-tabs");
    if (!tabsEl && logsEl.parentNode && typeof document.createElement === "function") {
      tabsEl = document.createElement("div");
      tabsEl.id = "lh-tabs";
      tabsEl.className = "lh-tabs";
      logsEl.parentNode.insertBefore(tabsEl, logsEl);
    }

    let ctx = { tabId: null, searchId: "", url: "", isLiveUrl: false };
    let backendOnline = true;
    let verifying = false;
    const findTab = (s) => (s && Array.isArray(s.tabs) && ctx.tabId !== null ? s.tabs.find((t) => t.tabId === ctx.tabId) || null : null);
    const syncVerifyBtn = () => { if (verifyBtn) verifyBtn.disabled = !(backendOnline && ctx.searchId && !verifying); };

    function renderTabs(tabs) {
      if (!tabsEl) return;
      tabsEl.textContent = "";
      const list = Array.isArray(tabs) ? tabs : [];
      if (list.length === 0) {
        if (tabsEl.style) tabsEl.style.display = "none";
        return;
      }
      if (tabsEl.style) tabsEl.style.display = "flex";
      for (const tab of list) {
        const row = document.createElement("div");
        row.className = "lh-tab-row";
        const label = document.createElement("span");
        label.className = "lh-tab-label";
        const idText = tab.searchId ? (tab.searchId.length > 14 ? `${tab.searchId.slice(0, 14)}…` : tab.searchId) : `Tab #${tab.tabId}`;
        label.textContent = `${idText} (${formatAge(tab.lastCaptureAgeMs)})`;
        label.title = tab.url || idText;
        row.appendChild(label);
        const badge = formatWsBadge(tab.wsState);
        if (badge) {
          const pill = document.createElement("span");
          pill.className = `lh-ws-badge ${badge.cls}`;
          pill.textContent = badge.label;
          row.appendChild(pill);
        }
        tabsEl.appendChild(row);
      }
    }

    function renderSnapshot(snapshot) {
      const s = snapshot || { status: "backend_offline", queueDepth: 0, errorCount: 0, lastCaptureAgeMs: null, tabs: [] };
      const status = STATUS_LABELS[s.status] ? s.status : "error";
      backendOnline = s.backendOnline !== false && status !== "backend_offline";
      pillEl.textContent = STATUS_LABELS[status];
      pillEl.className = `lh-pill lh-${status}`;
      renderTabs(s.tabs);
      const tabEntry = findTab(s);
      const ageMs = tabEntry && tabEntry.lastCaptureAgeMs !== null ? tabEntry.lastCaptureAgeMs : s.lastCaptureAgeMs;
      if (lastHitEl) lastHitEl.textContent = formatAge(ageMs);
      if (queueEl) queueEl.textContent = String(s.queueDepth || 0);
      if (errorsEl) errorsEl.textContent = String(s.errorCount || 0);
      if (flushBtn) flushBtn.disabled = !(s.queueDepth > 0);
      syncVerifyBtn();
      if (cbEl) {
        const eligible = Boolean(ctx.isLiveUrl && ctx.tabId !== null);
        cbEl.disabled = !eligible;
        cbEl.checked = Boolean(tabEntry && tabEntry.autoRefresh);
        if (hintEl) {
          const paused = tabEntry && tabEntry.autoRefreshPausedReason;
          hintEl.textContent = paused ? `Paused: ${paused}` : !eligible ? "Open /live tab" : cbEl.checked ? "Active (12m)" : "Off";
          hintEl.className = paused ? "lh-hint warn" : "lh-hint";
        }
      }
    }

    function renderLogs(logs) {
      logsEl.textContent = "";
      const items = Array.isArray(logs) ? logs.slice(-3).reverse() : [];
      if (items.length === 0) {
        const empty = document.createElement("div");
        empty.className = "lh-log-empty";
        empty.textContent = "No recent logs.";
        logsEl.appendChild(empty);
        return;
      }
      for (const entry of items) {
        const row = document.createElement("div");
        const lvl = entry.level === "error" || entry.level === "warn" ? entry.level : "info";
        row.className = `lh-log-line lh-lvl-${lvl}`;
        row.textContent = `${lvl === "error" ? "ERR" : lvl === "warn" ? "WRN" : "INF"} ${entry.message || ""}`;
        row.title = `[${entry.scope || "general"}] ${entry.message || ""}`;
        logsEl.appendChild(row);
      }
    }

    async function refresh() {
      if (!ext || !ext.runtime || typeof ext.runtime.sendMessage !== "function") return;
      try {
        const [health, logRes] = await Promise.all([
          ext.runtime.sendMessage({ type: "GET_LIVE_HEALTH" }),
          ext.runtime.sendMessage({ type: "GET_LOGS", limit: 3 }),
        ]);
        renderSnapshot(health);
        renderLogs(logRes && logRes.logs);
      } catch (_) {}
    }

    if (cbEl) {
      cbEl.addEventListener("change", async () => {
        if (!ext || !ext.runtime || ctx.tabId === null) return;
        try {
          const res = await ext.runtime.sendMessage({
            type: "SET_TAB_AUTO_REFRESH", tabId: ctx.tabId, searchId: ctx.searchId, url: ctx.url, enabled: cbEl.checked,
          });
          if (res && res.snapshot) renderSnapshot(res.snapshot);
        } catch (_) {}
      });
    }

    if (flushBtn) {
      flushBtn.addEventListener("click", async () => {
        if (!ext || !ext.runtime) return;
        flushBtn.disabled = true;
        try {
          const res = await ext.runtime.sendMessage({ type: "FLUSH_RETRIES" });
          if (res && res.snapshot) renderSnapshot(res.snapshot);
        } catch (_) {}
      });
    }

    if (verifyBtn) {
      const setVerifyMsg = (cls, text) => {
        if (!verifyMsgEl) return;
        verifyMsgEl.className = cls ? `status-msg ${cls}` : "status-msg";
        verifyMsgEl.textContent = text;
      };
      verifyBtn.addEventListener("click", async () => {
        if (!ext || !ext.runtime || !ctx.searchId || verifying) return;
        verifying = true;
        verifyBtn.disabled = true;
        verifyBtn.textContent = "Verifying...";
        setVerifyMsg("", "Checking candidates via /fetch...");
        try {
          const res = await ext.runtime.sendMessage({ type: "VERIFY_SOLD_LISTINGS", tabId: ctx.tabId, searchId: ctx.searchId });
          if (res && res.ok) {
            setVerifyMsg("ok", `Checked ${res.checked || 0}: ${res.verified_gone || 0} gone, ${res.high_confidence_sold || 0} high-conf sold, ${res.repriced || 0} repriced.`);
          } else {
            setVerifyMsg("error", (res && res.error) || "Sold verification failed.");
          }
        } catch (err) {
          setVerifyMsg("error", err instanceof Error ? err.message : String(err));
        } finally {
          verifying = false;
          verifyBtn.textContent = "Verify Sold (/fetch)";
          syncVerifyBtn();
          refresh();
        }
      });
    }

    function setContext(nextCtx) {
      ctx = {
        tabId: nextCtx && typeof nextCtx.tabId === "number" ? nextCtx.tabId : null,
        searchId: (nextCtx && nextCtx.searchId) || "",
        url: (nextCtx && nextCtx.url) || "",
        isLiveUrl: Boolean(nextCtx && nextCtx.isLiveUrl),
      };
      syncVerifyBtn();
      refresh();
    }

    const pollTimer = setInterval(refresh, 5000);
    if (typeof window !== "undefined") window.addEventListener("unload", () => clearInterval(pollTimer));
    refresh();
    return { setContext, refresh, renderSnapshot, renderTabs, renderLogs };
  }

  const api = { formatAge, formatWsBadge, STATUS_LABELS, createController };
  root.FloorWatchPopupHealth = createController() || api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof globalThis !== "undefined" ? globalThis : self);
