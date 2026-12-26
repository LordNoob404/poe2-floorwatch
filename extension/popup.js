(function () {
  "use strict";

  const ext = typeof browser !== "undefined" ? browser : chrome;
  const BACKEND_BASE_URL = "http://127.0.0.1:8787";

  const healthDot = document.getElementById("health-dot");
  const healthText = document.getElementById("health-text");
  const searchInfo = document.getElementById("search-info");
  const searchEmpty = document.getElementById("search-empty");
  const searchIdEl = document.getElementById("search-id");
  const searchLeagueEl = document.getElementById("search-league");
  const searchCountEl = document.getElementById("search-count");
  const noticeBanner = document.getElementById("notice-banner");
  const noticeActions = document.getElementById("notice-actions");
  const grantPermBtn = document.getElementById("grant-perm-btn");
  const reloadTabBtn = document.getElementById("reload-tab-btn");
  const labelInput = document.getElementById("label-input");
  const capInput = document.getElementById("cap-input");
  const modeSelect = document.getElementById("mode-select");
  const bootstrapBtn = document.getElementById("bootstrap-btn");
  const cancelBtn = document.getElementById("cancel-btn");
  const refreshIdsBtn = document.getElementById("refresh-ids-btn");
  const progressCard = document.getElementById("progress-card");
  const progressState = document.getElementById("progress-state");
  const progressCounts = document.getElementById("progress-counts");
  const progressBar = document.getElementById("progress-bar");
  const statusMsg = document.getElementById("status-msg");
  const dashboardBtn = document.getElementById("dashboard-btn");

  let backendOnline = false;
  let hasHostPermission = true;
  let requiredOrigins = ["https://www.pathofexile.com/*", "http://127.0.0.1:8787/*"];
  let currentTabId = null;
  let currentSearch = null;
  let currentBootstrap = null;
  let pollTimer = null;

  function isBootstrapActive(status) { return status === "running" || status === "waiting" || status === "uploading"; }

  function clampCapInput() {
    const raw = Number(capInput.value);
    if (!Number.isFinite(raw)) {
      return 250;
    }
    return Math.max(10, Math.min(400, Math.floor(raw)));
  }

  function updateButtons() {
    const active = Boolean(currentBootstrap && isBootstrapActive(currentBootstrap.status));
    const hasSearch = Boolean(currentSearch);
    const canTryBootstrap =
      hasSearch &&
      (currentSearch.resultCount > 0 || (!currentSearch.directLive && hasHostPermission));
    bootstrapBtn.disabled = !(backendOnline && canTryBootstrap && !active);
    cancelBtn.disabled = !active;
    if (refreshIdsBtn) {
      refreshIdsBtn.disabled = !(backendOnline && hasSearch && hasHostPermission && !active);
    }
  }

  function renderProgress(progress) {
    currentBootstrap = progress;
    if (!progress || progress.status === "idle") {
      progressCard.classList.remove("visible");
      updateButtons();
      return;
    }

    progressCard.classList.add("visible");
    const fetched = typeof progress.fetched === "number" ? progress.fetched : 0;
    const total = typeof progress.total === "number" ? progress.total : 0;
    const pct = total > 0 ? Math.min(100, Math.round((fetched / total) * 100)) : 0;

    progressState.textContent = progress.status.toUpperCase();
    progressCounts.textContent = `${fetched} / ${total}`;
    progressBar.style.width = `${progress.status === "completed" ? 100 : pct}%`;

    progressBar.className = "progress-bar";
    if (progress.status === "waiting") {
      progressBar.classList.add("waiting");
    } else if (progress.status === "error" || progress.status === "aborted") {
      progressBar.classList.add("error");
    }

    statusMsg.className = "status-msg";
    if (progress.status === "error" || progress.status === "aborted") {
      statusMsg.classList.add("error");
    } else if (progress.status === "completed") {
      statusMsg.classList.add("ok");
    }

    if (progress.waitMs > 0 && progress.status === "waiting") {
      const waitSec = (progress.waitMs / 1000).toFixed(1);
      statusMsg.textContent = progress.message || `Waiting ${waitSec}s (${progress.reason || "rate limit"})`;
    } else {
      statusMsg.textContent = progress.message || progress.error || "";
    }

    if (isBootstrapActive(progress.status)) {
      startPolling();
    } else {
      stopPolling();
    }
    updateButtons();
  }

  function startPolling() {
    if (pollTimer !== null) {
      return;
    }
    pollTimer = setInterval(async () => {
      try {
        const status = await ext.runtime.sendMessage({ type: "GET_BOOTSTRAP_STATUS" });
        renderProgress(status);
      } catch (_) {
        stopPolling();
      }
    }, 450);
  }

  function stopPolling() {
    if (pollTimer !== null) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
  }

  async function checkHealth() {
    try {
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), 2500);
      const response = await fetch(`${BACKEND_BASE_URL}/api/health`, {
        signal: controller.signal,
      });
      clearTimeout(timer);

      if (!response.ok) {
        throw new Error(`HTTP ${response.status}`);
      }

      const data = await response.json();
      backendOnline = true;
      healthDot.className = data && data.fx_stale ? "dot warn" : "dot ok";
      healthText.textContent = data && data.fx_stale ? "FX Stale" : "Connected";
    } catch (_) {
      backendOnline = false;
      healthDot.className = "dot err";
      healthText.textContent = "Offline";
    }
    updateButtons();
  }

  function defaultLabelForSearch(search) {
    if (search && typeof search.inferredLabel === "string" && search.inferredLabel.trim()) {
      return search.inferredLabel.trim();
    }
    return `${(search && search.league) || "PoE2"} - ${(search && search.searchId) || ""}`;
  }

  function updateNoticeBanner(search, permOk) {
    if (!noticeBanner) {
      return;
    }
    let message = "";
    let showGrant = false;
    let showReload = false;

    if (!permOk) {
      message = "Site access for Path of Exile Trade is not granted yet. Click 'Grant Site Access', then reload the search tab.";
      showGrant = true;
    } else if (search && search.directLive && search.resultCount === 0) {
      message = "Live Search tab detected (0 cached IDs). Open the regular search page once to capture IDs for bootstrap.";
    } else if (search && search.resultCount === 0) {
      message = "Search detected, but listing IDs haven't been captured yet (tab may have loaded before the extension). Click 'Reload Search Tab' or click Bootstrap to fetch them.";
      showReload = true;
    } else if (search && search.unbootstrapped) {
      message = "Hits received for an unbootstrapped search. Click Bootstrap Watchlist to train the model.";
    }

    if (message) {
      noticeBanner.textContent = message;
      noticeBanner.classList.add("visible");
    } else {
      noticeBanner.textContent = "";
      noticeBanner.classList.remove("visible");
    }

    if (noticeActions && grantPermBtn && reloadTabBtn) {
      grantPermBtn.style.display = showGrant ? "block" : "none";
      reloadTabBtn.style.display = showReload ? "block" : "none";
      if (showGrant || showReload) {
        noticeActions.classList.add("visible");
      } else {
        noticeActions.classList.remove("visible");
      }
    }
  }

  async function loadTabState() {
    try {
      const state = await ext.runtime.sendMessage({ type: "GET_TAB_STATE" });
      currentTabId = state && state.tabId !== undefined ? state.tabId : null;
      currentSearch = state && state.search ? state.search : null;
      hasHostPermission = state && state.hasHostPermission !== undefined ? Boolean(state.hasHostPermission) : true;
      if (state && Array.isArray(state.requiredOrigins) && state.requiredOrigins.length > 0) {
        requiredOrigins = state.requiredOrigins;
      }

      if (currentSearch) {
        searchInfo.style.display = "grid";
        searchEmpty.style.display = "none";
        searchIdEl.textContent = currentSearch.searchId;
        searchIdEl.title = currentSearch.searchId;
        searchLeagueEl.textContent = currentSearch.league || "-";
        searchCountEl.textContent =
          currentSearch.total && currentSearch.total !== currentSearch.resultCount
            ? `${currentSearch.resultCount} (${currentSearch.total} total)`
            : String(currentSearch.resultCount);

        if (!labelInput.value.trim()) {
          labelInput.value = defaultLabelForSearch(currentSearch);
        }
      } else {
        searchInfo.style.display = "none";
        searchEmpty.style.display = "block";
      }

      updateNoticeBanner(currentSearch, hasHostPermission);
      if (globalThis.FloorWatchPopupHealth && typeof globalThis.FloorWatchPopupHealth.setContext === "function") {
        globalThis.FloorWatchPopupHealth.setContext({ tabId: currentTabId, searchId: currentSearch ? currentSearch.searchId : "", url: (state && state.tabUrl) || "", isLiveUrl: Boolean(state && state.isLiveUrl) });
      }
      if (globalThis.FloorWatchPopupQueue) globalThis.FloorWatchPopupQueue.setContext({ tabId: currentTabId, search: currentSearch, backendOnline });
      if (state && state.bootstrap) { renderProgress(state.bootstrap); }
    } catch (_) {
      searchInfo.style.display = "none";
      searchEmpty.style.display = "block";
      updateNoticeBanner(null, true);
    }
    updateButtons();
  }

  bootstrapBtn.addEventListener("click", async () => {
    if (!currentSearch) {
      return;
    }
    const maxItems = clampCapInput();
    capInput.value = String(maxItems);
    const label = labelInput.value.trim() || defaultLabelForSearch(currentSearch);

    bootstrapBtn.disabled = true;
    try {
      const res = await ext.runtime.sendMessage({
        type: "START_BOOTSTRAP",
        tabId: currentTabId,
        searchId: currentSearch.searchId,
        label,
        maxItems,
        sampleMode: modeSelect ? modeSelect.value : "balanced",
      });

      if (res && !res.started) {
        renderProgress({
          status: "error",
          fetched: 0,
          total: 0,
          waitMs: 0,
          reason: "start_failed",
          message: res.error || "Could not start bootstrap.",
          error: res.error || "Could not start bootstrap.",
        });
      } else if (res && res.status) {
        renderProgress(res.status);
        startPolling();
      }
    } catch (err) {
      renderProgress({
        status: "error",
        fetched: 0,
        total: 0,
        waitMs: 0,
        reason: "error",
        message: err instanceof Error ? err.message : String(err),
        error: err instanceof Error ? err.message : String(err),
      });
    }
  });

  cancelBtn.addEventListener("click", async () => {
    cancelBtn.disabled = true;
    try {
      const res = await ext.runtime.sendMessage({ type: "CANCEL_BOOTSTRAP" });
      if (res && res.status) {
        renderProgress(res.status);
      }
    } catch (_) {}
  });

  if (refreshIdsBtn) {
    refreshIdsBtn.addEventListener("click", async () => {
      if (!currentSearch) {
        return;
      }
      refreshIdsBtn.disabled = true;
      refreshIdsBtn.textContent = "Checking...";
      try {
        const res = await ext.runtime.sendMessage({
          type: "REFRESH_SOLD_IDS",
          tabId: currentTabId,
          searchId: currentSearch.searchId,
        });
        if (res && res.ok) {
          renderProgress({
            status: "completed",
            fetched: 0,
            total: 0,
            waitMs: 0,
            reason: "refresh_ids",
            message: `Refreshed live IDs: ${res.marked_gone} gone (${res.estimated_sold} likely sold).`,
          });
        } else {
          renderProgress({
            status: "error",
            fetched: 0,
            total: 0,
            waitMs: 0,
            reason: "refresh_ids_failed",
            message: (res && res.error) || "Could not refresh sold IDs.",
            error: (res && res.error) || "Could not refresh sold IDs.",
          });
        }
      } catch (err) {
        renderProgress({
          status: "error",
          fetched: 0,
          total: 0,
          waitMs: 0,
          reason: "refresh_ids_failed",
          message: err instanceof Error ? err.message : String(err),
          error: err instanceof Error ? err.message : String(err),
        });
      } finally {
        refreshIdsBtn.textContent = "Refresh Sold IDs (1 search)";
        updateButtons();
      }
    });
  }

  dashboardBtn.addEventListener("click", () => {
    ext.tabs.create({ url: BACKEND_BASE_URL });
  });

  if (grantPermBtn) {
    grantPermBtn.addEventListener("click", async () => {
      try {
        if (ext.permissions && typeof ext.permissions.request === "function") {
          const granted = await ext.permissions.request({ origins: requiredOrigins });
          if (granted) {
            await loadTabState();
          }
        }
      } catch (_) {}
    });
  }

  if (reloadTabBtn) {
    reloadTabBtn.addEventListener("click", async () => {
      if (currentTabId === null) {
        return;
      }
      reloadTabBtn.disabled = true;
      reloadTabBtn.textContent = "Reloading...";
      try {
        await ext.runtime.sendMessage({ type: "RELOAD_TAB", tabId: currentTabId });
        setTimeout(() => {
          reloadTabBtn.disabled = false;
          reloadTabBtn.textContent = "Reload Search Tab";
          loadTabState();
        }, 2500);
      } catch (_) {
        reloadTabBtn.disabled = false;
        reloadTabBtn.textContent = "Reload Search Tab";
      }
    });
  }

  if (ext.runtime && ext.runtime.onMessage) {
    ext.runtime.onMessage.addListener((message) => {
      if (message && message.type === "BOOTSTRAP_PROGRESS" && message.progress) {
        renderProgress(message.progress);
      }
    });
  }

  window.addEventListener("unload", stopPolling);

  checkHealth();
  loadTabState();
})();
